"""WiFiSense Mapper — HA Person Sync & Companion App Indicator Discovery.

Bridges Home Assistant's native ``person.*`` entities, router ``device_tracker.*``
entities, and Home Assistant Companion App (``mobile_app``) sensor entities so
WiFiSense automatically adapts to phone replacements, randomized (private) Wi-Fi
MAC addresses, and device deep sleep/standby.

Circular feedback protection:
  All helpers strictly ignore WiFiSense Mapper's own entities (``platform == DOMAIN``)
  when inspecting ``person.*`` ``device_trackers`` attributes.
"""

from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .clients.base import APStats, RouterClient
from .const import DOMAIN
from .registry_helpers import get_device_entries

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

_GENERIC_HOSTNAMES: frozenset[str] = frozenset(
    {
        "unknown",
        "none",
        "null",
        "device",
        "android",
        "iphone",
        "ipad",
        "phone",
        "mobile",
        "wifi",
        "client",
        "localhost",
    }
)

_INVALID_WIFI_STRINGS: frozenset[str] = frozenset(
    {
        "",
        "unknown",
        "unavailable",
        "none",
        "null",
        "<not connected>",
        "not connected",
        "<unknown ssid>",
    }
)

_INVALID_BSSIDS: frozenset[str] = frozenset(
    {
        "00:00:00:00:00:00",
        "02:00:00:00:00:00",
        "ff:ff:ff:ff:ff:ff",
    }
)

_WALKING_ACTIVITIES: frozenset[str] = frozenset(
    {
        "walking",
        "running",
        "on_foot",
        "on foot",
        "on_bicycle",
        "cycling",
    }
)

_STATIONARY_ACTIVITIES: frozenset[str] = frozenset(
    {
        "still",
        "stationary",
    }
)

_VEHICLE_ACTIVITIES: frozenset[str] = frozenset(
    {
        "in_vehicle",
        "in vehicle",
        "automotive",
        "driving",
    }
)

_BLE_TRACKER_PLATFORMS: frozenset[str] = frozenset(
    {
        "private_ble_device",
        "bermuda",
        "ibeacon",
    }
)

_INVALID_AREA_STRINGS: frozenset[str] = frozenset(
    {
        "",
        "unknown",
        "unavailable",
        "none",
        "null",
        "not_home",
        "away",
    }
)


@dataclass
class BLERoomIndicators:
    """Room-level telemetry extracted from Private BLE Device / Bermuda trackers."""

    tracker_entity_id: str | None = None
    platform: str | None = None
    is_home: bool | None = None
    area_id: str | None = None
    area_name: str | None = None
    distance_m: float | None = None
    sensor_entity_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return a compact dictionary containing only populated indicator values."""
        summary: dict[str, Any] = {
            "platform": self.platform,
            "is_home": self.is_home,
            "area_id": self.area_id,
            "area_name": self.area_name,
            "distance_m": self.distance_m,
        }
        return {k: v for k, v in summary.items() if v is not None}


@dataclass
class CompanionAppIndicators:
    """Live telemetry extracted from an HA Companion App (mobile_app) device."""

    tracker_entity_id: str | None = None
    device_id: str | None = None
    state: str | None = None
    is_home: bool | None = None
    gps_accuracy: float | None = None
    wifi_ssid: str | None = None
    wifi_bssid: str | None = None
    wifi_ip: str | None = None
    wifi_rssi: int | None = None
    wifi_band: str | None = None
    detected_activity: str | None = None
    is_charging: bool | None = None
    is_interactive: bool | None = None
    sensor_entity_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Return a compact dictionary containing only populated indicator values."""
        summary: dict[str, Any] = {
            "state": self.state,
            "wifi_ssid": self.wifi_ssid,
            "wifi_bssid": self.wifi_bssid,
            "wifi_ip": self.wifi_ip,
            "wifi_rssi": self.wifi_rssi,
            "wifi_band": self.wifi_band,
            "detected_activity": self.detected_activity,
            "is_charging": self.is_charging,
            "is_interactive": self.is_interactive,
        }
        return {k: v for k, v in summary.items() if v is not None}


@dataclass
class SyncedPersonProfile:
    """Resolved Wi-Fi, BLE, and Companion App trackers linked to an HA person.* entity."""

    person_entity_id: str
    person_name: str
    router_tracker_entity_ids: list[str] = field(default_factory=list)
    synced_macs: list[str] = field(default_factory=list)
    synced_hostnames: dict[str, str] = field(default_factory=dict)
    companion_app: CompanionAppIndicators | None = None
    ble_tracker_entity_ids: list[str] = field(default_factory=list)
    ble_room: BLERoomIndicators | None = None
    non_wifisense_home: bool | None = None

    @property
    def has_wifi_or_companion(self) -> bool:
        """Return True if the person has at least one Wi-Fi, BLE, or Companion App tracker."""
        return bool(
            self.synced_macs
            or self.router_tracker_entity_ids
            or self.companion_app is not None
            or self.ble_room is not None
            or self.ble_tracker_entity_ids
        )


def is_wifisense_entity(hass: HomeAssistant, entity_id: str) -> bool:
    """Return True if an entity belongs to WiFiSense Mapper."""
    if not entity_id:
        return False
    if entity_id.startswith(f"{DOMAIN}.") or f"_{DOMAIN}_" in entity_id:
        return True
    try:
        from homeassistant.helpers import entity_registry as er

        ent_reg = er.async_get(hass)
        entry = ent_reg.async_get(entity_id)
        if entry is not None and entry.platform == DOMAIN:
            return True
    except Exception:  # noqa: BLE001, S110
        pass
    return False


def normalize_hostname(name: str | None) -> str:
    """Normalize a client hostname for fallback comparison.

    Returns an empty string for generic names or raw MAC addresses.
    """
    if not name or not isinstance(name, str):
        return ""
    cleaned = name.strip().lower()
    if not cleaned or cleaned in _GENERIC_HOSTNAMES:
        return ""
    if RouterClient.normalize_mac(cleaned):
        return ""
    return cleaned


def extract_mac_from_device_tracker(hass: HomeAssistant, entity_id: str) -> str | None:
    """Resolve a normalized MAC address from a device_tracker.* entity.

    Priority order:
      1. State attributes (mac, mac_address, wifi_mac)
      2. Linked Device Registry CONNECTION_NETWORK_MAC connections
      3. Entity Registry unique_id
    """
    state = hass.states.get(entity_id)
    if state is not None:
        attrs: dict[str, Any] = dict(state.attributes or {})
        for key in ("mac", "mac_address", "wifi_mac"):
            raw = attrs.get(key)
            if raw:
                norm = RouterClient.normalize_mac(str(raw))
                if norm:
                    return norm

    try:
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er

        ent_reg = er.async_get(hass)
        ent_entry = ent_reg.async_get(entity_id)
        if ent_entry is None:
            return None

        if ent_entry.device_id:
            dev_reg = dr.async_get(hass)
            device = dev_reg.async_get(ent_entry.device_id)
            if device is None:
                # Fallback scan for test doubles that lack async_get
                for dev in get_device_entries(dev_reg):
                    if getattr(dev, "id", None) == ent_entry.device_id:
                        device = dev
                        break
            if device is not None:
                for conn_type, conn_val in getattr(device, "connections", ()):
                    if conn_type == dr.CONNECTION_NETWORK_MAC:
                        norm = RouterClient.normalize_mac(str(conn_val))
                        if norm:
                            return norm

        if ent_entry.unique_id:
            norm = RouterClient.normalize_mac(str(ent_entry.unique_id))
            if norm:
                return norm
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("Failed to extract MAC for %s: %s", entity_id, exc)

    return None


def extract_hostname_from_device_tracker(
    hass: HomeAssistant, entity_id: str
) -> str | None:
    """Extract the most descriptive hostname/name for a device_tracker.* entity."""
    state = hass.states.get(entity_id)
    if state is not None:
        attrs: dict[str, Any] = dict(state.attributes or {})
        for key in ("host_name", "hostname", "ui_device_name", "friendly_name"):
            raw = attrs.get(key)
            if raw and isinstance(raw, str) and normalize_hostname(raw):
                return raw.strip()

    try:
        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er

        ent_reg = er.async_get(hass)
        ent_entry = ent_reg.async_get(entity_id)
        if ent_entry is not None and ent_entry.device_id:
            dev_reg = dr.async_get(hass)
            device = dev_reg.async_get(ent_entry.device_id)
            if device is not None:
                candidate = device.name_by_user or device.name
                if candidate and normalize_hostname(candidate):
                    return candidate.strip()
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("Failed to extract hostname for %s: %s", entity_id, exc)

    return None


def _matches_suffix(
    unique_id: str, entity_id: str, suffixes: tuple[str, ...]
) -> bool:
    """Check canonical unique_id suffix first (locale-independent), then entity_id suffix.

    Normalizes hyphens to underscores (iOS mobile_app uses UUID-prefixed hyphenated
    unique_ids such as ``<uuid>-bssid`` or bare ``bssid``).
    """
    uid_norm = (unique_id or "").lower().replace("-", "_")
    eid_norm = (entity_id or "").lower()
    for suffix in suffixes:
        bare = suffix.lstrip("_")
        if uid_norm == bare or uid_norm.endswith(suffix):
            return True
        if eid_norm == bare or eid_norm.endswith(suffix):
            return True
    return False


def _parse_bool_state(raw: str) -> bool | None:
    """Parse boolean-like HA sensor/binary_sensor states."""
    low = raw.strip().lower()
    if low in ("on", "true", "yes", "1", "charging", "full", "plugged_in"):
        return True
    if low in (
        "off",
        "false",
        "no",
        "0",
        "discharging",
        "unplugged",
        "not charging",
        "not_charging",
    ):
        return False
    return None


def _parse_band_from_frequency(raw: str) -> str | None:
    """Convert a Wi-Fi frequency in MHz to a human-readable band string."""
    try:
        freq = float(raw.strip())
    except ValueError:
        return None
    if 2400 <= freq <= 2500:
        return "2.4GHz"
    if 5000 <= freq <= 5900:
        return "5GHz"
    if 5925 <= freq <= 7125:
        return "6GHz"
    return None


def _parse_valid_ip(raw: str) -> str | None:
    """Validate an IPv4/IPv6 address string, ignoring placeholder values."""
    cleaned = raw.strip()
    if cleaned.lower() in _INVALID_WIFI_STRINGS or cleaned == "0.0.0.0":
        return None
    try:
        ip_obj = ipaddress.ip_address(cleaned)
        if ip_obj.is_unspecified:
            return None
        return str(ip_obj)
    except ValueError:
        return None


def _normalize_activity(raw: str) -> str | None:
    """Normalize Android/iOS Companion App detected activity strings."""
    low = raw.strip().lower()
    if low in _WALKING_ACTIVITIES:
        return "walking"
    if low in _STATIONARY_ACTIVITIES:
        return "stationary"
    if low in _VEHICLE_ACTIVITIES:
        return "in_vehicle"
    return None


def _is_mobile_app_tracker(hass: HomeAssistant, tracker_entity_id: str) -> bool:
    """Return True if a device_tracker belongs to the HA Companion App (mobile_app)."""
    try:
        from homeassistant.helpers import entity_registry as er

        ent_reg = er.async_get(hass)
        entry = ent_reg.async_get(tracker_entity_id)
        if entry is not None:
            if entry.platform == "mobile_app":
                return True
            if entry.device_id:
                state = hass.states.get(tracker_entity_id)
                if state and state.attributes.get("source_type") == "gps":
                    siblings = er.async_entries_for_device(ent_reg, entry.device_id)
                    if any(sib.platform == "mobile_app" for sib in siblings):
                        return True
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug(
            "Error checking mobile_app platform for %s: %s", tracker_entity_id, exc
        )
    return False


def discover_companion_app_indicators(
    hass: HomeAssistant,
    tracker_entity_id: str,
) -> CompanionAppIndicators | None:
    """Discover and read HA Companion App (mobile_app) indicator sensors for a tracker."""
    if not _is_mobile_app_tracker(hass, tracker_entity_id):
        return None

    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    ent_entry = ent_reg.async_get(tracker_entity_id)
    state = hass.states.get(tracker_entity_id)

    indicators = CompanionAppIndicators(
        tracker_entity_id=tracker_entity_id,
        device_id=ent_entry.device_id if ent_entry else None,
    )

    if state is not None and state.state not in ("unknown", "unavailable"):
        indicators.state = state.state
        indicators.is_home = state.state == "home"
        acc = state.attributes.get("gps_accuracy")
        if isinstance(acc, (int, float)):
            indicators.gps_accuracy = float(acc)

    if not ent_entry or not ent_entry.device_id:
        return indicators

    try:
        sibling_entries = er.async_entries_for_device(ent_reg, ent_entry.device_id)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug(
            "Failed to list device entities for %s: %s", tracker_entity_id, exc
        )
        return indicators

    for sib in sibling_entries:
        if sib.entity_id == tracker_entity_id or sib.domain not in (
            "sensor",
            "binary_sensor",
        ):
            continue
        uid = sib.unique_id or ""
        eid = sib.entity_id
        sib_state = hass.states.get(eid)
        raw_val = (
            sib_state.state
            if (sib_state is not None and sib_state.state not in ("unknown", "unavailable"))
            else None
        )

        matched = False
        if _matches_suffix(uid, eid, ("_wifi_bssid", "_bssid")):
            matched = True
            if raw_val and raw_val.strip().lower() not in _INVALID_WIFI_STRINGS:
                norm_bssid = RouterClient.normalize_mac(raw_val)
                if norm_bssid and norm_bssid not in _INVALID_BSSIDS:
                    indicators.wifi_bssid = norm_bssid
        elif _matches_suffix(uid, eid, ("_wifi_connection", "_ssid")):
            matched = True
            if raw_val and raw_val.strip().lower() not in _INVALID_WIFI_STRINGS:
                indicators.wifi_ssid = raw_val.strip()
        elif _matches_suffix(uid, eid, ("_wifi_ip_address", "_ip_address")):
            matched = True
            if raw_val:
                indicators.wifi_ip = _parse_valid_ip(raw_val)
        elif _matches_suffix(uid, eid, ("_wifi_signal_strength", "_rssi")):
            matched = True
            if raw_val:
                try:
                    rssi_val = int(float(raw_val.strip()))
                    if rssi_val < 0:
                        indicators.wifi_rssi = rssi_val
                except ValueError:
                    pass
        elif _matches_suffix(uid, eid, ("_wifi_frequency",)):
            matched = True
            if raw_val:
                indicators.wifi_band = _parse_band_from_frequency(raw_val)
        elif _matches_suffix(uid, eid, ("_detected_activity", "_activity")):
            matched = True
            if raw_val:
                indicators.detected_activity = _normalize_activity(raw_val)
        elif _matches_suffix(uid, eid, ("_is_charging", "_battery_state")):
            matched = True
            if raw_val:
                indicators.is_charging = _parse_bool_state(raw_val)
        elif _matches_suffix(uid, eid, ("_interactive",)):
            matched = True
            if raw_val:
                indicators.is_interactive = _parse_bool_state(raw_val)

        if matched:
            indicators.sensor_entity_ids.append(eid)

    return indicators


def _is_ble_tracker(hass: HomeAssistant, tracker_entity_id: str) -> str | None:
    """Return BLE platform name if tracker belongs to Private BLE, Bermuda, iBeacon, or bluetooth_le."""
    try:
        from homeassistant.helpers import entity_registry as er

        ent_reg = er.async_get(hass)
        entry = ent_reg.async_get(tracker_entity_id)
        if entry is not None and entry.platform in _BLE_TRACKER_PLATFORMS:
            return entry.platform
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug(
            "Error checking BLE platform for %s: %s", tracker_entity_id, exc
        )

    state = hass.states.get(tracker_entity_id)
    if state is not None and state.attributes.get("source_type") == "bluetooth_le":
        return "bluetooth_le"
    return None


def _resolve_area_by_name_or_id(
    hass: HomeAssistant, raw_area: str
) -> tuple[str | None, str | None]:
    """Resolve an HA area ID or human-readable area name to (area_id, area_name)."""
    cleaned = raw_area.strip()
    if not cleaned or cleaned.lower() in _INVALID_AREA_STRINGS:
        return (None, None)

    try:
        from homeassistant.helpers import area_registry as ar

        area_reg = ar.async_get(hass)
        area = area_reg.async_get_area(cleaned)
        if area is not None:
            return (area.id, area.name)

        target_lower = cleaned.lower()
        for candidate in area_reg.areas.values():
            if candidate.name and candidate.name.strip().lower() == target_lower:
                return (candidate.id, candidate.name)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug("Failed to resolve HA area '%s': %s", raw_area, exc)

    return (None, None)


def discover_ble_room_indicators(
    hass: HomeAssistant,
    tracker_entity_id: str,
) -> BLERoomIndicators | None:
    """Discover room/area and distance sensors for a BLE tracker device."""
    platform = _is_ble_tracker(hass, tracker_entity_id)
    if not platform:
        return None

    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    ent_entry = ent_reg.async_get(tracker_entity_id)
    state = hass.states.get(tracker_entity_id)

    is_home: bool | None = None
    if state is not None and state.state not in ("unknown", "unavailable", ""):
        if state.state == "home":
            is_home = True
        elif state.state == "not_home":
            is_home = False

    indicators = BLERoomIndicators(
        tracker_entity_id=tracker_entity_id,
        platform=platform,
        is_home=is_home,
    )

    if not ent_entry or not ent_entry.device_id:
        return indicators

    try:
        sibling_entries = er.async_entries_for_device(ent_reg, ent_entry.device_id)
    except Exception as exc:  # noqa: BLE001
        _LOGGER.debug(
            "Failed to list BLE device entities for %s: %s", tracker_entity_id, exc
        )
        return indicators

    for sib in sibling_entries:
        if sib.entity_id == tracker_entity_id or sib.domain != "sensor":
            continue
        uid = sib.unique_id or ""
        eid = sib.entity_id
        sib_state = hass.states.get(eid)
        raw_val = (
            sib_state.state
            if (
                sib_state is not None
                and sib_state.state not in ("unknown", "unavailable")
            )
            else None
        )

        matched = False
        if _matches_suffix(uid, eid, ("_area", "_room")):
            matched = True
            if raw_val:
                area_id, area_name = _resolve_area_by_name_or_id(hass, raw_val)
                if area_id:
                    indicators.area_id = area_id
                    indicators.area_name = area_name
        elif _matches_suffix(uid, eid, ("_distance", "_estimated_distance")):
            matched = True
            if raw_val:
                try:
                    dist_val = float(raw_val.strip())
                    if dist_val >= 0.0:
                        indicators.distance_m = round(dist_val, 2)
                except ValueError:
                    pass

        if matched:
            indicators.sensor_entity_ids.append(eid)

    return indicators


def _ble_preference_score(ind: BLERoomIndicators) -> tuple[int, int, int]:
    """Score BLE room trackers when a person has multiple BLE devices."""
    return (
        int(ind.area_id is not None),
        int(bool(ind.is_home)),
        int(ind.distance_m is not None),
    )


def _companion_preference_score(ind: CompanionAppIndicators) -> tuple[int, int, int]:
    """Score Companion App trackers when a person has multiple mobile_app devices."""
    has_wifi = int(bool(ind.wifi_ip or ind.wifi_bssid or ind.wifi_ssid))
    is_home = int(bool(ind.is_home))
    sensor_count = len(ind.sensor_entity_ids)
    return (is_home, has_wifi, sensor_count)


def discover_ha_person_profiles(
    hass: HomeAssistant,
    *,
    excluded_persons: set[str] | None = None,
    include_companion: bool = True,
    include_ble: bool = True,
) -> dict[str, SyncedPersonProfile]:
    """Discover all HA person.* entities with Wi-Fi/router, BLE, or Companion App trackers."""
    profiles: dict[str, SyncedPersonProfile] = {}
    if not hasattr(hass.states, "async_entity_ids"):
        return profiles

    excluded = {p.strip().lower() for p in (excluded_persons or set()) if p}

    for person_eid in sorted(hass.states.async_entity_ids("person")):
        if person_eid.lower() in excluded:
            continue
        state = hass.states.get(person_eid)
        if state is None:
            continue

        person_name = (
            state.attributes.get("friendly_name")
            or state.name
            or person_eid.split(".")[-1].replace("_", " ").title()
        )
        raw_trackers = state.attributes.get("device_trackers") or []
        if not isinstance(raw_trackers, (list, tuple, set)):
            continue

        router_trackers: list[str] = []
        synced_macs: list[str] = []
        synced_hostnames: dict[str, str] = {}
        seen_macs: set[str] = set()
        ble_trackers: list[str] = []
        best_companion: CompanionAppIndicators | None = None
        best_ble: BLERoomIndicators | None = None
        saw_valid_non_ws_tracker = False
        any_non_ws_home = False

        for raw_tid in raw_trackers:
            if not raw_tid or not isinstance(raw_tid, str):
                continue
            tid = raw_tid.strip()
            if not tid.startswith("device_tracker."):
                continue
            # Strictly exclude WiFiSense's own entities to prevent circular loops
            if is_wifisense_entity(hass, tid):
                continue

            t_state = hass.states.get(tid)
            if t_state is not None and t_state.state not in (
                "unknown",
                "unavailable",
                "",
            ):
                saw_valid_non_ws_tracker = True
                if t_state.state == "home":
                    any_non_ws_home = True

            if _is_mobile_app_tracker(hass, tid):
                if include_companion:
                    comp = discover_companion_app_indicators(hass, tid)
                    if comp is not None and (
                        best_companion is None
                        or _companion_preference_score(comp)
                        > _companion_preference_score(best_companion)
                    ):
                        best_companion = comp
                continue

            if _is_ble_tracker(hass, tid):
                ble_trackers.append(tid)
                if include_ble:
                    ble_ind = discover_ble_room_indicators(hass, tid)
                    if ble_ind is not None and (
                        best_ble is None
                        or _ble_preference_score(ble_ind)
                        > _ble_preference_score(best_ble)
                    ):
                        best_ble = ble_ind
                continue

            mac = extract_mac_from_device_tracker(hass, tid)
            source_type = (
                t_state.attributes.get("source_type") if t_state is not None else None
            )
            if mac or source_type == "router":
                router_trackers.append(tid)
                if mac and mac not in seen_macs:
                    seen_macs.add(mac)
                    synced_macs.append(mac)
                hostname = extract_hostname_from_device_tracker(hass, tid)
                if mac and hostname:
                    synced_hostnames[mac] = hostname

        non_wifisense_home: bool | None = (
            True
            if any_non_ws_home
            else (False if saw_valid_non_ws_tracker else None)
        )

        profile = SyncedPersonProfile(
            person_entity_id=person_eid,
            person_name=str(person_name),
            router_tracker_entity_ids=router_trackers,
            synced_macs=synced_macs,
            synced_hostnames=synced_hostnames,
            companion_app=best_companion,
            ble_tracker_entity_ids=ble_trackers,
            ble_room=best_ble,
            non_wifisense_home=non_wifisense_home,
        )
        if profile.has_wifi_or_companion:
            profiles[person_eid] = profile

    return profiles


def match_bssid_to_ap(
    bssid: str | None,
    ap_stats: dict[str, APStats],
    learned_bssid_map: dict[str, str],
) -> str | None:
    """Resolve a Wi-Fi radio BSSID to a known AP MAC in ap_stats.

    Priority:
      1. Exact match in learned_bssid_map (if target AP still exists)
      2. Exact match in ap_stats
      3. Known extra radio BSSIDs in APStats.extra["bssids"]
      4. Unique near-MAC heuristic for multi-radio APs (bytes 2..6 identical,
         or bytes 2..5 identical with last octet within ±16)
    """
    if not bssid:
        return None
    norm_bssid = RouterClient.normalize_mac(bssid)
    if not norm_bssid or norm_bssid in _INVALID_BSSIDS:
        return None

    mapped = learned_bssid_map.get(norm_bssid)
    if mapped and mapped in ap_stats:
        return mapped

    if norm_bssid in ap_stats:
        return norm_bssid

    # Extra radio BSSIDs advertised by the AP (e.g. Deco bridge multi-interface devices)
    for ap_mac, ap in ap_stats.items():
        if not isinstance(ap.extra, dict):
            continue
        extra_bssids = ap.extra.get("bssids")
        if not isinstance(extra_bssids, (list, tuple, set)):
            continue
        for cand_bssid in extra_bssids:
            if RouterClient.normalize_mac(str(cand_bssid)) == norm_bssid:
                return ap_mac

    # Multi-radio AP heuristic:
    # (a) octets 2..6 identical (only byte 0 LAA/virtual AP nibble differs)
    # (b) octets 2..5 identical (slice [3:14] = "bb:cc:dd:ee") and last octet within ±16
    bssid_tail = norm_bssid[3:]
    bssid_mid = norm_bssid[3:14]
    bssid_last = int(norm_bssid[-2:], 16)
    candidates: list[str] = []
    for ap_mac in ap_stats:
        norm_ap = RouterClient.normalize_mac(ap_mac)
        if not norm_ap:
            continue
        if norm_ap[3:] == bssid_tail:
            candidates.append(ap_mac)
        elif norm_ap[3:14] == bssid_mid:
            ap_last = int(norm_ap[-2:], 16)
            if abs(bssid_last - ap_last) <= 16:
                candidates.append(ap_mac)

    if len(candidates) == 1:
        return candidates[0]
    return None
