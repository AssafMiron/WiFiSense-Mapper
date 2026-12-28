"""Tests for router connectivity failure detection, HA Repair issues, entity availability, and reconfigure flow."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries, data_entry_flow
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wifisense_mapper import async_remove_entry
from custom_components.wifisense_mapper.binary_sensor import (
    CSIMotionBinarySensor,
    PresenceBinarySensor,
    WiFiSenseRFMotionBinarySensor,
    WiFiSenseUnidentifiedPresenceBinarySensor,
)
from custom_components.wifisense_mapper.clients.base import APStats
from custom_components.wifisense_mapper.clients.deco import DecoClient
from custom_components.wifisense_mapper.clients.unifi import UniFiClient
from custom_components.wifisense_mapper.const import (
    CONF_ROUTER_HOST,
    CONF_ROUTER_PASSWORD,
    CONF_ROUTER_TYPE,
    CONF_ROUTER_USERNAME,
    DOMAIN,
    ISSUE_COMPANION_UNREACHABLE,
    ISSUE_CSI_NODES_UNAVAILABLE,
    ISSUE_NO_AREAS_CONFIGURED,
    ISSUE_ROUTER_MISSING_CREDENTIALS,
    ISSUE_ROUTER_UNREACHABLE,
    ISSUE_UNASSIGNED_APS,
    ISSUE_UNIFI_NOT_LOADED,
    ROUTER_TYPE_DECO,
    ROUTER_TYPE_NONE,
    ROUTER_TYPE_UNIFI,
)
from custom_components.wifisense_mapper.coordinator import WiFiSenseCoordinator
from custom_components.wifisense_mapper.csi_discovery import CSINodeInfo
from custom_components.wifisense_mapper.device_tracker import WifiSenseDeviceTracker
from custom_components.wifisense_mapper.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.wifisense_mapper.engine.baseline import BaselineLearner
from custom_components.wifisense_mapper.engine.grid import SpatialGrid
from custom_components.wifisense_mapper.issues import (
    ALL_ISSUE_KEYS,
    issue_id_for_entry,
)
from custom_components.wifisense_mapper.sensor import (
    AreaRFDisturbanceSensor,
    CSIMotionScoreSensor,
    RSSISignalSensor,
    WifiClientCountSensor,
    WifiSensePersonActivitySensor,
    WifiSensePersonCoordinatesSensor,
    WifiSensePersonDistanceSensor,
    WifiSensePersonLocationSensor,
)


def _issue_exists(hass: HomeAssistant, issue_key: str, entry_id: str) -> bool:
    reg = ir.async_get(hass)
    return (
        reg.async_get_issue(DOMAIN, issue_id_for_entry(issue_key, entry_id)) is not None
    )


@pytest.mark.asyncio
async def test_deco_bridge_outage_and_recovery(hass: HomeAssistant, caplog) -> None:
    """Test Issue #16: stale Deco IP in companion tplink_deco marks entities unavailable, logs error, and raises/clears Repair issue."""
    deco_entry = MockConfigEntry(
        domain="tplink_deco",
        title="http://192.168.1.246",
        data={"host": "192.168.1.246"},
    )
    deco_entry.add_to_hass(hass)

    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_bridge_test",
        data={
            CONF_ROUTER_TYPE: ROUTER_TYPE_DECO,
            CONF_ROUTER_HOST: "192.168.1.246",
        },
        options={},
    )
    ws_entry.add_to_hass(hass)

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    dev_entry = dev_reg.async_get_or_create(
        config_entry_id=deco_entry.entry_id,
        identifiers={("tplink_deco", "b0:a7:b9:bb:32:30")},
        connections={(dr.CONNECTION_NETWORK_MAC, "b0:a7:b9:bb:32:30")},
        name="Living Room Deco",
        model="Deco X60",
    )
    dev_reg.async_update_device(dev_entry.id, area_id="living_room")

    tracker_entry = ent_reg.async_get_or_create(
        domain="device_tracker",
        platform="tplink_deco",
        unique_id="aa:bb:cc:11:22:33",
        config_entry=deco_entry,
    )

    # All companion trackers unavailable (stale router IP)
    hass.states.async_set(
        tracker_entry.entity_id, "unavailable", {"mac": "AA:BB:CC:11:22:33"}
    )

    client = DecoClient(host="192.168.1.246", hass=hass)
    assert await client.async_connect() is True
    assert client.is_bridge_mode is True

    coord = WiFiSenseCoordinator(hass, ws_entry, client)
    coord.grids["default"] = SpatialGrid("default")
    coord.baselines["default"] = BaselineLearner("default")
    coord.heatmap_enabled = False

    with caplog.at_level(logging.ERROR):
        await coord._async_update_data()

    # Outage detected
    assert coord.router_available is False
    assert coord.router_consecutive_failures == 1
    assert client.is_connected is False
    assert client.connection_issue_type == ISSUE_COMPANION_UNREACHABLE
    assert "192.168.1.246" in (coord.router_last_error or "")
    assert coord.router_clients == {}
    # AP stays registered in ap_stats so entities remain visible as unavailable
    assert "b0:a7:b9:bb:32:30" in coord.ap_stats
    # Actionable error logged once on transition
    assert any(
        "192.168.1.246" in rec.message and "DHCP" in rec.message
        for rec in caplog.records
    )
    # HA Repair issue created
    assert _issue_exists(hass, ISSUE_COMPANION_UNREACHABLE, ws_entry.entry_id)

    # Router-dependent entities report unavailable
    dev_info = DeviceInfo(identifiers={(DOMAIN, "test_hub")})
    presence = PresenceBinarySensor(
        coord, ws_entry, "living_room", "Living Room", dev_info
    )
    rf_motion = WiFiSenseRFMotionBinarySensor(
        coord, ws_entry, "living_room", "Living Room", dev_info
    )
    unid_presence = WiFiSenseUnidentifiedPresenceBinarySensor(
        coord, ws_entry, "living_room", "Living Room", dev_info
    )
    rssi = RSSISignalSensor(
        coord, ws_entry, "b0:a7:b9:bb:32:30", "Living Room Deco", dev_info
    )
    client_count = WifiClientCountSensor(
        coord, ws_entry, "default", "Default", dev_info
    )
    rf_dist = AreaRFDisturbanceSensor(
        coord, ws_entry, "living_room", "Living Room", dev_info
    )
    p_loc = WifiSensePersonLocationSensor(
        coord, ws_entry, "aa:bb:cc:11:22:33", "Alice", dev_info
    )
    p_act = WifiSensePersonActivitySensor(
        coord, ws_entry, "aa:bb:cc:11:22:33", "Alice", dev_info
    )
    p_coords = WifiSensePersonCoordinatesSensor(
        coord, ws_entry, "aa:bb:cc:11:22:33", "Alice", dev_info
    )
    p_dist = WifiSensePersonDistanceSensor(
        coord, ws_entry, "aa:bb:cc:11:22:33", "Alice", dev_info
    )
    tracker = WifiSenseDeviceTracker(coord, ws_entry, "aa:bb:cc:11:22:33", dev_info)

    for ent in (
        presence,
        rf_motion,
        unid_presence,
        rssi,
        client_count,
        rf_dist,
        p_loc,
        p_act,
        p_coords,
        p_dist,
        tracker,
    ):
        assert ent.available is False, f"{ent.__class__.__name__} should be unavailable"
    assert presence.extra_state_attributes["router_available"] is False

    # If a local CSI node in the same area IS online, PresenceBinarySensor stays available (degraded mode)
    coord.data = {
        "csi_nodes": [
            CSINodeInfo(
                device_id="csi_lr",
                platform="esphome",
                name="LR ESPectre",
                area_id="living_room",
                is_available=True,
            )
        ]
    }
    assert presence.available is True

    # Companion trackers recover -> outage clears and Repair issue is deleted
    hass.states.async_set(
        tracker_entry.entity_id,
        "home",
        {
            "mac": "AA:BB:CC:11:22:33",
            "deco_device": "Living Room Deco",
            "signal_level": -55,
        },
    )
    caplog.clear()
    with caplog.at_level(logging.INFO):
        await coord._async_update_data()

    assert coord.router_available is True
    assert coord.router_consecutive_failures == 0
    assert not _issue_exists(hass, ISSUE_COMPANION_UNREACHABLE, ws_entry.entry_id)
    assert any("restored" in rec.message.lower() for rec in caplog.records)
    assert presence.available is True
    assert rssi.available is True
    assert tracker.available is True


@pytest.mark.asyncio
async def test_deco_bridge_failed_setup_entry_detected(hass: HomeAssistant) -> None:
    """Test companion integration in SETUP_RETRY with zero trackers triggers outage issue."""
    deco_entry = MockConfigEntry(
        domain="tplink_deco",
        title="http://192.168.1.246",
        data={"host": "192.168.1.246"},
    )
    deco_entry.add_to_hass(hass)
    deco_entry._async_set_state(hass, ConfigEntryState.SETUP_RETRY, "Cannot connect")

    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_bridge_retry",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_DECO, CONF_ROUTER_HOST: "192.168.1.246"},
    )
    ws_entry.add_to_hass(hass)

    client = DecoClient(host="192.168.1.246", hass=hass)
    assert await client.async_connect() is True
    clients = await client.async_get_clients()
    assert clients == []
    assert client.is_connected is False
    assert client.connection_issue_type == ISSUE_COMPANION_UNREACHABLE
    assert "192.168.1.246" in (client.last_error or "")


@pytest.mark.asyncio
async def test_deco_direct_api_total_failure_surfaces_issue(
    hass: HomeAssistant,
) -> None:
    """Test direct Deco client re-raises when all internal API calls fail."""
    client = DecoClient(host="192.168.0.50", username="admin", password="pw")
    client._connected = True
    client._client = MagicMock()
    client._client.request.side_effect = ConnectionError(
        "Connect call failed ('192.168.0.50', 80)"
    )
    client._client.devices = []
    client._client.get_firmware.side_effect = ConnectionError("Connect call failed")
    client._client.get_status.side_effect = ConnectionError("Connect call failed")

    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_direct_fail",
        data={
            CONF_ROUTER_TYPE: ROUTER_TYPE_DECO,
            CONF_ROUTER_HOST: "192.168.0.50",
            CONF_ROUTER_USERNAME: "admin",
            CONF_ROUTER_PASSWORD: "pw",
        },
    )
    ws_entry.add_to_hass(hass)

    coord = WiFiSenseCoordinator(hass, ws_entry, client)
    coord.grids["default"] = SpatialGrid("default")
    coord.baselines["default"] = BaselineLearner("default")
    coord.heatmap_enabled = False

    await coord._async_update_data()

    assert client.is_connected is False
    assert client.connection_issue_type == ISSUE_ROUTER_UNREACHABLE
    assert coord.router_available is False
    assert _issue_exists(hass, ISSUE_ROUTER_UNREACHABLE, ws_entry.entry_id)


@pytest.mark.asyncio
async def test_deco_direct_missing_credentials_issue(hass: HomeAssistant) -> None:
    """Test missing credentials in direct Deco mode raises router_missing_credentials issue."""
    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_missing_creds",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_DECO},
    )
    ws_entry.add_to_hass(hass)

    client = DecoClient(host="", username="admin", password="", hass=hass)
    coord = WiFiSenseCoordinator(hass, ws_entry, client)
    coord.grids["default"] = SpatialGrid("default")
    coord.baselines["default"] = BaselineLearner("default")
    coord.heatmap_enabled = False

    await coord._async_update_data()

    assert coord.router_available is False
    assert _issue_exists(hass, ISSUE_ROUTER_MISSING_CREDENTIALS, ws_entry.entry_id)


@pytest.mark.asyncio
async def test_unifi_not_loaded_and_outage_issues(hass: HomeAssistant) -> None:
    """Test UniFiClient auto-connects, surfaces unifi_not_loaded, and detects tracker outages."""
    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_unifi_test",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_UNIFI},
    )
    ws_entry.add_to_hass(hass)

    unifi = UniFiClient(hass)
    coord = WiFiSenseCoordinator(hass, ws_entry, unifi)
    coord.grids["default"] = SpatialGrid("default")
    coord.baselines["default"] = BaselineLearner("default")
    coord.heatmap_enabled = False

    # Not loaded yet
    await coord._async_update_data()
    assert coord.router_available is False
    assert _issue_exists(hass, ISSUE_UNIFI_NOT_LOADED, ws_entry.entry_id)

    # Simulate UniFi loaded with all trackers unavailable
    unifi_entry = MockConfigEntry(
        domain="unifi",
        title="UniFi Controller",
        data={"host": "192.168.1.2"},
    )
    unifi_entry.add_to_hass(hass)
    hass.config.components.add("unifi")

    ent_reg = er.async_get(hass)
    tr_entry = ent_reg.async_get_or_create(
        domain="device_tracker",
        platform="unifi",
        unique_id="aa:bb:cc:dd:ee:10",
        config_entry=unifi_entry,
    )
    hass.states.async_set(
        tr_entry.entity_id, "unavailable", {"mac": "aa:bb:cc:dd:ee:10"}
    )

    await coord._async_update_data()
    assert coord.router_available is False
    assert not _issue_exists(hass, ISSUE_UNIFI_NOT_LOADED, ws_entry.entry_id)
    assert _issue_exists(hass, ISSUE_COMPANION_UNREACHABLE, ws_entry.entry_id)

    # Recover
    hass.states.async_set(tr_entry.entity_id, "home", {"mac": "aa:bb:cc:dd:ee:10"})
    await coord._async_update_data()
    assert coord.router_available is True
    assert not _issue_exists(hass, ISSUE_COMPANION_UNREACHABLE, ws_entry.entry_id)


@pytest.mark.asyncio
async def test_unassigned_aps_csi_unavailable_and_no_areas_issues(
    hass: HomeAssistant,
) -> None:
    """Test non-router repair issues: unassigned APs, offline CSI nodes, and no HA areas."""
    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_ops_issues",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_NONE},
    )
    ws_entry.add_to_hass(hass)

    coord = WiFiSenseCoordinator(hass, ws_entry, router_client=None)
    coord.heatmap_enabled = False
    await coord.async_initialize()

    # No areas configured -> warning repair issue created
    assert _issue_exists(hass, ISSUE_NO_AREAS_CONFIGURED, ws_entry.entry_id)

    # Unassigned AP triggers issue, assigning clears it
    coord.ap_stats = {
        "aa:11:22:33:44:55": APStats(mac="aa:11:22:33:44:55", name="Hallway Deco")
    }
    coord._apply_ap_mappings()
    assert _issue_exists(hass, ISSUE_UNASSIGNED_APS, ws_entry.entry_id)

    coord.ap_stats["aa:11:22:33:44:55"].area_id = "hallway"
    coord._apply_ap_mappings()
    assert not _issue_exists(hass, ISSUE_UNASSIGNED_APS, ws_entry.entry_id)

    # Offline CSI node clears stale values and raises warning issue
    csi_node = CSINodeInfo(
        device_id="node_1",
        platform="esphome",
        name="Hall ESPectre",
        floor_id="default",
        motion_score_entity_id="sensor.hall_motion_score",
        motion_detected_entity_id="binary_sensor.hall_motion",
        motion_score_value=42.0,
        motion_detected_value=True,
    )
    coord.csi_nodes = [csi_node]
    hass.states.async_set("sensor.hall_motion_score", "unavailable")
    hass.states.async_set("binary_sensor.hall_motion", "unavailable")
    coord._update_csi_states()
    coord.data = {"csi_nodes": coord.csi_nodes}

    assert csi_node.is_available is False
    assert csi_node.motion_score_value is None
    assert csi_node.motion_detected_value is False
    assert _issue_exists(hass, ISSUE_CSI_NODES_UNAVAILABLE, ws_entry.entry_id)

    dev_info = DeviceInfo(identifiers={(DOMAIN, "csi_test")})
    score_sensor = CSIMotionScoreSensor(coord, ws_entry, csi_node, dev_info)
    motion_sensor = CSIMotionBinarySensor(
        coord, ws_entry, "default", "Default", dev_info
    )
    assert score_sensor.available is False
    assert motion_sensor.available is False

    # CSI node recovers
    hass.states.async_set("sensor.hall_motion_score", "12.5")
    hass.states.async_set("binary_sensor.hall_motion", "on")
    coord._update_csi_states()
    assert csi_node.is_available is True
    assert csi_node.motion_score_value == 12.5
    assert csi_node.motion_detected_value is True
    assert not _issue_exists(hass, ISSUE_CSI_NODES_UNAVAILABLE, ws_entry.entry_id)
    assert score_sensor.available is True
    assert motion_sensor.available is True

    # Removing config entry cleans up remaining issues
    await async_remove_entry(hass, ws_entry)
    for key in ALL_ISSUE_KEYS:
        assert not _issue_exists(hass, key, ws_entry.entry_id)


@pytest.mark.asyncio
async def test_reconfigure_flow_direct_deco_and_bridge(hass: HomeAssistant) -> None:
    """Test ConfigFlow async_step_reconfigure updates router host/credentials and validates connectivity."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_reconfig_test",
        title="WiFiSense Mapper (Deco @ 192.168.1.246)",
        data={
            CONF_ROUTER_TYPE: ROUTER_TYPE_DECO,
            CONF_ROUTER_HOST: "192.168.1.246",
            CONF_ROUTER_USERNAME: "admin",
            CONF_ROUTER_PASSWORD: "secret",
        },
    )
    entry.add_to_hass(hass)

    # 1. Direct Deco failure shows cannot_connect
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    with patch(
        "custom_components.wifisense_mapper.clients.deco.DecoClient.async_connect",
        AsyncMock(return_value=False),
    ):
        fail_res = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_ROUTER_TYPE: ROUTER_TYPE_DECO,
                CONF_ROUTER_HOST: "192.168.1.250",
                CONF_ROUTER_USERNAME: "admin",
            },
        )
    assert fail_res["type"] == data_entry_flow.FlowResultType.FORM
    assert fail_res["errors"]["base"] == "cannot_connect"

    # 2. Direct Deco success preserves existing password when left blank and updates host
    with (
        patch(
            "custom_components.wifisense_mapper.clients.deco.DecoClient.async_connect",
            AsyncMock(return_value=True),
        ),
        patch(
            "custom_components.wifisense_mapper.clients.deco.DecoClient.async_disconnect",
            AsyncMock(),
        ),
        patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)),
    ):
        ok_res = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_ROUTER_TYPE: ROUTER_TYPE_DECO,
                CONF_ROUTER_HOST: "192.168.1.100",
                CONF_ROUTER_USERNAME: "admin",
            },
        )
    assert ok_res["type"] == data_entry_flow.FlowResultType.ABORT
    assert ok_res["reason"] == "reconfigure_successful"
    assert entry.data[CONF_ROUTER_HOST] == "192.168.1.100"
    assert entry.data[CONF_ROUTER_PASSWORD] == "secret"
    assert entry.title == "WiFiSense Mapper (Deco @ 192.168.1.100)"

    # 3. Companion bridge mode allows updating host without direct password test
    deco_companion = MockConfigEntry(domain="tplink_deco", title="http://192.168.1.101")
    deco_companion.add_to_hass(hass)
    res_bridge = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )
    with patch.object(
        hass.config_entries, "async_reload", AsyncMock(return_value=True)
    ):
        ok_bridge = await hass.config_entries.flow.async_configure(
            res_bridge["flow_id"],
            {
                CONF_ROUTER_TYPE: ROUTER_TYPE_DECO,
                CONF_ROUTER_HOST: "192.168.1.101",
                CONF_ROUTER_USERNAME: "admin",
            },
        )
    assert ok_bridge["type"] == data_entry_flow.FlowResultType.ABORT
    assert ok_bridge["reason"] == "reconfigure_successful"
    assert entry.data[CONF_ROUTER_HOST] == "192.168.1.101"


@pytest.mark.asyncio
async def test_diagnostics_and_troubleshooting_report_outage_details(
    hass: HomeAssistant,
) -> None:
    """Test diagnostics and troubleshooting UI surface router outage details and restore full menu."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_diag_outage",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_DECO, CONF_ROUTER_HOST: "192.168.1.246"},
    )
    entry.add_to_hass(hass)

    client = DecoClient(host="192.168.1.246", hass=hass)
    coord = WiFiSenseCoordinator(hass, entry, client)
    coord.router_available = False
    coord.router_last_error = "Connect call failed ('192.168.1.246', 80)"
    coord.router_consecutive_failures = 3
    coord.active_issues.add(ISSUE_ROUTER_UNREACHABLE)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {"coordinator": coord}

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["router_type"] == ROUTER_TYPE_DECO
    assert diag["router_host"] == "192.168.1.246"
    assert diag["router_mode"] == "direct"
    assert diag["router_available"] is False
    assert diag["router_consecutive_failures"] == 3
    assert "Connect call failed" in diag["router_last_error"]
    assert ISSUE_ROUTER_UNREACHABLE in diag["active_issues"]

    opt = await hass.config_entries.options.async_init(entry.entry_id)
    tr = await hass.config_entries.options.async_configure(
        opt["flow_id"], {"next_step_id": "troubleshooting"}
    )
    assert "Unreachable" in tr["description_placeholders"]["router_status"]
    assert ISSUE_ROUTER_UNREACHABLE in tr["description_placeholders"]["active_issues"]

    back = await hass.config_entries.options.async_configure(tr["flow_id"], {})
    assert back["type"] == data_entry_flow.FlowResultType.MENU
    assert "deco_anchors" in back["menu_options"]


def test_translations_parity_and_issue_keys() -> None:
    """Ensure strings.json and translations/en.json stay identical and cover every issue key."""
    base = Path(__file__).parent.parent / "custom_components" / "wifisense_mapper"
    strings_data = json.loads((base / "strings.json").read_text(encoding="utf-8"))
    en_data = json.loads(
        (base / "translations" / "en.json").read_text(encoding="utf-8")
    )

    assert strings_data == en_data
    assert "issues" in strings_data
    for key in ALL_ISSUE_KEYS:
        assert key in strings_data["issues"], f"Missing issue translation key: {key}"
        assert strings_data["issues"][key].get("title")
        assert strings_data["issues"][key].get("description")
