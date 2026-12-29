"""WiFiSense Mapper — Central DataUpdateCoordinator.

Orchestrates all data collection: router polling, CSI state reading,
vacuum map fetching, and spatial engine updates.

Update cycle (runs every ``poll_interval`` seconds):
  1. Poll router client → update router_clients dict.
  2. Query CSI node states from hass.states.
  3. Feed RSSI + CSI data into SpatialGrid per floor.
  4. Update BaselineLearner for each floor.
  5. Compute anomaly scores.
  6. (Optional) Fetch vacuum map image bytes.
  7. (Optional) Trigger async heatmap render in executor.

Thread safety:
  All state mutations happen inside the async coordinator update,
  which is serialized by the HA event loop. Executor jobs (heatmap
  rendering, router polling via tplinkrouterc6u) run in threads but
  only produce data that is consumed after they return.
"""

from __future__ import annotations

import logging
from collections import deque
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .clients.base import APStats, ClientInfo
from .const import (
    CONF_ADAPTIVE_POLLING,
    CONF_ALLOW_HOSTNAME_FALLBACK,
    CONF_AUTO_SYNC_HA_PERSONS,
    CONF_DECO_ANCHORS,
    CONF_EXCLUDED_PERSONS,
    CONF_FAST_EVENT_PUSH,
    CONF_MICRO_ZONES,
    CONF_PERSON_TAGS,
    CONF_POLL_INTERVAL,
    CONF_RF_COINCIDENCE_WINDOW_S,
    CONF_RF_OFF_DELAY,
    CONF_RF_PROXIMITY_THRESHOLD_M,
    CONF_RF_SENSING_ENABLED,
    CONF_RF_SENSITIVITY,
    CONF_RF_WALL_BLEED_SUPPRESSION,
    CONF_ROUTER_HOST,
    CONF_ROUTER_TYPE,
    CONF_STALE_MAC_THRESHOLD_HOURS,
    CONF_STATIONARY_DEVICES,
    CONF_USE_BLE_TRACKERS,
    CONF_USE_COMPANION_APP,
    CONF_VACUUM_ENTITIES,
    DEFAULT_ADAPTIVE_POLLING,
    DEFAULT_ALLOW_HOSTNAME_FALLBACK,
    DEFAULT_ANOMALY_THRESHOLD,
    DEFAULT_AUTO_SYNC_HA_PERSONS,
    DEFAULT_FAST_EVENT_PUSH,
    DEFAULT_GRID_RESOLUTION,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_RF_COINCIDENCE_WINDOW_S,
    DEFAULT_RF_OFF_DELAY,
    DEFAULT_RF_PROXIMITY_THRESHOLD_M,
    DEFAULT_RF_SENSING_ENABLED,
    DEFAULT_RF_SENSITIVITY,
    DEFAULT_RF_WALL_BLEED_SUPPRESSION,
    DEFAULT_STALE_MAC_THRESHOLD_HOURS,
    DEFAULT_USE_BLE_TRACKERS,
    DEFAULT_USE_COMPANION_APP,
    DOMAIN,
    ISSUE_COMPANION_UNREACHABLE,
    ISSUE_CSI_NODES_UNAVAILABLE,
    ISSUE_NO_AREAS_CONFIGURED,
    ISSUE_ROUTER_MISSING_CREDENTIALS,
    ISSUE_ROUTER_UNREACHABLE,
    ISSUE_STALE_PERSON_MAC,
    ISSUE_UNASSIGNED_APS,
    ISSUE_UNIFI_NOT_LOADED,
    LAYER_ANOMALY,
    LAYER_COVERAGE,
    LAYER_MOTION,
    LAYER_RF_LINKS,
    LAYER_SIGNAL,
    LAYER_VARIANCE,
    STATE_AWAY,
)
from .csi_discovery import CSINodeInfo, discover_csi_nodes
from .engine.baseline import BaselineLearner
from .engine.grid import SpatialGrid
from .engine.heatmap import HeatmapRenderer
from .engine.localization import MicroZone, PersonLocalizationEngine
from .engine.rf_crosscheck import RFCrossCheckEngine, RFCrossCheckResult
from .engine.rf_sensing import (
    RFPerturbationDetector,
    RFSensingSnapshot,
)
from .engine.vacuum_align import VacuumMapAligner
from .engine.vacuum_map_parser import VacuumMapFeatures, parse_vacuum_map_image
from .issues import (
    ROUTER_ISSUE_KEYS,
    async_clear_router_issues,
    async_create_entry_issue,
    async_delete_entry_issue,
)
from .person_sync import (
    SyncedPersonProfile,
    discover_ha_person_profiles,
    is_wifisense_entity,
    match_bssid_to_ap,
    normalize_hostname,
)
from .registry_helpers import get_all_areas, get_all_floors, get_floor_for_area
from .vacuum_helpers import (
    VacuumMapSource,
    async_fetch_map_image,
    discover_vacuum_maps,
)

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

    from .clients.base import RouterClient

_LOGGER = logging.getLogger(__name__)


class LogBufferHandler(logging.Handler):
    """In-memory ring buffer capturing recent log records for UI troubleshooting."""

    def __init__(self, capacity: int = 50) -> None:
        super().__init__()
        self.buffer: deque[str] = deque(maxlen=capacity)
        self.setFormatter(
            logging.Formatter(
                "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                datefmt="%H:%M:%S",
            )
        )

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            self.buffer.append(msg)
        except Exception:  # noqa: BLE001, S110
            pass


_LOG_BUFFER = LogBufferHandler(capacity=50)
_LOGGER.addHandler(_LOG_BUFFER)
logging.getLogger("custom_components.wifisense_mapper").addHandler(_LOG_BUFFER)


class WiFiSenseCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Central coordinator for all WiFiSense Mapper data."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        router_client: RouterClient | None,
    ) -> None:
        poll_interval = entry.options.get(
            "poll_interval",
            entry.data.get("poll_interval", DEFAULT_POLL_INTERVAL),
        )
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=poll_interval),
            config_entry=entry,
        )

        self.entry = entry
        self.router_client = router_client

        self.anomaly_threshold: float = entry.options.get(
            "anomaly_threshold", DEFAULT_ANOMALY_THRESHOLD
        )
        self.heatmap_enabled: bool = entry.options.get("heatmap_enabled", True)

        self.fast_event_push: bool = entry.options.get(
            CONF_FAST_EVENT_PUSH,
            entry.data.get(CONF_FAST_EVENT_PUSH, DEFAULT_FAST_EVENT_PUSH),
        )
        self.auto_sync_ha_persons: bool = bool(
            entry.options.get(
                CONF_AUTO_SYNC_HA_PERSONS,
                entry.data.get(
                    CONF_AUTO_SYNC_HA_PERSONS, DEFAULT_AUTO_SYNC_HA_PERSONS
                ),
            )
        )
        self.use_companion_app_sensors: bool = bool(
            entry.options.get(
                CONF_USE_COMPANION_APP,
                entry.data.get(CONF_USE_COMPANION_APP, DEFAULT_USE_COMPANION_APP),
            )
        )
        self.use_ble_trackers: bool = bool(
            entry.options.get(
                CONF_USE_BLE_TRACKERS,
                entry.data.get(CONF_USE_BLE_TRACKERS, DEFAULT_USE_BLE_TRACKERS),
            )
        )
        self.allow_hostname_fallback: bool = bool(
            entry.options.get(
                CONF_ALLOW_HOSTNAME_FALLBACK,
                entry.data.get(
                    CONF_ALLOW_HOSTNAME_FALLBACK, DEFAULT_ALLOW_HOSTNAME_FALLBACK
                ),
            )
        )
        self.stale_mac_threshold_hours: float = float(
            entry.options.get(
                CONF_STALE_MAC_THRESHOLD_HOURS,
                entry.data.get(
                    CONF_STALE_MAC_THRESHOLD_HOURS, DEFAULT_STALE_MAC_THRESHOLD_HOURS
                ),
            )
        )
        raw_excluded = entry.options.get(
            CONF_EXCLUDED_PERSONS,
            entry.data.get(CONF_EXCLUDED_PERSONS, []),
        )
        self.excluded_persons: set[str] = (
            {str(p).strip().lower() for p in raw_excluded if p}
            if isinstance(raw_excluded, (list, tuple, set))
            else set()
        )
        self._unsub_listeners: list[Any] = []
        self._person_unsub_listeners: list[Any] = []
        self._fast_debounce_handle: Any = None
        self._updating_fast: bool = False
        self._external_trackers: dict[str, str] = {}  # entity_id -> orig_mac
        self._learned_bssid_map: dict[str, str] = {}  # bssid -> ap_mac
        self._persisted_person_state: dict[str, Any] = {}
        self._client_first_seen_ts: dict[str, float] = {}
        self._initial_router_poll_done: bool = False
        self._person_sync_profiles: dict[str, SyncedPersonProfile] = {}
        self._person_tracker_memberships: dict[str, frozenset[str]] = {}
        self._warned_randomized_macs: set[str] = set()
        self._warned_missing_person_tags: set[str] = set()
        self._last_stale_person_mac_key: tuple[str, ...] = ()
        self._stale_person_mac_details: list[str] = []

        # Live data
        self.router_clients: dict[str, ClientInfo] = {}  # mac → ClientInfo
        self.ap_stats: dict[str, APStats] = {}  # mac → APStats
        self.csi_nodes: list[CSINodeInfo] = []
        self.vacuum_sources: list[VacuumMapSource] = []

        # Spatial engine — keyed by floor_id
        self.grids: dict[str, SpatialGrid] = {}
        self.baselines: dict[str, BaselineLearner] = {}
        self.aligners: dict[str, VacuumMapAligner] = {}
        self.heatmap_images: dict[str, dict[str, bytes]] = {}
        # floor_id → {layer_name → PNG bytes}

        self.localization_engine = PersonLocalizationEngine()
        self._renderer = HeatmapRenderer()
        self._scanning: bool = True

        # RF Disturbance & Motion Sensing (Deco Mesh Backhaul + Stationary IoT)
        self.rf_sensing_enabled: bool = entry.options.get(
            CONF_RF_SENSING_ENABLED,
            entry.data.get(CONF_RF_SENSING_ENABLED, DEFAULT_RF_SENSING_ENABLED),
        )
        self.rf_sensitivity: str = entry.options.get(
            CONF_RF_SENSITIVITY, DEFAULT_RF_SENSITIVITY
        )
        self.rf_off_delay: float = float(
            entry.options.get(CONF_RF_OFF_DELAY, DEFAULT_RF_OFF_DELAY)
        )
        self.adaptive_polling: bool = entry.options.get(
            CONF_ADAPTIVE_POLLING,
            entry.data.get(CONF_ADAPTIVE_POLLING, DEFAULT_ADAPTIVE_POLLING),
        )
        self.rf_detector = RFPerturbationDetector(
            sensitivity=self.rf_sensitivity,
            off_delay_sec=self.rf_off_delay,
            min_dwell_sec=180.0,
        )
        forced_stationary = entry.options.get(CONF_STATIONARY_DEVICES, [])
        if forced_stationary and isinstance(forced_stationary, list):
            self.rf_detector.classifier.set_forced_stationary(forced_stationary)
        person_tags = entry.options.get(CONF_PERSON_TAGS, {})
        if person_tags and isinstance(person_tags, dict):
            self.rf_detector.classifier.set_excluded_macs(list(person_tags.keys()))

        self.rf_proximity_threshold_m: float = float(
            entry.options.get(
                CONF_RF_PROXIMITY_THRESHOLD_M,
                entry.data.get(
                    CONF_RF_PROXIMITY_THRESHOLD_M, DEFAULT_RF_PROXIMITY_THRESHOLD_M
                ),
            )
        )
        self.rf_coincidence_window_s: float = float(
            entry.options.get(
                CONF_RF_COINCIDENCE_WINDOW_S,
                entry.data.get(
                    CONF_RF_COINCIDENCE_WINDOW_S, DEFAULT_RF_COINCIDENCE_WINDOW_S
                ),
            )
        )
        self.rf_wall_bleed_suppression: bool = bool(
            entry.options.get(
                CONF_RF_WALL_BLEED_SUPPRESSION,
                entry.data.get(
                    CONF_RF_WALL_BLEED_SUPPRESSION, DEFAULT_RF_WALL_BLEED_SUPPRESSION
                ),
            )
        )
        self.rf_crosscheck_engine = RFCrossCheckEngine(
            proximity_threshold_m=self.rf_proximity_threshold_m,
            coincidence_window_s=self.rf_coincidence_window_s,
            wall_bleed_suppression=self.rf_wall_bleed_suppression,
        )
        self.rf_crosscheck_results: dict[str, RFCrossCheckResult] = {}
        self.rf_snapshot: RFSensingSnapshot = RFSensingSnapshot()

        # Health, outage detection & transition logging state
        self.router_available: bool = True
        self.router_consecutive_failures: int = 0
        self.router_last_error: str | None = None
        self.active_issues: set[str] = set()
        self._last_unassigned_aps: tuple[str, ...] = ()
        self._last_unavailable_csi_nodes: tuple[str, ...] = ()
        self._failed_vacuum_sources: set[str] = set()
        self._failed_heatmap_layers: set[tuple[str, str]] = set()
        self._warned_no_rssi: bool = False
        self._fast_update_error_logged: bool = False

    def _extract_filtered_person_trackers(
        self, state: Any
    ) -> frozenset[str]:
        """Extract non-WiFiSense device_tracker entity IDs from a person.* state."""
        if state is None:
            return frozenset()
        raw = (getattr(state, "attributes", None) or {}).get("device_trackers") or []
        if not isinstance(raw, (list, tuple, set)):
            return frozenset()
        return frozenset(
            tid.strip()
            for tid in raw
            if isinstance(tid, str)
            and tid.strip().startswith("device_tracker.")
            and not is_wifisense_entity(self.hass, tid.strip())
        )

    def export_person_sync_state(self) -> dict[str, Any]:
        """Export learned BSSID mappings and per-person known MACs/hostnames for storage."""
        persons: dict[str, Any] = {}
        for key, tracker in self.localization_engine.trackers.items():
            persons[key] = {
                "known_macs": sorted(tracker.known_macs),
                "known_hostnames": sorted(tracker.known_hostnames),
                "mac_last_seen": {
                    mac: float(ts)
                    for mac, ts in tracker.mac_last_seen.items()
                    if isinstance(ts, (int, float))
                },
            }
        return {
            "learned_bssid_map": dict(self._learned_bssid_map),
            "persons": persons,
        }

    def restore_person_sync_state(self, data: dict[str, Any]) -> None:
        """Restore learned BSSID mappings and per-person known MACs/hostnames from storage."""
        from .clients.base import RouterClient

        if not isinstance(data, dict):
            return

        raw_bssid_map = data.get("learned_bssid_map")
        if isinstance(raw_bssid_map, dict):
            for raw_bssid, raw_ap in raw_bssid_map.items():
                norm_bssid = RouterClient.normalize_mac(str(raw_bssid))
                norm_ap = RouterClient.normalize_mac(str(raw_ap))
                if norm_bssid and norm_ap:
                    self._learned_bssid_map[norm_bssid] = norm_ap

        raw_persons = data.get("persons")
        if isinstance(raw_persons, dict):
            self._persisted_person_state = dict(raw_persons)
            for key, tracker in self.localization_engine.trackers.items():
                self._merge_persisted_state_into_tracker(key, tracker)

    def _merge_persisted_state_into_tracker(self, key: str, tracker: Any) -> None:
        """Merge persisted known MACs, hostnames, and last-seen timestamps into a tracker."""
        from .clients.base import RouterClient

        saved = self._persisted_person_state.get(key)
        if not isinstance(saved, dict):
            return
        for raw_mac in saved.get("known_macs") or []:
            norm_mac = RouterClient.normalize_mac(str(raw_mac))
            if norm_mac:
                tracker.known_macs.add(norm_mac)
        for raw_host in saved.get("known_hostnames") or []:
            norm_host = normalize_hostname(str(raw_host))
            if norm_host:
                tracker.known_hostnames.add(norm_host)
        raw_last_seen = saved.get("mac_last_seen")
        if isinstance(raw_last_seen, dict):
            for raw_mac, ts in raw_last_seen.items():
                norm_mac = RouterClient.normalize_mac(str(raw_mac))
                if norm_mac and isinstance(ts, (int, float)):
                    existing_ts = tracker.mac_last_seen.get(norm_mac, 0.0)
                    tracker.mac_last_seen[norm_mac] = max(existing_ts, float(ts))
        tracker.latest_state.known_macs = sorted(tracker.known_macs)

    def sync_ha_persons(self) -> bool:
        """Reconcile HA person.* entities and manual person_tags into localization trackers.

        Returns True if any tracker's known MACs, synced trackers, or companion/BLE sensors changed.
        """
        from .clients.base import RouterClient

        changed = False
        before_snapshot: dict[str, tuple[Any, ...]] = {
            key: (
                frozenset(t.known_macs),
                tuple(t.synced_macs),
                tuple(t.synced_device_trackers),
            )
            for key, t in self.localization_engine.trackers.items()
        }
        before_companion_sensors = frozenset(
            sid
            for p in self._person_sync_profiles.values()
            if p.companion_app
            for sid in p.companion_app.sensor_entity_ids
        )
        before_ble_sensors = frozenset(
            sid
            for p in self._person_sync_profiles.values()
            if p.ble_room
            for sid in p.ble_room.sensor_entity_ids
        )

        # A. Auto-sync all HA person.* entities with Wi-Fi, BLE, or Companion App trackers
        if self.auto_sync_ha_persons:
            profiles = discover_ha_person_profiles(
                self.hass,
                excluded_persons=self.excluded_persons,
                include_companion=self.use_companion_app_sensors,
                include_ble=self.use_ble_trackers,
            )
            self._person_sync_profiles = profiles
            for person_eid, profile in profiles.items():
                tracker = self.localization_engine.get_tracker_by_person(person_eid)
                if tracker is None:
                    tracker = self.localization_engine.configure_person(
                        mac=profile.synced_macs[0] if profile.synced_macs else "",
                        person_entity_id=person_eid,
                        person_name=profile.person_name,
                        tracker_key=person_eid,
                    )
                    changed = True
                else:
                    tracker.person_entity_id = person_eid
                    tracker.latest_state.person_entity_id = person_eid
                    if profile.person_name:
                        tracker.person_name = profile.person_name
                        tracker.latest_state.person_name = profile.person_name

                self._merge_persisted_state_into_tracker(tracker.tracker_key, tracker)

                tracker.synced_macs = list(profile.synced_macs)
                all_synced_tids = list(profile.router_tracker_entity_ids)
                if profile.companion_app and profile.companion_app.tracker_entity_id:
                    all_synced_tids.append(profile.companion_app.tracker_entity_id)
                all_synced_tids.extend(profile.ble_tracker_entity_ids)
                tracker.synced_device_trackers = all_synced_tids
                tracker.latest_state.synced_device_trackers = list(all_synced_tids)
                tracker.latest_state.companion_app_linked = (
                    profile.companion_app is not None
                )
                tracker.latest_state.ble_room_linked = profile.ble_room is not None
                self._person_tracker_memberships[person_eid] = frozenset(
                    all_synced_tids
                )

                for smac in profile.synced_macs:
                    tracker.known_macs.add(smac)
                    if RouterClient.is_randomized_mac(smac):
                        self._warn_if_randomized_mac(
                            smac, profile.person_name, person_eid
                        )
                for raw_host in profile.synced_hostnames.values():
                    norm_host = normalize_hostname(raw_host)
                    if norm_host:
                        tracker.known_hostnames.add(norm_host)

                tracker.latest_state.known_macs = sorted(tracker.known_macs)
                if not tracker.mac and profile.synced_macs:
                    first_mac = profile.synced_macs[0]
                    tracker.set_active_mac(
                        first_mac,
                        source="ha_person_sync",
                        is_randomized=RouterClient.is_randomized_mac(first_mac),
                    )
                elif (
                    tracker.mac
                    and tracker.latest_state.mac_resolution_source == "manual_tag"
                    and tracker.mac in profile.synced_macs
                ):
                    tracker.latest_state.mac_resolution_source = "ha_person_sync"
                    tracker.latest_state.is_randomized_mac = (
                        RouterClient.is_randomized_mac(tracker.mac)
                    )
        else:
            self._person_sync_profiles = {}

        # B. Merge manual CONF_PERSON_TAGS (preserving MAC-keyed standalone tags)
        person_tags: dict[str, Any] = self.entry.options.get(
            CONF_PERSON_TAGS, self.entry.data.get(CONF_PERSON_TAGS, {})
        )
        existing_person_ids: set[str] = set()
        if hasattr(self.hass.states, "async_entity_ids"):
            existing_person_ids = set(self.hass.states.async_entity_ids("person"))

        if isinstance(person_tags, dict):
            for raw_mac, tag_data in person_tags.items():
                norm_mac = RouterClient.normalize_mac(raw_mac) or raw_mac.lower()
                person_entity_id: str | None = None
                person_name: str | None = None
                if isinstance(tag_data, str):
                    person_entity_id = tag_data
                    person_name = tag_data.split(".")[-1].replace("_", " ").title()
                elif isinstance(tag_data, dict):
                    person_entity_id = tag_data.get("person_entity_id")
                    person_name = tag_data.get("person_name")

                if person_entity_id:
                    existing_tracker = self.localization_engine.get_tracker_by_person(
                        person_entity_id
                    )
                    if existing_tracker is not None:
                        existing_tracker.manual_macs.add(norm_mac)
                        existing_tracker.known_macs.add(norm_mac)
                        existing_tracker.latest_state.known_macs = sorted(
                            existing_tracker.known_macs
                        )
                        tracker = existing_tracker
                    else:
                        tracker = self.localization_engine.configure_person(
                            mac=norm_mac,
                            person_entity_id=person_entity_id,
                            person_name=person_name,
                        )
                        tracker.manual_macs.add(norm_mac)
                        tracker.latest_state.is_randomized_mac = (
                            RouterClient.is_randomized_mac(norm_mac)
                        )
                else:
                    tracker = self.localization_engine.configure_person(
                        mac=norm_mac,
                        person_entity_id=None,
                        person_name=person_name,
                    )
                    tracker.manual_macs.add(norm_mac)
                    tracker.latest_state.is_randomized_mac = (
                        RouterClient.is_randomized_mac(norm_mac)
                    )

                if RouterClient.is_randomized_mac(norm_mac):
                    self._warn_if_randomized_mac(
                        norm_mac,
                        tracker.person_name,
                        person_entity_id,
                    )

                if (
                    person_entity_id
                    and existing_person_ids
                    and self.hass.states.get(person_entity_id) is None
                    and person_entity_id not in self._warned_missing_person_tags
                ):
                    self._warned_missing_person_tags.add(person_entity_id)
                    _LOGGER.warning(
                        "Person tag for MAC %s references missing entity '%s'. "
                        "Update it in Settings → Devices & Services → WiFiSense Mapper → "
                        "Configure → Person Tag Mapping & Wearables.",
                        norm_mac,
                        person_entity_id,
                    )

        # C. Keep RF stationary classifier excluded MACs synchronized
        all_known_macs = sorted(self.localization_engine.all_known_macs())
        if all_known_macs:
            self.rf_detector.classifier.set_excluded_macs(all_known_macs)

        after_snapshot: dict[str, tuple[Any, ...]] = {
            key: (
                frozenset(t.known_macs),
                tuple(t.synced_macs),
                tuple(t.synced_device_trackers),
            )
            for key, t in self.localization_engine.trackers.items()
        }
        after_companion_sensors = frozenset(
            sid
            for p in self._person_sync_profiles.values()
            if p.companion_app
            for sid in p.companion_app.sensor_entity_ids
        )
        after_ble_sensors = frozenset(
            sid
            for p in self._person_sync_profiles.values()
            if p.ble_room
            for sid in p.ble_room.sensor_entity_ids
        )
        return (
            changed
            or before_snapshot != after_snapshot
            or before_companion_sensors != after_companion_sensors
            or before_ble_sensors != after_ble_sensors
        )

    def _warn_if_randomized_mac(
        self,
        mac: str,
        person_name: str,
        person_entity_id: str | None = None,
    ) -> None:
        """Emit a one-time debug note when a locally administered MAC is seen.

        Fixed per-SSID private MACs remain stable on a home network and work normally;
        warnings/repair issues are reserved for actual staleness or rotation.
        """
        norm = mac.lower()
        if norm in self._warned_randomized_macs:
            return
        self._warned_randomized_macs.add(norm)
        target = f"{person_name} ({person_entity_id})" if person_entity_id else person_name
        _LOGGER.debug(
            "Locally administered (private/randomized) Wi-Fi MAC %s observed for %s. "
            "Fixed per-SSID private MACs work normally; if this device rotates MACs "
            "periodically, WiFiSense will correlate it via HA Person Sync, Companion App "
            "BSSID/IP, or Private BLE / Bermuda room sensors.",
            norm,
            target,
        )

    def _async_setup_person_membership_listener(self) -> None:
        """Subscribe to HA person.* entities and react ONLY when device_trackers change."""
        for unsub in self._person_unsub_listeners:
            try:
                unsub()
            except Exception:  # noqa: BLE001, S110
                pass
        self._person_unsub_listeners.clear()

        if not self.auto_sync_ha_persons:
            return
        if not hasattr(self.hass.states, "async_entity_ids"):
            return

        from homeassistant.helpers.event import async_track_state_change_event

        person_ids = [
            pid
            for pid in self.hass.states.async_entity_ids("person")
            if pid.lower() not in self.excluded_persons
        ]
        if not person_ids:
            return

        unsub = async_track_state_change_event(
            self.hass,
            person_ids,
            self._async_handle_person_membership_change,
        )
        self._person_unsub_listeners.append(unsub)
        _LOGGER.debug(
            "Registered loop-safe HA person membership listener for %d entities: %s",
            len(person_ids),
            person_ids,
        )

    @callback
    def _async_handle_person_membership_change(self, event: Any) -> None:
        """Handle person.* state change ONLY if non-WiFiSense device_trackers changed."""
        event_data = getattr(event, "data", {})
        entity_id = event_data.get("entity_id", "")
        old_state = event_data.get("old_state")
        new_state = event_data.get("new_state")

        if not entity_id.startswith("person.") or new_state is None:
            return
        if entity_id.lower() in self.excluded_persons:
            return

        old_trackers = self._extract_filtered_person_trackers(old_state)
        new_trackers = self._extract_filtered_person_trackers(new_state)
        if old_trackers == new_trackers:
            # Ignore regular home/not_home/GPS updates to prevent circular loops
            return

        _LOGGER.info(
            "HA person '%s' device_trackers changed (%s -> %s); re-syncing WiFiSense mapping.",
            entity_id,
            sorted(old_trackers),
            sorted(new_trackers),
        )
        changed = self.sync_ha_persons()
        if changed and self.fast_event_push:
            self._async_setup_fast_entity_listeners()

        try:
            self._update_person_localizations()
            self.async_set_updated_data(self._current_data())
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "Failed to refresh person localization after HA person sync: %s", exc
            )

    def _async_setup_fast_entity_listeners(self) -> None:
        """(Re)register fast-path state change listeners for CSI, router trackers, and Companion App sensors."""
        for unsub in self._unsub_listeners:
            try:
                unsub()
            except Exception:  # noqa: BLE001, S110
                pass
        self._unsub_listeners.clear()
        self._external_trackers.clear()

        if not self.fast_event_push:
            return

        from homeassistant.helpers import entity_registry as er
        from homeassistant.helpers.event import async_track_state_change_event

        from .clients.base import RouterClient

        entities_to_track: set[str] = set()

        # Track CSI sensors
        for node in self.csi_nodes:
            if node.motion_score_entity_id:
                entities_to_track.add(node.motion_score_entity_id)
            if node.motion_detected_entity_id:
                entities_to_track.add(node.motion_detected_entity_id)
            if node.presence_entity_id:
                entities_to_track.add(node.presence_entity_id)

        # Track external router device_tracker entities in HA matching ANY known person MAC
        ent_reg = er.async_get(self.hass)
        known_macs = self.localization_engine.all_known_macs()
        clean_mac_map: dict[str, str] = {
            m.lower().replace(":", "").replace("-", ""): m for m in known_macs
        }
        for reg_entry in ent_reg.entities.values():
            if reg_entry.domain == "device_tracker":
                if reg_entry.platform == DOMAIN:
                    continue
                uid = (
                    (reg_entry.unique_id or "")
                    .lower()
                    .replace(":", "")
                    .replace("-", "")
                )
                for clean_mac, orig_mac in clean_mac_map.items():
                    if clean_mac and clean_mac in uid:
                        entities_to_track.add(reg_entry.entity_id)
                        self._external_trackers[reg_entry.entity_id] = orig_mac
                        break

        # Explicitly include synced router trackers & Companion App sensors
        for profile in self._person_sync_profiles.values():
            for tid in profile.router_tracker_entity_ids:
                if is_wifisense_entity(self.hass, tid):
                    continue
                entities_to_track.add(tid)
                if tid not in self._external_trackers:
                    st = self.hass.states.get(tid)
                    raw_mac = (
                        (st.attributes.get("mac") or st.attributes.get("mac_address"))
                        if st is not None
                        else None
                    )
                    norm_mac = RouterClient.normalize_mac(str(raw_mac)) if raw_mac else ""
                    if norm_mac:
                        self._external_trackers[tid] = norm_mac
            if self.use_companion_app_sensors and profile.companion_app:
                if profile.companion_app.tracker_entity_id:
                    entities_to_track.add(profile.companion_app.tracker_entity_id)
                for sid in profile.companion_app.sensor_entity_ids:
                    entities_to_track.add(sid)
            if self.use_ble_trackers:
                for tid in profile.ble_tracker_entity_ids:
                    entities_to_track.add(tid)
                if profile.ble_room:
                    for sid in profile.ble_room.sensor_entity_ids:
                        entities_to_track.add(sid)

        # Defensive guard: filter out any entities belonging to our own domain or person.*
        safe_entities = [
            eid
            for eid in entities_to_track
            if not eid.startswith(f"{DOMAIN}.")
            and f"_{DOMAIN}_" not in eid
            and not eid.startswith("person.")
        ]

        if safe_entities:
            _LOGGER.debug(
                "Registering fast-path state change listener for %d entities: %s",
                len(safe_entities),
                safe_entities,
            )
            unsub = async_track_state_change_event(
                self.hass,
                safe_entities,
                self._async_handle_fast_event,
            )
            self._unsub_listeners.append(unsub)

    def async_setup_event_listeners(self) -> None:
        """Register fast-path state change listeners and loop-safe HA person membership listener."""
        self._async_setup_person_membership_listener()
        self._async_setup_fast_entity_listeners()

    @callback
    def _async_handle_fast_event(self, event: Any) -> None:
        """Handle incoming state change with 250ms debouncing and change validation."""
        if not self._scanning:
            return

        event_data = getattr(event, "data", {})
        entity_id = event_data.get("entity_id", "")
        old_state = event_data.get("old_state")
        new_state = event_data.get("new_state")

        # Ignore unavailable / unknown / empty states
        if new_state is None or new_state.state in ("unknown", "unavailable"):
            return

        # Ignore events where neither state nor attributes changed
        if (
            old_state is not None
            and old_state.state == new_state.state
            and old_state.attributes == new_state.attributes
        ):
            return

        # Defensive guard: Never react to our own integration's entities
        if entity_id.startswith(f"{DOMAIN}.") or f"_{DOMAIN}_" in entity_id:
            return

        if self._fast_debounce_handle is not None:
            self._fast_debounce_handle.cancel()
        self._fast_debounce_handle = self.hass.loop.call_later(
            0.25, self._run_fast_update
        )

    @callback
    def _run_fast_update(self) -> None:
        """Execute in-memory fast-path localization update and notify HA entities."""
        self._fast_debounce_handle = None
        if self._updating_fast or not self._scanning:
            return

        self._updating_fast = True
        try:
            # 1. Update CSI states from HA states
            self._update_csi_states()

            # 2. Update client states from external device_tracker entities if available
            self._update_clients_from_external_trackers()

            # 2.5. Refresh Companion App indicators & HA person sync if present
            if self.auto_sync_ha_persons and self._person_sync_profiles:
                self.sync_ha_persons()

            # 3. Fast localization update
            self._update_person_localizations()

            # 4. Notify HA entities immediately without executor jobs or heatmap rendering
            self._fast_update_error_logged = False
            self.async_set_updated_data(self._current_data())
            _LOGGER.debug("Fast-path localization update dispatched to HA entities.")
        except Exception as exc:  # noqa: BLE001
            if not self._fast_update_error_logged:
                self._fast_update_error_logged = True
                _LOGGER.warning("Fast-path localization update failed: %s", exc)
            else:
                _LOGGER.debug("Fast-path update failed: %s", exc)
        finally:
            self._updating_fast = False

    def _update_clients_from_external_trackers(self) -> None:
        """Update client telemetry from cached external router device_tracker entities."""
        for entity_id, orig_mac in self._external_trackers.items():
            st = self.hass.states.get(entity_id)
            if st is None:
                continue
            attrs = st.attributes
            client = self.router_clients.get(orig_mac)
            if not client:
                client = ClientInfo(mac=orig_mac)
                self.router_clients[orig_mac] = client

            is_home = st.state not in ("not_home", "unavailable", "unknown")
            if client.extra is None:
                client.extra = {}
            client.extra["is_home"] = is_home

            raw_sig = (
                attrs.get("rssi") or attrs.get("signal_level") or attrs.get("signal")
            )
            if isinstance(raw_sig, dict):
                val = (
                    raw_sig.get("band5")
                    or raw_sig.get("band2_4")
                    or raw_sig.get("band6")
                )
                if isinstance(val, (int, float)):
                    client.rssi = int(val)
            elif isinstance(raw_sig, (int, float)):
                val_int = int(raw_sig)
                if val_int < 0:
                    client.rssi = val_int

            ap_val = (
                attrs.get("ap_mac")
                or attrs.get("ap_bssid")
                or attrs.get("bssid")
                or attrs.get("connected_ap")
                or attrs.get("ap")
            )
            if ap_val:
                norm_ap = str(ap_val).strip().lower().replace("-", ":")
                if norm_ap in self.ap_stats:
                    client.ap_mac = norm_ap
                else:
                    matched_mac = next(
                        (
                            ap.mac
                            for ap in self.ap_stats.values()
                            if ap.name
                            and ap.name.lower() == str(ap_val).strip().lower()
                        ),
                        None,
                    )
                    client.ap_mac = matched_mac or norm_ap
            if attrs.get("ip"):
                client.ip = str(attrs["ip"])
            if attrs.get("ssid"):
                client.ssid = str(attrs["ssid"])
            if attrs.get("band"):
                client.band = str(attrs["band"])

    def async_unload_listeners(self) -> None:
        """Unsubscribe all fast-path and person membership event listeners."""
        for unsub in self._unsub_listeners:
            try:
                unsub()
            except Exception:  # noqa: BLE001, S110
                pass
        self._unsub_listeners.clear()
        for unsub in self._person_unsub_listeners:
            try:
                unsub()
            except Exception:  # noqa: BLE001, S110
                pass
        self._person_unsub_listeners.clear()
        self._external_trackers.clear()
        if self._fast_debounce_handle is not None:
            self._fast_debounce_handle.cancel()
            self._fast_debounce_handle = None

    # ─── Initial setup ────────────────────────────────────────────────────────

    async def async_initialize(self) -> None:
        """Discover nodes, initialize grids, and load persisted state."""
        _LOGGER.debug("WiFiSenseCoordinator: initializing")

        # Discover CSI nodes
        self.csi_nodes = discover_csi_nodes(self.hass)
        _LOGGER.info("Found %d CSI node(s)", len(self.csi_nodes))

        # Discover vacuum map sources (include explicitly configured entities)
        configured_vacs: list[str] = list(
            self.entry.options.get(
                CONF_VACUUM_ENTITIES,
                self.entry.data.get(CONF_VACUUM_ENTITIES, []),
            )
            or []
        )
        self.vacuum_sources = discover_vacuum_maps(
            self.hass, additional_entity_ids=configured_vacs or None
        )
        _LOGGER.info("Found %d vacuum map source(s)", len(self.vacuum_sources))
        for vac_eid in configured_vacs:
            if self.hass.states.get(vac_eid) is None:
                _LOGGER.warning(
                    "Configured vacuum map entity '%s' was not found in Home Assistant. "
                    "Update it in Settings → Devices & Services → WiFiSense Mapper → "
                    "Configure → General & Sensing Settings.",
                    vac_eid,
                )

        # Configure micro zones
        micro_zones: list[dict[str, Any]] = self.entry.options.get(
            CONF_MICRO_ZONES, self.entry.data.get(CONF_MICRO_ZONES, [])
        )
        self.localization_engine.set_micro_zones(micro_zones)

        # Configure person trackers (HA person auto-sync + manual person tags)
        self.sync_ha_persons()

        # Check HA Areas registry
        areas = get_all_areas(self.hass)
        if not areas:
            _LOGGER.warning(
                "No Areas are configured in Home Assistant. Room presence, RF motion, "
                "and area coverage entities cannot be created until you define Areas "
                "in Settings → Areas, Labels & Zones and reload WiFiSense Mapper."
            )
            async_create_entry_issue(
                self.hass,
                self.entry.entry_id,
                ISSUE_NO_AREAS_CONFIGURED,
                severity=ir.IssueSeverity.WARNING,
            )
            self.active_issues.add(ISSUE_NO_AREAS_CONFIGURED)
        else:
            async_delete_entry_issue(
                self.hass, self.entry.entry_id, ISSUE_NO_AREAS_CONFIGURED
            )
            self.active_issues.discard(ISSUE_NO_AREAS_CONFIGURED)

        # Initialize grids per floor
        floors = get_all_floors(self.hass)
        for floor in floors:
            if floor.floor_id not in self.grids:
                self.grids[floor.floor_id] = SpatialGrid(
                    floor_id=floor.floor_id,
                    resolution_m=DEFAULT_GRID_RESOLUTION,
                )
            if floor.floor_id not in self.baselines:
                self.baselines[floor.floor_id] = BaselineLearner(floor.floor_id)

        # Fallback: if no floors defined, use a single "default" grid
        if not floors:
            _LOGGER.warning(
                "No floors defined in HA. Using a single default grid. "
                "Consider defining Floors and Areas in Settings → Areas & Zones."
            )
            self.grids.setdefault("default", SpatialGrid(floor_id="default"))
            self.baselines.setdefault("default", BaselineLearner("default"))

        # Seed AP mappings and set CSI node positions from area assignments
        self._apply_ap_mappings()
        self._update_node_positions()

    # ─── Main update cycle ────────────────────────────────────────────────────

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch new data from all sources and update spatial state."""
        if not self._scanning:
            return self._current_data()

        # 0. Fetch & parse vacuum maps (Roborock / Valetudo)
        await self._async_fetch_and_parse_vacuum_maps()

        # 1. Poll router
        if self.router_client:
            poll_error: str | None = None
            issue_type: str | None = None
            try:
                clients = await self.router_client.async_get_clients()
                clients_connected = bool(
                    getattr(self.router_client, "is_connected", True)
                )
                is_bridge = bool(getattr(self.router_client, "is_bridge_mode", False))
                # Avoid a redundant reconnect attempt in the same cycle for direct
                # clients that just failed; still read registry APs in bridge mode.
                if clients_connected or is_bridge:
                    ap_list = await self.router_client.async_get_ap_stats()
                    if ap_list:
                        self.ap_stats = {a.mac: a for a in ap_list}
                if not bool(getattr(self.router_client, "is_connected", True)):
                    poll_error = (
                        getattr(self.router_client, "last_error", None)
                        or "Router client disconnected or unreachable."
                    )
                    issue_type = getattr(
                        self.router_client, "connection_issue_type", None
                    )
                else:
                    self.router_clients = {c.mac: c for c in clients}
                    self._handle_router_poll_success()
            except Exception as exc:  # noqa: BLE001
                poll_error = str(exc) or exc.__class__.__name__
                issue_type = getattr(self.router_client, "connection_issue_type", None)

            if poll_error is not None:
                self._handle_router_poll_failure(poll_error, issue_type)

        # Apply AP mappings regardless of router poll outcome so configured nodes exist
        self._apply_ap_mappings()

        # 2. Read CSI entity states
        self._update_csi_states()

        # 3. Update spatial grids with new RSSI samples
        self._feed_rssi_to_grids()

        # 4. Feed CSI scores to grids
        self._feed_csi_to_grids()

        # 4.5. Update RF link disturbance sensing (Deco backhaul + stationary IoT)
        await self._async_update_rf_sensing()

        # 4.75. Re-sync HA person.* entities & Companion App sensors (handles late-loading integrations)
        if self.sync_ha_persons() and self._unsub_listeners:
            self._async_setup_fast_entity_listeners()

        # 5. Update person localization & activity engine
        self._update_person_localizations()

        # 5.5. Check for stale manual person MAC mappings
        self._check_stale_person_macs()

        # 6. Update baselines and compute anomaly scores
        anomaly_scores: dict[str, dict] = {}
        for floor_id, grid in self.grids.items():
            bl = self.baselines[floor_id]
            bl.update_from_grid(grid)
            scores = bl.compute_anomaly_scores(grid)
            anomaly_scores[floor_id] = scores

        # 7. Render heatmaps (in executor — non-blocking)
        if self.heatmap_enabled:
            await self._async_render_heatmaps(anomaly_scores)

        _LOGGER.debug(
            "Coordinator update complete: %d clients, %d CSI nodes, %d floors",
            len(self.router_clients),
            len(self.csi_nodes),
            len(self.grids),
        )

        return self._current_data(anomaly_scores=anomaly_scores)

    # ─── AP & Node mappings ───────────────────────────────────────────────────

    def _apply_ap_mappings(self) -> None:
        """Apply manual and auto-discovered area/floor assignments to APs and clients."""
        from .clients.base import APStats, RouterClient
        from .registry_helpers import (
            async_sync_device_area,
            auto_link_ap_to_ha_device,
        )

        node_area_map: dict[str, str] = self.entry.options.get("node_area_map", {})
        node_floor_map: dict[str, str] = self.entry.options.get("node_floor_map", {})
        node_coords_map: dict[str, Any] = self.entry.options.get("node_coords_map", {})
        deco_anchors: dict[str, Any] = self.entry.options.get(
            CONF_DECO_ANCHORS, self.entry.data.get(CONF_DECO_ANCHORS, {})
        )
        room_coords_map: dict[str, Any] = self.entry.options.get("room_coords_map", {})
        overwrite_registry: bool = self.entry.options.get(
            "overwrite_ha_device_areas", False
        )

        # 1. Seed any AP configured in options that is not yet in ap_stats
        for raw_mac, area_id in node_area_map.items():
            norm_mac = RouterClient.normalize_mac(raw_mac)
            if not norm_mac:
                continue
            if norm_mac not in self.ap_stats:
                self.ap_stats[norm_mac] = APStats(
                    mac=norm_mac,
                    name=None,
                    area_id=area_id,
                    floor_id=node_floor_map.get(raw_mac)
                    or node_floor_map.get(norm_mac),
                    client_count=0,
                    extra={"configured_in_options": True},
                )
            else:
                self.ap_stats[norm_mac].area_id = area_id
                if raw_mac in node_floor_map or norm_mac in node_floor_map:
                    self.ap_stats[norm_mac].floor_id = node_floor_map.get(
                        raw_mac
                    ) or node_floor_map.get(norm_mac)

        for mac, ap in self.ap_stats.items():
            # 2. Configured options override (node maps & deco anchors)
            anchor = (
                deco_anchors.get(mac)
                or deco_anchors.get(ap.mac)
                or (ap.name and deco_anchors.get(ap.name))
            )
            if anchor and isinstance(anchor, dict):
                if anchor.get("area_id"):
                    ap.area_id = anchor["area_id"]
                if anchor.get("floor_id"):
                    ap.floor_id = anchor["floor_id"]

            if mac in node_area_map:
                ap.area_id = node_area_map[mac]
            if mac in node_floor_map:
                ap.floor_id = node_floor_map[mac]

            # 3. Auto-discovery from HA Device & Area Registry if unassigned
            if not ap.area_id or not ap.floor_id:
                auto_area, auto_floor = auto_link_ap_to_ha_device(
                    self.hass, ap.mac, ap.name
                )
                if not ap.area_id and auto_area:
                    ap.area_id = auto_area
                if not ap.floor_id and auto_floor:
                    ap.floor_id = auto_floor

            # 4. If floor_id is still unassigned but area_id is known, inherit from HA area
            if ap.area_id and not ap.floor_id:
                from .registry_helpers import get_floor_for_area

                area_floor = get_floor_for_area(self.hass, ap.area_id)
                if area_floor:
                    ap.floor_id = area_floor.floor_id

            # 5. Sync area back to HA device registry
            if ap.area_id:
                async_sync_device_area(
                    self.hass,
                    ap.mac,
                    ap.area_id,
                    overwrite=overwrite_registry,
                )

            # 6. Register AP position on floor grid
            floor_id = ap.floor_id or "default"
            grid = self.grids.get(floor_id) or self.grids.get("default")
            if grid:
                if anchor and isinstance(anchor, dict):
                    x_m = float(
                        anchor.get(
                            "x_m", (anchor.get("x_pct", 50.0) / 100.0) * grid.width_m
                        )
                    )
                    y_m = float(
                        anchor.get(
                            "y_m", (anchor.get("y_pct", 50.0) / 100.0) * grid.height_m
                        )
                    )
                    grid.set_ap_marker(
                        ap.mac,
                        ap.name or f"Deco {ap.mac[-5:]}",
                        x_m,
                        y_m,
                        ap.area_id,
                    )
                else:
                    coords = node_coords_map.get(mac) or node_coords_map.get(ap.mac)
                    if (
                        coords
                        and isinstance(coords, (list, tuple))
                        and len(coords) >= 2
                    ):
                        grid.set_ap_marker(
                            ap.mac,
                            ap.name or f"Deco {ap.mac[-5:]}",
                            float(coords[0]),
                            float(coords[1]),
                            ap.area_id,
                        )

        # 6. Apply room label positions onto floor grids
        for r_key, r_info in room_coords_map.items():
            if isinstance(r_info, dict):
                r_floor = r_info.get("floor_id") or "default"
                grid = self.grids.get(r_floor) or self.grids.get("default")
                if grid:
                    grid.set_room_label(
                        area_id=r_info.get("area_id") or r_key,
                        name=r_info.get("name") or r_key,
                        x_m=float(r_info.get("x_m", 0.0)),
                        y_m=float(r_info.get("y_m", 0.0)),
                        segment_id=r_info.get("segment_id"),
                    )

        # Propagate AP area/floor onto associated clients
        for client in self.router_clients.values():
            if client.ap_mac and client.ap_mac in self.ap_stats:
                ap = self.ap_stats[client.ap_mac]
                if ap.area_id and not client.area_id:
                    client.area_id = ap.area_id
                if ap.floor_id and not client.floor_id:
                    client.floor_id = ap.floor_id

        # Check for APs lacking an HA Area assignment
        unassigned = tuple(
            sorted(ap.name or ap.mac for ap in self.ap_stats.values() if not ap.area_id)
        )
        if unassigned:
            if unassigned != self._last_unassigned_aps:
                self._last_unassigned_aps = unassigned
                ap_list_str = ", ".join(unassigned)
                _LOGGER.warning(
                    "WiFiSense Mapper found %d AP/mesh node(s) without a Home Assistant "
                    "Area assignment (%s). Assign them in Settings → Devices & Services → "
                    "WiFiSense Mapper → Configure → Access Points & Deco Hub Placements "
                    "so room presence and coverage work accurately.",
                    len(unassigned),
                    ap_list_str,
                )
                async_create_entry_issue(
                    self.hass,
                    self.entry.entry_id,
                    ISSUE_UNASSIGNED_APS,
                    severity=ir.IssueSeverity.WARNING,
                    translation_placeholders={
                        "count": str(len(unassigned)),
                        "ap_list": ap_list_str,
                    },
                )
                self.active_issues.add(ISSUE_UNASSIGNED_APS)
        elif self._last_unassigned_aps:
            self._last_unassigned_aps = ()
            _LOGGER.info(
                "All discovered AP/mesh nodes are now assigned to Home Assistant Areas."
            )
            async_delete_entry_issue(
                self.hass, self.entry.entry_id, ISSUE_UNASSIGNED_APS
            )
            self.active_issues.discard(ISSUE_UNASSIGNED_APS)

    def _router_host_display(self) -> str:
        """Return a human-readable router host string for logs and repair issues."""
        if self.router_client:
            effective = getattr(self.router_client, "effective_host", "")
            if isinstance(effective, str) and effective.strip():
                return effective.strip()
        data_host = self.entry.data.get(CONF_ROUTER_HOST, "")
        if isinstance(data_host, str) and data_host.strip():
            return data_host.strip()
        return "unknown host"

    def _handle_router_poll_failure(
        self, error_msg: str, issue_type: str | None = None
    ) -> None:
        """Record router outage, log actionable transition messages, and raise Repair issue."""
        self.router_consecutive_failures += 1
        self.router_available = False
        self.router_last_error = error_msg
        self.router_clients = {}

        host_display = self._router_host_display()
        router_type = str(self.entry.data.get(CONF_ROUTER_TYPE, "router"))
        companion = (
            getattr(self.router_client, "companion_integration", None)
            if self.router_client
            else None
        )
        if not isinstance(companion, str):
            companion = None

        if self.router_consecutive_failures == 1:
            if companion and issue_type == ISSUE_COMPANION_UNREACHABLE:
                _LOGGER.error(
                    "WiFiSense Mapper cannot receive router telemetry from companion "
                    "integration '%s' (host: %s): %s. Presence, RSSI, RF motion, and "
                    "tracker entities are now marked unavailable. Verify the router's "
                    "current IP address, update '%s' and WiFiSense Mapper "
                    "(Settings → Devices & Services → WiFiSense Mapper → ⋮ → Reconfigure), "
                    "and set a static DHCP reservation to prevent future IP changes.",
                    companion,
                    host_display,
                    error_msg,
                    companion,
                )
            elif issue_type == ISSUE_ROUTER_MISSING_CREDENTIALS:
                _LOGGER.error(
                    "WiFiSense Mapper router configuration is missing credentials "
                    "(type: %s): %s. Open Settings → Devices & Services → WiFiSense "
                    "Mapper → ⋮ → Reconfigure to update host and password.",
                    router_type,
                    error_msg,
                )
            elif issue_type == ISSUE_UNIFI_NOT_LOADED:
                _LOGGER.error(
                    "WiFiSense Mapper requires the UniFi Network integration to be "
                    "loaded in Home Assistant: %s",
                    error_msg,
                )
            else:
                _LOGGER.error(
                    "WiFiSense Mapper cannot reach router (%s at %s): %s. Presence, "
                    "RSSI, RF motion, and tracker entities are now marked unavailable. "
                    "Check the router's IP address and credentials, update WiFiSense "
                    "Mapper via Settings → Devices & Services → WiFiSense Mapper → "
                    "⋮ → Reconfigure, and consider setting a static DHCP reservation.",
                    router_type,
                    host_display,
                    error_msg,
                )
        elif self.router_consecutive_failures % 30 == 0:
            _LOGGER.warning(
                "Router at %s is still unreachable after %d consecutive failed polls: %s",
                host_display,
                self.router_consecutive_failures,
                error_msg,
            )
        else:
            _LOGGER.debug(
                "Router poll still failing (attempt %d, host=%s): %s",
                self.router_consecutive_failures,
                host_display,
                error_msg,
            )

        # Ensure only the single current router repair issue is active
        effective_issue = issue_type or ISSUE_ROUTER_UNREACHABLE
        for key in ROUTER_ISSUE_KEYS:
            if key != effective_issue:
                async_delete_entry_issue(self.hass, self.entry.entry_id, key)
                self.active_issues.discard(key)

        placeholders: dict[str, str] | None = None
        if effective_issue == ISSUE_COMPANION_UNREACHABLE:
            placeholders = {
                "integration": companion or router_type,
                "host": host_display,
                "error": error_msg,
            }
        elif effective_issue == ISSUE_ROUTER_MISSING_CREDENTIALS:
            placeholders = {"router_type": router_type}
        elif effective_issue == ISSUE_UNIFI_NOT_LOADED:
            placeholders = None
        else:
            effective_issue = ISSUE_ROUTER_UNREACHABLE
            placeholders = {
                "router_type": router_type,
                "host": host_display,
                "error": error_msg,
            }

        async_create_entry_issue(
            self.hass,
            self.entry.entry_id,
            effective_issue,
            severity=ir.IssueSeverity.ERROR,
            translation_placeholders=placeholders,
        )
        self.active_issues.add(effective_issue)

    def _handle_router_poll_success(self) -> None:
        """Clear outage state, repair issues, and emit recovery log if needed."""
        host_display = self._router_host_display()
        if self.router_consecutive_failures > 0 or not self.router_available:
            _LOGGER.info(
                "Router connection restored (%s) after %d failed poll(s).",
                host_display,
                self.router_consecutive_failures,
            )
            async_clear_router_issues(self.hass, self.entry.entry_id)
            for key in ROUTER_ISSUE_KEYS:
                self.active_issues.discard(key)

        self.router_consecutive_failures = 0
        self.router_available = True
        self.router_last_error = None

        if self.router_clients:
            has_rssi = any(c.rssi is not None for c in self.router_clients.values())
            if not has_rssi and not self._warned_no_rssi:
                self._warned_no_rssi = True
                _LOGGER.info(
                    "Connected router returned %d client(s) without RSSI signal strength "
                    "values. AP average RSSI sensors and distance estimates will report "
                    "unknown until RSSI data is available.",
                    len(self.router_clients),
                )
            elif has_rssi:
                self._warned_no_rssi = False

    # ─── CSI state reading ────────────────────────────────────────────────────

    def _update_csi_states(self) -> None:
        """Read current CSI entity states from HA state machine and clear stale values."""
        for node in self.csi_nodes:
            any_available = False

            if node.motion_score_entity_id:
                state = self.hass.states.get(node.motion_score_entity_id)
                if state and state.state not in ("unknown", "unavailable"):
                    any_available = True
                    try:
                        node.motion_score_value = float(state.state)
                    except ValueError:
                        node.motion_score_value = None
                        _LOGGER.warning(
                            "CSI node '%s' entity '%s' reported non-numeric motion score '%s'.",
                            node.name,
                            node.motion_score_entity_id,
                            state.state,
                        )
                else:
                    node.motion_score_value = None

            motion_eid = node.motion_detected_entity_id or node.presence_entity_id
            if motion_eid:
                state = self.hass.states.get(motion_eid)
                if state and state.state not in ("unknown", "unavailable"):
                    any_available = True
                    node.motion_detected_value = state.state.lower() in (
                        "on",
                        "home",
                        "detected",
                        "motion",
                        "true",
                    )
                else:
                    node.motion_detected_value = False

            node.is_available = any_available

        unavailable_nodes = tuple(
            sorted(n.name or n.device_id for n in self.csi_nodes if not n.is_available)
        )
        if unavailable_nodes != self._last_unavailable_csi_nodes:
            self._last_unavailable_csi_nodes = unavailable_nodes
            if unavailable_nodes:
                node_list_str = ", ".join(unavailable_nodes)
                _LOGGER.warning(
                    "CSI node(s) unavailable (%s). Stale motion states were cleared; "
                    "check ESP32 power, WiFi, and ESPHome/MQTT status.",
                    node_list_str,
                )
                async_create_entry_issue(
                    self.hass,
                    self.entry.entry_id,
                    ISSUE_CSI_NODES_UNAVAILABLE,
                    severity=ir.IssueSeverity.WARNING,
                    translation_placeholders={
                        "count": str(len(unavailable_nodes)),
                        "node_list": node_list_str,
                    },
                )
                self.active_issues.add(ISSUE_CSI_NODES_UNAVAILABLE)
            else:
                _LOGGER.info("All CSI node(s) are back online.")
                async_delete_entry_issue(
                    self.hass, self.entry.entry_id, ISSUE_CSI_NODES_UNAVAILABLE
                )
                self.active_issues.discard(ISSUE_CSI_NODES_UNAVAILABLE)

    # ─── Spatial grid feeding ─────────────────────────────────────────────────

    def _feed_rssi_to_grids(self) -> None:
        """Route RSSI samples to the correct floor grid."""
        for mac, client in self.router_clients.items():
            if client.rssi is None:
                continue
            floor_id = self._resolve_floor_for_client(client)
            grid = self.grids.get(floor_id) or self.grids.get("default")
            if grid and client.ap_mac:
                grid.update_rssi(
                    ap_mac=client.ap_mac,
                    client_mac=mac,
                    rssi=client.rssi,
                )

    def _feed_csi_to_grids(self) -> None:
        """Route CSI motion scores to the correct floor grid."""
        for node in self.csi_nodes:
            score = getattr(node, "motion_score_value", None)
            if score is None:
                continue
            floor_id = node.floor_id or "default"
            grid = self.grids.get(floor_id) or self.grids.get("default")
            if grid:
                grid.update_csi_score(node.device_id, float(score))

    # ─── Vacuum map fetching & parsing ────────────────────────────────────────

    async def _async_fetch_and_parse_vacuum_maps(self) -> None:
        """Fetch vacuum map image bytes and parse semantic features in executor."""
        for source in self.vacuum_sources:
            try:
                img_bytes = await async_fetch_map_image(self.hass, source.entity_id)
                if not img_bytes:
                    if source.entity_id not in self._failed_vacuum_sources:
                        self._failed_vacuum_sources.add(source.entity_id)
                        _LOGGER.warning(
                            "Failed to fetch vacuum map image from '%s' (empty or unavailable). "
                            "Verify the vacuum entity is online in Home Assistant.",
                            source.entity_id,
                        )
                    else:
                        _LOGGER.debug(
                            "Vacuum map still unavailable for '%s'", source.entity_id
                        )
                    continue

                if source.entity_id in self._failed_vacuum_sources:
                    self._failed_vacuum_sources.discard(source.entity_id)
                    _LOGGER.info(
                        "Vacuum map fetching recovered for '%s'.", source.entity_id
                    )

                source.last_map_bytes = img_bytes

                floor_id = source.floor_id or next(iter(self.grids), "default")
                grid = self.grids.get(floor_id) or self.grids.get("default")
                w_m = grid.width_m if grid else 10.0
                h_m = grid.height_m if grid else 10.0

                from functools import partial

                features: VacuumMapFeatures = await self.hass.async_add_executor_job(
                    partial(
                        parse_vacuum_map_image,
                        img_bytes,
                        segments=source.room_segments,
                        width_m=w_m,
                        height_m=h_m,
                        floor_id=floor_id,
                    )
                )

                self.localization_engine.set_vacuum_features(floor_id, features)

                # Auto-enrich micro-zones with detected furniture if none configured
                if features.furniture and not self.localization_engine.micro_zones:
                    for f in features.furniture:
                        self.localization_engine.micro_zones.append(
                            MicroZone.from_dict(f.to_micro_zone_dict())
                        )
                _LOGGER.debug(
                    "Parsed vacuum map for floor=%s: %d rooms, %d furniture items",
                    floor_id,
                    len(features.rooms),
                    len(features.furniture),
                )
            except Exception as exc:  # noqa: BLE001
                if source.entity_id not in self._failed_vacuum_sources:
                    self._failed_vacuum_sources.add(source.entity_id)
                    _LOGGER.warning(
                        "Failed to fetch/parse vacuum map from '%s': %s. "
                        "Verify the vacuum entity is available in Home Assistant.",
                        source.entity_id,
                        exc,
                    )
                else:
                    _LOGGER.debug(
                        "Failed to fetch/parse vacuum map from %s: %s",
                        source.entity_id,
                        exc,
                    )

    # ─── Heatmap rendering ────────────────────────────────────────────────────

    async def _async_render_heatmaps(self, anomaly_scores: dict[str, dict]) -> None:
        """Render all heatmap layers for all floors in executor threads."""
        for floor_id, grid in self.grids.items():
            scores = anomaly_scores.get(floor_id, {})
            layers: dict[str, bytes] = {}

            for layer in [
                LAYER_SIGNAL,
                LAYER_VARIANCE,
                LAYER_MOTION,
                LAYER_ANOMALY,
                LAYER_COVERAGE,
                LAYER_RF_LINKS,
            ]:
                try:
                    if layer == LAYER_SIGNAL:
                        png = await self.hass.async_add_executor_job(
                            self._renderer.render_signal, grid
                        )
                    elif layer == LAYER_VARIANCE:
                        png = await self.hass.async_add_executor_job(
                            self._renderer.render_variance, grid
                        )
                    elif layer == LAYER_MOTION:
                        png = await self.hass.async_add_executor_job(
                            self._renderer.render_motion, grid
                        )
                    elif layer == LAYER_COVERAGE:
                        png = await self.hass.async_add_executor_job(
                            self._renderer.render_coverage, grid
                        )
                    elif layer == LAYER_RF_LINKS:
                        if hasattr(self._renderer, "render_rf_links"):
                            png = await self.hass.async_add_executor_job(
                                self._renderer.render_rf_links, grid, self.rf_snapshot
                            )
                        else:
                            continue
                    else:  # anomaly
                        png = await self.hass.async_add_executor_job(
                            self._renderer.render_anomaly, grid, scores
                        )
                    layers[layer] = png
                    layer_key = (floor_id, layer)
                    if layer_key in self._failed_heatmap_layers:
                        self._failed_heatmap_layers.discard(layer_key)
                        _LOGGER.info(
                            "Heatmap rendering recovered for floor='%s' layer='%s'.",
                            floor_id,
                            layer,
                        )
                except Exception as exc:  # noqa: BLE001
                    layer_key = (floor_id, layer)
                    if layer_key not in self._failed_heatmap_layers:
                        self._failed_heatmap_layers.add(layer_key)
                        _LOGGER.warning(
                            "Heatmap render failed for floor='%s' layer='%s': %s. "
                            "Check Pillow installation in Troubleshooting or HA logs.",
                            floor_id,
                            layer,
                            exc,
                        )
                    else:
                        _LOGGER.debug(
                            "Heatmap render failed for floor=%s layer=%s: %s",
                            floor_id,
                            layer,
                            exc,
                        )

            self.heatmap_images[floor_id] = layers

    # ─── Helper methods ───────────────────────────────────────────────────────

    def _resolve_floor_for_client(self, client: ClientInfo) -> str:
        """Return the floor_id for a router client based on its AP location."""
        if client.floor_id:
            return client.floor_id
        if client.ap_mac and client.ap_mac in self.ap_stats:
            ap = self.ap_stats[client.ap_mac]
            if ap.floor_id:
                return ap.floor_id
        return next(iter(self.grids), "default")

    def _update_node_positions(self) -> None:
        """Assign CSI node floor_id based on device area assignments."""
        for node in self.csi_nodes:
            if node.area_id and not node.floor_id:
                floor = get_floor_for_area(self.hass, node.area_id)
                if floor:
                    node.floor_id = floor.floor_id

    def _select_connected_client(
        self, macs: list[str] | set[str], claimed_macs: set[str]
    ) -> ClientInfo | None:
        """Pick the best connected router client from a candidate MAC collection."""
        from .clients.base import RouterClient

        best: ClientInfo | None = None
        best_score: tuple[int, int] = (-1, -999)
        for raw_mac in macs:
            norm = RouterClient.normalize_mac(raw_mac) or raw_mac.lower()
            if norm in claimed_macs:
                continue
            cand = self.router_clients.get(norm) or self.router_clients.get(raw_mac)
            if cand is None:
                continue
            is_home = int(cand.extra.get("is_home", True) if cand.extra else True)
            if cand.rssi is not None or cand.ip is not None:
                is_home = 1
            if not is_home:
                continue
            rssi_score = cand.rssi if cand.rssi is not None else -100
            score = (is_home, rssi_score)
            if score > best_score:
                best = cand
                best_score = score
        return best

    def _record_router_client_appearances(self, now: float) -> None:
        """Track when router client MACs first appeared for safe AP transition matching.

        Pre-existing clients seen on the very first non-empty snapshot receive
        timestamp ``0.0`` so startup devices are never mistaken for newly rotated MACs.
        """
        current_macs = {m.lower() for m in self.router_clients}
        if not current_macs:
            return

        if not self._initial_router_poll_done:
            self._client_first_seen_ts = {mac: 0.0 for mac in current_macs}
            self._initial_router_poll_done = True
            return

        # Prune departed clients so a returning MAC gets a fresh timestamp
        for gone in [m for m in self._client_first_seen_ts if m not in current_macs]:
            del self._client_first_seen_ts[gone]

        for mac in current_macs:
            if mac not in self._client_first_seen_ts:
                self._client_first_seen_ts[mac] = now

    def _update_person_localizations(self) -> None:
        """Calculate real-time position, micro-zone, and activity for all configured person trackers."""
        import math
        import time

        from .clients.base import RouterClient
        from .engine.localization import calculate_distance_from_rssi
        from .registry_helpers import get_area_name_from_id, get_floor_name_from_id

        now = time.time()
        self._record_router_client_appearances(now)
        home_ssids = {
            c.ssid.strip().lower()
            for c in self.router_clients.values()
            if c.ssid and c.ssid.strip()
        }
        claimed_macs: set[str] = set()

        # First pass: resolve primary router clients (synced + manual) to avoid stealing
        resolved_clients: dict[str, tuple[ClientInfo | None, str]] = {}
        for key, tracker in self.localization_engine.trackers.items():
            # Tier 1: Synced HA person router tracker MACs
            client = self._select_connected_client(tracker.synced_macs, claimed_macs)
            source = "ha_person_sync"
            if client is None:
                # Tier 2: Manual person_tags MACs (and previously known MACs)
                manual_candidates = list(tracker.manual_macs)
                for m in tracker.known_macs:
                    if m not in manual_candidates and m not in tracker.synced_macs:
                        manual_candidates.append(m)
                if not manual_candidates and tracker.mac:
                    manual_candidates = [tracker.mac]
                client = self._select_connected_client(manual_candidates, claimed_macs)
                source = "manual_tag"

            if client is not None:
                claimed_macs.add(client.mac.lower())
            resolved_clients[key] = (client, source)

        # Second pass: IP correlation, AP transition match, hostname fallback,
        # Companion App BSSID/RSSI direct path, BLE/Bermuda room fusion, and tracking update
        for key, tracker in self.localization_engine.trackers.items():
            profile = (
                self._person_sync_profiles.get(tracker.person_entity_id)
                if tracker.person_entity_id
                else None
            )
            companion = (
                profile.companion_app
                if (profile and self.use_companion_app_sensors)
                else None
            )
            ble = (
                profile.ble_room
                if (profile and self.use_ble_trackers)
                else None
            )

            companion_ap_mac: str | None = (
                match_bssid_to_ap(
                    companion.wifi_bssid,
                    self.ap_stats,
                    self._learned_bssid_map,
                )
                if (companion is not None and companion.wifi_bssid)
                else None
            )

            companion_on_home_wifi = False
            if companion is not None:
                if companion_ap_mac is not None:
                    companion_on_home_wifi = True
                elif companion.wifi_ssid and home_ssids:
                    companion_on_home_wifi = (
                        companion.wifi_ssid.strip().lower() in home_ssids
                    )

            client, resolution_source = resolved_clients.get(key, (None, "manual_tag"))

            # Tier 3: Companion App LAN IP -> router client randomized MAC auto-recovery (Android)
            if (
                client is None
                and companion is not None
                and companion.wifi_ip
                and companion.is_home is not False
                and (companion_on_home_wifi or not home_ssids)
            ):
                for cand in self.router_clients.values():
                    if cand.mac.lower() in claimed_macs:
                        continue
                    if cand.ip and cand.ip.strip() == companion.wifi_ip.strip():
                        client = cand
                        resolution_source = "companion_ip_match"
                        claimed_macs.add(cand.mac.lower())
                        self.rf_detector.classifier.set_excluded_macs(
                            sorted(
                                self.localization_engine.all_known_macs()
                                | {cand.mac.lower()}
                            )
                        )
                        _LOGGER.info(
                            "Matched Companion App IP %s to router client %s for %s.",
                            companion.wifi_ip,
                            cand.mac,
                            tracker.person_name,
                        )
                        break

            # Tier 3.5: AP + newly-appeared randomized MAC transition match (iOS & Android)
            if (
                client is None
                and companion is not None
                and companion_ap_mac is not None
                and companion.is_home is not False
                and self._initial_router_poll_done
            ):
                other_known_macs: set[str] = set()
                for o_key, o_tracker in self.localization_engine.trackers.items():
                    if o_key == key:
                        continue
                    other_known_macs.update(m.lower() for m in o_tracker.known_macs)
                    if o_tracker.mac:
                        other_known_macs.add(o_tracker.mac.lower())
                forced_stationary: set[str] = getattr(
                    self.rf_detector.classifier, "_forced_stationary", set()
                )
                ap_candidates: list[ClientInfo] = []
                for cand in self.router_clients.values():
                    norm_cand_mac = cand.mac.lower()
                    if cand.ap_mac != companion_ap_mac:
                        continue
                    if norm_cand_mac in claimed_macs:
                        continue
                    if not RouterClient.is_randomized_mac(norm_cand_mac):
                        continue
                    if norm_cand_mac in other_known_macs:
                        continue
                    if norm_cand_mac in forced_stationary:
                        continue
                    first_seen = self._client_first_seen_ts.get(norm_cand_mac, 0.0)
                    if first_seen > 0.0 and (now - first_seen) <= 300.0:
                        ap_candidates.append(cand)
                if len(ap_candidates) == 1:
                    matched_cand = ap_candidates[0]
                    norm_matched = matched_cand.mac.lower()
                    client = matched_cand
                    resolution_source = "ap_transition_match"
                    claimed_macs.add(norm_matched)
                    self.rf_detector.classifier.set_excluded_macs(
                        sorted(
                            self.localization_engine.all_known_macs() | {norm_matched}
                        )
                    )
                    _LOGGER.info(
                        "AP transition match correlated newly appeared randomized MAC %s "
                        "on AP %s for %s.",
                        norm_matched,
                        companion_ap_mac,
                        tracker.person_name,
                    )

            # Tier 4: Opt-in hostname fallback for newly rotated randomized MACs
            if (
                client is None
                and self.allow_hostname_fallback
                and tracker.known_hostnames
            ):
                for cand in self.router_clients.values():
                    norm_cand_mac = cand.mac.lower()
                    if norm_cand_mac in claimed_macs:
                        continue
                    if not RouterClient.is_randomized_mac(norm_cand_mac):
                        continue
                    norm_host = normalize_hostname(cand.hostname)
                    if norm_host and norm_host in tracker.known_hostnames:
                        client = cand
                        resolution_source = "hostname_fallback"
                        claimed_macs.add(norm_cand_mac)
                        self.rf_detector.classifier.set_excluded_macs(
                            sorted(
                                self.localization_engine.all_known_macs()
                                | {norm_cand_mac}
                            )
                        )
                        _LOGGER.info(
                            "Hostname fallback matched randomized MAC %s (%s) for %s.",
                            norm_cand_mac,
                            cand.hostname,
                            tracker.person_name,
                        )
                        break

            if client is not None:
                norm_active = RouterClient.normalize_mac(client.mac) or client.mac.lower()
                tracker.mac_last_seen[norm_active] = now
                norm_host = normalize_hostname(client.hostname)
                if norm_host:
                    tracker.known_hostnames.add(norm_host)
                if (
                    client.ap_mac
                    and companion is not None
                    and companion.wifi_bssid
                ):
                    self._learned_bssid_map[companion.wifi_bssid] = client.ap_mac
                tracker.set_active_mac(
                    norm_active,
                    source=resolution_source,
                    is_randomized=RouterClient.is_randomized_mac(norm_active),
                )
            elif tracker.mac:
                tracker.latest_state.is_randomized_mac = RouterClient.is_randomized_mac(
                    tracker.mac
                )

            # Tier 5: Companion App direct Wi-Fi telemetry (iOS BSSID + Android BSSID/RSSI)
            is_connected = False
            if client is not None:
                is_connected = (
                    client.extra.get("is_home", True) if client.extra else True
                )
                if client.rssi is not None or client.ip is not None:
                    is_connected = True

            ap_mac = client.ap_mac if client else None
            if (
                ap_mac is None
                and companion is not None
                and companion_ap_mac is not None
                and (companion_on_home_wifi or companion.is_home is True)
            ):
                ap_mac = companion_ap_mac

            rssi = client.rssi if (client and client.rssi is not None) else None
            if (
                rssi is None
                and companion is not None
                and companion.wifi_rssi is not None
                and (companion_on_home_wifi or ap_mac is not None)
            ):
                rssi = companion.wifi_rssi

            band = (client.band if client else None) or (
                companion.wifi_band if companion else None
            )

            tracker.has_live_companion_wifi = bool(
                companion is not None
                and (companion_on_home_wifi or companion_ap_mac is not None)
            )

            if (
                client is None
                and tracker.has_live_companion_wifi
                and (ap_mac is not None or rssi is not None)
            ):
                is_connected = True
                tracker.latest_state.mac_resolution_source = "companion_direct"

            # Tier 6: BLE / Private BLE Device / Bermuda room-level fusion
            ble_has_room = bool(
                ble is not None and ble.area_id and ble.is_home is not False
            )
            tracker.has_live_ble_room = ble_has_room
            tracker.latest_state.ble_room_linked = ble is not None
            tracker.latest_state.ble_indicators = (
                ble.to_dict() if ble is not None else {}
            )

            if not is_connected and ble_has_room:
                is_connected = True
                tracker.latest_state.mac_resolution_source = "ble_room_sensor"

            tracker.latest_state.companion_app_linked = companion is not None
            tracker.latest_state.companion_indicators = (
                companion.to_dict() if companion is not None else {}
            )

            ap_obj = self.ap_stats.get(ap_mac) if ap_mac else None
            ap_name = ap_obj.name if ap_obj else None

            area_id = (
                (client and client.area_id)
                or (ap_obj and ap_obj.area_id)
                or (ble.area_id if (ble_has_room and ble is not None) else None)
            )
            floor_id = (
                (client and client.floor_id)
                or (ap_obj and ap_obj.floor_id)
                or (client and self._resolve_floor_for_client(client))
                or None
            )
            if floor_id is None and area_id:
                area_floor = get_floor_for_area(self.hass, area_id)
                if area_floor:
                    floor_id = area_floor.floor_id
            if floor_id is None:
                floor_id = "default"
            floor_name = get_floor_name_from_id(self.hass, floor_id)
            area_name = (
                get_area_name_from_id(self.hass, area_id)
                if area_id
                else (tracker.current_area_name or "Home")
            )

            grid = self.grids.get(floor_id) or self.grids.get("default")
            grid_w = grid.width_m if grid else 10.0
            grid_h = grid.height_m if grid else 10.0

            ap_pos = grid.get_ap_position_m(ap_mac) if (grid and ap_mac) else None

            # Calculate distances to all known APs on this floor
            ap_distances: dict[str, float] = {}
            if rssi is not None and ap_name:
                d = calculate_distance_from_rssi(rssi, band=band)
                if d is not None:
                    ap_distances[ap_name] = d

            for other_mac, other_ap in self.ap_stats.items():
                if other_ap.name and other_ap.name not in ap_distances:
                    other_pos = grid.get_ap_position_m(other_mac) if grid else None
                    if (
                        other_pos
                        and tracker.latest_state.x_m > 0
                        and tracker.latest_state.y_m > 0
                    ):
                        geom_d = round(
                            math.hypot(
                                tracker.latest_state.x_m - other_pos[0],
                                tracker.latest_state.y_m - other_pos[1],
                            ),
                            1,
                        )
                        ap_distances[other_ap.name] = geom_d

            # Get local CSI motion score on this floor / area
            csi_score = 0.0
            for node in self.csi_nodes:
                if node.floor_id == floor_id or node.area_id == area_id:
                    score = getattr(node, "motion_score_value", None)
                    if score is not None:
                        csi_score = max(csi_score, float(score))

            # Collect all known AP coordinates on this floor for triangulation
            all_ap_positions: dict[str, tuple[float, float]] = {}
            for o_mac, o_ap in self.ap_stats.items():
                if grid:
                    pos = grid.get_ap_position_m(o_mac)
                    if pos:
                        all_ap_positions[o_ap.name or o_mac] = pos

            vac_features = self.localization_engine.get_vacuum_features(floor_id)

            tracker.update(
                ap_mac=ap_mac,
                ap_name=ap_name,
                band=band,
                rssi=rssi,
                floor_id=floor_id,
                floor_name=floor_name,
                area_id=area_id,
                area_name=area_name,
                ap_pos_m=ap_pos,
                grid_width_m=grid_w,
                grid_height_m=grid_h,
                csi_motion_score=csi_score,
                micro_zones=self.localization_engine.micro_zones,
                is_connected=is_connected,
                ap_distances=ap_distances,
                all_ap_positions=all_ap_positions,
                vacuum_features=vac_features,
                companion_is_home=companion.is_home if companion else None,
                companion_on_home_wifi=companion_on_home_wifi,
                companion_activity=companion.detected_activity if companion else None,
                companion_is_charging=companion.is_charging if companion else None,
                ha_person_is_home=profile.non_wifisense_home if profile else None,
                ble_distance_m=(
                    ble.distance_m if (ble_has_room and ble is not None) else None
                ),
                has_live_area_sensor=ble_has_room,
            )

    def _check_stale_person_macs(self) -> None:
        """Detect stale person MAC mappings when the linked person is home or active elsewhere."""
        import time

        from .clients.base import RouterClient

        if not self.router_available:
            return

        now = time.time()
        threshold_s = max(1.0, self.stale_mac_threshold_hours) * 3600.0
        stale_items: list[str] = []

        person_tags: dict[str, Any] = self.entry.options.get(
            CONF_PERSON_TAGS, self.entry.data.get(CONF_PERSON_TAGS, {})
        )
        if isinstance(person_tags, dict):
            for raw_mac, tag_data in person_tags.items():
                norm_mac = RouterClient.normalize_mac(raw_mac) or raw_mac.lower()
                if norm_mac in self.router_clients:
                    continue

                person_eid = (
                    tag_data
                    if isinstance(tag_data, str)
                    else (
                        tag_data.get("person_entity_id")
                        if isinstance(tag_data, dict)
                        else None
                    )
                )
                if not person_eid:
                    continue

                tracker = self.localization_engine.get_tracker_by_person(person_eid)
                if tracker is None:
                    continue

                profile = self._person_sync_profiles.get(person_eid)
                person_state = self.hass.states.get(person_eid)
                person_is_home = bool(
                    (person_state is not None and person_state.state == "home")
                    or (profile and profile.non_wifisense_home is True)
                    or (
                        profile
                        and profile.companion_app
                        and profile.companion_app.is_home is True
                    )
                )
                active_on_other_mac = bool(
                    tracker.mac
                    and tracker.mac != norm_mac
                    and tracker.mac in self.router_clients
                )
                last_seen = tracker.mac_last_seen.get(norm_mac, 0.0)
                exceeded_threshold = (
                    person_is_home
                    and (last_seen == 0.0 or (now - last_seen) >= threshold_s)
                )

                if active_on_other_mac:
                    stale_items.append(
                        f"{tracker.person_name}: old MAC {norm_mac} replaced by {tracker.mac}"
                    )
                elif exceeded_threshold:
                    stale_items.append(
                        f"{tracker.person_name}: manual MAC {norm_mac} unseen while person is home"
                    )

        # Also check auto-synced persons whose synced router MACs all went unseen
        # while the person is home and lacks live MAC-independent tracking.
        for person_eid, profile in self._person_sync_profiles.items():
            if not profile.synced_macs:
                continue
            tracker = self.localization_engine.get_tracker_by_person(person_eid)
            if tracker is None:
                continue
            if tracker.mac and tracker.mac in self.router_clients:
                continue
            if tracker.has_live_companion_wifi or tracker.has_live_ble_room:
                continue
            person_state = self.hass.states.get(person_eid)
            person_is_home = bool(
                (person_state is not None and person_state.state == "home")
                or profile.non_wifisense_home is True
                or (profile.companion_app and profile.companion_app.is_home is True)
            )
            if not person_is_home:
                continue
            if all(m not in self.router_clients for m in profile.synced_macs):
                latest_seen = max(
                    (tracker.mac_last_seen.get(m, 0.0) for m in profile.synced_macs),
                    default=0.0,
                )
                if latest_seen == 0.0 or (now - latest_seen) >= threshold_s:
                    stale_items.append(
                        f"{tracker.person_name}: synced MAC(s) {', '.join(profile.synced_macs)} "
                        "unseen while person is home"
                    )

        stale_key = tuple(sorted(stale_items))
        self._stale_person_mac_details = stale_items
        if stale_key:
            if stale_key != self._last_stale_person_mac_key:
                self._last_stale_person_mac_key = stale_key
                details = "; ".join(stale_items)
                _LOGGER.warning(
                    "Detected %d stale person MAC mapping(s): %s. Update them in "
                    "Settings → Devices & Services → WiFiSense Mapper → Configure → "
                    "Person Tag Mapping & Wearables.",
                    len(stale_items),
                    details,
                )
                async_create_entry_issue(
                    self.hass,
                    self.entry.entry_id,
                    ISSUE_STALE_PERSON_MAC,
                    severity=ir.IssueSeverity.WARNING,
                    translation_placeholders={
                        "count": str(len(stale_items)),
                        "details": details,
                    },
                )
                self.active_issues.add(ISSUE_STALE_PERSON_MAC)
        elif self._last_stale_person_mac_key:
            self._last_stale_person_mac_key = ()
            _LOGGER.info("All person MAC mappings are now up to date.")
            async_delete_entry_issue(
                self.hass, self.entry.entry_id, ISSUE_STALE_PERSON_MAC
            )
            self.active_issues.discard(ISSUE_STALE_PERSON_MAC)

    @property
    def is_scanning(self) -> bool:
        """Return True if scanning is active."""
        return self._scanning

    def get_recent_logs(self, max_lines: int = 30) -> list[str]:
        """Return recent log records captured by the in-memory buffer."""
        items = list(_LOG_BUFFER.buffer)
        return items[-max_lines:] if len(items) > max_lines else items

    def get_area_coverage_summary(self) -> dict[str, Any]:
        """Compute area-level mesh coverage, cross-coverage, and dead-zones."""
        from .registry_helpers import get_all_areas, get_floor_for_area

        all_areas = {a.id: a.name for a in get_all_areas(self.hass)}
        area_ap_map: dict[str, list[str]] = {aid: [] for aid in all_areas}
        floor_ap_map: dict[str, list[str]] = {}

        for mac, ap in self.ap_stats.items():
            if ap.area_id and ap.area_id in area_ap_map:
                area_ap_map[ap.area_id].append(mac)
            if ap.floor_id:
                floor_ap_map.setdefault(ap.floor_id, []).append(mac)

        covered = []
        cross_covered = []
        uncovered = []

        for aid in all_areas:
            direct_aps = area_ap_map.get(aid, [])
            floor = get_floor_for_area(self.hass, aid)
            floor_id = floor.floor_id if floor else None
            mesh_aps = floor_ap_map.get(floor_id, []) if floor_id else []

            # Multi-AP mesh coverage:
            # 1. An area is cross-covered if it has >= 2 direct APs OR its floor has >= 2 mesh APs
            # 2. An area is covered if it has >= 1 direct AP OR its floor has >= 1 mesh AP
            if len(direct_aps) >= 2 or len(mesh_aps) >= 2:
                cross_covered.append(aid)
                covered.append(aid)
            elif len(direct_aps) >= 1 or len(mesh_aps) >= 1:
                covered.append(aid)
            else:
                uncovered.append(aid)

        return {
            "area_ap_map": area_ap_map,
            "floor_ap_map": floor_ap_map,
            "covered_area_ids": covered,
            "cross_covered_area_ids": cross_covered,
            "uncovered_area_ids": uncovered,
            "covered_count": len(covered),
            "cross_covered_count": len(cross_covered),
            "uncovered_count": len(uncovered),
            "total_areas": len(all_areas),
            "all_areas": all_areas,
        }

    async def _async_update_rf_sensing(self) -> None:
        """Feed telemetry to RF perturbation detector and evaluate area presence."""
        if not self.rf_sensing_enabled:
            self.rf_snapshot = RFSensingSnapshot()
            return

        # 1. Feed Deco backhaul links if router client is available and supports it
        if (
            self.router_client
            and self.router_available
            and hasattr(self.router_client, "async_get_backhaul_links")
        ):
            try:
                cached_aps = list(self.ap_stats.values()) if self.ap_stats else None
                try:
                    backhaul_links = await self.router_client.async_get_backhaul_links(
                        aps=cached_aps
                    )
                except TypeError:
                    backhaul_links = await self.router_client.async_get_backhaul_links()
                for b_link in backhaul_links:
                    sat_mac = b_link["satellite_mac"]
                    parent_mac = b_link["parent_mac"]
                    rssi = b_link.get("rssi")
                    if rssi is None:
                        continue

                    # Look up area of satellite AP
                    area_id = b_link.get("area_id")
                    if not area_id and sat_mac in self.ap_stats:
                        area_id = self.ap_stats[sat_mac].area_id
                    if not area_id and parent_mac in self.ap_stats:
                        area_id = self.ap_stats[parent_mac].area_id

                    floor_id = None
                    if sat_mac in self.ap_stats:
                        floor_id = self.ap_stats[sat_mac].floor_id

                    self.rf_detector.feed_backhaul_sample(
                        satellite_mac=sat_mac,
                        parent_mac=parent_mac,
                        rssi=rssi,
                        area_id=area_id,
                        floor_id=floor_id,
                        satellite_name=b_link.get("satellite_name"),
                    )
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug(
                    "Failed to harvest backhaul links for RF sensing: %s", exc
                )

        # 2. Feed stationary IoT client links
        for client in self.router_clients.values():
            if client.rssi is None or not client.ap_mac:
                continue

            area_id = client.area_id
            floor_id = client.floor_id
            if not area_id and client.ap_mac in self.ap_stats:
                area_id = self.ap_stats[client.ap_mac].area_id
                floor_id = self.ap_stats[client.ap_mac].floor_id

            self.rf_detector.feed_client_sample(
                client_mac=client.mac,
                ap_mac=client.ap_mac,
                rssi=client.rssi,
                client_name=client.hostname,
                area_id=area_id,
                floor_id=floor_id,
            )

        # 3. Evaluate area states and disturbance scores
        self.rf_snapshot = self.rf_detector.evaluate_areas()

        # 4. Cross-check RF disturbance with tracked persons to detect unknown presence and triage proximity
        from .registry_helpers import get_all_areas

        all_area_ids = {a.id for a in get_all_areas(self.hass)}
        self.rf_crosscheck_results, _ = self.rf_crosscheck_engine.evaluate(
            rf_snapshot=self.rf_snapshot,
            trackers=self.localization_engine.trackers,
            ap_stats=self.ap_stats,
            grids=self.grids,
            all_area_ids=all_area_ids,
        )

        # 5. Adaptive polling interval adjustment
        if self.adaptive_polling:
            configured_interval = timedelta(
                seconds=self.entry.options.get(
                    CONF_POLL_INTERVAL,
                    self.entry.data.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL),
                )
            )
            if self.rf_snapshot.burst_recommended:
                burst_interval = timedelta(seconds=3)
                if self.update_interval != burst_interval:
                    self.update_interval = burst_interval
                    _LOGGER.debug(
                        "RF disturbance detected: accelerated polling to 3s burst mode"
                    )
            elif self.update_interval != configured_interval:
                self.update_interval = configured_interval
                _LOGGER.debug(
                    "RF field quiet: restored polling interval to %ds",
                    configured_interval.total_seconds(),
                )

    def _current_data(self, anomaly_scores: dict | None = None) -> dict[str, Any]:
        """Return the coordinator's data snapshot for entity polling."""
        return {
            "router_clients": self.router_clients,
            "ap_stats": self.ap_stats,
            "csi_nodes": self.csi_nodes,
            "grids": self.grids,
            "baselines": self.baselines,
            "anomaly_scores": anomaly_scores or {},
            "heatmap_images": self.heatmap_images,
            "scanning": self._scanning,
            "coverage": self.get_area_coverage_summary(),
            "person_tracking": self.localization_engine.all_states(),
            "rf_sensing": self.rf_snapshot,
            "rf_crosscheck": self.rf_crosscheck_results,
            "router_available": self.router_available,
            "router_last_error": self.router_last_error,
        }

    # ─── Structured Query / Snapshot Builders (SupportsResponse & WS API) ─────

    def _compute_ap_avg_rssi(self, ap_mac: str) -> float | None:
        """Compute average RSSI (dBm) across router clients connected to an AP."""
        norm_mac = ap_mac.lower()
        values = [
            float(c.rssi)
            for c in self.router_clients.values()
            if c.ap_mac and c.ap_mac.lower() == norm_mac and c.rssi is not None
        ]
        if not values:
            return None
        return round(sum(values) / len(values), 1)

    def get_floor_snapshot(
        self,
        floor_id: str | None = None,
        *,
        include_grid: bool = False,
    ) -> dict[str, Any]:
        """Return a JSON-serializable 2D snapshot for a floor.

        Raises ``KeyError`` if the requested floor (or any floor) does not exist.
        """
        from .registry_helpers import get_area_name_from_id, get_floor_name_from_id

        if floor_id is not None:
            if floor_id not in self.grids:
                raise KeyError(f"Unknown floor_id: {floor_id}")
            target_floor = floor_id
        else:
            target_floor = next(iter(self.grids), "")
            if not target_floor:
                raise KeyError("No floors available")

        grid = self.grids[target_floor]
        width_m = max(1.0, float(grid.width_m))
        height_m = max(1.0, float(grid.height_m))
        floor_name = get_floor_name_from_id(self.hass, target_floor)
        available_floors = [
            {
                "floor_id": fid,
                "floor_name": get_floor_name_from_id(self.hass, fid),
            }
            for fid in sorted(self.grids.keys())
        ]

        # Access points on this floor
        aps: list[dict[str, Any]] = []
        ap_positions_pct: dict[str, tuple[float, float]] = {}
        for ap in self.ap_stats.values():
            ap_floor = ap.floor_id or "default"
            if ap_floor != target_floor and not (
                target_floor == "default" and ap.floor_id is None
            ):
                continue
            pos_m = grid.get_ap_position_m(ap.mac)
            marker = grid.ap_markers.get(ap.mac.lower())
            x_m: float | None = None
            y_m: float | None = None
            x_pct: float | None = None
            y_pct: float | None = None
            if pos_m is not None:
                x_m, y_m = round(float(pos_m[0]), 2), round(float(pos_m[1]), 2)
            elif isinstance(marker, dict):
                raw_x = marker.get("x_m")
                raw_y = marker.get("y_m")
                if isinstance(raw_x, (int, float)) and isinstance(raw_y, (int, float)):
                    x_m, y_m = round(float(raw_x), 2), round(float(raw_y), 2)
            if x_m is not None and y_m is not None:
                x_pct = round((x_m / width_m) * 100.0, 1)
                y_pct = round((y_m / height_m) * 100.0, 1)
                ap_positions_pct[ap.mac.lower()] = (x_pct, y_pct)

            area_name = (
                get_area_name_from_id(self.hass, ap.area_id) if ap.area_id else None
            )
            aps.append(
                {
                    "mac": ap.mac,
                    "name": ap.name or ap.mac,
                    "area_id": ap.area_id,
                    "area_name": area_name,
                    "floor_id": ap.floor_id or target_floor,
                    "x_m": x_m,
                    "y_m": y_m,
                    "x_pct": x_pct,
                    "y_pct": y_pct,
                    "channel": ap.channel,
                    "band": ap.band,
                    "client_count": ap.client_count,
                    "avg_rssi": self._compute_ap_avg_rssi(ap.mac),
                }
            )

        # Rooms (grid room_labels + vacuum parsed rooms)
        rooms_by_area: dict[str, dict[str, Any]] = {}
        for area_id, info in grid.room_labels.items():
            if not isinstance(info, dict):
                continue
            rx = float(info.get("x_m", 0.0))
            ry = float(info.get("y_m", 0.0))
            rooms_by_area[area_id] = {
                "area_id": area_id,
                "name": str(info.get("name") or get_area_name_from_id(self.hass, area_id)),
                "x_m": round(rx, 2),
                "y_m": round(ry, 2),
                "x_pct": round((rx / width_m) * 100.0, 1),
                "y_pct": round((ry / height_m) * 100.0, 1),
                "segment_id": info.get("segment_id"),
            }

        vac_features = self.localization_engine.get_vacuum_features(target_floor)
        if vac_features is not None:
            for room in getattr(vac_features, "rooms", []):
                r_area_id = getattr(room, "area_id", None) or str(
                    getattr(room, "segment_id", "")
                )
                if not r_area_id or r_area_id in rooms_by_area:
                    continue
                rx = float(getattr(room, "centroid_x_m", 0.0))
                ry = float(getattr(room, "centroid_y_m", 0.0))
                rooms_by_area[r_area_id] = {
                    "area_id": r_area_id,
                    "name": str(getattr(room, "name", r_area_id)),
                    "x_m": round(rx, 2),
                    "y_m": round(ry, 2),
                    "x_pct": round((rx / width_m) * 100.0, 1),
                    "y_pct": round((ry / height_m) * 100.0, 1),
                    "segment_id": (
                        str(room.segment_id)
                        if getattr(room, "segment_id", None) is not None
                        else None
                    ),
                }

        # Micro-zones
        micro_zones = [
            {
                "name": mz.name,
                "area_id": mz.area_id,
                "floor_id": mz.floor_id,
                "x_m": round(float(mz.x_m), 2),
                "y_m": round(float(mz.y_m), 2),
                "x_pct": round((float(mz.x_m) / width_m) * 100.0, 1),
                "y_pct": round((float(mz.y_m) / height_m) * 100.0, 1),
                "radius_m": round(float(mz.radius_m), 2),
            }
            for mz in self.localization_engine.micro_zones
            if mz.floor_id == target_floor
        ]

        # Tracked persons
        persons = [
            st.to_dict()
            for st in self.localization_engine.all_states().values()
            if st.floor_id == target_floor or target_floor == "default"
        ]

        # CSI nodes
        csi_nodes: list[dict[str, Any]] = []
        for node in self.csi_nodes:
            node_floor = node.floor_id or "default"
            if node_floor != target_floor:
                continue
            pos = grid.get_csi_position_m(node.device_id)
            csi_nodes.append(
                {
                    "device_id": node.device_id,
                    "name": node.name,
                    "area_id": node.area_id,
                    "floor_id": node_floor,
                    "x_m": round(float(pos[0]), 2) if pos else None,
                    "y_m": round(float(pos[1]), 2) if pos else None,
                    "motion_score": getattr(node, "motion_score_value", None),
                    "motion_detected": bool(
                        getattr(node, "motion_detected_value", False)
                    ),
                    "is_available": bool(getattr(node, "is_available", False)),
                }
            )

        # RF links on this floor
        rf_links: list[dict[str, Any]] = []
        for link in self.rf_snapshot.link_states.values():
            link_floor = link.get("floor_id")
            if link_floor != target_floor and not (
                target_floor == "default" and link_floor is None
            ):
                continue
            entry_link = dict(link)
            ap_mac_val = str(link.get("ap_mac") or "").lower()
            if ap_mac_val in ap_positions_pct:
                entry_link["ap_x_pct"], entry_link["ap_y_pct"] = ap_positions_pct[
                    ap_mac_val
                ]
            rf_links.append(entry_link)

        # RF areas summary for this floor
        rf_status = self.get_rf_sensing_status()
        floor_area_ids = {
            a.id
            for a in get_all_areas(self.hass)
            if (
                (fl := get_floor_for_area(self.hass, a.id)) is not None
                and fl.floor_id == target_floor
            )
        }
        rf_areas = [
            area_entry
            for area_entry in rf_status["areas"]
            if target_floor == "default" or area_entry["area_id"] in floor_area_ids
        ]

        payload: dict[str, Any] = {
            "entry_id": self.entry.entry_id,
            "floor_id": target_floor,
            "floor_name": floor_name,
            "available_floors": available_floors,
            "dimensions": {
                "width_m": round(float(grid.width_m), 2),
                "height_m": round(float(grid.height_m), 2),
                "resolution_m": float(grid.resolution_m),
                "cols": grid.cols,
                "rows": grid.rows,
            },
            "scanning": self._scanning,
            "router_available": self.router_available,
            "aps": aps,
            "rooms": list(rooms_by_area.values()),
            "micro_zones": micro_zones,
            "persons": persons,
            "csi_nodes": csi_nodes,
            "rf_links": rf_links,
            "rf_areas": rf_areas,
            "heatmap_layers": sorted(self.heatmap_images.get(target_floor, {}).keys()),
        }
        if include_grid:
            payload["grid"] = grid.to_dict()
        return payload

    def get_person_locations(
        self,
        *,
        person_entity_id: str | None = None,
        area_id: str | None = None,
        home_only: bool = False,
    ) -> dict[str, Any]:
        """Return JSON-serializable person localization records with optional filters."""
        target_person = person_entity_id.lower() if person_entity_id else None
        items: list[dict[str, Any]] = []
        for st in self.localization_engine.all_states().values():
            if target_person and (
                not st.person_entity_id or st.person_entity_id.lower() != target_person
            ):
                continue
            if area_id and st.area_id != area_id:
                continue
            if home_only and not st.is_home:
                continue
            items.append(st.to_dict())

        return {
            "entry_id": self.entry.entry_id,
            "router_available": self.router_available,
            "count": len(items),
            "home_count": sum(1 for p in items if p["activity"] != STATE_AWAY),
            "persons": items,
        }

    def get_coverage_report(self) -> dict[str, Any]:
        """Return a JSON-serializable mesh coverage, AP health, and issues report."""
        summary = self.get_area_coverage_summary()
        total_areas = int(summary["total_areas"])
        covered_count = int(summary["covered_count"])
        coverage_pct = (
            round((covered_count / total_areas) * 100.0, 1) if total_areas > 0 else 0.0
        )

        cross_set = set(summary["cross_covered_area_ids"])
        covered_set = set(summary["covered_area_ids"])
        area_ap_map: dict[str, list[str]] = summary["area_ap_map"]
        all_areas: dict[str, str] = summary["all_areas"]

        areas: list[dict[str, Any]] = []
        for aid, aname in sorted(all_areas.items(), key=lambda kv: kv[1].lower()):
            if aid in cross_set:
                status = "cross_covered"
            elif aid in covered_set:
                status = "covered"
            else:
                status = "uncovered"
            ap_macs = list(area_ap_map.get(aid, []))
            ap_mac_set = {m.lower() for m in ap_macs}
            client_count = sum(
                1
                for c in self.router_clients.values()
                if c.area_id == aid or (c.ap_mac and c.ap_mac.lower() in ap_mac_set)
            )
            areas.append(
                {
                    "area_id": aid,
                    "area_name": aname,
                    "status": status,
                    "ap_macs": ap_macs,
                    "client_count": client_count,
                }
            )

        aps = [
            {
                "mac": ap.mac,
                "name": ap.name or ap.mac,
                "area_id": ap.area_id,
                "floor_id": ap.floor_id,
                "client_count": ap.client_count,
                "avg_rssi": self._compute_ap_avg_rssi(ap.mac),
                "channel": ap.channel,
                "band": ap.band,
            }
            for ap in sorted(
                self.ap_stats.values(), key=lambda a: (a.name or a.mac).lower()
            )
        ]

        unassigned_aps = sorted(
            ap.name or ap.mac for ap in self.ap_stats.values() if not ap.area_id
        )

        return {
            "entry_id": self.entry.entry_id,
            "router_available": self.router_available,
            "total_areas": total_areas,
            "covered_count": covered_count,
            "cross_covered_count": int(summary["cross_covered_count"]),
            "uncovered_count": int(summary["uncovered_count"]),
            "coverage_pct": coverage_pct,
            "areas": areas,
            "aps": aps,
            "unassigned_aps": unassigned_aps,
            "active_issues": sorted(self.active_issues),
        }

    def get_rf_sensing_status(
        self,
        *,
        area_id: str | None = None,
    ) -> dict[str, Any]:
        """Return JSON-serializable RF disturbance scores, links, and cross-check verdicts."""
        from .registry_helpers import get_area_name_from_id

        area_ids: set[str] = set()
        area_ids.update(self.rf_snapshot.area_scores.keys())
        area_ids.update(self.rf_snapshot.area_motion.keys())
        area_ids.update(self.rf_crosscheck_results.keys())
        if area_id is not None:
            area_ids = {aid for aid in area_ids if aid == area_id}

        areas: list[dict[str, Any]] = []
        for aid in sorted(area_ids):
            cc = self.rf_crosscheck_results.get(aid)
            areas.append(
                {
                    "area_id": aid,
                    "area_name": get_area_name_from_id(self.hass, aid),
                    "motion_detected": bool(self.rf_snapshot.area_motion.get(aid, False)),
                    "disturbance_score": float(
                        self.rf_snapshot.area_scores.get(aid, 0.0)
                    ),
                    "active_links_count": int(
                        self.rf_snapshot.area_active_links.get(aid, 0)
                    ),
                    "unidentified_motion": bool(cc.unidentified_motion)
                    if cc
                    else False,
                    "occupant_type": cc.occupant_type if cc else "none",
                    "verified_occupants": list(cc.verified_occupants) if cc else [],
                    "unidentified_count": int(cc.unidentified_count) if cc else 0,
                    "rf_corroborated_occupant": cc.rf_corroborated_occupant
                    if cc
                    else None,
                    "last_unidentified_ts": cc.last_unidentified_ts if cc else None,
                }
            )

        links: list[dict[str, Any]] = []
        for link in self.rf_snapshot.link_states.values():
            if area_id is not None and link.get("area_id") != area_id:
                continue
            links.append(dict(link))

        return {
            "entry_id": self.entry.entry_id,
            "rf_sensing_enabled": self.rf_sensing_enabled,
            "sensitivity": self.rf_sensitivity,
            "off_delay_sec": self.rf_off_delay,
            "has_active_perturbation": bool(self.rf_snapshot.has_active_perturbation),
            "burst_recommended": bool(self.rf_snapshot.burst_recommended),
            "areas": areas,
            "links": links,
        }

    # ─── Scanning control ─────────────────────────────────────────────────────

    def start_scan(self) -> None:
        """Resume data collection."""
        self._scanning = True
        _LOGGER.info("WiFiSense scanning started")

    def stop_scan(self) -> None:
        """Pause data collection without unloading the integration."""
        self._scanning = False
        _LOGGER.info("WiFiSense scanning paused")
