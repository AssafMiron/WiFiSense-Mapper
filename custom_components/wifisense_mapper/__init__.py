"""WiFiSense Mapper — Integration Entry Point.

Handles:
  - async_setup_entry:  Initialize coordinator, platforms, services, storage.
  - async_unload_entry: Clean up coordinator and all platforms.
  - Service handlers for all wifisense_mapper.* services.
"""

from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store

from .clients.base import RouterClient
from .clients.deco import DecoClient
from .clients.unifi import UniFiClient
from .const import (
    CONF_ROUTER_HOST,
    CONF_ROUTER_PASSWORD,
    CONF_ROUTER_TYPE,
    CONF_ROUTER_USERNAME,
    DOMAIN,
    LAYER_SIGNAL,
    PLATFORMS,
    ROUTER_TYPE_DECO,
    ROUTER_TYPE_UNIFI,
    SERVICE_CALIBRATE_VACUUM,
    SERVICE_EXPORT_MAP,
    SERVICE_GENERATE_HEATMAP,
    SERVICE_GET_COVERAGE_REPORT,
    SERVICE_GET_FLOOR_SNAPSHOT,
    SERVICE_GET_PERSON_LOCATIONS,
    SERVICE_GET_RF_SENSING_STATUS,
    SERVICE_LEARN_BASELINE,
    SERVICE_LINK_NODE_AREA,
    SERVICE_START_SCAN,
    SERVICE_STOP_SCAN,
    STORAGE_KEY_BASELINES,
    STORAGE_KEY_CALIBRATION,
    STORAGE_KEY_GRIDS,
    STORAGE_KEY_PERSON_SYNC,
    STORAGE_VERSION,
)
from .coordinator import WiFiSenseCoordinator
from .engine.baseline import BaselineLearner
from .engine.grid import SpatialGrid
from .engine.vacuum_align import VacuumMapAligner
from .issues import async_clear_all_entry_issues
from .websocket_api import async_register_websocket_commands

try:
    import probatio as vol
except ImportError:
    import voluptuous as vol  # type: ignore[no-redef]

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up WiFiSense Mapper from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    # Build router client
    router_client: RouterClient | None = _build_router_client(hass, entry)

    # Initialize coordinator
    coordinator = WiFiSenseCoordinator(hass, entry, router_client)

    # Load persisted state from HA storage
    await _load_persisted_state(hass, entry, coordinator)

    # Run initial discovery (CSI nodes, vacuum sources, floor/area grids)
    await coordinator.async_initialize()

    # Migrate legacy MAC-keyed person entities/devices to stable person.* keys
    _async_migrate_person_registry_entries(hass, entry, coordinator)

    # First data fetch
    await coordinator.async_config_entry_first_refresh()

    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
        "stores": _build_stores(hass, entry),
    }

    # Set up platforms
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Register fast-path event listeners
    coordinator.async_setup_event_listeners()

    # Register WebSocket API commands (once per Home Assistant instance)
    async_register_websocket_commands(hass)

    # Register LLM API for HA Assist and MCP Server (once per Home Assistant instance)
    try:
        from .llm import async_register_llm_api

        async_register_llm_api(hass)
    except ImportError as exc:
        _LOGGER.debug("Skipping LLM API registration: %s", exc)

    # Register services (once, even with multiple entries)
    if not hass.services.has_service(DOMAIN, SERVICE_START_SCAN):
        _register_services(hass)

    # Listen for option changes to update coordinator settings
    entry.async_on_unload(entry.add_update_listener(_async_options_update))

    # Schedule periodic state persistence
    async def _save_state_periodic(_now: Any = None) -> None:
        await _save_persisted_state(hass, entry, coordinator)

    from datetime import timedelta

    from homeassistant.helpers.event import async_track_time_interval

    entry.async_on_unload(
        async_track_time_interval(hass, _save_state_periodic, timedelta(minutes=15))
    )

    _LOGGER.info("WiFiSense Mapper entry %s loaded successfully", entry.entry_id)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry and clean up all resources."""
    coordinator: WiFiSenseCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    # Unload fast event listeners
    coordinator.async_unload_listeners()

    # Save state before unloading
    await _save_persisted_state(hass, entry, coordinator)

    # Disconnect router client
    if coordinator.router_client:
        await coordinator.router_client.async_disconnect()

    # Unload platforms
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id)

    # Remove services and unregister LLM API if no entries remain
    if not hass.data[DOMAIN]:
        try:
            from .llm import async_unregister_llm_api

            async_unregister_llm_api(hass)
        except ImportError as exc:
            _LOGGER.debug("Skipping LLM API unregistration: %s", exc)
        for service in [
            SERVICE_START_SCAN,
            SERVICE_STOP_SCAN,
            SERVICE_GENERATE_HEATMAP,
            SERVICE_LEARN_BASELINE,
            SERVICE_CALIBRATE_VACUUM,
            SERVICE_EXPORT_MAP,
            SERVICE_LINK_NODE_AREA,
            SERVICE_GET_FLOOR_SNAPSHOT,
            SERVICE_GET_PERSON_LOCATIONS,
            SERVICE_GET_COVERAGE_REPORT,
            SERVICE_GET_RF_SENSING_STATUS,
        ]:
            hass.services.async_remove(DOMAIN, service)

    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove persisted repair issues when a config entry is deleted."""
    async_clear_all_entry_issues(hass, entry.entry_id)


def _async_migrate_person_registry_entries(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: WiFiSenseCoordinator,
) -> None:
    """Losslessly migrate legacy MAC-keyed person entity/device IDs to person.* keys."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    prefixes = (
        "person_location",
        "person_activity",
        "person_coordinates",
        "person_distance",
        "tracker",
    )

    for tracker_key, tracker in coordinator.localization_engine.trackers.items():
        if not tracker_key.startswith("person.") or not tracker.manual_macs:
            continue

        for old_mac in sorted(tracker.manual_macs):
            norm_old = old_mac.lower().replace("-", ":").replace(".", ":")
            if not norm_old or norm_old == tracker_key:
                continue

            # Migrate entity unique IDs (preserving existing entity_id & history)
            for prefix in prefixes:
                old_uid = f"{entry.entry_id}_{prefix}_{norm_old}"
                new_uid = f"{entry.entry_id}_{prefix}_{tracker_key}"
                domain = "device_tracker" if prefix == "tracker" else "sensor"
                old_eid = ent_reg.async_get_entity_id(domain, DOMAIN, old_uid)
                new_eid = ent_reg.async_get_entity_id(domain, DOMAIN, new_uid)
                if old_eid and not new_eid:
                    ent_reg.async_update_entity(old_eid, new_unique_id=new_uid)
                    _LOGGER.info(
                        "Migrated person entity '%s' unique_id from %s to %s",
                        old_eid,
                        old_uid,
                        new_uid,
                    )

            # Migrate device registry identifier (use non-deprecated lookup when available)
            old_ident = (DOMAIN, f"{entry.entry_id}_person_{norm_old}")
            new_ident = (DOMAIN, f"{entry.entry_id}_person_{tracker_key}")
            if hasattr(dev_reg, "async_get_device_by_identifier"):
                old_dev = dev_reg.async_get_device_by_identifier(
                    old_ident, entry.entry_id
                )
                new_dev = dev_reg.async_get_device_by_identifier(
                    new_ident, entry.entry_id
                )
            else:
                old_dev = dev_reg.async_get_device(identifiers={old_ident})
                new_dev = dev_reg.async_get_device(identifiers={new_ident})
            if old_dev and not new_dev:
                dev_reg.async_update_device(old_dev.id, new_identifiers={new_ident})
                _LOGGER.info(
                    "Migrated person device '%s' identifier to %s",
                    old_dev.name or old_ident[1],
                    new_ident[1],
                )


# ─── Router client factory ────────────────────────────────────────────────────


def _build_router_client(
    hass: HomeAssistant, entry: ConfigEntry
) -> RouterClient | None:
    router_type = entry.data.get(CONF_ROUTER_TYPE, "none")
    if router_type == ROUTER_TYPE_DECO:
        return DecoClient(
            host=entry.data.get(CONF_ROUTER_HOST, ""),
            username=entry.data.get(CONF_ROUTER_USERNAME, "admin"),
            password=entry.data.get(CONF_ROUTER_PASSWORD, ""),
            hass=hass,
        )
    elif router_type == ROUTER_TYPE_UNIFI:
        return UniFiClient(hass)
    return None


# ─── Storage helpers ──────────────────────────────────────────────────────────


def _build_stores(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Store]:
    return {
        "grids": Store(hass, STORAGE_VERSION, f"{STORAGE_KEY_GRIDS}.{entry.entry_id}"),
        "baselines": Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_BASELINES}.{entry.entry_id}"
        ),
        "calibration": Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_CALIBRATION}.{entry.entry_id}"
        ),
        "person_sync": Store(
            hass, STORAGE_VERSION, f"{STORAGE_KEY_PERSON_SYNC}.{entry.entry_id}"
        ),
    }


async def _load_persisted_state(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: WiFiSenseCoordinator,
) -> None:
    """Load grids, baselines, calibration, and person sync state from HA storage."""
    stores = _build_stores(hass, entry)

    grid_data = await stores["grids"].async_load() or {}
    for floor_id, gd in grid_data.items():
        try:
            coordinator.grids[floor_id] = SpatialGrid.from_dict(gd)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "Failed to restore grid for floor %s (%s); starting with a fresh grid",
                floor_id,
                exc,
            )

    baseline_data = await stores["baselines"].async_load() or {}
    for floor_id, bd in baseline_data.items():
        try:
            coordinator.baselines[floor_id] = BaselineLearner.from_dict(bd)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "Failed to restore baseline for floor %s (%s); starting with a fresh baseline",
                floor_id,
                exc,
            )

    calibration_data = await stores["calibration"].async_load() or {}
    for floor_id, cd in calibration_data.items():
        try:
            coordinator.aligners[floor_id] = VacuumMapAligner.from_dict(cd)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "Failed to restore calibration for floor %s (%s); recalibration may be needed",
                floor_id,
                exc,
            )

    person_sync_data = await stores["person_sync"].async_load() or {}
    if person_sync_data:
        try:
            coordinator.restore_person_sync_state(person_sync_data)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning(
                "Failed to restore person sync state (%s); starting fresh",
                exc,
            )

    _LOGGER.debug(
        "Loaded state: %d grids, %d baselines, %d calibrations, %d learned BSSIDs",
        len(coordinator.grids),
        len(coordinator.baselines),
        len(coordinator.aligners),
        len(coordinator._learned_bssid_map),
    )


async def _save_persisted_state(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: WiFiSenseCoordinator,
) -> None:
    """Persist grids, baselines, calibration, and person sync state to HA storage."""
    stores = _build_stores(hass, entry)

    payloads = {
        "grids": {fid: grid.to_dict() for fid, grid in coordinator.grids.items()},
        "baselines": {fid: bl.to_dict() for fid, bl in coordinator.baselines.items()},
        "calibration": {fid: al.to_dict() for fid, al in coordinator.aligners.items()},
        "person_sync": coordinator.export_person_sync_state(),
    }
    for key, payload in payloads.items():
        try:
            await stores[key].async_save(payload)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.error(
                "Failed to persist WiFiSense %s state to HA storage: %s", key, exc
            )
    _LOGGER.debug("WiFiSense state persisted to HA storage")


# ─── Options update listener ──────────────────────────────────────────────────


async def _async_options_update(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload integration when options change."""
    _LOGGER.debug("Options updated, reloading WiFiSense entry")
    await hass.config_entries.async_reload(entry.entry_id)


# ─── Service registration ─────────────────────────────────────────────────────


def _resolve_coordinator(
    hass: HomeAssistant, entry_id: str | None = None
) -> WiFiSenseCoordinator:
    """Resolve a WiFiSenseCoordinator for service calls, raising ServiceValidationError if missing."""
    entries: dict[str, Any] = hass.data.get(DOMAIN, {})
    if not entries:
        raise ServiceValidationError("WiFiSense Mapper is not loaded.")
    if entry_id is not None:
        entry_data = entries.get(entry_id)
        if not entry_data or "coordinator" not in entry_data:
            raise ServiceValidationError(
                f"Unknown WiFiSense Mapper config entry_id: {entry_id}"
            )
        return entry_data["coordinator"]
    first_data = next(iter(entries.values()), None)
    if not isinstance(first_data, dict) or "coordinator" not in first_data:
        raise ServiceValidationError("WiFiSense Mapper coordinator is unavailable.")
    return first_data["coordinator"]


def _register_services(hass: HomeAssistant) -> None:
    """Register all wifisense_mapper services."""

    async def handle_start_scan(call: ServiceCall) -> None:
        for entry_data in hass.data.get(DOMAIN, {}).values():
            entry_data["coordinator"].start_scan()

    async def handle_stop_scan(call: ServiceCall) -> None:
        for entry_data in hass.data.get(DOMAIN, {}).values():
            entry_data["coordinator"].stop_scan()

    async def handle_generate_heatmap(call: ServiceCall) -> None:
        floor_id: str | None = call.data.get("floor_id")

        for entry_data in hass.data.get(DOMAIN, {}).values():
            coordinator: WiFiSenseCoordinator = entry_data["coordinator"]
            floors_to_render = (
                [floor_id] if floor_id else list(coordinator.grids.keys())
            )

            for fid in floors_to_render:
                grid = coordinator.grids.get(fid)
                if grid is None:
                    continue
                scores = coordinator.baselines.get(
                    fid, BaselineLearner(fid)
                ).compute_anomaly_scores(grid)
                await coordinator._async_render_heatmaps({fid: scores})

            coordinator.async_update_listeners()

    async def handle_learn_baseline(call: ServiceCall) -> None:
        floor_id: str | None = call.data.get("floor_id")

        for entry_data in hass.data.get(DOMAIN, {}).values():
            coordinator: WiFiSenseCoordinator = entry_data["coordinator"]
            floors_to_reset = (
                [floor_id] if floor_id else list(coordinator.baselines.keys())
            )
            for fid in floors_to_reset:
                if fid in coordinator.baselines:
                    coordinator.baselines[fid].reset()
            _LOGGER.info("Baseline reset for floors: %s", floors_to_reset)

    async def handle_calibrate_vacuum(call: ServiceCall) -> None:
        floor_id: str = call.data["floor_id"]
        points_raw = call.data["calibration_points"]

        if isinstance(points_raw, str):
            try:
                points_raw = json.loads(points_raw)
            except json.JSONDecodeError as exc:
                raise HomeAssistantError(
                    f"Invalid calibration_points JSON: {exc}"
                ) from exc

        for entry_data in hass.data.get(DOMAIN, {}).values():
            coordinator: WiFiSenseCoordinator = entry_data["coordinator"]
            if floor_id not in coordinator.aligners:
                coordinator.aligners[floor_id] = VacuumMapAligner(floor_id)
            aligner = coordinator.aligners[floor_id]
            aligner.reset_calibration()
            for pt in points_raw:
                aligner.add_calibration_point(
                    vac_px=float(pt["vac_px"]),
                    vac_py=float(pt["vac_py"]),
                    grid_col=float(pt["grid_col"]),
                    grid_row=float(pt["grid_row"]),
                )
            if aligner.is_calibrated:
                _LOGGER.info(
                    "Vacuum map calibrated for floor %s (residual=%.2f cells)",
                    floor_id,
                    aligner.calibration_residual(),
                )
            else:
                raise HomeAssistantError(
                    "Calibration failed. Provide at least 3 non-collinear point pairs."
                )

    async def handle_export_map(call: ServiceCall) -> ServiceResponse:
        floor_id: str = call.data["floor_id"]
        fmt: str = call.data.get("format", "png")
        layer: str = call.data.get("layer", LAYER_SIGNAL)
        save_to_www: bool = bool(call.data.get("save_to_www", True))
        include_base64: bool = bool(call.data.get("include_base64", False))
        entry_id: str | None = call.data.get("entry_id")

        coordinators = (
            [_resolve_coordinator(hass, entry_id)]
            if entry_id is not None
            else [
                entry_data["coordinator"]
                for entry_data in hass.data.get(DOMAIN, {}).values()
            ]
        )
        if not coordinators:
            raise ServiceValidationError("WiFiSense Mapper is not loaded.")

        def _write_text(path: Path, content: str) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")

        def _write_bytes(path: Path, content: bytes) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

        response: ServiceResponse = None
        for coordinator in coordinators:
            if fmt == "json":
                grid = coordinator.grids.get(floor_id)
                if grid is None:
                    raise HomeAssistantError(f"No grid data for floor: {floor_id}")
                data = grid.to_dict()
                file_path_str: str | None = None
                url_str: str | None = None
                if save_to_www:
                    out_path = (
                        Path(hass.config.config_dir)
                        / "www"
                        / f"wifisense_{floor_id}.json"
                    )
                    await hass.async_add_executor_job(
                        _write_text, out_path, json.dumps(data, indent=2)
                    )
                    file_path_str = str(out_path)
                    url_str = f"/local/wifisense_{floor_id}.json"
                    _LOGGER.info("Grid JSON exported to %s", out_path)
                if call.return_response:
                    response = {
                        "floor_id": floor_id,
                        "format": "json",
                        "file_path": file_path_str,
                        "url": url_str,
                        "grid": data,
                    }
            else:
                images = coordinator.heatmap_images.get(floor_id, {})
                png = images.get(layer)
                if not png:
                    raise HomeAssistantError(
                        f"No heatmap rendered for floor={floor_id} layer={layer}"
                    )
                file_path_str = None
                url_str = None
                if save_to_www:
                    out_path = (
                        Path(hass.config.config_dir)
                        / "www"
                        / f"wifisense_{floor_id}_{layer}.png"
                    )
                    await hass.async_add_executor_job(_write_bytes, out_path, png)
                    file_path_str = str(out_path)
                    url_str = f"/local/wifisense_{floor_id}_{layer}.png"
                    _LOGGER.info("Heatmap PNG exported to %s", out_path)
                if call.return_response:
                    payload: dict[str, Any] = {
                        "floor_id": floor_id,
                        "format": "png",
                        "layer": layer,
                        "file_path": file_path_str,
                        "url": url_str,
                        "image_entity_id": f"image.{floor_id}_{layer}_heatmap",
                        "size_bytes": len(png),
                    }
                    if include_base64:
                        payload["png_base64"] = base64.b64encode(png).decode("ascii")
                    response = payload

        return response if call.return_response else None

    async def handle_get_floor_snapshot(call: ServiceCall) -> ServiceResponse:
        coordinator = _resolve_coordinator(hass, call.data.get("entry_id"))
        try:
            return coordinator.get_floor_snapshot(
                floor_id=call.data.get("floor_id"),
                include_grid=bool(call.data.get("include_grid", False)),
            )
        except KeyError as exc:
            raise ServiceValidationError(str(exc)) from exc

    async def handle_get_person_locations(call: ServiceCall) -> ServiceResponse:
        coordinator = _resolve_coordinator(hass, call.data.get("entry_id"))
        return coordinator.get_person_locations(
            person_entity_id=call.data.get("person_entity_id"),
            area_id=call.data.get("area_id"),
            home_only=bool(call.data.get("home_only", False)),
        )

    async def handle_get_coverage_report(call: ServiceCall) -> ServiceResponse:
        coordinator = _resolve_coordinator(hass, call.data.get("entry_id"))
        return coordinator.get_coverage_report()

    async def handle_get_rf_sensing_status(call: ServiceCall) -> ServiceResponse:
        coordinator = _resolve_coordinator(hass, call.data.get("entry_id"))
        return coordinator.get_rf_sensing_status(area_id=call.data.get("area_id"))

    async def handle_link_node_area(call: ServiceCall) -> None:
        node_id: str = call.data["node_id"]
        area_id: str = call.data["area_id"]

        for entry_data in hass.data.get(DOMAIN, {}).values():
            coordinator: WiFiSenseCoordinator = entry_data["coordinator"]
            # Update CSI node
            for node in coordinator.csi_nodes:
                if node.device_id == node_id:
                    node.area_id = area_id
                    _LOGGER.info("CSI node %s linked to area %s", node_id, area_id)
                    return
            # Update AP
            if node_id in coordinator.ap_stats:
                coordinator.ap_stats[node_id].area_id = area_id
                _LOGGER.info("AP %s linked to area %s", node_id, area_id)
                return
            raise HomeAssistantError(f"Node not found: {node_id}")

    hass.services.async_register(DOMAIN, SERVICE_START_SCAN, handle_start_scan)
    hass.services.async_register(DOMAIN, SERVICE_STOP_SCAN, handle_stop_scan)
    hass.services.async_register(
        DOMAIN,
        SERVICE_GENERATE_HEATMAP,
        handle_generate_heatmap,
        schema=vol.Schema(
            {
                vol.Optional("floor_id"): cv.string,
                vol.Optional("layer", default=LAYER_SIGNAL): vol.In(
                    ["signal", "variance", "motion", "anomaly"]
                ),
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_LEARN_BASELINE,
        handle_learn_baseline,
        schema=vol.Schema({vol.Optional("floor_id"): cv.string}),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CALIBRATE_VACUUM,
        handle_calibrate_vacuum,
        schema=vol.Schema(
            {
                vol.Required("floor_id"): cv.string,
                vol.Required("calibration_points"): vol.Any(str, list),
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_EXPORT_MAP,
        handle_export_map,
        schema=vol.Schema(
            {
                vol.Required("floor_id"): cv.string,
                vol.Optional("format", default="png"): vol.In(["png", "json"]),
                vol.Optional("layer", default=LAYER_SIGNAL): vol.In(
                    ["signal", "variance", "motion", "anomaly"]
                ),
                vol.Optional("save_to_www", default=True): cv.boolean,
                vol.Optional("include_base64", default=False): cv.boolean,
                vol.Optional("entry_id"): cv.string,
            }
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_LINK_NODE_AREA,
        handle_link_node_area,
        schema=vol.Schema(
            {
                vol.Required("node_id"): cv.string,
                vol.Required("area_id"): cv.string,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_FLOOR_SNAPSHOT,
        handle_get_floor_snapshot,
        schema=vol.Schema(
            {
                vol.Optional("floor_id"): cv.string,
                vol.Optional("include_grid", default=False): cv.boolean,
                vol.Optional("entry_id"): cv.string,
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_PERSON_LOCATIONS,
        handle_get_person_locations,
        schema=vol.Schema(
            {
                vol.Optional("person_entity_id"): cv.string,
                vol.Optional("area_id"): cv.string,
                vol.Optional("home_only", default=False): cv.boolean,
                vol.Optional("entry_id"): cv.string,
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_COVERAGE_REPORT,
        handle_get_coverage_report,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_RF_SENSING_STATUS,
        handle_get_rf_sensing_status,
        schema=vol.Schema(
            {
                vol.Optional("area_id"): cv.string,
                vol.Optional("entry_id"): cv.string,
            }
        ),
        supports_response=SupportsResponse.ONLY,
    )
