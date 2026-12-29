"""WiFiSense Mapper — Home Assistant Diagnostics.

Dumps coordinator state, Pillow/system health, router stats, CSI discovery,
vacuum map mappings, and recent log messages with sanitized sensitive values.
"""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_ROUTER_HOST, CONF_ROUTER_TYPE, DOMAIN
from .coordinator import WiFiSenseCoordinator


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    entry_data = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    coordinator: WiFiSenseCoordinator | None = entry_data.get("coordinator")

    pillow_installed = False
    try:
        import PIL

        pillow_installed = True
    except ImportError:
        pillow_installed = False

    router_type = entry.data.get(CONF_ROUTER_TYPE, "none")
    router_host = entry.data.get(CONF_ROUTER_HOST, "")

    diag: dict[str, Any] = {
        "entry_id": entry.entry_id,
        "router_type": router_type,
        "router_host": router_host,
        "options": {
            k: v for k, v in entry.options.items() if "password" not in k.lower()
        },
        "system_health": {
            "pillow_installed": pillow_installed,
            "pillow_version": getattr(PIL, "__version__", None)
            if pillow_installed
            else None,
            "scanning_active": coordinator.is_scanning if coordinator else False,
        },
    }

    if coordinator:
        router_client = coordinator.router_client
        if router_client is None:
            router_mode = "none"
        elif getattr(router_client, "is_bridge_mode", False):
            router_mode = "ha_bridge"
        else:
            router_mode = "direct"

        effective_host = (
            getattr(router_client, "effective_host", "") or router_host
            if router_client
            else router_host
        )
        unassigned_aps = sorted(
            ap.name or ap.mac for ap in coordinator.ap_stats.values() if not ap.area_id
        )
        unavailable_csi_nodes = sorted(
            n.name or n.device_id
            for n in coordinator.csi_nodes
            if not getattr(n, "is_available", True)
        )

        coverage = coordinator.get_area_coverage_summary()
        person_sync_summary: dict[str, Any] = {}
        engine = getattr(coordinator, "localization_engine", None)
        if engine and getattr(engine, "trackers", None):
            for key, tracker in engine.trackers.items():
                st = tracker.latest_state
                person_sync_summary[key] = {
                    "person_entity_id": st.person_entity_id,
                    "person_name": st.person_name,
                    "active_mac": st.mac,
                    "is_randomized_mac": st.is_randomized_mac,
                    "mac_resolution_source": st.mac_resolution_source,
                    "known_macs": list(st.known_macs),
                    "synced_device_trackers": list(st.synced_device_trackers),
                    "companion_app_linked": st.companion_app_linked,
                    "companion_indicators": dict(st.companion_indicators),
                    "ble_room_linked": st.ble_room_linked,
                    "ble_indicators": dict(st.ble_indicators),
                }
        diag.update(
            {
                "router_host": effective_host,
                "router_mode": router_mode,
                "router_connected": router_client.is_connected
                if router_client
                else False,
                "router_available": coordinator.router_available,
                "router_last_error": coordinator.router_last_error,
                "router_consecutive_failures": coordinator.router_consecutive_failures,
                "ap_count": len(coordinator.ap_stats),
                "unassigned_aps": unassigned_aps,
                "client_count": len(coordinator.router_clients),
                "csi_node_count": len(coordinator.csi_nodes),
                "unavailable_csi_nodes": unavailable_csi_nodes,
                "vacuum_source_count": len(coordinator.vacuum_sources),
                "floors_configured": list(coordinator.grids.keys()),
                "active_issues": sorted(coordinator.active_issues),
                "person_sync_summary": person_sync_summary,
                "learned_bssid_map": dict(coordinator._learned_bssid_map),
                "coverage_summary": coverage,
                "recent_logs": coordinator.get_recent_logs(max_lines=30),
            }
        )

    return diag
