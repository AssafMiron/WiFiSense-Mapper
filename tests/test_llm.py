"""Tests for WiFiSense Mapper LLM API and Assist tools."""

from __future__ import annotations

import dataclasses
import json
import sys
import types
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import llm
from pytest_homeassistant_custom_component.common import MockConfigEntry

try:
    from probatio import to_openapi
except ImportError:
    from voluptuous_openapi import convert as to_openapi

from custom_components.wifisense_mapper.clients.base import APStats, ClientInfo
from custom_components.wifisense_mapper.const import (
    CONF_ROUTER_TYPE,
    DOMAIN,
    ROUTER_TYPE_NONE,
    SERVICE_GET_COVERAGE_REPORT,
    SERVICE_GET_FLOOR_SNAPSHOT,
    SERVICE_GET_PERSON_LOCATIONS,
    SERVICE_GET_RF_SENSING_STATUS,
)
from custom_components.wifisense_mapper.csi_discovery import CSINodeInfo
from custom_components.wifisense_mapper.engine.grid import SpatialGrid
from custom_components.wifisense_mapper.engine.localization import MicroZone
from custom_components.wifisense_mapper.engine.rf_crosscheck import RFCrossCheckResult
from custom_components.wifisense_mapper.engine.rf_sensing import RFSensingSnapshot
from custom_components.wifisense_mapper.llm import (
    _LLM_UNSUB_KEY,
    LLM_API_ID,
    GetCoverageReportTool,
    GetFloorSnapshotTool,
    async_get_tools,
    async_register_llm_api,
    async_unregister_llm_api,
)


def _unwrap_tool_result(result: Any) -> dict[str, Any]:
    """Extract dict payload from HA 2026.10+ ToolResult or older dict returns."""
    return result.data if hasattr(result, "data") else result


def _make_llm_context() -> llm.LLMContext:
    """Build an LLMContext compatible with both HA 2024.x and HA 2026+."""
    field_names = {f.name for f in dataclasses.fields(llm.LLMContext)}
    kwargs: dict[str, Any] = {
        "platform": "test_platform",
        "context": Context(),
        "language": "en",
        "assistant": "conversation",
        "device_id": None,
    }
    if "user_prompt" in field_names:
        kwargs["user_prompt"] = "Where is Alice?"
    return llm.LLMContext(**kwargs)


async def _setup_loaded_entry(
    hass: HomeAssistant, entry_id: str = "llm_api_entry_001"
) -> tuple[MockConfigEntry, Any]:
    """Set up a WiFiSense entry populated with realistic spatial data."""
    floor_reg = fr.async_get(hass)
    area_reg = ar.async_get(hass)
    floor = floor_reg.async_get_floor_by_name("Ground Floor") or floor_reg.async_create(
        "Ground Floor"
    )
    living = area_reg.async_get_or_create("Living Room")
    kitchen = area_reg.async_get_or_create("Kitchen")
    area_reg.async_update(living.id, floor_id=floor.floor_id)
    area_reg.async_update(kitchen.id, floor_id=floor.floor_id)

    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id=entry_id,
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_NONE},
        options={},
    )
    entry.add_to_hass(hass)

    with (
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(return_value=True),
        ),
        patch(
            "custom_components.wifisense_mapper.coordinator.WiFiSenseCoordinator._async_update_data",
            AsyncMock(
                return_value={"router_clients": {}, "ap_stats": {}, "scanning": True}
            ),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()

    coord = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    grid = SpatialGrid(floor.floor_id, width_m=12.0, height_m=8.0, resolution_m=0.5)
    grid.set_ap_marker("b0:a7:b9:00:00:01", "Living Deco", 3.0, 2.0, living.id)
    grid.set_csi_position("csi_01", 4.0, 3.0)
    grid.set_room_label(living.id, "Living Room", 3.0, 2.5, segment_id="16")
    coord.grids = {floor.floor_id: grid}
    coord.heatmap_images = {floor.floor_id: {"signal": b"\x89PNG\r\n\x1a\nFAKE"}}
    coord.ap_stats = {
        "b0:a7:b9:00:00:01": APStats(
            mac="b0:a7:b9:00:00:01",
            name="Living Deco",
            channel=36,
            band="5GHz",
            client_count=1,
            area_id=living.id,
            floor_id=floor.floor_id,
        ),
        "b0:a7:b9:00:00:02": APStats(
            mac="b0:a7:b9:00:00:02",
            name="Unassigned Deco",
            channel=6,
            band="2.4GHz",
            client_count=0,
            area_id=None,
            floor_id=floor.floor_id,
        ),
    }
    coord.router_clients = {
        "aa:bb:cc:dd:ee:01": ClientInfo(
            mac="aa:bb:cc:dd:ee:01",
            ip="192.168.1.50",
            hostname="alice-phone",
            rssi=-58,
            ap_mac="b0:a7:b9:00:00:01",
            area_id=living.id,
            floor_id=floor.floor_id,
        )
    }
    node = CSINodeInfo(
        device_id="csi_01",
        platform="esphome",
        name="Living CSI",
        area_id=living.id,
        floor_id=floor.floor_id,
    )
    node.motion_score_value = 12.5
    node.motion_detected_value = True
    node.is_available = True
    coord.csi_nodes = [node]
    coord.localization_engine.micro_zones = [
        MicroZone("Sofa", living.id, floor.floor_id, 3.0, 2.5, 1.5)
    ]

    alice = coord.localization_engine.configure_person(
        mac="aa:bb:cc:dd:ee:01",
        person_entity_id="person.alice",
        person_name="Alice",
        tracker_key="person.alice",
    )
    alice.latest_state.floor_id = floor.floor_id
    alice.latest_state.area_id = living.id
    alice.latest_state.area_name = "Living Room"
    alice.latest_state.activity = "Stationary / Sitting"

    bob = coord.localization_engine.configure_person(
        mac="aa:bb:cc:dd:ee:02",
        person_entity_id="person.bob",
        person_name="Bob",
        tracker_key="person.bob",
    )
    bob.latest_state.floor_id = floor.floor_id
    bob.latest_state.area_id = kitchen.id
    bob.latest_state.area_name = "Kitchen"
    bob.latest_state.activity = "Away"

    coord.rf_snapshot = RFSensingSnapshot(
        area_motion={living.id: True},
        area_scores={living.id: 72.5},
        area_active_links={living.id: 1},
        link_states={
            "link_1": {
                "link_id": "link_1",
                "link_type": "backhaul",
                "ap_mac": "b0:a7:b9:00:00:01",
                "peer_mac": "b0:a7:b9:00:00:02",
                "area_id": living.id,
                "floor_id": floor.floor_id,
                "is_perturbed": True,
                "disturbance_score": 72.5,
            }
        },
        has_active_perturbation=True,
        burst_recommended=True,
    )
    coord.rf_crosscheck_results = {
        living.id: RFCrossCheckResult(
            area_id=living.id,
            unidentified_motion=False,
            occupant_type="verified",
            verified_occupants=["Alice"],
            unidentified_count=0,
            rf_corroborated_occupant="Alice",
            disturbance_score=72.5,
            active_links_count=1,
        )
    }

    return entry, coord


@pytest.mark.asyncio
async def test_llm_api_registration_and_tool_calls(hass: HomeAssistant) -> None:
    """LLM API registers on setup, exposes 4 tools, and returns JSON payloads."""
    entry, coord = await _setup_loaded_entry(hass)
    floor_id = next(iter(coord.grids.keys()))
    living = ar.async_get(hass).async_get_or_create("Living Room")

    assert any(api.id == LLM_API_ID for api in llm.async_get_apis(hass))
    assert _LLM_UNSUB_KEY not in hass.data[DOMAIN]

    ctx = _make_llm_context()
    api_instance = await llm.async_get_api(hass, DOMAIN, ctx)
    tool_names = [t.name for t in api_instance.tools]
    assert tool_names == [
        SERVICE_GET_FLOOR_SNAPSHOT,
        SERVICE_GET_PERSON_LOCATIONS,
        SERVICE_GET_COVERAGE_REPORT,
        SERVICE_GET_RF_SENSING_STATUS,
    ]
    assert floor_id in api_instance.api_prompt

    # APIInstance.async_call_tool imports homeassistant.components.conversation for
    # trace logging, which depends on optional 'hassil' in minimal test environments.
    fake_conv = types.ModuleType("homeassistant.components.conversation")
    fake_conv.ConversationTraceEventType = types.SimpleNamespace(TOOL_CALL="tool_call")  # type: ignore[attr-defined]
    fake_conv.async_conversation_trace_append = lambda *_a, **_kw: None  # type: ignore[attr-defined]

    with patch.dict(sys.modules, {"homeassistant.components.conversation": fake_conv}):
        # get_floor_snapshot: default, explicit + include_grid, invalid floor_id
        snap_default = _unwrap_tool_result(
            await api_instance.async_call_tool(
                llm.ToolInput(tool_name=SERVICE_GET_FLOOR_SNAPSHOT, tool_args={})
            )
        )
        assert json.dumps(snap_default)
        assert snap_default["floor_id"] == floor_id
        assert "grid" not in snap_default

        snap_full = _unwrap_tool_result(
            await api_instance.async_call_tool(
                llm.ToolInput(
                    tool_name=SERVICE_GET_FLOOR_SNAPSHOT,
                    tool_args={"floor_id": floor_id, "include_grid": True},
                )
            )
        )
        assert json.dumps(snap_full)
        assert "grid" in snap_full
        assert len(snap_full["aps"]) == 2
        assert len(snap_full["persons"]) == 2

        snap_missing = _unwrap_tool_result(
            await api_instance.async_call_tool(
                llm.ToolInput(
                    tool_name=SERVICE_GET_FLOOR_SNAPSHOT,
                    tool_args={"floor_id": "nonexistent_floor"},
                )
            )
        )
        assert json.dumps(snap_missing)
        assert "error" in snap_missing
        assert snap_missing["available_floors"] == [floor_id]

        # get_person_locations: unfiltered and filtered
        people_all = _unwrap_tool_result(
            await api_instance.async_call_tool(
                llm.ToolInput(tool_name=SERVICE_GET_PERSON_LOCATIONS, tool_args={})
            )
        )
        assert json.dumps(people_all)
        assert people_all["count"] == 2
        assert people_all["home_count"] == 1

        people_filtered = _unwrap_tool_result(
            await api_instance.async_call_tool(
                llm.ToolInput(
                    tool_name=SERVICE_GET_PERSON_LOCATIONS,
                    tool_args={
                        "person_entity_id": "person.alice",
                        "area_id": living.id,
                        "home_only": True,
                    },
                )
            )
        )
        assert json.dumps(people_filtered)
        assert people_filtered["count"] == 1
        assert people_filtered["persons"][0]["person_name"] == "Alice"

        # get_coverage_report (default + explicit valid entry_id)
        cov = _unwrap_tool_result(
            await api_instance.async_call_tool(
                llm.ToolInput(
                    tool_name=SERVICE_GET_COVERAGE_REPORT,
                    tool_args={"entry_id": entry.entry_id},
                )
            )
        )
        assert json.dumps(cov)
        assert cov["total_areas"] == 2
        assert cov["unassigned_aps"] == ["Unassigned Deco"]

        # get_rf_sensing_status: unfiltered and filtered
        rf_all = _unwrap_tool_result(
            await api_instance.async_call_tool(
                llm.ToolInput(tool_name=SERVICE_GET_RF_SENSING_STATUS, tool_args={})
            )
        )
        assert json.dumps(rf_all)
        assert rf_all["has_active_perturbation"] is True
        assert len(rf_all["links"]) == 1

        rf_filtered = _unwrap_tool_result(
            await api_instance.async_call_tool(
                llm.ToolInput(
                    tool_name=SERVICE_GET_RF_SENSING_STATUS,
                    tool_args={"area_id": living.id},
                )
            )
        )
        assert json.dumps(rf_filtered)
        assert len(rf_filtered["areas"]) == 1
        assert rf_filtered["areas"][0]["occupant_type"] == "verified"

        # Invalid entry_id returns structured error (does not raise)
        for tool_name in tool_names:
            err_resp = _unwrap_tool_result(
                await api_instance.async_call_tool(
                    llm.ToolInput(
                        tool_name=tool_name, tool_args={"entry_id": "bad_entry"}
                    )
                )
            )
            assert json.dumps(err_resp)
            assert "error" in err_resp

    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await hass.config_entries.async_unload(entry.entry_id) is True


@pytest.mark.asyncio
async def test_llm_tool_openapi_schemas(hass: HomeAssistant) -> None:
    """Every LLM tool schema serializes cleanly to OpenAPI for MCP Server."""
    entry, _coord = await _setup_loaded_entry(hass)
    api_instance = await llm.async_get_api(hass, DOMAIN, _make_llm_context())

    for tool in api_instance.tools:
        schema = to_openapi(
            tool.parameters, custom_serializer=api_instance.custom_serializer
        )
        assert schema["type"] == "object"
        assert isinstance(schema["properties"], dict)
        assert "entry_id" in schema["properties"]
        assert json.dumps(schema)

    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await hass.config_entries.async_unload(entry.entry_id) is True


@pytest.mark.asyncio
async def test_assist_platform_async_get_tools(hass: HomeAssistant) -> None:
    """HA 2026+ async_get_tools contributes domain-prefixed tools to Assist."""
    ctx = _make_llm_context()

    # Before any entry is loaded -> None
    assert async_get_tools(hass, ctx, llm.LLM_API_ASSIST) is None

    entry, coord = await _setup_loaded_entry(hass)
    floor_id = next(iter(coord.grids.keys()))

    # Non-Assist API -> None
    assert async_get_tools(hass, ctx, "other_api") is None

    result = async_get_tools(hass, ctx, llm.LLM_API_ASSIST)
    assert result is not None
    expected_names = [
        f"{DOMAIN}__{SERVICE_GET_FLOOR_SNAPSHOT}",
        f"{DOMAIN}__{SERVICE_GET_PERSON_LOCATIONS}",
        f"{DOMAIN}__{SERVICE_GET_COVERAGE_REPORT}",
        f"{DOMAIN}__{SERVICE_GET_RF_SENSING_STATUS}",
    ]
    assert [t.name for t in result.tools] == expected_names
    assert result.prompt is not None
    assert floor_id in result.prompt
    assert f"{DOMAIN}__{SERVICE_GET_PERSON_LOCATIONS}" in result.prompt

    # Verify calling a prefixed tool returns valid data
    person_tool = next(
        t for t in result.tools if t.name == f"{DOMAIN}__{SERVICE_GET_PERSON_LOCATIONS}"
    )
    payload = await person_tool.async_call(
        hass,
        llm.ToolInput(tool_name=person_tool.name, tool_args={"home_only": True}),
        ctx,
    )
    assert json.dumps(payload)
    assert payload["count"] == 1

    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await hass.config_entries.async_unload(entry.entry_id) is True


@pytest.mark.asyncio
async def test_llm_api_lifecycle_reload_and_multi_entry(hass: HomeAssistant) -> None:
    """LLM API unregisters on final unload, reloads cleanly, and handles 2 entries."""
    entry1, _ = await _setup_loaded_entry(hass, entry_id="llm_entry_1")
    assert any(api.id == LLM_API_ID for api in llm.async_get_apis(hass))

    # Add a second entry -> API stays registered cleanly without duplicate error
    entry2, _ = await _setup_loaded_entry(hass, entry_id="llm_entry_2")
    assert sum(1 for api in llm.async_get_apis(hass) if api.id == LLM_API_ID) == 1

    # Unload first entry -> API remains registered for second entry
    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await hass.config_entries.async_unload(entry1.entry_id) is True
    assert any(api.id == LLM_API_ID for api in llm.async_get_apis(hass))

    # Unload second (final) entry -> API is unregistered
    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await hass.config_entries.async_unload(entry2.entry_id) is True
    assert not any(api.id == LLM_API_ID for api in llm.async_get_apis(hass))
    assert _LLM_UNSUB_KEY not in hass.data

    # Reload entry1 -> cleanly re-registers without raising
    with (
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(return_value=True),
        ),
        patch(
            "custom_components.wifisense_mapper.coordinator.WiFiSenseCoordinator._async_update_data",
            AsyncMock(
                return_value={"router_clients": {}, "ap_stats": {}, "scanning": True}
            ),
        ),
    ):
        assert await hass.config_entries.async_setup(entry1.entry_id) is True
        await hass.async_block_till_done()
    assert any(api.id == LLM_API_ID for api in llm.async_get_apis(hass))

    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await hass.config_entries.async_unload(entry1.entry_id) is True
    assert not any(api.id == LLM_API_ID for api in llm.async_get_apis(hass))


@pytest.mark.asyncio
async def test_llm_edge_cases_and_fallback_paths(hass: HomeAssistant) -> None:
    """Cover unloaded/malformed hass.data, HA < 2026 imports, and None unsub."""
    ctx = _make_llm_context()

    # No integration entries loaded
    floor_tool = GetFloorSnapshotTool()
    res_unloaded = await floor_tool.async_call(
        hass, llm.ToolInput(tool_name=floor_tool.name, tool_args={}), ctx
    )
    assert res_unloaded == {"error": "WiFiSense Mapper integration is not loaded."}

    # Malformed entry dict missing coordinator
    hass.data[DOMAIN] = {"broken": {}}
    cov_tool = GetCoverageReportTool()
    res_broken = await cov_tool.async_call(
        hass, llm.ToolInput(tool_name=cov_tool.name, tool_args={}), ctx
    )
    assert res_broken == {"error": "WiFiSense Mapper coordinator is unavailable."}

    # HA < 2026 where homeassistant.components.llm is unavailable
    with patch.dict(sys.modules, {"homeassistant.components.llm": None}):
        assert async_get_tools(hass, ctx, llm.LLM_API_ASSIST) is None

    # HA 2024.12 behavior where llm.async_register_api returns None
    hass.data.pop(DOMAIN, None)
    hass.data.pop(_LLM_UNSUB_KEY, None)
    with (
        patch.object(llm, "async_get_apis", return_value=[]),
        patch.object(llm, "async_register_api", return_value=None) as reg_mock,
    ):
        async_register_llm_api(hass)
        reg_mock.assert_called_once()
    assert _LLM_UNSUB_KEY not in hass.data
    async_unregister_llm_api(hass)  # safe no-op

    # Setup & unload gracefully skip LLM API when .llm raises ImportError
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="llm_import_err_001",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_NONE},
        options={},
    )
    entry.add_to_hass(hass)
    with (
        patch.dict(sys.modules, {"custom_components.wifisense_mapper.llm": None}),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            AsyncMock(return_value=True),
        ),
        patch(
            "custom_components.wifisense_mapper.coordinator.WiFiSenseCoordinator._async_update_data",
            AsyncMock(
                return_value={"router_clients": {}, "ap_stats": {}, "scanning": True}
            ),
        ),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()
        with patch.object(
            hass.config_entries,
            "async_unload_platforms",
            AsyncMock(return_value=True),
        ):
            assert await hass.config_entries.async_unload(entry.entry_id) is True
