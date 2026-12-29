"""WiFiSense Mapper — Home Assistant WebSocket API.

Provides low-latency query commands and live floor snapshot subscriptions
for custom Lovelace cards and external WebSocket clients.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN

if TYPE_CHECKING:
    from .coordinator import WiFiSenseCoordinator

try:
    import probatio as vol
except ImportError:
    import voluptuous as vol  # type: ignore[no-redef]

_LOGGER = logging.getLogger(__name__)
_WS_REGISTERED_KEY = f"{DOMAIN}_ws_registered"


def _resolve_coordinator(
    hass: HomeAssistant, entry_id: str | None
) -> WiFiSenseCoordinator | None:
    """Resolve a WiFiSenseCoordinator by optional config entry_id."""
    entries: dict[str, Any] = hass.data.get(DOMAIN, {})
    if not entries:
        return None
    if entry_id is not None:
        entry_data = entries.get(entry_id)
        if not entry_data:
            return None
        return entry_data.get("coordinator")
    first_data = next(iter(entries.values()), None)
    return first_data.get("coordinator") if isinstance(first_data, dict) else None


def async_register_websocket_commands(hass: HomeAssistant) -> None:
    """Register all WiFiSense Mapper WebSocket commands once per Home Assistant instance."""
    if hass.data.get(_WS_REGISTERED_KEY):
        return
    hass.data[_WS_REGISTERED_KEY] = True

    websocket_api.async_register_command(hass, ws_get_floor_snapshot)
    websocket_api.async_register_command(hass, ws_subscribe_floor)
    websocket_api.async_register_command(hass, ws_get_person_locations)
    websocket_api.async_register_command(hass, ws_get_coverage_report)
    websocket_api.async_register_command(hass, ws_get_rf_sensing_status)
    _LOGGER.debug("Registered WiFiSense Mapper WebSocket API commands")


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/get_floor_snapshot",
        vol.Optional("floor_id"): str,
        vol.Optional("include_grid", default=False): bool,
        vol.Optional("entry_id"): str,
    }
)
@callback
def ws_get_floor_snapshot(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return a single JSON snapshot for a floor."""
    coordinator = _resolve_coordinator(hass, msg.get("entry_id"))
    if coordinator is None:
        connection.send_error(
            msg["id"], "not_found", "WiFiSense Mapper integration entry not found"
        )
        return
    try:
        snapshot = coordinator.get_floor_snapshot(
            floor_id=msg.get("floor_id"),
            include_grid=bool(msg.get("include_grid", False)),
        )
    except KeyError as exc:
        connection.send_error(msg["id"], "not_found", str(exc))
        return
    connection.send_result(msg["id"], snapshot)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/subscribe_floor",
        vol.Optional("floor_id"): str,
        vol.Optional("include_grid", default=False): bool,
        vol.Optional("entry_id"): str,
    }
)
@callback
def ws_subscribe_floor(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Subscribe to live floor snapshot pushes on every coordinator update."""
    coordinator = _resolve_coordinator(hass, msg.get("entry_id"))
    if coordinator is None:
        connection.send_error(
            msg["id"], "not_found", "WiFiSense Mapper integration entry not found"
        )
        return

    floor_id: str | None = msg.get("floor_id")
    include_grid: bool = bool(msg.get("include_grid", False))
    try:
        initial_snapshot = coordinator.get_floor_snapshot(
            floor_id=floor_id,
            include_grid=include_grid,
        )
    except KeyError as exc:
        connection.send_error(msg["id"], "not_found", str(exc))
        return

    @callback
    def _on_update() -> None:
        try:
            snapshot = coordinator.get_floor_snapshot(
                floor_id=floor_id,
                include_grid=include_grid,
            )
        except KeyError as exc:
            _LOGGER.debug(
                "Skipping WebSocket floor push for floor_id=%s: %s", floor_id, exc
            )
            return
        connection.send_message(websocket_api.event_message(msg["id"], snapshot))

    unsub = coordinator.async_add_listener(_on_update)
    connection.subscriptions[msg["id"]] = unsub
    connection.send_result(msg["id"])
    connection.send_message(websocket_api.event_message(msg["id"], initial_snapshot))


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/get_person_locations",
        vol.Optional("person_entity_id"): str,
        vol.Optional("area_id"): str,
        vol.Optional("home_only", default=False): bool,
        vol.Optional("entry_id"): str,
    }
)
@callback
def ws_get_person_locations(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return tracked person locations with optional filtering."""
    coordinator = _resolve_coordinator(hass, msg.get("entry_id"))
    if coordinator is None:
        connection.send_error(
            msg["id"], "not_found", "WiFiSense Mapper integration entry not found"
        )
        return
    data = coordinator.get_person_locations(
        person_entity_id=msg.get("person_entity_id"),
        area_id=msg.get("area_id"),
        home_only=bool(msg.get("home_only", False)),
    )
    connection.send_result(msg["id"], data)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/get_coverage_report",
        vol.Optional("entry_id"): str,
    }
)
@callback
def ws_get_coverage_report(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return mesh coverage, AP health, and active issues."""
    coordinator = _resolve_coordinator(hass, msg.get("entry_id"))
    if coordinator is None:
        connection.send_error(
            msg["id"], "not_found", "WiFiSense Mapper integration entry not found"
        )
        return
    connection.send_result(msg["id"], coordinator.get_coverage_report())


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/get_rf_sensing_status",
        vol.Optional("area_id"): str,
        vol.Optional("entry_id"): str,
    }
)
@callback
def ws_get_rf_sensing_status(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return RF disturbance scores, links, and cross-check verdicts."""
    coordinator = _resolve_coordinator(hass, msg.get("entry_id"))
    if coordinator is None:
        connection.send_error(
            msg["id"], "not_found", "WiFiSense Mapper integration entry not found"
        )
        return
    connection.send_result(
        msg["id"],
        coordinator.get_rf_sensing_status(area_id=msg.get("area_id")),
    )
