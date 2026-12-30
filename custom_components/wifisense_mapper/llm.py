"""WiFiSense Mapper — Home Assistant LLM API & Assist Tools.

Thin wrapper around WiFiSenseCoordinator query builders exposing indoor person
locations, floor snapshots, mesh coverage reports, and RF sensing status to
Home Assistant Assist LLMs and the built-in Model Context Protocol (MCP) Server.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import llm
from homeassistant.util.json import JsonObjectType, JsonValueType

from .const import (
    DOMAIN,
    SERVICE_GET_COVERAGE_REPORT,
    SERVICE_GET_FLOOR_SNAPSHOT,
    SERVICE_GET_PERSON_LOCATIONS,
    SERVICE_GET_RF_SENSING_STATUS,
)

if TYPE_CHECKING:
    from .coordinator import WiFiSenseCoordinator

try:
    import probatio as vol
except ImportError:
    import voluptuous as vol  # type: ignore[no-redef]

_LOGGER = logging.getLogger(__name__)

LLM_API_ID = DOMAIN
LLM_API_NAME = "WiFiSense Mapper"
_LLM_UNSUB_KEY = f"{DOMAIN}_llm_api_unsub"


def _resolve_coordinator(
    hass: HomeAssistant, entry_id: str | None = None
) -> tuple[WiFiSenseCoordinator | None, str | None]:
    """Resolve a WiFiSenseCoordinator by optional config entry_id."""
    entries: dict[str, Any] = hass.data.get(DOMAIN, {})
    if not entries:
        return None, "WiFiSense Mapper integration is not loaded."
    if entry_id is not None:
        entry_data = entries.get(entry_id)
        if not isinstance(entry_data, dict) or "coordinator" not in entry_data:
            return None, f"Unknown WiFiSense Mapper config entry_id: {entry_id}"
        return entry_data["coordinator"], None
    first_data = next(iter(entries.values()), None)
    if not isinstance(first_data, dict) or "coordinator" not in first_data:
        return None, "WiFiSense Mapper coordinator is unavailable."
    return first_data["coordinator"], None


def _collect_floor_ids(hass: HomeAssistant) -> list[str]:
    """Collect sorted unique floor IDs across all loaded WiFiSense entries."""
    floor_ids: set[str] = set()
    for entry_data in hass.data.get(DOMAIN, {}).values():
        if isinstance(entry_data, dict) and (coord := entry_data.get("coordinator")):
            floor_ids.update(coord.grids.keys())
    return sorted(floor_ids)


def _build_api_prompt(hass: HomeAssistant, prefix: str = "") -> str:
    """Build concise tool usage instructions for LLMs."""
    lines = [
        "WiFiSense Mapper provides indoor Wi-Fi spatial intelligence for Home Assistant:",
        (
            f"- Use `{prefix}{SERVICE_GET_PERSON_LOCATIONS}` to answer where tracked "
            "people are, their room, activity state, or who is currently in an area."
        ),
        (
            f"- Use `{prefix}{SERVICE_GET_COVERAGE_REPORT}` to check mesh Wi-Fi coverage "
            "per area, AP health, unassigned APs, and active repair issues."
        ),
        (
            f"- Use `{prefix}{SERVICE_GET_RF_SENSING_STATUS}` to inspect device-free RF "
            "motion, disturbance scores, and unidentified presence verdicts."
        ),
        (
            f"- Use `{prefix}{SERVICE_GET_FLOOR_SNAPSHOT}` for a full 2D floor overview "
            "(dimensions, APs, rooms, micro-zones, persons, CSI nodes, RF links). Keep "
            "`include_grid=false` unless raw spatial grid cells are explicitly requested."
        ),
    ]
    floor_ids = _collect_floor_ids(hass)
    if floor_ids:
        lines.append(f"Available WiFiSense floor_ids: {', '.join(floor_ids)}.")
    return "\n".join(lines)


class GetFloorSnapshotTool(llm.Tool):
    """LLM tool wrapping WiFiSenseCoordinator.get_floor_snapshot."""

    integration = DOMAIN
    description = (
        "Return a structured 2D snapshot of a WiFiSense floor including dimensions, "
        "access points, rooms, micro-zones, tracked persons, CSI nodes, RF links, "
        "and rendered heatmap layers."
    )
    parameters = vol.Schema(
        {
            vol.Optional(
                "floor_id",
                description=(
                    "Optional HA floor registry ID to inspect. Defaults to the first "
                    "configured floor."
                ),
            ): str,
            vol.Optional(
                "include_grid",
                default=False,
                description=(
                    "Include raw serialized sparse spatial grid cells (large payload; "
                    "keep false unless explicitly requested)."
                ),
            ): bool,
            vol.Optional(
                "entry_id",
                description=(
                    "Optional WiFiSense Mapper config entry ID when multiple hubs are "
                    "configured."
                ),
            ): str,
        }
    )

    def __init__(self, prefix: str = "") -> None:
        """Initialize tool with optional domain prefix."""
        self.name = f"{prefix}{SERVICE_GET_FLOOR_SNAPSHOT}"

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> JsonObjectType:
        """Return a floor snapshot payload."""
        data = self.parameters(tool_input.tool_args)
        coordinator, err = _resolve_coordinator(hass, data.get("entry_id"))
        if coordinator is None:
            return {"error": err or "WiFiSense Mapper coordinator is unavailable."}
        try:
            return coordinator.get_floor_snapshot(
                floor_id=data.get("floor_id"),
                include_grid=bool(data.get("include_grid", False)),
            )
        except KeyError as exc:
            available_floors = cast(
                list[JsonValueType], sorted(coordinator.grids.keys())
            )
            return {
                "error": str(exc),
                "available_floors": available_floors,
            }


class GetPersonLocationsTool(llm.Tool):
    """LLM tool wrapping WiFiSenseCoordinator.get_person_locations."""

    integration = DOMAIN
    description = (
        "Return indoor room locations, activity states, coordinates, and tracking "
        "metadata for WiFiSense tracked persons, optionally filtered by person, area, "
        "or home status."
    )
    parameters = vol.Schema(
        {
            vol.Optional(
                "person_entity_id",
                description=(
                    "Optional Home Assistant person entity ID to filter by "
                    "(e.g. 'person.alice')."
                ),
            ): str,
            vol.Optional(
                "area_id",
                description=(
                    "Optional Home Assistant area ID to filter persons currently in "
                    "that area."
                ),
            ): str,
            vol.Optional(
                "home_only",
                default=False,
                description="When true, only include persons currently at home.",
            ): bool,
            vol.Optional(
                "entry_id",
                description=(
                    "Optional WiFiSense Mapper config entry ID when multiple hubs are "
                    "configured."
                ),
            ): str,
        }
    )

    def __init__(self, prefix: str = "") -> None:
        """Initialize tool with optional domain prefix."""
        self.name = f"{prefix}{SERVICE_GET_PERSON_LOCATIONS}"

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> JsonObjectType:
        """Return filtered person location records."""
        data = self.parameters(tool_input.tool_args)
        coordinator, err = _resolve_coordinator(hass, data.get("entry_id"))
        if coordinator is None:
            return {"error": err or "WiFiSense Mapper coordinator is unavailable."}
        return coordinator.get_person_locations(
            person_entity_id=data.get("person_entity_id"),
            area_id=data.get("area_id"),
            home_only=bool(data.get("home_only", False)),
        )


class GetCoverageReportTool(llm.Tool):
    """LLM tool wrapping WiFiSenseCoordinator.get_coverage_report."""

    integration = DOMAIN
    description = (
        "Return mesh Wi-Fi coverage statistics across Home Assistant areas, access "
        "point health metrics, unassigned APs, and active repair issues."
    )
    parameters = vol.Schema(
        {
            vol.Optional(
                "entry_id",
                description=(
                    "Optional WiFiSense Mapper config entry ID when multiple hubs are "
                    "configured."
                ),
            ): str,
        }
    )

    def __init__(self, prefix: str = "") -> None:
        """Initialize tool with optional domain prefix."""
        self.name = f"{prefix}{SERVICE_GET_COVERAGE_REPORT}"

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> JsonObjectType:
        """Return the mesh coverage and health report."""
        data = self.parameters(tool_input.tool_args)
        coordinator, err = _resolve_coordinator(hass, data.get("entry_id"))
        if coordinator is None:
            return {"error": err or "WiFiSense Mapper coordinator is unavailable."}
        return coordinator.get_coverage_report()


class GetRFSensingStatusTool(llm.Tool):
    """LLM tool wrapping WiFiSenseCoordinator.get_rf_sensing_status."""

    integration = DOMAIN
    description = (
        "Return per-area device-free RF motion status, disturbance scores, active RF "
        "link metrics, and cross-check verdicts (verified occupants vs. unidentified "
        "motion)."
    )
    parameters = vol.Schema(
        {
            vol.Optional(
                "area_id",
                description="Optional Home Assistant area ID to filter RF status.",
            ): str,
            vol.Optional(
                "entry_id",
                description=(
                    "Optional WiFiSense Mapper config entry ID when multiple hubs are "
                    "configured."
                ),
            ): str,
        }
    )

    def __init__(self, prefix: str = "") -> None:
        """Initialize tool with optional domain prefix."""
        self.name = f"{prefix}{SERVICE_GET_RF_SENSING_STATUS}"

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> JsonObjectType:
        """Return RF sensing status and cross-check verdicts."""
        data = self.parameters(tool_input.tool_args)
        coordinator, err = _resolve_coordinator(hass, data.get("entry_id"))
        if coordinator is None:
            return {"error": err or "WiFiSense Mapper coordinator is unavailable."}
        return coordinator.get_rf_sensing_status(area_id=data.get("area_id"))


def build_llm_tools(prefix: str = "") -> list[llm.Tool]:
    """Build all WiFiSense Mapper LLM tools with an optional name prefix."""
    return [
        GetFloorSnapshotTool(prefix=prefix),
        GetPersonLocationsTool(prefix=prefix),
        GetCoverageReportTool(prefix=prefix),
        GetRFSensingStatusTool(prefix=prefix),
    ]


class WiFiSenseLLMAPI(llm.API):
    """LLM API exposing WiFiSense Mapper spatial query tools."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the WiFiSense Mapper LLM API."""
        super().__init__(
            hass=hass,
            id=LLM_API_ID,
            name=LLM_API_NAME,
        )

    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        """Return an API instance containing all WiFiSense query tools."""
        return llm.APIInstance(
            api=self,
            api_prompt=_build_api_prompt(self.hass),
            llm_context=llm_context,
            tools=build_llm_tools(),
            custom_serializer=getattr(llm, "selector_serializer", None),
        )


@callback
def async_register_llm_api(hass: HomeAssistant) -> None:
    """Register the WiFiSense Mapper LLM API once per Home Assistant instance."""
    if _LLM_UNSUB_KEY in hass.data or any(
        api.id == LLM_API_ID for api in llm.async_get_apis(hass)
    ):
        return
    # HA 2024.12 typed async_register_api -> None; HA 2025+ returns an unregister callback.
    register_api = cast(
        Callable[[HomeAssistant, llm.API], Callable[[], None] | None],
        llm.async_register_api,
    )
    unsub = register_api(hass, WiFiSenseLLMAPI(hass))
    if callable(unsub):
        hass.data[_LLM_UNSUB_KEY] = unsub
    _LOGGER.debug("Registered WiFiSense Mapper LLM API (%s)", LLM_API_ID)


@callback
def async_unregister_llm_api(hass: HomeAssistant) -> None:
    """Unregister the WiFiSense Mapper LLM API if an unregister callback was stored."""
    unsub = hass.data.pop(_LLM_UNSUB_KEY, None)
    if callable(unsub):
        unsub()
        _LOGGER.debug("Unregistered WiFiSense Mapper LLM API (%s)", LLM_API_ID)


@callback
def async_get_tools(
    hass: HomeAssistant, llm_context: llm.LLMContext, api_id: str
) -> Any:
    """Contribute prefixed WiFiSense Mapper tools to Home Assistant's Assist API (HA 2026+)."""
    if api_id != llm.LLM_API_ASSIST or not hass.data.get(DOMAIN):
        return None
    try:
        from homeassistant.components.llm import LLMTools
    except ImportError:
        return None
    prefix = f"{DOMAIN}__"
    return LLMTools(
        tools=build_llm_tools(prefix=prefix),
        prompt=_build_api_prompt(hass, prefix=prefix),
    )
