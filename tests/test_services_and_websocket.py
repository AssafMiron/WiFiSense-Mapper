"""Tests for SupportsResponse services and WebSocket API."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import floor_registry as fr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wifisense_mapper.clients.base import APStats, ClientInfo
from custom_components.wifisense_mapper.const import (
    CONF_ROUTER_TYPE,
    DOMAIN,
    ROUTER_TYPE_NONE,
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
)
from custom_components.wifisense_mapper.csi_discovery import CSINodeInfo
from custom_components.wifisense_mapper.engine.grid import SpatialGrid
from custom_components.wifisense_mapper.engine.localization import MicroZone
from custom_components.wifisense_mapper.engine.rf_crosscheck import RFCrossCheckResult
from custom_components.wifisense_mapper.engine.rf_sensing import RFSensingSnapshot


async def _setup_loaded_entry(hass: HomeAssistant) -> tuple[MockConfigEntry, object]:
    """Set up a WiFiSense entry with realistic floor, area, AP, person, CSI, and RF data."""
    floor_reg = fr.async_get(hass)
    area_reg = ar.async_get(hass)
    floor = floor_reg.async_create("Ground Floor")
    living = area_reg.async_get_or_create("Living Room")
    kitchen = area_reg.async_get_or_create("Kitchen")
    area_reg.async_update(living.id, floor_id=floor.floor_id)
    area_reg.async_update(kitchen.id, floor_id=floor.floor_id)

    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_api_entry_001",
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
async def test_supports_response_query_services(hass: HomeAssistant) -> None:
    """All 4 SupportsResponse.ONLY query services return valid JSON-serializable payloads."""
    entry, coord = await _setup_loaded_entry(hass)
    floor_id = next(iter(coord.grids.keys()))
    area_reg = ar.async_get(hass)
    living = area_reg.async_get_or_create("Living Room")

    # get_floor_snapshot
    snap = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_FLOOR_SNAPSHOT,
        {"floor_id": floor_id, "include_grid": True},
        blocking=True,
        return_response=True,
    )
    assert snap is not None
    assert json.dumps(snap)
    assert snap["floor_id"] == floor_id
    assert snap["dimensions"]["width_m"] == 12.0
    assert len(snap["aps"]) == 2
    assert snap["aps"][0]["avg_rssi"] == -58.0
    assert len(snap["rooms"]) == 1
    assert len(snap["micro_zones"]) == 1
    assert len(snap["persons"]) == 2
    assert len(snap["csi_nodes"]) == 1
    assert len(snap["rf_links"]) == 1
    assert snap["rf_links"][0]["ap_x_pct"] == 25.0
    assert snap["heatmap_layers"] == ["signal"]
    assert "grid" in snap

    # get_person_locations (unfiltered + filtered)
    all_people = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_PERSON_LOCATIONS,
        {},
        blocking=True,
        return_response=True,
    )
    assert all_people is not None
    assert all_people["count"] == 2
    assert all_people["home_count"] == 1

    filtered_people = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_PERSON_LOCATIONS,
        {"person_entity_id": "person.alice", "area_id": living.id, "home_only": True},
        blocking=True,
        return_response=True,
    )
    assert filtered_people is not None
    assert json.dumps(filtered_people)
    assert filtered_people["count"] == 1
    assert filtered_people["persons"][0]["person_name"] == "Alice"

    # get_coverage_report
    cov = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_COVERAGE_REPORT,
        {},
        blocking=True,
        return_response=True,
    )
    assert cov is not None
    assert json.dumps(cov)
    assert cov["total_areas"] == 2
    assert cov["unassigned_aps"] == ["Unassigned Deco"]
    assert len(cov["aps"]) == 2

    # get_rf_sensing_status
    rf = await hass.services.async_call(
        DOMAIN,
        SERVICE_GET_RF_SENSING_STATUS,
        {"area_id": living.id},
        blocking=True,
        return_response=True,
    )
    assert rf is not None
    assert json.dumps(rf)
    assert rf["has_active_perturbation"] is True
    assert len(rf["areas"]) == 1
    assert rf["areas"][0]["occupant_type"] == "verified"
    assert len(rf["links"]) == 1

    # Validation errors
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_FLOOR_SNAPSHOT,
            {"floor_id": "does_not_exist"},
            blocking=True,
            return_response=True,
        )
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_COVERAGE_REPORT,
            {"entry_id": "bad_entry"},
            blocking=True,
            return_response=True,
        )
    # SupportsResponse.ONLY must reject return_response=False
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_GET_FLOOR_SNAPSHOT,
            {},
            blocking=True,
            return_response=False,
        )

    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await hass.config_entries.async_unload(entry.entry_id) is True


@pytest.mark.asyncio
async def test_export_map_supports_optional_response(hass: HomeAssistant) -> None:
    """export_map works fire-and-forget and returns structured JSON/PNG responses."""
    entry, coord = await _setup_loaded_entry(hass)
    floor_id = next(iter(coord.grids.keys()))
    raw_png = coord.heatmap_images[floor_id]["signal"]

    # 1. Backward-compatible fire-and-forget write to disk
    await hass.services.async_call(
        DOMAIN,
        SERVICE_EXPORT_MAP,
        {"floor_id": floor_id, "format": "png", "layer": "signal"},
        blocking=True,
    )
    out_png = Path(hass.config.config_dir) / "www" / f"wifisense_{floor_id}_signal.png"
    assert out_png.read_bytes() == raw_png

    # 2. JSON response without writing file
    out_json = Path(hass.config.config_dir) / "www" / f"wifisense_{floor_id}.json"
    json_resp = await hass.services.async_call(
        DOMAIN,
        SERVICE_EXPORT_MAP,
        {"floor_id": floor_id, "format": "json", "save_to_www": False},
        blocking=True,
        return_response=True,
    )
    assert json_resp is not None
    assert json_resp["file_path"] is None
    assert "grid" in json_resp
    assert not out_json.exists()

    # 3. PNG response with base64 payload
    png_resp = await hass.services.async_call(
        DOMAIN,
        SERVICE_EXPORT_MAP,
        {
            "floor_id": floor_id,
            "format": "png",
            "layer": "signal",
            "save_to_www": False,
            "include_base64": True,
        },
        blocking=True,
        return_response=True,
    )
    assert png_resp is not None
    assert png_resp["size_bytes"] == len(raw_png)
    assert png_resp["png_base64"] == base64.b64encode(raw_png).decode("ascii")

    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await hass.config_entries.async_unload(entry.entry_id) is True


@pytest.mark.asyncio
async def test_websocket_commands_and_floor_subscription(
    hass: HomeAssistant, hass_ws_client
) -> None:
    """All 5 WebSocket commands work, including live subscribe_floor pushes & unsubscribe."""
    entry, coord = await _setup_loaded_entry(hass)
    floor_id = next(iter(coord.grids.keys()))
    client = await hass_ws_client(hass)

    # get_floor_snapshot (valid, with explicit entry_id)
    await client.send_json(
        {
            "id": 1,
            "type": f"{DOMAIN}/get_floor_snapshot",
            "floor_id": floor_id,
            "entry_id": entry.entry_id,
        }
    )
    msg = await client.receive_json()
    assert msg["success"] is True
    assert msg["result"]["floor_id"] == floor_id

    # get_floor_snapshot (not_found)
    await client.send_json(
        {"id": 2, "type": f"{DOMAIN}/get_floor_snapshot", "floor_id": "missing_floor"}
    )
    err_msg = await client.receive_json()
    assert err_msg["success"] is False
    assert err_msg["error"]["code"] == "not_found"

    # get_person_locations
    await client.send_json(
        {"id": 3, "type": f"{DOMAIN}/get_person_locations", "home_only": True}
    )
    p_msg = await client.receive_json()
    assert p_msg["success"] is True
    assert p_msg["result"]["count"] == 1

    # get_coverage_report
    await client.send_json({"id": 4, "type": f"{DOMAIN}/get_coverage_report"})
    c_msg = await client.receive_json()
    assert c_msg["success"] is True
    assert c_msg["result"]["total_areas"] == 2

    # get_rf_sensing_status
    await client.send_json({"id": 5, "type": f"{DOMAIN}/get_rf_sensing_status"})
    r_msg = await client.receive_json()
    assert r_msg["success"] is True
    assert r_msg["result"]["has_active_perturbation"] is True

    # subscribe_floor -> result + initial snapshot event
    await client.send_json(
        {"id": 6, "type": f"{DOMAIN}/subscribe_floor", "floor_id": floor_id}
    )
    sub_res = await client.receive_json()
    assert sub_res["success"] is True
    init_evt = await client.receive_json()
    assert init_evt["type"] == "event"
    assert init_evt["id"] == 6
    assert init_evt["event"]["floor_id"] == floor_id
    assert init_evt["event"]["persons"][0]["area_name"] == "Living Room"

    # Trigger coordinator update -> live pushed event
    coord.localization_engine.trackers["person.alice"].latest_state.area_name = (
        "Kitchen"
    )
    coord.async_set_updated_data(coord._current_data())
    push_evt = await client.receive_json()
    assert push_evt["type"] == "event"
    assert push_evt["id"] == 6
    assert push_evt["event"]["persons"][0]["area_name"] == "Kitchen"

    # Floor removed while subscribed -> update is skipped cleanly without error
    saved_grid = coord.grids.pop(floor_id)
    coord.async_set_updated_data(coord._current_data())
    coord.grids[floor_id] = saved_grid

    # Unsubscribe cleanly
    await client.send_json({"id": 7, "type": "unsubscribe_events", "subscription": 6})
    unsub_res = await client.receive_json()
    assert unsub_res["success"] is True

    # subscribe_floor with missing floor_id returns not_found
    await client.send_json(
        {
            "id": 8,
            "type": f"{DOMAIN}/subscribe_floor",
            "floor_id": "missing_floor",
        }
    )
    missing_sub_res = await client.receive_json()
    assert missing_sub_res["success"] is False
    assert missing_sub_res["error"]["code"] == "not_found"

    # Unknown entry_id returns not_found across all WS commands
    for req_id, cmd in enumerate(
        (
            f"{DOMAIN}/get_floor_snapshot",
            f"{DOMAIN}/subscribe_floor",
            f"{DOMAIN}/get_person_locations",
            f"{DOMAIN}/get_coverage_report",
            f"{DOMAIN}/get_rf_sensing_status",
        ),
        start=9,
    ):
        await client.send_json({"id": req_id, "type": cmd, "entry_id": "bad_entry"})
        bad_res = await client.receive_json()
        assert bad_res["success"] is False
        assert bad_res["error"]["code"] == "not_found"

    with patch.object(
        hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)
    ):
        assert await hass.config_entries.async_unload(entry.entry_id) is True

    # After all entries are unloaded, commands return not_found cleanly
    await client.send_json({"id": 20, "type": f"{DOMAIN}/get_coverage_report"})
    unloaded_res = await client.receive_json()
    assert unloaded_res["success"] is False
    assert unloaded_res["error"]["code"] == "not_found"

    await client.close()
    await hass.async_block_till_done()


def test_services_yaml_documents_all_services() -> None:
    """services.yaml must parse cleanly and document every registered service."""
    services_path = (
        Path(__file__).resolve().parent.parent
        / "custom_components"
        / "wifisense_mapper"
        / "services.yaml"
    )
    data = yaml.safe_load(services_path.read_text(encoding="utf-8"))
    expected = {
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
    }
    assert expected.issubset(set(data.keys()))
