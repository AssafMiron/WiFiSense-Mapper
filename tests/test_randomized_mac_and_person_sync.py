"""Tests for Issue #18: Randomized MAC support, HA Person sync, and Companion App fusion."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import MagicMock

import pytest
from homeassistant import data_entry_flow
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wifisense_mapper import _async_migrate_person_registry_entries
from custom_components.wifisense_mapper.clients.base import (
    APStats,
    ClientInfo,
    RouterClient,
)
from custom_components.wifisense_mapper.const import (
    CONF_ALLOW_HOSTNAME_FALLBACK,
    CONF_AUTO_SYNC_HA_PERSONS,
    CONF_EXCLUDED_PERSONS,
    CONF_FAST_EVENT_PUSH,
    CONF_PERSON_TAGS,
    CONF_ROUTER_TYPE,
    CONF_STALE_MAC_THRESHOLD_HOURS,
    CONF_USE_COMPANION_APP,
    DOMAIN,
    ISSUE_STALE_PERSON_MAC,
    ROUTER_TYPE_NONE,
    STATE_AWAY,
    STATE_STATIONARY,
    STATE_WALKING,
)
from custom_components.wifisense_mapper.coordinator import WiFiSenseCoordinator
from custom_components.wifisense_mapper.device_tracker import WifiSenseDeviceTracker
from custom_components.wifisense_mapper.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.wifisense_mapper.engine.grid import SpatialGrid
from custom_components.wifisense_mapper.engine.localization import (
    STANDBY_MAX_AGE_S,
    PersonTracker,
)
from custom_components.wifisense_mapper.engine.rf_sensing import (
    StationaryDeviceClassifier,
)
from custom_components.wifisense_mapper.issues import issue_id_for_entry
from custom_components.wifisense_mapper.person_sync import (
    discover_ha_person_profiles,
    match_bssid_to_ap,
)
from custom_components.wifisense_mapper.sensor import WifiSensePersonLocationSensor


def _issue_exists(hass: HomeAssistant, issue_key: str, entry_id: str) -> bool:
    reg = ir.async_get(hass)
    return (
        reg.async_get_issue(DOMAIN, issue_id_for_entry(issue_key, entry_id)) is not None
    )


def _setup_mobile_app_device(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    device_name: str = "S23 FE",
    tracker_state: str = "home",
    wifi_ip: str | None = "192.168.1.50",
    wifi_bssid: str | None = "b2:a7:b9:bb:32:32",
    wifi_ssid: str | None = "HomeNet",
    wifi_rssi: str | None = "-58",
    wifi_freq: str | None = "5180",
    detected_activity: str | None = "still",
    is_charging: str | None = "off",
    interactive: str | None = "on",
) -> tuple[str, list[str]]:
    """Create a mobile_app device with tracker and canonical indicator sensors."""
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    dev = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("mobile_app", f"dev_{device_name.lower().replace(' ', '_')}")},
        name=device_name,
    )
    slug = device_name.lower().replace(" ", "_")
    tracker = ent_reg.async_get_or_create(
        domain="device_tracker",
        platform="mobile_app",
        unique_id=f"{slug}_tracker",
        device_id=dev.id,
        config_entry=config_entry,
    )
    hass.states.async_set(
        tracker.entity_id,
        tracker_state,
        {"source_type": "gps", "gps_accuracy": 10},
    )

    sensor_ids: list[str] = []
    defs = [
        ("sensor", f"{slug}_wifi_ip_address", wifi_ip),
        ("sensor", f"{slug}_wifi_bssid", wifi_bssid),
        ("sensor", f"{slug}_wifi_connection", wifi_ssid),
        ("sensor", f"{slug}_wifi_signal_strength", wifi_rssi),
        ("sensor", f"{slug}_wifi_frequency", wifi_freq),
        ("sensor", f"{slug}_detected_activity", detected_activity),
        ("binary_sensor", f"{slug}_is_charging", is_charging),
        ("binary_sensor", f"{slug}_interactive", interactive),
    ]
    for domain, uid, val in defs:
        ent = ent_reg.async_get_or_create(
            domain=domain,
            platform="mobile_app",
            unique_id=uid,
            device_id=dev.id,
            config_entry=config_entry,
        )
        if val is not None:
            hass.states.async_set(ent.entity_id, val)
        sensor_ids.append(ent.entity_id)

    return tracker.entity_id, sensor_ids


def test_is_randomized_mac_detection() -> None:
    """Verify IEEE 802 locally administered unicast MAC detection."""
    # Locally administered unicast (second hex char 2, 6, a, e)
    assert RouterClient.is_randomized_mac("8e:11:22:33:44:55") is True
    assert RouterClient.is_randomized_mac("02:aa:bb:cc:dd:ee") is True
    assert RouterClient.is_randomized_mac("16-22-33-44-55-66") is True
    assert RouterClient.is_randomized_mac("3A:44:55:66:77:88") is True

    # Universally administered unicast
    assert RouterClient.is_randomized_mac("aa:bb:cc:dd:ee:01") is True  # second char 'a'
    assert RouterClient.is_randomized_mac("b0:a7:b9:bb:32:30") is False
    assert RouterClient.is_randomized_mac("00:11:22:33:44:55") is False
    assert RouterClient.is_randomized_mac("d4:5d:64:11:22:33") is False

    # Multicast / broadcast (bit 0 set)
    assert RouterClient.is_randomized_mac("ff:ff:ff:ff:ff:ff") is False
    assert RouterClient.is_randomized_mac("03:11:22:33:44:55") is False

    # Invalid inputs
    assert RouterClient.is_randomized_mac("") is False
    assert RouterClient.is_randomized_mac("not-a-mac") is False


def test_stationary_classifier_excludes_randomized_macs() -> None:
    """Randomized MACs are excluded from auto-stationary IoT links unless forced."""
    clf = StationaryDeviceClassifier(min_samples=2, min_dwell_sec=0.0)
    rand_mac = "8e:11:22:33:44:55"
    static_mac = "b0:a7:b9:00:00:11"

    for t in (1.0, 10.0, 20.0):
        clf.record_client(rand_mac, "ap:01", now=t)
        clf.record_client(static_mac, "ap:01", now=t)

    assert clf.is_stationary(static_mac, now=25.0) is True
    assert clf.is_stationary(rand_mac, now=25.0) is False

    # Explicit user override still wins
    clf.set_forced_stationary([rand_mac])
    assert clf.is_stationary(rand_mac, now=25.0) is True


def test_match_bssid_to_ap_exact_learned_and_heuristic() -> None:
    """Test BSSID matching via learned map, direct match, and unique near-MAC heuristic."""
    ap_stats = {
        "b0:a7:b9:bb:32:30": APStats(mac="b0:a7:b9:bb:32:30", name="Office Deco"),
        "b0:a7:b9:cc:44:10": APStats(mac="b0:a7:b9:cc:44:10", name="Kitchen Deco"),
    }
    learned = {"de:ad:be:ef:11:22": "b0:a7:b9:cc:44:10"}

    # Learned map wins
    assert match_bssid_to_ap("DE:AD:BE:EF:11:22", ap_stats, learned) == "b0:a7:b9:cc:44:10"
    # Direct hit
    assert match_bssid_to_ap("b0:a7:b9:bb:32:30", ap_stats, learned) == "b0:a7:b9:bb:32:30"
    # Multi-radio near-MAC heuristic (LAA bit flipped + last octet +2)
    assert match_bssid_to_ap("b2:a7:b9:bb:32:32", ap_stats, {}) == "b0:a7:b9:bb:32:30"
    # Unknown BSSID
    assert match_bssid_to_ap("99:88:77:66:55:44", ap_stats, {}) is None
    # Placeholder invalid BSSID
    assert match_bssid_to_ap("02:00:00:00:00:00", ap_stats, {}) is None


@pytest.mark.asyncio
async def test_discover_ha_person_profiles_and_exclusions(hass: HomeAssistant) -> None:
    """Auto-sync discovers HA persons with Wi-Fi or mobile_app trackers and skips others."""
    deco_entry = MockConfigEntry(domain="tplink_deco", entry_id="deco_e")
    deco_entry.add_to_hass(hass)
    mobile_entry = MockConfigEntry(domain="mobile_app", entry_id="mobile_e")
    mobile_entry.add_to_hass(hass)

    ent_reg = er.async_get(hass)
    router_dt = ent_reg.async_get_or_create(
        domain="device_tracker",
        platform="tplink_deco",
        unique_id="8e:22:33:44:55:66",
        config_entry=deco_entry,
    )
    hass.states.async_set(
        router_dt.entity_id,
        "home",
        {"mac": "8E:22:33:44:55:66", "host_name": "S23-FE"},
    )
    # WiFiSense's own tracker must be ignored to prevent circular loops
    ws_dt = ent_reg.async_get_or_create(
        domain="device_tracker",
        platform=DOMAIN,
        unique_id="ws_tracker_person.alice",
    )
    hass.states.async_set(ws_dt.entity_id, "Office")

    mobile_dt_id, _ = _setup_mobile_app_device(hass, mobile_entry, device_name="Pixel 9")

    # Person 1: router + WiFiSense own tracker (WiFiSense ignored)
    hass.states.async_set(
        "person.alice",
        "home",
        {"friendly_name": "Alice", "device_trackers": [router_dt.entity_id, ws_dt.entity_id]},
    )
    # Person 2: mobile_app only
    hass.states.async_set(
        "person.bob",
        "home",
        {"friendly_name": "Bob", "device_trackers": [mobile_dt_id]},
    )
    # Person 3: no wifi or mobile_app trackers
    hass.states.async_set(
        "person.guest",
        "not_home",
        {"friendly_name": "Guest", "device_trackers": []},
    )
    # Person 4: excluded by user
    hass.states.async_set(
        "person.excluded",
        "home",
        {"friendly_name": "Excluded", "device_trackers": [router_dt.entity_id]},
    )

    profiles = discover_ha_person_profiles(
        hass, excluded_persons={"person.excluded"}, include_companion=True
    )
    assert set(profiles.keys()) == {"person.alice", "person.bob"}
    assert profiles["person.alice"].synced_macs == ["8e:22:33:44:55:66"]
    assert profiles["person.alice"].router_tracker_entity_ids == [router_dt.entity_id]
    assert profiles["person.bob"].companion_app is not None
    assert profiles["person.bob"].companion_app.wifi_ip == "192.168.1.50"
    assert profiles["person.bob"].companion_app.wifi_band == "5GHz"


@pytest.mark.asyncio
async def test_live_phone_swap_issue_18_no_loop(hass: HomeAssistant) -> None:
    """Issue #18: swapping S21 FE -> S23 FE (8e:... randomized MAC) live-syncs without loops."""
    deco_entry = MockConfigEntry(domain="tplink_deco", entry_id="deco_swap")
    deco_entry.add_to_hass(hass)
    ent_reg = er.async_get(hass)

    old_dt = ent_reg.async_get_or_create(
        domain="device_tracker",
        platform="tplink_deco",
        unique_id="d4:5d:64:11:22:33",
        config_entry=deco_entry,
    )
    new_dt = ent_reg.async_get_or_create(
        domain="device_tracker",
        platform="tplink_deco",
        unique_id="8e:aa:bb:cc:dd:ee",
        config_entry=deco_entry,
    )
    hass.states.async_set(
        old_dt.entity_id, "not_home", {"mac": "d4:5d:64:11:22:33", "host_name": "S21-FE"}
    )
    hass.states.async_set(
        new_dt.entity_id,
        "home",
        {"mac": "8e:aa:bb:cc:dd:ee", "host_name": "S23-FE", "rssi": -52},
    )
    hass.states.async_set(
        "person.assaf",
        "home",
        {"friendly_name": "Assaf", "device_trackers": [old_dt.entity_id]},
    )

    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_swap",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_NONE},
        options={
            CONF_AUTO_SYNC_HA_PERSONS: True,
            CONF_FAST_EVENT_PUSH: True,
            CONF_PERSON_TAGS: {
                "d4:5d:64:11:22:33": {
                    "person_entity_id": "person.assaf",
                    "person_name": "Assaf",
                }
            },
        },
    )
    ws_entry.add_to_hass(hass)

    coord = WiFiSenseCoordinator(hass, ws_entry, router_client=None)
    coord.grids["default"] = SpatialGrid("default")
    coord.ap_stats = {
        "b0:a7:b9:bb:32:30": APStats(
            mac="b0:a7:b9:bb:32:30", name="Office Deco", area_id="office", floor_id="default"
        )
    }
    coord.router_clients = {
        "8e:aa:bb:cc:dd:ee": ClientInfo(
            mac="8e:aa:bb:cc:dd:ee",
            ip="192.168.1.77",
            hostname="S23-FE",
            rssi=-52,
            ap_mac="b0:a7:b9:bb:32:30",
            ssid="HomeNet",
            band="5GHz",
        )
    }

    await coord.async_initialize()
    coord.async_setup_event_listeners()

    # Keyed stably by person.assaf (not static MAC)
    assert "person.assaf" in coord.localization_engine.trackers
    tracker = coord.localization_engine.trackers["person.assaf"]
    assert tracker.mac == "d4:5d:64:11:22:33"

    # Normal person state update with identical device_trackers -> ignored (no loop)
    hass.states.async_set(
        "person.assaf",
        "not_home",
        {"friendly_name": "Assaf", "device_trackers": [old_dt.entity_id]},
    )
    await hass.async_block_till_done()
    assert tracker.mac == "d4:5d:64:11:22:33"

    # User swaps phone tracker on person.assaf to new S23 FE randomized MAC
    hass.states.async_set(
        "person.assaf",
        "home",
        {"friendly_name": "Assaf", "device_trackers": [new_dt.entity_id]},
    )
    await hass.async_block_till_done()

    assert tracker.mac == "8e:aa:bb:cc:dd:ee"
    assert tracker.latest_state.is_randomized_mac is True
    assert tracker.latest_state.mac_resolution_source == "ha_person_sync"
    assert tracker.latest_state.distance_m is not None
    assert "8e:aa:bb:cc:dd:ee" in coord.rf_detector.classifier._excluded_macs
    assert new_dt.entity_id in coord._external_trackers

    # Stale MAC repair raised for old manual tag
    coord._check_stale_person_macs()
    assert _issue_exists(hass, ISSUE_STALE_PERSON_MAC, ws_entry.entry_id)

    coord.async_unload_listeners()


@pytest.mark.asyncio
async def test_companion_app_ip_match_bssid_fallback_and_activity_fusion(
    hass: HomeAssistant,
) -> None:
    """Companion App IP recovers rotated randomized MAC; BSSID/RSSI acts as direct fallback."""
    mobile_entry = MockConfigEntry(domain="mobile_app", entry_id="mob_fusion")
    mobile_entry.add_to_hass(hass)
    mobile_dt_id, _ = _setup_mobile_app_device(
        hass,
        mobile_entry,
        device_name="Assaf S23",
        tracker_state="home",
        wifi_ip="192.168.1.99",
        wifi_bssid="b2:a7:b9:bb:32:32",
        wifi_ssid="HomeNet",
        wifi_rssi="-54",
        wifi_freq="5180",
        detected_activity="walking",
        is_charging="off",
    )
    hass.states.async_set(
        "person.assaf",
        "home",
        {"friendly_name": "Assaf", "device_trackers": [mobile_dt_id]},
    )

    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_mob",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_NONE},
        options={CONF_AUTO_SYNC_HA_PERSONS: True, CONF_USE_COMPANION_APP: True},
    )
    ws_entry.add_to_hass(hass)

    coord = WiFiSenseCoordinator(hass, ws_entry, router_client=None)
    coord.grids["default"] = SpatialGrid("default")
    coord.ap_stats = {
        "b0:a7:b9:bb:32:30": APStats(
            mac="b0:a7:b9:bb:32:30", name="Office Deco", area_id="office", floor_id="default"
        )
    }
    # Router has a rotated randomized MAC with matching LAN IP!
    coord.router_clients = {
        "6e:44:55:66:77:88": ClientInfo(
            mac="6e:44:55:66:77:88",
            ip="192.168.1.99",
            hostname=None,
            rssi=-60,
            ap_mac="b0:a7:b9:bb:32:30",
            ssid="HomeNet",
            band="5GHz",
        )
    }

    await coord.async_initialize()
    coord._update_person_localizations()

    tracker = coord.localization_engine.trackers["person.assaf"]
    assert tracker.mac == "6e:44:55:66:77:88"
    assert tracker.latest_state.mac_resolution_source == "companion_ip_match"
    assert tracker.latest_state.is_randomized_mac is True
    assert tracker.latest_state.companion_app_linked is True
    assert tracker.latest_state.activity == STATE_WALKING
    # Learned exact BSSID -> AP mapping
    assert coord._learned_bssid_map["b2:a7:b9:bb:32:32"] == "b0:a7:b9:bb:32:30"

    # Now router drops the client completely -> falls back to direct Companion App BSSID + RSSI
    coord.router_clients = {}
    coord._update_person_localizations()
    coord.data = coord._current_data()
    assert tracker.has_live_companion_wifi is True
    assert tracker.latest_state.mac_resolution_source == "companion_direct"
    assert tracker.latest_state.ap_mac == "b0:a7:b9:bb:32:30"
    assert tracker.latest_state.rssi == -54

    # Even when router_available is False, person sensors stay available with live Companion Wi-Fi
    coord.router_client = MagicMock()
    coord.router_available = False
    dev_info = DeviceInfo(identifiers={(DOMAIN, "test")})
    loc_sensor = WifiSensePersonLocationSensor(
        coord, ws_entry, "person.assaf", "Assaf", dev_info
    )
    dt_entity = WifiSenseDeviceTracker(coord, ws_entry, "person.assaf", dev_info)
    assert loc_sensor.available is True
    assert dt_entity.available is True
    assert dt_entity.is_connected is True


def test_companion_app_standby_and_immediate_away() -> None:
    """Companion App holds last room during standby/charging and sets Away immediately when not_home."""
    tracker = PersonTracker(mac="d4:5d:64:11:22:33", person_entity_id="person.alice", person_name="Alice")
    t0 = time.time() - (STANDBY_MAX_AGE_S + 120)
    tracker.latest_state.last_seen_ts = t0

    # Deep sleep while on home Wi-Fi & charging -> holds Stationary instead of Away
    st = tracker.update(
        ap_mac=None,
        rssi=None,
        floor_id="default",
        floor_name="Ground Floor",
        area_id="bedroom",
        area_name="Bedroom",
        ap_pos_m=None,
        grid_width_m=10.0,
        grid_height_m=10.0,
        is_connected=False,
        companion_is_home=True,
        companion_on_home_wifi=True,
        companion_is_charging=True,
        now_ts=time.time(),
    )
    assert st.activity == STATE_STATIONARY
    assert st.confidence > 0.0

    # Leaves home + off home Wi-Fi -> immediate Away without waiting 10m decay
    tracker.latest_state.last_seen_ts = time.time()
    st_away = tracker.update(
        ap_mac=None,
        rssi=None,
        floor_id="default",
        floor_name="Ground Floor",
        area_id="bedroom",
        area_name="Bedroom",
        ap_pos_m=None,
        grid_width_m=10.0,
        grid_height_m=10.0,
        is_connected=False,
        companion_is_home=False,
        companion_on_home_wifi=False,
        now_ts=time.time(),
    )
    assert st_away.activity == STATE_AWAY
    assert st_away.confidence == 0.0


@pytest.mark.asyncio
async def test_opt_in_hostname_fallback(hass: HomeAssistant) -> None:
    """Hostname fallback is disabled by default and never steals another person's MAC."""
    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_host",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_NONE},
        options={
            CONF_AUTO_SYNC_HA_PERSONS: False,
            CONF_ALLOW_HOSTNAME_FALLBACK: False,
            CONF_PERSON_TAGS: {
                "d4:5d:64:11:22:33": {
                    "person_entity_id": "person.alice",
                    "person_name": "Alice",
                }
            },
        },
    )
    ws_entry.add_to_hass(hass)

    coord = WiFiSenseCoordinator(hass, ws_entry, router_client=None)
    coord.grids["default"] = SpatialGrid("default")
    coord.ap_stats = {
        "b0:a7:b9:bb:32:30": APStats(
            mac="b0:a7:b9:bb:32:30", name="Living Room Deco", area_id="living_room"
        )
    }
    await coord.async_initialize()
    tracker = coord.localization_engine.get_tracker_by_person("person.alice")
    assert tracker is not None
    tracker.known_hostnames.add("alice-phone")

    coord.router_clients = {
        "2e:11:22:33:44:55": ClientInfo(
            mac="2e:11:22:33:44:55",
            ip="192.168.1.44",
            hostname="Alice-Phone",
            rssi=-60,
            ap_mac="b0:a7:b9:bb:32:30",
        )
    }

    # Disabled by default -> does not match
    coord._update_person_localizations()
    assert tracker.mac == "d4:5d:64:11:22:33"

    # Enable opt-in fallback -> matches rotated randomized MAC
    coord.allow_hostname_fallback = True
    coord._update_person_localizations()
    assert tracker.mac == "2e:11:22:33:44:55"
    assert tracker.latest_state.mac_resolution_source == "hostname_fallback"


@pytest.mark.asyncio
async def test_legacy_registry_migration_to_person_key(hass: HomeAssistant) -> None:
    """Legacy MAC-keyed person entities and devices migrate seamlessly to person.<slug>."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_mig",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_NONE},
        options={
            CONF_AUTO_SYNC_HA_PERSONS: True,
            CONF_PERSON_TAGS: {
                "d4:5d:64:11:22:33": {
                    "person_entity_id": "person.alice",
                    "person_name": "Alice",
                }
            },
        },
    )
    ws_entry.add_to_hass(hass)
    hass.states.async_set(
        "person.alice", "home", {"friendly_name": "Alice", "device_trackers": []}
    )
    mobile_entry = MockConfigEntry(domain="mobile_app", entry_id="mob_mig")
    mobile_entry.add_to_hass(hass)
    mob_dt, _ = _setup_mobile_app_device(hass, mobile_entry, device_name="Alice Phone")
    hass.states.async_set(
        "person.alice", "home", {"friendly_name": "Alice", "device_trackers": [mob_dt]}
    )

    old_mac = "d4:5d:64:11:22:33"
    legacy_dev = dev_reg.async_get_or_create(
        config_entry_id=ws_entry.entry_id,
        identifiers={(DOMAIN, f"{ws_entry.entry_id}_person_{old_mac}")},
        name="WiFiSense — Alice",
    )
    legacy_sensor = ent_reg.async_get_or_create(
        domain="sensor",
        platform=DOMAIN,
        unique_id=f"{ws_entry.entry_id}_person_location_{old_mac}",
        config_entry=ws_entry,
        device_id=legacy_dev.id,
    )
    legacy_tracker = ent_reg.async_get_or_create(
        domain="device_tracker",
        platform=DOMAIN,
        unique_id=f"{ws_entry.entry_id}_tracker_{old_mac}",
        config_entry=ws_entry,
        device_id=legacy_dev.id,
    )

    coord = WiFiSenseCoordinator(hass, ws_entry, router_client=None)
    await coord.async_initialize()
    _async_migrate_person_registry_entries(hass, ws_entry, coord)

    # entity_id preserved, unique_id migrated to person.alice
    migrated_sensor = ent_reg.async_get(legacy_sensor.entity_id)
    migrated_tracker = ent_reg.async_get(legacy_tracker.entity_id)
    assert migrated_sensor is not None
    assert migrated_sensor.unique_id == f"{ws_entry.entry_id}_person_location_person.alice"
    assert migrated_tracker is not None
    assert migrated_tracker.unique_id == f"{ws_entry.entry_id}_tracker_person.alice"

    if hasattr(dev_reg, "async_get_device_by_identifier"):
        migrated_dev = dev_reg.async_get_device_by_identifier(
            (DOMAIN, f"{ws_entry.entry_id}_person_person.alice"),
            ws_entry.entry_id,
        )
    else:
        migrated_dev = dev_reg.async_get_device(
            identifiers={(DOMAIN, f"{ws_entry.entry_id}_person_person.alice")}
        )
    assert migrated_dev is not None
    assert migrated_dev.id == legacy_dev.id


@pytest.mark.asyncio
async def test_options_flow_person_tracking_and_diagnostics(
    hass: HomeAssistant,
) -> None:
    """Options flow exposes new sync/companion controls, randomized MAC warnings, and diagnostics."""
    hass.states.async_set("person.alice", "home", {"friendly_name": "Alice"})
    hass.states.async_set(
        "device_tracker.alice_rand",
        "home",
        {"mac": "8e:11:22:33:44:55", "friendly_name": "Alice S23"},
    )

    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_opt_p",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_NONE},
        options={},
    )
    ws_entry.add_to_hass(hass)

    coord = WiFiSenseCoordinator(hass, ws_entry, router_client=None)
    tracker = coord.localization_engine.configure_person(
        mac="8e:11:22:33:44:55",
        person_entity_id="person.alice",
        person_name="Alice",
        tracker_key="person.alice",
    )
    tracker.set_active_mac("8e:11:22:33:44:55", source="ha_person_sync", is_randomized=True)
    hass.data.setdefault(DOMAIN, {})[ws_entry.entry_id] = {"coordinator": coord}

    # Check diagnostics includes person_sync_summary
    diag = await async_get_config_entry_diagnostics(hass, ws_entry)
    assert "person_sync_summary" in diag
    assert diag["person_sync_summary"]["person.alice"]["is_randomized_mac"] is True
    assert diag["person_sync_summary"]["person.alice"]["active_mac"] == "8e:11:22:33:44:55"

    # Check options flow form and placeholders
    opt = await hass.config_entries.options.async_init(ws_entry.entry_id)
    form = await hass.config_entries.options.async_configure(
        opt["flow_id"], {"next_step_id": "person_tracking"}
    )
    assert form["type"] == data_entry_flow.FlowResultType.FORM
    placeholders = form["description_placeholders"]
    assert "sync_summary" in placeholders
    assert "randomized_warning" in placeholders
    assert "Randomized" in placeholders["randomized_warning"]
    assert "client_legend" in placeholders
    assert "client_count" in placeholders

    saved = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {
            CONF_AUTO_SYNC_HA_PERSONS: True,
            CONF_USE_COMPANION_APP: True,
            CONF_ALLOW_HOSTNAME_FALLBACK: True,
            CONF_STALE_MAC_THRESHOLD_HOURS: 12,
            CONF_EXCLUDED_PERSONS: [],
        },
    )
    assert saved["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert saved["data"][CONF_ALLOW_HOSTNAME_FALLBACK] is True
    assert saved["data"][CONF_STALE_MAC_THRESHOLD_HOURS] == 12
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_ios_companion_app_hyphenated_unique_ids_and_bssid_direct(
    hass: HomeAssistant,
) -> None:
    """iOS Companion App hyphenated unique_ids work without wifi_ip or wifi_rssi."""
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    mobile_entry = MockConfigEntry(domain="mobile_app", entry_id="mob_ios")
    mobile_entry.add_to_hass(hass)

    dev = dev_reg.async_get_or_create(
        config_entry_id=mobile_entry.entry_id,
        identifiers={("mobile_app", "ios_iphone_15")},
        name="Assaf iPhone",
    )
    tracker = ent_reg.async_get_or_create(
        domain="device_tracker",
        platform="mobile_app",
        unique_id="1234abcd-tracker",
        device_id=dev.id,
        config_entry=mobile_entry,
    )
    hass.states.async_set(tracker.entity_id, "home", {"source_type": "gps"})

    ios_sensors = [
        ("sensor", "1234abcd-bssid", "b2:a7:b9:bb:32:32"),
        ("sensor", "1234abcd-ssid", "unavailable"),
        ("sensor", "1234abcd-activity", "Walking"),
        ("sensor", "1234abcd-battery_state", "Charging"),
    ]
    for domain, uid, val in ios_sensors:
        ent = ent_reg.async_get_or_create(
            domain=domain,
            platform="mobile_app",
            unique_id=uid,
            device_id=dev.id,
            config_entry=mobile_entry,
        )
        hass.states.async_set(ent.entity_id, val)

    hass.states.async_set(
        "person.assaf_ios",
        "home",
        {"friendly_name": "Assaf iOS", "device_trackers": [tracker.entity_id]},
    )

    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_ios",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_NONE},
        options={CONF_AUTO_SYNC_HA_PERSONS: True, CONF_USE_COMPANION_APP: True},
    )
    ws_entry.add_to_hass(hass)

    coord = WiFiSenseCoordinator(hass, ws_entry, router_client=None)
    coord.grids["default"] = SpatialGrid("default")
    coord.ap_stats = {
        "b0:a7:b9:bb:32:30": APStats(
            mac="b0:a7:b9:bb:32:30",
            name="Office Deco",
            area_id="office",
            floor_id="default",
        )
    }
    # Router has another device on a home SSID, but iPhone MAC isn't matched and SSID is unavailable
    coord.router_clients = {
        "00:11:22:33:44:55": ClientInfo(
            mac="00:11:22:33:44:55",
            ip="192.168.1.10",
            ssid="HomeNet",
            ap_mac="b0:a7:b9:bb:32:30",
        )
    }

    await coord.async_initialize()
    coord._update_person_localizations()

    p_tracker = coord.localization_engine.trackers["person.assaf_ios"]
    assert p_tracker.has_live_companion_wifi is True
    assert p_tracker.latest_state.mac_resolution_source == "companion_direct"
    assert p_tracker.latest_state.ap_mac == "b0:a7:b9:bb:32:30"
    assert p_tracker.latest_state.activity == STATE_WALKING
    assert p_tracker.latest_state.companion_indicators["is_charging"] is True


@pytest.mark.asyncio
async def test_ap_transition_match_uniqueness_and_startup_guard(
    hass: HomeAssistant,
) -> None:
    """AP transition match adopts a single newly appeared LAA client, never startup or ambiguous ones."""
    mobile_entry = MockConfigEntry(domain="mobile_app", entry_id="mob_ap_trans")
    mobile_entry.add_to_hass(hass)
    mobile_dt_id, _ = _setup_mobile_app_device(
        hass,
        mobile_entry,
        device_name="iPhone Transition",
        tracker_state="home",
        wifi_ip=None,
        wifi_bssid="b2:a7:b9:bb:32:32",
        wifi_ssid="HomeNet",
        wifi_rssi=None,
    )
    hass.states.async_set(
        "person.trans",
        "home",
        {"friendly_name": "Trans", "device_trackers": [mobile_dt_id]},
    )

    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_trans",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_NONE},
        options={CONF_AUTO_SYNC_HA_PERSONS: True, CONF_USE_COMPANION_APP: True},
    )
    ws_entry.add_to_hass(hass)

    coord = WiFiSenseCoordinator(hass, ws_entry, router_client=None)
    coord.grids["default"] = SpatialGrid("default")
    coord.ap_stats = {
        "b0:a7:b9:bb:32:30": APStats(
            mac="b0:a7:b9:bb:32:30",
            name="Office Deco",
            area_id="office",
            floor_id="default",
        )
    }

    # Initial poll: pre-existing LAA client must NOT be adopted (startup guard)
    coord.router_clients = {
        "2e:00:00:00:00:01": ClientInfo(
            mac="2e:00:00:00:00:01",
            ip="192.168.1.20",
            ssid="HomeNet",
            ap_mac="b0:a7:b9:bb:32:30",
            rssi=-60,
        )
    }
    await coord.async_initialize()
    coord._update_person_localizations()
    tracker = coord.localization_engine.trackers["person.trans"]
    assert tracker.mac == ""
    assert tracker.latest_state.mac_resolution_source == "companion_direct"

    # Second poll: TWO newly appeared LAA clients on same AP -> ambiguous, do NOT guess
    coord.router_clients = {
        "2e:00:00:00:00:01": ClientInfo(
            mac="2e:00:00:00:00:01",
            ip="192.168.1.20",
            ssid="HomeNet",
            ap_mac="b0:a7:b9:bb:32:30",
            rssi=-60,
        ),
        "6e:00:00:00:00:02": ClientInfo(
            mac="6e:00:00:00:00:02",
            ip="192.168.1.21",
            ssid="HomeNet",
            ap_mac="b0:a7:b9:bb:32:30",
            rssi=-55,
        ),
        "ae:00:00:00:00:03": ClientInfo(
            mac="ae:00:00:00:00:03",
            ip="192.168.1.22",
            ssid="HomeNet",
            ap_mac="b0:a7:b9:bb:32:30",
            rssi=-58,
        ),
    }
    coord._update_person_localizations()
    assert tracker.mac == ""
    assert tracker.latest_state.mac_resolution_source == "companion_direct"

    # Third poll: only ONE newly appeared LAA client remains -> adopted!
    del coord.router_clients["ae:00:00:00:00:03"]
    coord._update_person_localizations()
    assert tracker.mac == "6e:00:00:00:00:02"
    assert tracker.latest_state.mac_resolution_source == "ap_transition_match"
    assert tracker.latest_state.is_randomized_mac is True


@pytest.mark.asyncio
async def test_match_bssid_extra_bssids_and_deco_bridge_harvesting(
    hass: HomeAssistant,
) -> None:
    """Deco bridge harvests all MACs into APStats.extra['bssids'] and match_bssid_to_ap uses them."""
    from custom_components.wifisense_mapper.clients.deco import DecoClient

    dev_reg = dr.async_get(hass)
    deco_entry = MockConfigEntry(domain="tplink_deco", entry_id="deco_multi_bssid")
    deco_entry.add_to_hass(hass)
    dev_reg.async_get_or_create(
        config_entry_id=deco_entry.entry_id,
        identifiers={("tplink_deco", "b4:a7:b9:11:22:39")},
        connections={(dr.CONNECTION_NETWORK_MAC, "b0:a7:b9:11:22:30")},
        name="Living Room Deco",
        model="Deco XE75",
    )

    client = DecoClient(host="", username="", password="", hass=hass)
    aps = client._get_ap_stats_from_ha_bridge()
    assert len(aps) == 1
    assert aps[0].mac == "b0:a7:b9:11:22:30"
    assert "b4:a7:b9:11:22:39" in aps[0].extra["bssids"]

    ap_map = {aps[0].mac: aps[0]}
    assert match_bssid_to_ap("B4:A7:B9:11:22:39", ap_map, {}) == "b0:a7:b9:11:22:30"
    # Byte-0 LAA/virtual AP nibble heuristic (octets 2..6 identical)
    assert match_bssid_to_ap("b6:a7:b9:11:22:30", ap_map, {}) == "b0:a7:b9:11:22:30"


@pytest.mark.asyncio
async def test_person_sync_storage_round_trip(hass: HomeAssistant) -> None:
    """Learned BSSID maps and per-person known MACs/hostnames survive HA storage round-trip."""
    from custom_components.wifisense_mapper import (
        _load_persisted_state,
        _save_persisted_state,
    )

    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_persist",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_NONE},
        options={CONF_AUTO_SYNC_HA_PERSONS: True},
    )
    ws_entry.add_to_hass(hass)

    coord1 = WiFiSenseCoordinator(hass, ws_entry, router_client=None)
    coord1._learned_bssid_map["de:ad:be:ef:00:01"] = "b0:a7:b9:bb:32:30"
    t1 = coord1.localization_engine.configure_person(
        mac="8e:aa:bb:cc:dd:ee",
        person_entity_id="person.persisted",
        person_name="Persisted User",
        tracker_key="person.persisted",
    )
    t1.known_hostnames.add("persisted-phone")
    t1.mac_last_seen["8e:aa:bb:cc:dd:ee"] = 1700000000.0
    await _save_persisted_state(hass, ws_entry, coord1)

    hass.states.async_set(
        "person.persisted",
        "home",
        {"friendly_name": "Persisted User", "device_trackers": []},
    )
    ent_reg = er.async_get(hass)
    mob_entry = MockConfigEntry(domain="mobile_app", entry_id="mob_persist")
    mob_entry.add_to_hass(hass)
    mob_dt_id, _ = _setup_mobile_app_device(hass, mob_entry, device_name="Persist Phone")
    hass.states.async_set(
        "person.persisted",
        "home",
        {"friendly_name": "Persisted User", "device_trackers": [mob_dt_id]},
    )

    coord2 = WiFiSenseCoordinator(hass, ws_entry, router_client=None)
    await _load_persisted_state(hass, ws_entry, coord2)
    await coord2.async_initialize()

    assert coord2._learned_bssid_map["de:ad:be:ef:00:01"] == "b0:a7:b9:bb:32:30"
    t2 = coord2.localization_engine.trackers["person.persisted"]
    assert "8e:aa:bb:cc:dd:ee" in t2.known_macs
    assert "persisted-phone" in t2.known_hostnames
    assert t2.mac_last_seen["8e:aa:bb:cc:dd:ee"] == 1700000000.0
    assert ent_reg.async_get(mob_dt_id) is not None


@pytest.mark.asyncio
async def test_ble_private_ble_bermuda_fusion_and_availability(
    hass: HomeAssistant,
) -> None:
    """Private BLE / Bermuda room & distance sensors provide MAC-independent room tracking."""
    from homeassistant.helpers import area_registry as ar

    area_reg = ar.async_get(hass)
    office = area_reg.async_get_or_create("Office")

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    ble_entry = MockConfigEntry(domain="bermuda", entry_id="bermuda_e")
    ble_entry.add_to_hass(hass)
    ble_dev = dev_reg.async_get_or_create(
        config_entry_id=ble_entry.entry_id,
        identifiers={("bermuda", "irk_alice_watch")},
        name="Alice Watch",
    )
    ble_dt = ent_reg.async_get_or_create(
        domain="device_tracker",
        platform="private_ble_device",
        unique_id="alice_watch_tracker",
        device_id=ble_dev.id,
        config_entry=ble_entry,
    )
    area_sensor = ent_reg.async_get_or_create(
        domain="sensor",
        platform="bermuda",
        unique_id="alice_watch_area",
        device_id=ble_dev.id,
        config_entry=ble_entry,
    )
    dist_sensor = ent_reg.async_get_or_create(
        domain="sensor",
        platform="bermuda",
        unique_id="alice_watch_distance",
        device_id=ble_dev.id,
        config_entry=ble_entry,
    )
    hass.states.async_set(
        ble_dt.entity_id, "home", {"source_type": "bluetooth_le"}
    )
    hass.states.async_set(area_sensor.entity_id, "Office")
    hass.states.async_set(dist_sensor.entity_id, "1.8")

    hass.states.async_set(
        "person.alice_ble",
        "home",
        {"friendly_name": "Alice BLE", "device_trackers": [ble_dt.entity_id]},
    )

    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_ble",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_NONE},
        options={CONF_AUTO_SYNC_HA_PERSONS: True, CONF_FAST_EVENT_PUSH: True},
    )
    ws_entry.add_to_hass(hass)

    coord = WiFiSenseCoordinator(hass, ws_entry, router_client=None)
    coord.grids["default"] = SpatialGrid("default")
    await coord.async_initialize()
    coord.async_setup_event_listeners()
    coord._update_person_localizations()
    coord.data = coord._current_data()

    tracker = coord.localization_engine.trackers["person.alice_ble"]
    assert tracker.has_live_ble_room is True
    assert tracker.latest_state.ble_room_linked is True
    assert tracker.latest_state.mac_resolution_source == "ble_room_sensor"
    assert tracker.latest_state.area_id == office.id
    assert tracker.latest_state.area_name == "Office"
    assert tracker.latest_state.distance_m == 1.8

    # Stay available even if router goes down
    coord.router_client = MagicMock()
    coord.router_available = False
    dev_info = DeviceInfo(identifiers={(DOMAIN, "test_ble")})
    loc_sensor = WifiSensePersonLocationSensor(
        coord, ws_entry, "person.alice_ble", "Alice BLE", dev_info
    )
    dt_entity = WifiSenseDeviceTracker(coord, ws_entry, "person.alice_ble", dev_info)
    assert loc_sensor.available is True
    assert dt_entity.available is True
    assert dt_entity.is_connected is True
    assert dt_entity.extra_state_attributes["ble_room_linked"] is True
    assert dt_entity.extra_state_attributes["ble_indicators"]["area_name"] == "Office"

    coord.async_unload_listeners()


@pytest.mark.asyncio
async def test_loop_safe_non_wifisense_home_authority(hass: HomeAssistant) -> None:
    """non_wifisense_home ignores WiFiSense trackers, holds home on standby, and sets Away promptly."""
    ent_reg = er.async_get(hass)
    gps_entry = MockConfigEntry(domain="gpslogger", entry_id="gps_e")
    gps_entry.add_to_hass(hass)
    gps_dt = ent_reg.async_get_or_create(
        domain="device_tracker",
        platform="gpslogger",
        unique_id="bob_gps",
        config_entry=gps_entry,
    )
    ws_dt = ent_reg.async_get_or_create(
        domain="device_tracker",
        platform=DOMAIN,
        unique_id="ws_tracker_person.bob_ha",
    )
    hass.states.async_set(gps_dt.entity_id, "home", {"source_type": "gps"})
    hass.states.async_set(ws_dt.entity_id, "not_home")
    hass.states.async_set(
        "person.bob_ha",
        "home",
        {"friendly_name": "Bob HA", "device_trackers": [gps_dt.entity_id, ws_dt.entity_id]},
    )

    # Person with only non-WiFiSense BLE tracker: home holds after STANDBY_MAX_AGE_S
    tracker = PersonTracker(
        mac="d4:5d:64:11:22:99",
        person_entity_id="person.bob_ha",
        person_name="Bob HA",
    )
    tracker.latest_state.last_seen_ts = time.time() - (STANDBY_MAX_AGE_S + 120)
    st_home = tracker.update(
        ap_mac=None,
        rssi=None,
        floor_id="default",
        floor_name="Ground Floor",
        area_id=None,
        area_name="Home",
        ap_pos_m=None,
        grid_width_m=10.0,
        grid_height_m=10.0,
        is_connected=False,
        ha_person_is_home=True,
        now_ts=time.time(),
    )
    assert st_home.activity == STATE_STATIONARY
    assert st_home.confidence == 0.25

    # Non-WiFiSense trackers say not_home -> immediate Away
    st_away = tracker.update(
        ap_mac=None,
        rssi=None,
        floor_id="default",
        floor_name="Ground Floor",
        area_id=None,
        area_name="Home",
        ap_pos_m=None,
        grid_width_m=10.0,
        grid_height_m=10.0,
        is_connected=False,
        ha_person_is_home=False,
        now_ts=time.time(),
    )
    assert st_away.activity == STATE_AWAY
    assert st_away.confidence == 0.0


@pytest.mark.asyncio
async def test_stable_laa_no_warning_and_calm_options_note(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Stable randomized MAC logs at debug (not warning) and shows calm informational note in UI."""
    import logging

    ws_entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="ws_calm",
        data={CONF_ROUTER_TYPE: ROUTER_TYPE_NONE},
        options={},
    )
    ws_entry.add_to_hass(hass)

    coord = WiFiSenseCoordinator(hass, ws_entry, router_client=None)
    coord.router_clients = {
        "8e:11:22:33:44:55": ClientInfo(
            mac="8e:11:22:33:44:55", ip="192.168.1.55", rssi=-55
        )
    }
    tracker = coord.localization_engine.configure_person(
        mac="8e:11:22:33:44:55",
        person_entity_id="person.calm",
        person_name="Calm",
        tracker_key="person.calm",
    )
    tracker.set_active_mac(
        "8e:11:22:33:44:55", source="ha_person_sync", is_randomized=True
    )

    with caplog.at_level(logging.WARNING, logger="custom_components.wifisense_mapper"):
        coord._warn_if_randomized_mac("8e:11:22:33:44:55", "Calm", "person.calm")
    assert not any("8e:11:22:33:44:55" in r.message for r in caplog.records)

    hass.data.setdefault(DOMAIN, {})[ws_entry.entry_id] = {"coordinator": coord}
    opt = await hass.config_entries.options.async_init(ws_entry.entry_id)
    form = await hass.config_entries.options.async_configure(
        opt["flow_id"], {"next_step_id": "person_tracking"}
    )
    note = form["description_placeholders"]["randomized_warning"]
    assert "ℹ️" in note
    assert "⚠️" not in note


def test_strings_and_en_json_parity() -> None:
    """strings.json and translations/en.json must remain byte-for-byte identical."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent / "custom_components" / "wifisense_mapper"
    assert (root / "strings.json").read_text(encoding="utf-8") == (
        root / "translations" / "en.json"
    ).read_text(encoding="utf-8")
