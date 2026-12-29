"""WiFiSense Mapper — Device Tracker Entities.

Provides rough room-level device tracking for WiFi clients.

Position estimate strategy (in priority order):
  1. AP area assignment: if the client's associated AP has an area
     assigned, use that area as the client's location.
  2. CSI triangulation: if multiple CSI nodes see motion correlated
     with client RSSI, use the strongest CSI node's area.
  3. Floor-level fallback: if only floor is known, report the floor name.
  4. "not_home": if the client is not currently associated.

Accuracy notes:
  - Room-level WiFi tracking has ~2–8 meter accuracy in typical homes.
  - It tracks DEVICES (phones, laptops), not people directly.
  - A device in standby (no active WiFi traffic) may show stale data
    or roam between APs without triggering a position update.
  - Do not rely on this for security-critical presence detection.
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.device_tracker import (
    TrackerEntity,
)
from homeassistant.components.device_tracker.const import SourceType
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import WiFiSenseCoordinator

_LOGGER = logging.getLogger(__name__)

# Maximum number of device tracker entities to create
# (prevents entity explosion on large networks)
MAX_TRACKED_DEVICES = 50


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: WiFiSenseCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    from .const import CONF_PERSON_TAGS
    from .registry_helpers import get_device_entries
    from .sensor import _person_device_info

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    track_all = entry.options.get("track_all_clients", False)
    tracked_macs: list[str] = list(entry.options.get("tracked_client_macs", []))
    person_tags: dict[str, Any] = entry.options.get(CONF_PERSON_TAGS, {})

    engine_trackers = getattr(coordinator, "localization_engine", None)
    person_tracker_map = engine_trackers.trackers if engine_trackers else {}
    covered_person_macs: set[str] = set()
    for p_tracker in person_tracker_map.values():
        covered_person_macs.update(m.lower() for m in getattr(p_tracker, "known_macs", set()))
        if p_tracker.mac:
            covered_person_macs.add(p_tracker.mac.lower())

    valid_tracker_keys: set[str] = set(person_tracker_map.keys())
    for tm in tracked_macs:
        valid_tracker_keys.add(tm.lower().replace("-", ":").replace(".", ":"))
    for pm in person_tags:
        norm_pm = pm.lower().replace("-", ":").replace(".", ":")
        if norm_pm not in covered_person_macs:
            valid_tracker_keys.add(norm_pm)
            if pm not in tracked_macs:
                tracked_macs.append(pm)

    # 1. Automatically prune previously registered tracker entities that are no longer wanted
    existing_entries = er.async_entries_for_config_entry(ent_reg, entry.entry_id)
    for entity_entry in existing_entries:
        if (
            entity_entry.domain == "device_tracker"
            and entity_entry.unique_id.startswith(f"{entry.entry_id}_tracker_")
        ):
            key = entity_entry.unique_id.replace(f"{entry.entry_id}_tracker_", "")
            if not track_all and key not in valid_tracker_keys and key not in tracked_macs:
                _LOGGER.info(
                    "Auto-removing unwanted device tracker entity: %s (%s)",
                    entity_entry.entity_id,
                    key,
                )
                ent_reg.async_remove(entity_entry.entity_id)

    # 2. Migrate and remove legacy separate device entries so tracker entities attach to the unified person device
    devices = get_device_entries(dev_reg)
    for dev in devices:
        for ident in dev.identifiers:
            if ident[0] == DOMAIN and ident[1].startswith(f"{entry.entry_id}_tracker_"):
                _LOGGER.info(
                    "Migrating/removing legacy separate device tracker entry: %s",
                    dev.name or ident[1],
                )
                dev_reg.async_remove_device(dev.id)
                break

    if not track_all and not valid_tracker_keys:
        _LOGGER.debug(
            "WiFi device tracking disabled by default to prevent entity clutter. Cleaned up old entries."
        )
        return

    # Create trackers: person-keyed trackers first, then standalone/client trackers
    entities: list[TrackerEntity] = []
    seen_keys: set[str] = set()
    seen_macs: set[str] = set()

    for tracker_key, p_tracker in person_tracker_map.items():
        if tracker_key in seen_keys:
            continue
        seen_keys.add(tracker_key)
        active_mac = p_tracker.mac or tracker_key
        if ":" in active_mac:
            seen_macs.add(active_mac.lower())
        seen_macs.update(m.lower() for m in getattr(p_tracker, "known_macs", set()))
        client = coordinator.router_clients.get(active_mac)
        label = client.hostname if client and client.hostname else None
        device_info = _person_device_info(
            entry, tracker_key, p_tracker.person_name, device_label=label
        )
        entities.append(
            WifiSenseDeviceTracker(coordinator, entry, tracker_key, device_info)
        )

    for mac in tracked_macs:
        norm_mac = mac.lower().replace("-", ":").replace(".", ":")
        if norm_mac in seen_keys or norm_mac in seen_macs:
            continue
        seen_keys.add(norm_mac)
        seen_macs.add(norm_mac)
        client = coordinator.router_clients.get(
            norm_mac
        ) or coordinator.router_clients.get(mac)
        tag_data = person_tags.get(mac) or person_tags.get(norm_mac)
        person_name = (
            tag_data.get("person_name")
            if isinstance(tag_data, dict)
            else str(tag_data)
            if isinstance(tag_data, str)
            else None
        )
        label = client.hostname if client and client.hostname else None
        if person_name:
            device_info = _person_device_info(
                entry, norm_mac, person_name, device_label=label
            )
        else:
            device_info = DeviceInfo(
                identifiers={(DOMAIN, f"{entry.entry_id}_client_{norm_mac}")},
                name=f"WiFiSense — {label or f'Device {norm_mac[-5:]}'}",
                manufacturer=MANUFACTURER,
                model="WiFi Client Tracker",
            )
        entities.append(
            WifiSenseDeviceTracker(coordinator, entry, norm_mac, device_info)
        )

    # If track_all is True, add any remaining discovered router clients
    if track_all:
        for mac, client in list(coordinator.router_clients.items())[
            :MAX_TRACKED_DEVICES
        ]:
            norm_mac = mac.lower().replace("-", ":").replace(".", ":")
            if norm_mac in seen_macs:
                continue
            seen_macs.add(norm_mac)
            device_info = DeviceInfo(
                identifiers={(DOMAIN, f"{entry.entry_id}_client_{norm_mac}")},
                name=f"WiFiSense — {client.hostname or f'Device {norm_mac[-5:]}'}",
                manufacturer=MANUFACTURER,
                model="WiFi Client Tracker",
            )
            entities.append(
                WifiSenseDeviceTracker(coordinator, entry, norm_mac, device_info)
            )

    if entities:
        async_add_entities(entities)


class WifiSenseDeviceTracker(CoordinatorEntity[WiFiSenseCoordinator], TrackerEntity):
    """Room-level WiFi device tracker.

    State: area name (room) or "not_home" if not associated.
    Source type: router (accurate to AP level, not GPS).
    """

    _attr_has_entity_name = True
    _attr_name: str | None = None
    _attr_source_type = SourceType.ROUTER

    def __init__(
        self,
        coordinator: WiFiSenseCoordinator,
        entry: ConfigEntry,
        mac: str,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(coordinator)
        self._mac = mac
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_tracker_{mac}"
        self._device_info = device_info

    @property
    def device_info(self) -> DeviceInfo:
        return self._device_info

    def _active_mac(self) -> str:
        """Return the active resolved MAC for this tracker (supports dynamic person sync)."""
        person_tracking = (self.coordinator.data or {}).get("person_tracking", {})
        p_state = person_tracking.get(self._mac)
        if p_state and getattr(p_state, "mac", ""):
            return str(p_state.mac)
        return self._mac

    @property
    def available(self) -> bool:
        """Mark unavailable when router telemetry cannot be polled and no Companion Wi-Fi is live."""
        if not super().available:
            return False
        if (
            self.coordinator.router_client is None
            or self.coordinator.router_available
        ):
            return True
        engine = getattr(self.coordinator, "localization_engine", None)
        tracker = (
            engine.get_tracker(self._mac)
            if (engine and hasattr(engine, "get_tracker"))
            else None
        )
        return bool(
            tracker
            and (
                getattr(tracker, "has_live_companion_wifi", False)
                or getattr(tracker, "has_live_ble_room", False)
            )
        )

    @property
    def is_connected(self) -> bool:
        """Return True if the device is currently associated or tracked home."""
        active_mac = self._active_mac()
        if active_mac in self.coordinator.router_clients:
            return True
        person_tracking = (self.coordinator.data or {}).get("person_tracking", {})
        p_state = person_tracking.get(self._mac)
        return bool(
            p_state
            and p_state.activity != "Away"
            and p_state.confidence > 0.0
            and p_state.mac_resolution_source in ("companion_direct", "ble_room_sensor")
        )

    @property
    def latitude(self) -> float | None:
        return None  # WiFi tracking doesn't provide GPS coordinates

    @property
    def longitude(self) -> float | None:
        return None

    @property
    def state(self) -> str | None:
        """Return the area/room name or home/not_home state for this device."""
        person_tracking = (self.coordinator.data or {}).get("person_tracking", {})
        if self._mac in person_tracking:
            p_state = person_tracking[self._mac]
            if p_state.activity == "Away" or p_state.confidence <= 0.0:
                return "not_home"
            return p_state.area_name

        client = self.coordinator.router_clients.get(self._active_mac())
        if client is None:
            return "not_home"

        # Priority 1: client's direct area assignment
        if client.area_id:
            return self._area_name(client.area_id)

        # Priority 2: AP's area assignment
        if client.ap_mac:
            ap = self.coordinator.ap_stats.get(client.ap_mac)
            if ap and ap.area_id:
                return self._area_name(ap.area_id)
            if ap and ap.name:
                return ap.name  # Fall back to AP name if no area

        # Priority 3: floor name
        if client.floor_id:
            return self._floor_name(client.floor_id)

        return "home"  # Connected but location unknown

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        active_mac = self._active_mac()
        attrs: dict[str, Any] = {"mac": active_mac}
        client = self.coordinator.router_clients.get(active_mac)
        if client:
            ap_obj = self.coordinator.ap_stats.get(client.ap_mac or "")
            attrs.update(
                {
                    "ip": client.ip,
                    "ssid": client.ssid,
                    "band": client.band,
                    "rssi": client.rssi,
                    "ap_mac": client.ap_mac,
                    "ap_name": getattr(ap_obj, "name", None),
                }
            )

        person_tracking = (self.coordinator.data or {}).get("person_tracking", {})
        if self._mac in person_tracking:
            p_state = person_tracking[self._mac]
            attrs.update(
                {
                    "person_name": p_state.person_name,
                    "activity": p_state.activity,
                    "micro_zone": p_state.micro_zone,
                    "x_m": round(p_state.x_m, 2),
                    "y_m": round(p_state.y_m, 2),
                    "x_pct": round(p_state.x_pct, 1),
                    "y_pct": round(p_state.y_pct, 1),
                    "confidence": round(p_state.confidence, 2),
                    "speed_mps": round(p_state.speed_mps, 2),
                    "known_macs": list(p_state.known_macs),
                    "is_randomized_mac": p_state.is_randomized_mac,
                    "mac_resolution_source": p_state.mac_resolution_source,
                    "companion_app_linked": p_state.companion_app_linked,
                    "companion_indicators": dict(p_state.companion_indicators),
                    "ble_room_linked": p_state.ble_room_linked,
                    "ble_indicators": dict(p_state.ble_indicators),
                }
            )

        return attrs

    def _area_name(self, area_id: str) -> str:
        try:
            from homeassistant.helpers import area_registry as ar

            reg = ar.async_get(self.hass)
            area = reg.async_get_area(area_id)
            return area.name if area else area_id
        except Exception:  # noqa: BLE001
            return area_id

    def _floor_name(self, floor_id: str) -> str:
        try:
            from homeassistant.helpers import floor_registry as fr

            reg = fr.async_get(self.hass)
            floor = reg.async_get_floor(floor_id)
            return floor.name if floor else floor_id
        except Exception:  # noqa: BLE001
            return floor_id
