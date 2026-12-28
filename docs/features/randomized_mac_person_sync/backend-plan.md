# Backend Plan — Randomized MAC Support, HA Person Sync & Companion App Fusion

## 1. Module Layout

- `custom_components/wifisense_mapper/clients/base.py`:
  - Add `RouterClient.is_randomized_mac(mac: str) -> bool` checking IEEE 802 locally administered unicast bit (`(first_octet & 0x02) and not (first_octet & 0x01)`).
- `custom_components/wifisense_mapper/const.py` & `issues.py`:
  - Add option keys/defaults (`CONF_AUTO_SYNC_HA_PERSONS`, `CONF_USE_COMPANION_APP`, `CONF_ALLOW_HOSTNAME_FALLBACK`, `CONF_STALE_MAC_THRESHOLD_HOURS`, `CONF_EXCLUDED_PERSONS`) and `ISSUE_STALE_PERSON_MAC`.
  - Keep `VERSION = "0.3.1"`.
- `custom_components/wifisense_mapper/person_sync.py` (new):
  - `CompanionAppIndicators`, `SyncedPersonProfile` dataclasses.
  - `is_wifisense_entity()`, `extract_mac_from_device_tracker()`, `extract_hostname_from_device_tracker()`, `normalize_hostname()`.
  - `discover_companion_app_indicators()` — `device_id` lookup + locale-independent `unique_id` suffix matching (with `entity_id` suffix fallback).
  - `discover_ha_person_profiles()` — discovers all HA `person.*` entities with Wi-Fi/router or `mobile_app` trackers (honoring `excluded_persons`).
  - `match_bssid_to_ap()` — learned `bssid -> ap_mac` map, direct hit, and unique near-MAC multi-radio heuristic (octets 2–5 match, last octet delta <= 16).
- `custom_components/wifisense_mapper/engine/localization.py`:
  - Person-first `tracker_key` on `PersonTracker` and `PersonTrackingState` (backward-compatible with MAC-keyed standalone tags).
  - `known_macs`, `manual_macs`, `synced_macs`, `synced_device_trackers`, `known_hostnames`, `mac_last_seen`, `has_live_companion_wifi`, `set_active_mac()`.
  - Companion App fusion inside `PersonTracker.update()` (standby vs. immediate `Away`, walking promotion, charging jitter damping).
  - `PersonLocalizationEngine.get_tracker()`, `get_tracker_by_person()`, `all_known_macs()`.
- `custom_components/wifisense_mapper/engine/rf_sensing.py`:
  - Exclude randomized MACs from automatic stationary IoT anchor classification unless explicitly forced.
- `custom_components/wifisense_mapper/engine/rf_crosscheck.py`:
  - Store `tracker_key` in `PersonObservation` and resolve trackers cleanly by `tracker_key` or `mac`.
- `custom_components/wifisense_mapper/coordinator.py`:
  - `sync_ha_persons()` invoked in `async_initialize()` and `_async_update_data()`.
  - Loop-safe `_async_setup_person_membership_listener()` reacting only to filtered `device_trackers` set diffs.
  - Dynamic fast-path listener binding covering all `known_macs`, synced router trackers, and Companion App sensor entities.
  - 4-tier active client resolution + Companion App direct BSSID/RSSI fallback + `bssid -> ap_mac` learning.
  - `_check_stale_person_macs()` managing `ISSUE_STALE_PERSON_MAC`.
- `custom_components/wifisense_mapper/__init__.py`:
  - `_async_migrate_person_registry_entries()` migrating legacy MAC-based person entity `unique_id`s and device identifiers to `person.<slug>` before platform setup.
- `custom_components/wifisense_mapper/sensor.py` & `device_tracker.py`:
  - Key person entities by `tracker_key`; expose new attributes; keep `available` True when `has_live_companion_wifi` is active.
- `custom_components/wifisense_mapper/config_flow.py`, `strings.json`, `translations/en.json`, `diagnostics.py`:
  - Options Flow toggles, randomized MAC warnings, live sync summary, `stale_person_mac` translations, and `person_sync_summary` in diagnostics.

## 2. Circular Feedback Prevention

1. `is_wifisense_entity()` filters out any entity belonging to `wifisense_mapper` when scanning `person.*` `device_trackers`.
2. `_async_handle_person_membership_change()` compares `frozenset` of filtered `device_trackers` between `old_state` and `new_state`; normal `home`/`not_home`/GPS updates are ignored immediately.
3. Fast-path listener (`_async_handle_fast_event`) continues strictly excluding `person.*` and `wifisense_mapper` entities.

## 3. Verification Strategy

- Unit & integration tests in `tests/test_randomized_mac_and_person_sync.py`.
- Full CI parity: `ruff check`, `mypy`, and `pytest --cov`.
