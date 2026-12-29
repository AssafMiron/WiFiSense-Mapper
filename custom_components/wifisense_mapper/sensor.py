"""WiFiSense Mapper — Sensor Entities.

Exposes per-floor and per-area measurements as HA sensor entities:
  - WifiClientCountSensor  : count of associated WiFi clients in area
  - RSSISignalSensor       : average RSSI for an AP / area
  - CSIMotionScoreSensor   : aggregated CSI motion score for an area
  - AnomalyScoreSensor     : max spatial anomaly z-score for a floor
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import SIGNAL_STRENGTH_DECIBELS_MILLIWATT, UnitOfLength
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER, MODEL
from .coordinator import WiFiSenseCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensor entities from config entry."""
    coordinator: WiFiSenseCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    from homeassistant.helpers import device_registry as dr

    from .registry_helpers import get_all_areas, get_device_entries

    entities: list[SensorEntity] = []

    # Main integration hub device info (Service Hub)
    # Area coverage and floor-level sensors attach directly here to prevent device proliferation.
    hub_device_info = DeviceInfo(
        identifiers={(DOMAIN, entry.entry_id)},
        name="WiFiSense Mapper",
        manufacturer=MANUFACTURER,
        model=MODEL,
        entry_type=DeviceEntryType.SERVICE,
    )
    entities.append(MeshCoverageSensor(coordinator, entry, hub_device_info))

    # Per-person tracking sensors (keyed by stable tracker_key: person.* or standalone MAC)
    trackers = coordinator.localization_engine.trackers
    for tracker_key, tracker in trackers.items():
        person_name = tracker.person_name
        active_mac = tracker.mac or tracker_key
        client = coordinator.router_clients.get(active_mac)
        label = client.hostname if client and client.hostname else None
        person_dev_info = _person_device_info(
            entry, tracker_key, person_name, device_label=label
        )
        entities.append(
            WifiSensePersonLocationSensor(
                coordinator, entry, tracker_key, person_name, person_dev_info
            )
        )
        entities.append(
            WifiSensePersonActivitySensor(
                coordinator, entry, tracker_key, person_name, person_dev_info
            )
        )
        entities.append(
            WifiSensePersonCoordinatesSensor(
                coordinator, entry, tracker_key, person_name, person_dev_info
            )
        )
        entities.append(
            WifiSensePersonDistanceSensor(
                coordinator, entry, tracker_key, person_name, person_dev_info
            )
        )

    # Per-area coverage sensors (attached to Main Service Hub)
    for area in get_all_areas(hass):
        entities.append(
            AreaCoverageSensor(coordinator, entry, area.id, area.name, hub_device_info)
        )
        entities.append(
            AreaRFDisturbanceSensor(
                coordinator, entry, area.id, area.name, hub_device_info
            )
        )

    # Per-floor sensors (attached to Main Service Hub)
    for floor_id in coordinator.grids:
        floor_name = _get_floor_name(hass, floor_id)
        entities.append(
            AnomalyScoreSensor(
                coordinator, entry, floor_id, floor_name, hub_device_info
            )
        )
        entities.append(
            WifiClientCountSensor(
                coordinator, entry, floor_id, floor_name, hub_device_info
            )
        )

    # Per-CSI-node sensors
    for node in coordinator.csi_nodes:
        if node.motion_score_entity_id:
            device_info = _node_device_info(entry, node.device_id, node.name)
            entities.append(CSIMotionScoreSensor(coordinator, entry, node, device_info))

    # Per-AP RSSI sensors (deduplicated by MAC)
    seen_ap_macs: set[str] = set()
    for ap_mac, ap in coordinator.ap_stats.items():
        if ap_mac in seen_ap_macs:
            continue
        seen_ap_macs.add(ap_mac)
        device_info = _ap_device_info(entry, ap_mac, ap.name or ap_mac)
        entities.append(
            RSSISignalSensor(coordinator, entry, ap_mac, ap.name or ap_mac, device_info)
        )

    # Clean up legacy obsolete area and floor device entries from HA Device Registry
    dev_reg = dr.async_get(hass)
    devices = get_device_entries(dev_reg)
    valid_ap_idents = {f"{entry.entry_id}_ap_{m}" for m in seen_ap_macs}
    for dev in devices:
        for ident in dev.identifiers:
            if ident[0] == DOMAIN:
                if ident[1].startswith(f"{entry.entry_id}_area_"):
                    dev_reg.async_remove_device(dev.id)
                    break
                if (
                    ident[1].startswith(f"{entry.entry_id}_ap_")
                    and ident[1] not in valid_ap_idents
                ):
                    dev_reg.async_remove_device(dev.id)
                    break
                if any(ident[1] == f"{entry.entry_id}_{f}" for f in coordinator.grids):
                    dev_reg.async_remove_device(dev.id)
                    break

    async_add_entities(entities)


class WiFiSenseBaseSensor(CoordinatorEntity[WiFiSenseCoordinator], SensorEntity):
    """Base class for all WiFiSense sensor entities."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: WiFiSenseCoordinator,
        entry: ConfigEntry,
        unique_suffix: str,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{unique_suffix}"
        self._attr_device_info = device_info


class WifiClientCountSensor(WiFiSenseBaseSensor):
    """Number of WiFi clients associated to APs on a given floor."""

    _attr_icon = "mdi:wifi"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "clients"

    def __init__(
        self,
        coordinator: WiFiSenseCoordinator,
        entry: ConfigEntry,
        floor_id: str,
        floor_name: str,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(coordinator, entry, f"client_count_{floor_id}", device_info)
        self._floor_id = floor_id
        self._floor_name = floor_name
        self._attr_name = "WiFi Client Count"

    @property
    def available(self) -> bool:
        """Mark unavailable when router telemetry cannot be polled."""
        return super().available and (
            self.coordinator.router_client is None or self.coordinator.router_available
        )

    @property
    def native_value(self) -> int:
        """Return count of clients on this floor."""
        data = self.coordinator.data or {}
        clients = data.get("router_clients", {})
        ap_stats = data.get("ap_stats", {})

        # Collect AP MACs that are on this floor
        floor_ap_macs = {
            mac for mac, ap in ap_stats.items() if (ap.floor_id or "") == self._floor_id
        }

        if not floor_ap_macs:
            # If no floor assignment, return total
            return len(clients)

        return sum(1 for c in clients.values() if c.ap_mac in floor_ap_macs)


class RSSISignalSensor(WiFiSenseBaseSensor):
    """Average RSSI across all clients on a given AP."""

    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = SIGNAL_STRENGTH_DECIBELS_MILLIWATT

    def __init__(
        self,
        coordinator: WiFiSenseCoordinator,
        entry: ConfigEntry,
        ap_mac: str,
        ap_name: str,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(
            coordinator, entry, f"rssi_{ap_mac.replace(':', '_')}", device_info
        )
        self._ap_mac = ap_mac
        self._attr_name = "Average RSSI"

    @property
    def available(self) -> bool:
        """Mark unavailable when router telemetry cannot be polled."""
        return super().available and (
            self.coordinator.router_client is None or self.coordinator.router_available
        )

    @property
    def native_value(self) -> float | None:
        """Return average RSSI of clients on this AP."""
        data = self.coordinator.data or {}
        clients = data.get("router_clients", {})

        values = [
            c.rssi
            for c in clients.values()
            if c.ap_mac == self._ap_mac and c.rssi is not None
        ]
        if not values:
            return None
        return round(sum(values) / len(values), 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        ap = self.coordinator.ap_stats.get(self._ap_mac)
        if not ap:
            return {}
        return {
            "ap_name": ap.name,
            "channel": ap.channel,
            "band": ap.band,
            "client_count": ap.client_count,
            "noise_floor": ap.noise_floor,
        }


class CSIMotionScoreSensor(WiFiSenseBaseSensor):
    """CSI motion score from an ESPectre/TOMMY node."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:motion-sensor"
    _attr_native_unit_of_measurement = "score"

    def __init__(
        self,
        coordinator: WiFiSenseCoordinator,
        entry: ConfigEntry,
        node: Any,  # CSINodeInfo
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(coordinator, entry, f"csi_score_{node.device_id}", device_info)
        self._node = node
        self._attr_name = "Motion Score"

    @property
    def available(self) -> bool:
        """Mark unavailable when the backing CSI node is offline."""
        return super().available and bool(getattr(self._node, "is_available", True))

    @property
    def native_value(self) -> float | None:
        """Return the latest CSI motion score."""
        return getattr(self._node, "motion_score_value", None)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "device_id": self._node.device_id,
            "platform": self._node.platform,
            "area_id": self._node.area_id,
            "floor_id": self._node.floor_id,
            "source_entity": self._node.motion_score_entity_id,
        }


class AnomalyScoreSensor(WiFiSenseBaseSensor):
    """Maximum spatial anomaly z-score for a floor."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:alert-circle-outline"
    _attr_native_unit_of_measurement = "σ"

    def __init__(
        self,
        coordinator: WiFiSenseCoordinator,
        entry: ConfigEntry,
        floor_id: str,
        floor_name: str,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(coordinator, entry, f"anomaly_{floor_id}", device_info)
        self._floor_id = floor_id
        self._attr_name = "Anomaly Score"

    @property
    def native_value(self) -> float | None:
        """Return the current max anomaly z-score for this floor."""
        data = self.coordinator.data or {}
        scores = data.get("anomaly_scores", {}).get(self._floor_id, {})
        bl = self.coordinator.baselines.get(self._floor_id)
        if bl is None or not scores:
            return 0.0
        return round(bl.max_anomaly_score(scores), 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        bl = self.coordinator.baselines.get(self._floor_id)
        return {
            "floor_id": self._floor_id,
            "baseline_warmed_up": bl.is_warmed_up if bl else False,
            "sample_count": bl._sample_count if bl else 0,
        }


class MeshCoverageSensor(WiFiSenseBaseSensor):
    """Overall mesh coverage, cross-coverage, and dead-zone detector."""

    _attr_name = "Coverage"
    _attr_icon = "mdi:access-point-network"

    def __init__(
        self,
        coordinator: WiFiSenseCoordinator,
        entry: ConfigEntry,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(coordinator, entry, "mesh_coverage_status", device_info)

    @property
    def native_value(self) -> str:
        data = self.coordinator.data or {}
        cov = data.get("coverage", {})
        uncovered = cov.get("uncovered_count", 0)
        total = cov.get("total_areas", 0)
        cross = cov.get("cross_covered_count", 0)

        if total == 0:
            return "No areas configured"
        if uncovered > 0:
            return f"{uncovered} dead zone(s) detected"
        if cross > 0:
            return f"Full coverage ({cross} cross-covered)"
        return "Covered"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        return {
            **data.get("coverage", {}),
            "router_available": self.coordinator.router_available,
        }


class AreaCoverageSensor(WiFiSenseBaseSensor):
    """Deco coverage status for an individual Home Assistant Area."""

    _attr_icon = "mdi:wifi-marker"

    def __init__(
        self,
        coordinator: WiFiSenseCoordinator,
        entry: ConfigEntry,
        area_id: str,
        area_name: str,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(coordinator, entry, f"area_coverage_{area_id}", device_info)
        self._area_id = area_id
        self._area_name = area_name
        self._attr_name = f"{area_name} WiFi Coverage"
        from .registry_helpers import get_floor_for_area

        floor = get_floor_for_area(coordinator.hass, area_id)
        self._floor_id = floor.floor_id if floor else None
        self._floor_name = floor.name if floor else None

    @property
    def native_value(self) -> str:
        data = self.coordinator.data or {}
        cov = data.get("coverage", {})
        covered_ids = cov.get("covered_area_ids", [])
        cross_covered_ids = cov.get("cross_covered_area_ids", [])
        area_ap_map = cov.get("area_ap_map", {})
        direct_aps = area_ap_map.get(self._area_id, [])

        if len(direct_aps) >= 1:
            return "Direct AP Coverage"
        if self._area_id in cross_covered_ids:
            return "Mesh Cross-Covered"
        if self._area_id in covered_ids:
            return "Mesh Covered"
        return "Uncovered / Dead Zone"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        cov = data.get("coverage", {})
        area_ap_map = cov.get("area_ap_map", {})
        direct_aps = area_ap_map.get(self._area_id, [])
        floor_ap_map = cov.get("floor_ap_map", {})
        ap_stats = data.get("ap_stats", {})
        clients = data.get("router_clients", {})

        if self._floor_id is None:
            from .registry_helpers import get_floor_for_area

            floor = get_floor_for_area(self.coordinator.hass, self._area_id)
            if floor:
                self._floor_id = floor.floor_id
                self._floor_name = floor.name

        floor_id = self._floor_id
        floor_aps = floor_ap_map.get(floor_id, []) if floor_id else []

        all_aps = sorted(set(direct_aps + floor_aps))
        assigned_ap_details = [
            {
                "mac": mac,
                "name": getattr(ap_stats.get(mac), "name", mac),
                "client_count": getattr(ap_stats.get(mac), "client_count", 0),
            }
            for mac in all_aps
            if mac in ap_stats
        ]

        client_count = sum(1 for c in clients.values() if c.area_id == self._area_id)

        quality = "Poor / None"
        if len(direct_aps) >= 1:
            quality = "Excellent (Direct AP)"
        elif len(floor_aps) >= 2:
            quality = "Excellent (Mesh Overlap)"
        elif len(floor_aps) >= 1:
            quality = "Good (Mesh Coverage)"

        return {
            "area_id": self._area_id,
            "area_name": self._area_name,
            "status": self.native_value,
            "floor": self._floor_name or floor_id,
            "direct_ap_count": len(direct_aps),
            "mesh_ap_count": len(floor_aps),
            "coverage_quality": quality,
            "cross_covered": len(direct_aps) >= 2 or len(floor_aps) >= 2,
            "assigned_aps": assigned_ap_details,
            "active_clients_in_area": client_count,
            "router_available": self.coordinator.router_available,
        }


def _person_available(coordinator: WiFiSenseCoordinator, tracker_key: str) -> bool:
    """Return True when router telemetry is available OR live Companion Wi-Fi/BLE covers this person."""
    if coordinator.router_client is None or coordinator.router_available:
        return True
    engine = getattr(coordinator, "localization_engine", None)
    tracker = engine.get_tracker(tracker_key) if (engine and hasattr(engine, "get_tracker")) else None
    return bool(
        tracker
        and (
            getattr(tracker, "has_live_companion_wifi", False)
            or getattr(tracker, "has_live_ble_room", False)
        )
    )


class WifiSensePersonLocationSensor(WiFiSenseBaseSensor):
    """Current room/area location and micro-zone for a tracked person."""

    _attr_icon = "mdi:account-location"

    def __init__(
        self,
        coordinator: WiFiSenseCoordinator,
        entry: ConfigEntry,
        mac: str,
        person_name: str,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(coordinator, entry, f"person_location_{mac}", device_info)
        self._mac = mac
        self._person_name = person_name
        self._attr_name = "Location"

    @property
    def available(self) -> bool:
        """Mark unavailable when router telemetry cannot be polled and no Companion Wi-Fi is live."""
        return super().available and _person_available(self.coordinator, self._mac)

    @property
    def native_value(self) -> str:
        """Return current room / transition description."""
        person_tracking = (self.coordinator.data or {}).get("person_tracking", {})
        state = person_tracking.get(self._mac)
        if not state:
            return "Unknown"
        if state.activity == "Away" or state.confidence <= 0.0:
            return "Away"
        if (
            state.activity == "Room Transitioning"
            and state.last_area_name
            and state.last_area_name != state.area_name
        ):
            return f"{state.last_area_name} → {state.area_name}"
        return state.area_name

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        person_tracking = (self.coordinator.data or {}).get("person_tracking", {})
        state = person_tracking.get(self._mac)
        if not state:
            return {"mac": self._mac}
        return state.to_dict()


class WifiSensePersonActivitySensor(WiFiSenseBaseSensor):
    """Real-time physical activity state for a tracked person."""

    _attr_icon = "mdi:motion-sensor"

    def __init__(
        self,
        coordinator: WiFiSenseCoordinator,
        entry: ConfigEntry,
        mac: str,
        person_name: str,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(coordinator, entry, f"person_activity_{mac}", device_info)
        self._mac = mac
        self._person_name = person_name
        self._attr_name = "Activity"

    @property
    def available(self) -> bool:
        """Mark unavailable when router telemetry cannot be polled and no Companion Wi-Fi is live."""
        return super().available and _person_available(self.coordinator, self._mac)

    @property
    def native_value(self) -> str:
        person_tracking = (self.coordinator.data or {}).get("person_tracking", {})
        state = person_tracking.get(self._mac)
        if not state:
            return "Unknown"
        return state.activity

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        person_tracking = (self.coordinator.data or {}).get("person_tracking", {})
        state = person_tracking.get(self._mac)
        if not state:
            return {"mac": self._mac}
        return {
            "mac": state.mac or self._mac,
            "is_randomized_mac": state.is_randomized_mac,
            "mac_resolution_source": state.mac_resolution_source,
            "confidence": state.confidence,
            "dwell_time_s": int(state.dwell_time_s),
            "speed_mps": state.speed_mps,
            "micro_zone": state.micro_zone,
            "room": state.area_name,
            "floor": state.floor_name,
        }


class WifiSensePersonCoordinatesSensor(WiFiSenseBaseSensor):
    """Normalized and metric coordinates for floorplan overlays."""

    _attr_icon = "mdi:crosshairs-gps"

    def __init__(
        self,
        coordinator: WiFiSenseCoordinator,
        entry: ConfigEntry,
        mac: str,
        person_name: str,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(coordinator, entry, f"person_coordinates_{mac}", device_info)
        self._mac = mac
        self._person_name = person_name
        self._attr_name = "Coordinates"

    @property
    def available(self) -> bool:
        """Mark unavailable when router telemetry cannot be polled and no Companion Wi-Fi is live."""
        return super().available and _person_available(self.coordinator, self._mac)

    @property
    def native_value(self) -> str:
        """Return formatted (x, y) coordinates."""
        person_tracking = (self.coordinator.data or {}).get("person_tracking", {})
        state = person_tracking.get(self._mac)
        if not state:
            return "0.00, 0.00"
        return f"{state.x_m:.2f}, {state.y_m:.2f}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        person_tracking = (self.coordinator.data or {}).get("person_tracking", {})
        state = person_tracking.get(self._mac)
        if not state:
            return {"mac": self._mac, "x_pct": 50.0, "y_pct": 50.0}
        return {
            "mac": state.mac or self._mac,
            "x_m": state.x_m,
            "y_m": state.y_m,
            "x_pct": state.x_pct,
            "y_pct": state.y_pct,
            "floor_id": state.floor_id,
            "floor_name": state.floor_name,
            "speed_mps": state.speed_mps,
        }


class WifiSensePersonDistanceSensor(WiFiSenseBaseSensor):
    """Real-time distance of tracked person from their connected Deco mesh hub."""

    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfLength.METERS
    _attr_icon = "mdi:map-marker-distance"

    def __init__(
        self,
        coordinator: WiFiSenseCoordinator,
        entry: ConfigEntry,
        mac: str,
        person_name: str,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(coordinator, entry, f"person_distance_{mac}", device_info)
        self._mac = mac
        self._person_name = person_name
        self._attr_name = "Distance"

    @property
    def available(self) -> bool:
        """Mark unavailable when router telemetry cannot be polled and no Companion Wi-Fi is live."""
        return super().available and _person_available(self.coordinator, self._mac)

    @property
    def native_value(self) -> float | None:
        """Return distance in meters."""
        person_tracking = (self.coordinator.data or {}).get("person_tracking", {})
        state = person_tracking.get(self._mac)
        if not state or state.activity == "Away" or state.confidence <= 0.0:
            return None
        return state.distance_m

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        person_tracking = (self.coordinator.data or {}).get("person_tracking", {})
        state = person_tracking.get(self._mac)
        if not state:
            return {"mac": self._mac}

        rssi = state.rssi
        quality = "Unknown"
        if rssi is not None:
            if rssi >= -55:
                quality = "Excellent"
            elif rssi >= -67:
                quality = "Good"
            elif rssi >= -75:
                quality = "Fair"
            else:
                quality = "Weak"

        return {
            "mac": state.mac or self._mac,
            "is_randomized_mac": state.is_randomized_mac,
            "mac_resolution_source": state.mac_resolution_source,
            "connected_ap": state.connected_ap_name or state.ap_mac or "Unknown",
            "connected_ap_mac": state.ap_mac,
            "rssi": state.rssi,
            "band": state.band,
            "signal_quality": quality,
            "floor": state.floor_name,
            "room": state.area_name,
            "all_deco_distances": state.distances_to_aps,
        }


class AreaRFDisturbanceSensor(WiFiSenseBaseSensor):
    """Sensor reporting the RF disturbance and variance score for an area."""

    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1
    _attr_icon = "mdi:waveform"
    _attr_translation_key = "rf_disturbance"

    def __init__(
        self,
        coordinator: WiFiSenseCoordinator,
        entry: ConfigEntry,
        area_id: str,
        area_name: str,
        device_info: DeviceInfo,
    ) -> None:
        super().__init__(coordinator, entry, f"rf_disturbance_{area_id}", device_info)
        self._area_id = area_id
        self._area_name = area_name
        self._attr_name = f"{area_name} RF Disturbance"
        self._attr_suggested_area = area_name

    @property
    def available(self) -> bool:
        """Mark unavailable when router telemetry cannot be polled."""
        return super().available and (
            self.coordinator.router_client is None or self.coordinator.router_available
        )

    @property
    def native_value(self) -> float:
        """Return the current disturbance score percentage (0-100%)."""
        data = self.coordinator.data or {}
        rf_snapshot = data.get("rf_sensing")
        if rf_snapshot and hasattr(rf_snapshot, "area_scores"):
            return float(rf_snapshot.area_scores.get(self._area_id, 0.0))
        return 0.0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        rf_snapshot = data.get("rf_sensing")
        is_motion = False
        active_links = 0
        if rf_snapshot:
            is_motion = bool(rf_snapshot.area_motion.get(self._area_id, False))
            active_links = rf_snapshot.area_active_links.get(self._area_id, 0)

        return {
            "area_id": self._area_id,
            "area_name": self._area_name,
            "motion_detected": is_motion,
            "active_links_count": active_links,
            "sensitivity": self.coordinator.rf_sensitivity,
            "off_delay_sec": self.coordinator.rf_off_delay,
        }


# ─── Device info helpers ───────────────────────────────────────────────────────


def _get_floor_name(hass: HomeAssistant, floor_id: str) -> str:
    try:
        from homeassistant.helpers import floor_registry as fr

        reg = fr.async_get(hass)
        floor = reg.async_get_floor(floor_id)
        return floor.name if floor else floor_id
    except Exception:  # noqa: BLE001
        return floor_id


def _floor_device_info(
    entry: ConfigEntry, floor_id: str, floor_name: str
) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_{floor_id}")},
        name=f"WiFiSense — {floor_name}",
        manufacturer=MANUFACTURER,
        model=MODEL,
        entry_type=DeviceEntryType.SERVICE,
    )


def _node_device_info(entry: ConfigEntry, device_id: str, name: str) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_csi_{device_id}")},
        name=f"WiFiSense CSI — {name}",
        manufacturer=MANUFACTURER,
        model="ESP32 CSI Node",
    )


def _ap_device_info(entry: ConfigEntry, ap_mac: str, ap_name: str) -> DeviceInfo:
    norm_mac = ap_mac.lower().replace("-", ":").replace(".", ":")
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_ap_{norm_mac}")},
        name=f"WiFiSense AP — {ap_name}",
        manufacturer=MANUFACTURER,
        model="WiFi Access Point",
    )


def _person_device_info(
    entry: ConfigEntry,
    mac: str,
    person_name: str,
    device_label: str | None = None,
) -> DeviceInfo:
    norm_key = (
        mac.lower()
        if mac.lower().startswith("person.")
        else mac.lower().replace("-", ":").replace(".", ":")
    )
    display_name = f"WiFiSense — {person_name}"
    if device_label and device_label.lower() != person_name.lower():
        display_name = f"WiFiSense — {person_name} ({device_label})"
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.entry_id}_person_{norm_key}")},
        name=display_name,
        manufacturer=MANUFACTURER,
        model="WiFi Person Tracker",
    )
