# PRD — Randomized Wi-Fi MAC Support, HA Person Sync & Companion App Fusion

- **Issue**: [#18 — Support randomized (private) Wi-Fi MAC addresses & HA person device_tracker syncing](https://github.com/AssafMiron/WiFiSense-Mapper/issues/18)
- **Target Version**: `0.3.1` (unreleased)
- **Status**: Approved for Implementation

---

## 1. Problem Statement & Home Assistant Use Cases

WiFiSense Mapper historically keyed person tracking by static MAC addresses stored in `options.person_tags`. Modern Android and iOS devices enable randomized (locally administered) Wi-Fi MAC addresses by default, causing presence tracking to break silently when:

1. A user replaces a phone (e.g. `S21 FE` → `S23 FE`) and updates `person.<name>` in Home Assistant to point to the new router `device_tracker.*` entity.
2. A phone rotates its randomized Wi-Fi MAC address on the home SSID.
3. A phone enters deep sleep/standby and drops off router polling while still connected to home Wi-Fi (or actively reported by the HA Companion App).

### Key Use Cases
- **Zero-config phone replacement**: When a user updates a Home Assistant `person.*` entity's attached `device_trackers`, WiFiSense automatically discovers and adopts the new router MAC/tracker without manual re-tagging or losing entity history.
- **Automatic HA person syncing**: All Home Assistant `person.*` entities that have a Wi-Fi/router tracker or `mobile_app` Companion App tracker are synced automatically (with an opt-out exclusion list).
- **Companion App indicator fusion**: When a `person.*` entity includes a `mobile_app` tracker, WiFiSense reads its Wi-Fi IP, BSSID, SSID, RSSI, frequency, charging state, interactive state, and detected activity to recover rotated randomized MACs, provide direct AP/RSSI fallback, distinguish standby from truly Away, and corroborate walking vs. stationary activity.
- **Randomized MAC visibility & safety**: Locally administered MACs (IEEE 802 LAA unicast bit) are detected, flagged with non-blocking UI warnings/logs/attributes, and excluded from automatic stationary IoT RF sensing classification.
- **Stale MAC repair alerts**: When a manually tagged MAC goes unseen past a configurable threshold while the linked `person.*` is home or active on a different tracker, Home Assistant surfaces a `stale_person_mac` warning Repair issue.

---

## 2. Integration Scope

### In Scope
- IEEE 802 locally administered unicast MAC detection (`RouterClient.is_randomized_mac`).
- Person-first tracker identity (`tracker_key = person.<slug>`) with lossless migration of existing MAC-based entity `unique_id`s and device registry identifiers.
- Automatic syncing of all HA `person.*` entities with Wi-Fi or `mobile_app` trackers (`auto_sync_ha_persons`, default `True`), plus `excluded_persons` opt-out list.
- Loop-safe state-change listener on `person.*` entities that reacts **only** when the `device_trackers` membership set changes (filtering out WiFiSense's own entities).
- Companion App (`mobile_app`) indicator discovery by `device_id` and locale-independent `unique_id` suffix matching.
- 4-tier active client resolution: HA person synced MACs → manual `person_tags` MACs → Companion App LAN IP match → opt-in hostname fallback for randomized MACs, plus direct Companion App BSSID/RSSI fallback.
- RF sensing safeguard excluding randomized MACs from automatic stationary IoT classification unless explicitly forced.
- `stale_person_mac` HA Repair issue and `person_sync_summary` Diagnostics output.
- Options Flow controls, randomized MAC warnings, translations (`strings.json` / `en.json`), docs, and unit tests.

### Out of Scope
- Changing Wi-Fi router DHCP/MAC settings automatically on behalf of the user.
- Matching randomized MACs solely by hostname without explicit user opt-in (`allow_hostname_fallback` defaults to `False`).
- Replacing the HA Person integration or creating/modifying `person.*` entities.

---

## 3. Entity, Repair & Config Option Model

### New Options (`entry.options`)
| Option Key | Type | Default | Description |
|---|---|---|---|
| `auto_sync_ha_persons` | `bool` | `true` | Automatically sync all HA `person.*` entities with Wi-Fi or `mobile_app` trackers |
| `use_companion_app_sensors` | `bool` | `true` | Read Companion App (`mobile_app`) Wi-Fi, GPS, activity, and charging sensors |
| `allow_hostname_fallback` | `bool` | `false` | Opt-in fallback matching a newly rotated randomized MAC by known hostname |
| `stale_mac_threshold_hours` | `int` | `24` | Hours before an unseen manual MAC raises a `stale_person_mac` Repair while the person is home |
| `excluded_persons` | `list[str]` | `[]` | HA `person.*` entity IDs to exclude from automatic syncing |

### Enriched Person Entity Attributes
- `tracker_key`, `mac` (active MAC), `known_macs`, `is_randomized_mac`, `mac_resolution_source` (`ha_person_sync`, `manual_tag`, `companion_ip_match`, `hostname_fallback`, `companion_direct`), `synced_device_trackers`, `companion_app_linked`, `companion_indicators`.

### Repair Issue
- `stale_person_mac` (`WARNING`, non-fixable, entry-scoped): raised when a manual `person_tags` MAC is stale while the associated `person.*` is tracked on another MAC/device or marked `home`.

---

## 4. Acceptance Criteria

1. Swapping a phone in HA's `person.*` settings automatically updates the person's active MAC, re-binds fast-path listeners, updates RF sensing exclusions, and preserves entity `unique_id`s with zero circular loops.
2. Randomized MACs (second hex digit in `2, 6, a, e`) are accurately detected, flagged in Options Flow/logs/attributes, and never auto-classified as stationary IoT anchors.
3. Companion App `mobile_app` sensors (matched by canonical `unique_id` suffix) automatically recover rotated randomized MACs via LAN IP correlation, learn `bssid -> ap_mac` mappings, provide direct BSSID/RSSI fallback, prevent false `Away` on standby, speed up `Away` when `not_home` + off home Wi-Fi, and corroborate walking/charging states.
4. Hostname fallback is strictly opt-in and never steals a MAC actively claimed by another person.
5. Existing standalone `person_tags` configurations without HA `person.*` states remain fully backward compatible.
6. `strings.json` and `translations/en.json` remain identical and pass hassfest rules.
7. `ruff`, `mypy`, and `pytest` pass cleanly with coverage >= 60%.

---

## 5. Edge Cases & Mitigations

- **Circular feedback loops**: WiFiSense filters out its own `platform == DOMAIN` entities whenever inspecting `person.*` `device_trackers`, and its `person.*` listener only triggers when filtered `device_trackers` membership changes.
- **Standby vs. Away**: Deep-sleep router dropouts hold last room when `mobile_app` reports `home`, home Wi-Fi, or charging; conversely, `mobile_app` `not_home` off home Wi-Fi transitions to `Away` immediately.
- **Multi-radio AP BSSID offsets**: Deco/mesh BSSIDs often differ from LAN AP MACs; WiFiSense learns exact `bssid -> ap_mac` mappings from live matched clients and uses a unique near-MAC heuristic fallback.
- **Non-English HA locales**: Companion App sensors are matched by canonical `unique_id` suffix first before falling back to `entity_id` suffixes.
- **Late-loading integrations**: `_async_update_data()` re-runs lightweight in-memory person sync so integrations loaded after WiFiSense self-heal automatically.
