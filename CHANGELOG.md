# Changelog

All notable changes to the **WiFiSense Mapper** integration will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [0.4.0] - 2026-12-29

### Added
- **Home Assistant Assist LLM & MCP Server API (PR #22)**:
  - Added `llm.py` (`homeassistant.helpers.llm`) registering the `WiFiSense Mapper` LLM API (`id="wifisense_mapper"`) wrapping the four coordinator query builders (`get_floor_snapshot`, `get_person_locations`, `get_coverage_report`, `get_rf_sensing_status`) so HA Assist conversation agents and Home Assistant's built-in MCP Server get structured indoor location, floor snapshot, mesh coverage, and RF sensing tools out of the box.
  - Added the HA 2026+ Assist platform hook (`async_get_tools`) contributing domain-prefixed tools (`wifisense_mapper__*`) and dynamic available `floor_id` context automatically to the default Assist API without warning logs.
  - Used portable `vol.Schema` definitions with plain `str`/`bool` types for clean OpenAPI serialization across both `probatio.to_openapi` (HA 2026+) and `voluptuous_openapi` (HA 2024–2025), and wired clean multi-entry register/unregister lifecycle in `__init__.py`.
- **Structured Query Actions & WebSocket API (PR #21)**:
  - Added `SupportsResponse.ONLY` query actions (`wifisense_mapper.get_floor_snapshot`, `wifisense_mapper.get_person_locations`, `wifisense_mapper.get_coverage_report`, `wifisense_mapper.get_rf_sensing_status`) backed by reusable coordinator query builders.
  - Upgraded `wifisense_mapper.export_map` to `SupportsResponse.OPTIONAL` with `save_to_www`, `include_base64`, and `entry_id` options while preserving backward-compatible fire-and-forget `/config/www/` exports.
  - Added native Home Assistant WebSocket API commands (`wifisense_mapper/get_floor_snapshot`, `wifisense_mapper/subscribe_floor` with immediate initial snapshot and live push on every coordinator update, `wifisense_mapper/get_person_locations`, `wifisense_mapper/get_coverage_report`, `wifisense_mapper/get_rf_sensing_status`) and added `websocket_api` to `manifest.json` dependencies.
  - Updated `services.yaml`, `docs/configuration.md`, and added `tests/test_services_and_websocket.py`.
- **MAC-Independent Person Tracking (PR #20)**:
  - Persisted learned AP radio BSSID mappings (`wifi_bssid → ap_mac`) and per-person `known_macs` across restarts in Home Assistant storage (`wifisense_mapper.person_sync`).
  - Strengthened iOS & Android Companion App support with `wifi_bssid` and `wifi_ssid` handling alongside Deco BSSID lookups and enriched diagnostics.
  - Fused Home Assistant `person.*` home/away authority with Private BLE Device, Bermuda, and iBeacon room/distance sensors (`use_ble_trackers`, default `true`), exposing `ble_room_linked` and `ble_indicators` entity attributes and diagnostics.
  - Added automatic AP transition MAC recovery (`ap_transition_match`) when a rotated randomized MAC joins the AP reported by `wifi_bssid`.

### Fixed
- **CI Test Teardown for WebSocket Suite (PR #21)**:
  - Upgraded `.github/workflows/validate.yml` (`lint`, `typecheck`, `test`) to Python 3.14 so CI tests run against current Home Assistant 2026 and `pytest-homeassistant-custom-component` (which handles `pycares`'s `_run_safe_shutdown_loop` daemon thread in `verify_cleanup`).
  - Explicitly closed the WebSocket test client and drained tasks in `tests/test_services_and_websocket.py`, and added `not_found` coverage across all WebSocket commands.

### Improved
- **Calmer Randomized / LAA MAC Notices (PR #20)**:
  - Fixed per-SSID private (randomized) MACs now show calm informational notices instead of warning logs unless a tracked MAC actually becomes stale or rotates without live Companion App / BLE coverage.
  - Updated `docs/configuration.md`, `docs/entities.md`, `docs/troubleshooting.md`, and expanded `tests/test_randomized_mac_and_person_sync.py`.

---

## [0.3.1] - 2026-12-27

### Added
- **Randomized (Private) Wi-Fi MAC Support, HA Person Auto-Sync & Companion App Fusion (Fixes #18)**:
  - Added `RouterClient.is_randomized_mac()` detecting IEEE 802 locally administered unicast addresses (second hex digit `2`, `6`, `a`, or `e`).
  - Added `person_sync.py` to automatically discover and sync all Home Assistant `person.*` entities that have a Wi-Fi/router or `mobile_app` Companion App tracker (`auto_sync_ha_persons`, default `true`, with `excluded_persons` opt-out).
  - Added loop-safe `person.*` membership change listener reacting **only** when non-WiFiSense `device_trackers` membership changes, so phone replacements update the active MAC, fast-path listeners, and RF exclusions live without circular feedback loops.
  - Added lossless person-first identity migration (`person.<slug>` entity `unique_id`s and device registry identifiers) preserving existing entity IDs and recorder history across device swaps.
  - Added HA Companion App (`mobile_app`) indicator discovery by `device_id` and locale-independent `unique_id` suffix matching (`wifi_ip`, `wifi_bssid`, `wifi_ssid`, `wifi_rssi`, `wifi_frequency`, `detected_activity`, `is_charging`, `interactive`) for automatic IP→MAC recovery, learned `bssid -> ap_mac` mapping + direct AP/RSSI fallback, standby vs. immediate `Away` disambiguation, and activity/charging corroboration.
  - Added opt-in hostname fallback (`allow_hostname_fallback`, default `false`) for newly rotated randomized MACs and excluded randomized MACs from automatic stationary IoT RF sensing classification.
  - Added `stale_person_mac` HA Repair warning (`stale_mac_threshold_hours`, default `24h`), randomized MAC warnings and live sync summary in the Person Tracking Options Flow, `person_sync_summary` in Diagnostics, enriched person entity attributes, and iOS/Android troubleshooting guidance.
- **Home Assistant Repair Issues & Actionable Error Reporting (Fixes #16)**:
  - Added centralized `issues.py` helper managing entry-scoped HA Repair issues (`Settings → System → Repairs`) that automatically create on failure and clear on recovery (and on entry removal).
  - Surfaces clear, actionable alerts and logs for: unreachable direct router (`router_unreachable`), unreachable companion integration such as `tplink_deco` or `unifi` (`companion_integration_unreachable`), missing router credentials (`router_missing_credentials`), unloaded UniFi integration (`unifi_integration_not_loaded`), unassigned AP/mesh nodes (`unassigned_aps`), offline CSI nodes (`csi_nodes_unavailable`), and missing HA Areas (`no_areas_configured`).
- **Config Flow Reconfigure Support**:
  - Added `async_step_reconfigure` (`⋮ → Reconfigure`) so users can update router type, IP/hostname, or credentials after a DHCP IP change without deleting and re-adding the integration.
- **Expanded Diagnostics & Health Reporting**:
  - Added `router_type`, `router_host`, `router_mode`, `router_available`, `router_last_error`, `router_consecutive_failures`, `unassigned_aps`, `unavailable_csi_nodes`, and `active_issues` to Diagnostics downloads and the Troubleshooting UI step.

### Fixed
- **Silent Router/Deco Outage Masking (#16)**:
  - Detected companion `tplink_deco` and `unifi` outages when all tracker entities are `unavailable`/`unknown` or the companion config entry is in `SETUP_RETRY`/`SETUP_ERROR`, and skipped emitting bogus client records for unavailable trackers.
  - Fixed direct Deco API client silently swallowing exceptions when all internal requests failed; now re-raises so coordinator transitions immediately to outage mode.
  - Marked router-dependent entities (`PresenceBinarySensor` when no local CSI node is online, `WiFiSenseRFMotionBinarySensor`, `WiFiSenseUnidentifiedPresenceBinarySensor`, `WifiClientCountSensor`, `RSSISignalSensor`, `AreaRFDisturbanceSensor`, person tracking sensors, and `WifiSenseDeviceTracker`) as `unavailable` instead of silently reporting `off`/`not_home`/`unknown` during router outages.
  - Added transition-based logging (`ERROR` on first failure, `WARNING` every 30th repeated failure, `INFO` on recovery) to keep logs clear and actionable without flooding.
- **CSI, Vacuum, Heatmap & Storage Observability**:
  - Cleared stale CSI motion/score values when source entities become `unavailable`/`unknown` and marked `CSIMotionScoreSensor` (and all-offline `CSIMotionBinarySensor`) as `unavailable`.
  - Logged non-numeric CSI motion scores, missing configured vacuum/person entities, first-time vacuum map fetch failures, heatmap render failures, fast-path update errors, and HA storage persistence errors.
  - Passed configured `vacuum_entities` into coordinator startup discovery.
- **UniFi Bridge Fixes**:
  - Fixed `UniFiClient` missing auto-connect in `async_get_clients()` and replaced deprecated `hass.helpers` registry calls with `entity_registry.async_get` / `device_registry.async_get`.
- **Troubleshooting Menu Fix**:
  - Restored `deco_anchors` to the menu returned after submitting the Troubleshooting step.

---

## [0.3.0] - 2026-10-01

### Added
- **Device-Free RF Motion & Disturbance Sensing**:
  - Implemented non-invasive human presence & walking detection using Deco mesh wireless backhaul and stationary Wi-Fi IoT device links without requiring dedicated ESP32 hardware.
  - Automatic classification of stationary Wi-Fi client anchors (zero-roaming, continuous uptime).
  - Rolling baseline variance tracker and anomaly detection engine with adjustable sensitivity.
  - New Home Assistant entities: `binary_sensor.<area>_rf_motion` and `sensor.<area>_rf_disturbance_score`.
  - Real-time RF link perturbation visualization layer on 2D floorplans.
- **Unidentified Presence Detection & RF Proximity Cross-Checking**:
  - Implemented `RFCrossCheckEngine` to cross-reference RF motion disturbances with known/identified wearable & phone tracking coordinates.
  - New Home Assistant binary sensor: `binary_sensor.<area>_unidentified_presence` alerting on presence when motion occurs without any recognized client or person in the area.
  - Enriched existing `binary_sensor.presence_<area>` entities with presence triage attributes (`occupant_type`, `unidentified_motion`, `verified_occupants`, `unidentified_count`, `rf_corroborated_occupant`).
  - Spatial ray-bounding box wall bleed suppression (`rf_wall_bleed_suppression`) to prevent backhaul links crossing adjacent room boundaries from generating false room alerts.
  - Configurable coincidence window (`rf_coincidence_window_sec`) and proximity radius (`rf_proximity_threshold_m`) in Options Flow.
- **Adaptive Polling & Stationary Device Selection**:
  - Added temporary polling burst acceleration (5s interval) during active RF disturbance events with seamless recovery to background polling interval (60s).
  - Added manual stationary device selector in Options Flow allowing users to explicitly designate or override stationary IoT anchors.

## [0.2.7] - 2026-09-28

### Fixed
- **Fast Event Feedback Loop & Database Bloat Prevention**:
  - Filtered out WiFiSense's own `device_tracker` entities and `person.*` entities from the Fast Event Push listener to eliminate recursive state change feedback loops.
  - Implemented deduplication and state change validation to prevent redundant coordinator updates and recorder database bloat.
- **Fast-Path Optimization & Normalization**:
  - Pre-cached floor lookups for area coverage sensors, reducing repeated registry queries.
  - Normalized AP MAC addresses across fast-path telemetry ingestion and localization engine.
  - Cached person tracker state objects for efficient fast-path resolution.
- **PersonTracker State & Presence Detection**:
  - Fixed `AttributeError: 'PersonTracker' object has no attribute 'state'` in `binary_sensor.py` and `engine/localization.py`.
  - Added `state`, `is_home`, and `current_area_id` properties to `PersonTracker` and `PersonTrackingState` ensuring robust room-level presence updates.

### Improved
- **Deco Spatial Anchors Placement UX**:
  - Replaced raw MAC schema keys in Deco anchors step with user-friendly labels including router name and area.
  - Auto-populated assigned Home Assistant area in the Deco anchors placement dropdown.
  - Provided visual indicators in Area selection for vacuum-analyzed rooms (`[🧹 Vacuum: ...]`) and floors.
  - Simplified menu and dialog copy for non-technical users in `strings.json` and `translations/en.json`.

---

## [0.2.6] - 2026-09-27

### Added
- **Dual-Interval Engine Architecture**:
  - Implemented fast-path event push subscribing via `async_track_state_change_event` to HA client and AP state changes for immediate 250ms debounced spatial updates.
  - Retained 60s slow-path polling cycle for background mesh topology reconciliation and fetching updated vacuum map images.
- **Semantic Roborock Map Parser**:
  - Added `vacuum_map_parser.py` supporting Roborock S8 MaxV map images and semantic segments.
  - Implemented 2D Bresenham raycasting for obstacle and wall penetration path loss calculations (3.5 dB/wall).
  - Automatically identifies furniture micro-zones (sofas, desks, beds, dining tables, dock stations).
- **Constrained Multi-AP Vector Localization**:
  - Replaced MAC-byte angle hashing with vector-based AP triangulation and wall attenuation path loss.
  - Clamps client coordinates to walkable floor areas and snaps stationary clients to furniture micro-zones.
  - Added real-time speed calculation ($m/s$) and activity state classification (`stationary`, `pacing`, `moving`).
- **Deco Spatial Anchors in Options Flow**:
  - Added UI configuration steps in `WiFiSenseOptionsFlow` to place mesh units at known $(x, y)$ coordinates.
  - Added user toggle for Fast Event Push.

---

## [0.2.5] - 2026-09-18

### Added
- **Physical Distance Sensor**:
  - Added physical distance estimation sensor (`sensor.wifisense_mapper_<client>_distance`) based on WiFi signal path loss and attenuation models.
- **Mesh Coverage Optimization**:
  - Enhanced multi-AP mesh coverage calculations and dead zone detection.

### Fixed
- **Device Registry & Entity Minimization**:
  - Minimized device proliferation and deduplicated entities across binary sensors, sensors, and device trackers.
  - Improved device grouping and proper linkage with Home Assistant area and floor registries.
- **Deco Telemetry & Localization**:
  - Refined Deco client data normalization and AP association tracking.
  - Enhanced localization stability and active tracking resolution.

---

## [0.2.4] - 2026-09-02

### Fixed
- **Entity Naming & HA Best Practices**:
  - Deduplicated friendly names for entities where `has_entity_name = True` across image, binary sensor, and sensor platforms to prevent stuttering names in Home Assistant UI (e.g., avoiding "Ground Floor Heatmap Ground Floor Heatmap").
- **Deco AP & Client Attribution**:
  - Supported AP nickname-to-MAC resolution when Deco reports AP names as node nicknames (e.g., "office", "bedroom") instead of MAC addresses.
  - Added support for Deco string dBm, bar levels (1–4 bars converted to dBm), and multi-band RSSI dictionary formats.
  - Added strict MAC format validation in `RouterClient.normalize_mac` to prevent room names and nicknames from being treated as valid MACs.
- **Area Matching & Auto-Discovery**:
  - Guarded AP auto-matching against generic node names (e.g., "Main Deco", "Deco X60", "Living Room Deco") and misaligned parent integration areas.
- **Person Tracker Standby Telemetry**:
  - Resolved room tracking and active states when client AP is known even if RSSI is null or unmeasured.

---

## [0.2.3] - 2026-09-01

### Added
- **Deco Home Assistant Entity Bridge Mode**:
  - Automatically bridges through Home Assistant's `tplink_deco` device trackers and Device Registry to eliminate single-session admin web lockout and `{}` empty response errors.
  - Harvests connected clients, signal levels, and Deco node MAC associations without creating conflicting web sessions.
  - 1-Click zero-credentials setup when Deco is detected in Home Assistant.
- **Multi-AP Spatial Coverage & Overlays**:
  - Added `SpatialGrid.compute_multi_ap_coverage` computing dead zones (0.0), single AP coverage (1.0), and cross-covered overlap zones (2.0).
  - New `LAYER_COVERAGE` heatmap layer exposing `image.wifisense_mapper_<floor>_coverage` image entities for every floor.
  - Automatic rendering of room labels and Deco AP markers (`📶 Deco Name`) directly on floor heatmaps.
- **HA Device Registry Area Synchronization**:
  - Added `async_sync_device_area` to automatically update unassigned Deco devices in Home Assistant's native Device Registry with mapped areas.
  - Added `overwrite_ha_device_areas` toggle in Options Flow (`ap_mapping`).

### Fixed
- **Auto-Matcher Room Name Prioritization**:
  - Resolved latent mismatch bug by prioritizing device names (e.g. "Bedroom Deco" matching "bedroom" area with score $\ge 0.7$) over default parent integration areas (like "office").
- **Person Localization Standby & Coarse Positioning**:
  - Prevented person trackers from defaulting to `"Unknown Room"` during initial idle state.
  - Added coarse AP centering with confidence halo when exact dBm signal is unavailable.

---

## [0.2.2] - 2026-08-31

### Fixed
- **Options Flow Translation & Formatting**:
  - Provided missing formatjs translation placeholders (`ap_legend`, `seg_legend`, `client_legend`, `ap_count`, `segment_count`, `client_count`) across Options Flow steps to resolve `[formatjs Error: MISSING_VALUE]`.
  - Replaced dummy input textboxes (`info_no_vac`, `info_no_clients`, `info_no_aps`) with clean descriptive summaries.
- **Person WiFi Tracker Pipeline**:
  - Instantiated `WifiSenseDeviceTracker` entities directly from `person_tags` and `tracked_client_macs` at setup time, ensuring person trackers exist immediately before live router client telemetry arrives.
  - Enhanced client discovery in Options Flow across HA `device_tracker` entities and device registry devices.
- **Deco AP Naming & Telemetry Seeding**:
  - Expanded Deco node friendly name extraction across `custom_nickname`, `nickname`, `alias`, `room`, `location`, `device_name`, `model_name`, and `hardware_ver`.
  - Auto-seeded `self.ap_stats` from `node_area_map` during coordinator initialize and updates, activating room presence sensors, `area_ap_map`, and AP RSSI sensors immediately.
  - Elevated Deco client fetch errors from silent debug logs to warnings.
- **Sensors**:
  - Returned `0.0` default for `AnomalyScoreSensor.native_value` when idle to prevent `Unknown` state in UI.
  - Added `presence_entity_id` fallback when evaluating CSI motion states.
  - Fixed `matched_device` initialization in `registry_helpers.py` to prevent `UnboundLocalError`.

---

## [0.2.1] - 2026-08-31

### Fixed
- **Deco Client Telemetry & Persona Detection ([#6](https://github.com/AssafMiron/WiFiSense-Mapper/issues/6))**:
  - Replaced brittle `get_status()` with direct per-node `admin/client?form=client_list` requests (`{"device_mac": node_mac}`), bypassing `admin/wireless?form=wlan` errors on Deco X60 and ensuring client enumeration.
  - Added extraction of nested `signal_level` (`band5`, `band2_4`, `band6`) for client RSSI.
  - Added base64 string decoding for node `nickname`, `custom_nickname`, and client `name`.
  - Maintained per-node client AP association (`ap_mac`) for accurate presence localization.
- **Access Point Naming & Options Flow UX**:
  - Cross-referenced MAC addresses with Home Assistant's `device_registry` to retrieve user-configured friendly names (e.g., "Kitchen Deco", "Office Deco").
  - Displayed friendly names directly as the dropdown labels in Options Flow.
- **Robot Vacuum Room Segments**:
  - Expanded segment discovery to scan `vacuum.*` domain entities in addition to `image.*` and `camera.*` entities across multiple attribute schemas (`rooms`, `room_list`, `segments`, `map_rooms`, etc.).
- **Home Assistant Deprecations**:
  - Replaced deprecated `location_name` property override on `TrackerEntity` with `@property def state` in `device_tracker.py`.
  - Updated device registry iteration to avoid deprecation warnings in HA 2024+.

---

## [0.2.0] - 2026-08-31

### Added
- **Indoor Person Localization & Wearables Tracking**:
  - Added real-time person tracking binding discovered WiFi client MACs (smartwatches, smartphones, ESP32 tags) to Home Assistant `person.*` entities in Options Flow.
  - Implemented 2D Constant-Velocity Kalman filtering (`KalmanFilter2D`) to smooth RSSI telemetry and eliminate room boundary ping-pong / jitter.
  - Implemented multi-floor feasibility guards (`FloorTransitionGuard`) preventing spurious multi-floor ceiling bleed jumps.
  - Added micro-zone and furniture proximity detection (`MicroZone`) for sub-room localization (e.g., *"At Desk"*, *"On Couch"*).
  - Added real-time physical activity classification (`ActivityClassifier`): `Stationary / Sitting`, `Walking / Moving`, `Room Transitioning`, and `Away`.
- **Entities & Dashboard Visualizations**:
  - Added `sensor.wifisense_<person>_location` exposing current room / transition name with confidence, dwell time, and speed attributes.
  - Added `sensor.wifisense_<person>_activity` for automation triggers and presence telemetry.
  - Added `sensor.wifisense_<person>_coordinates` with normalized `x_pct` and `y_pct` coordinates (0–100%) for Lovelace `picture-elements` card overlays.
  - Upgraded `WifiSenseDeviceTracker` to integrate filtered indoor person location and coordinates attributes.
- **Unit & Integration Tests**:
  - Added comprehensive test suites in `tests/test_localization.py` and `tests/test_person_tracking.py`.

---

## [0.1.1] - 2026-08-30

### Fixed
- **Deco Client Data Parsing ([#3](https://github.com/AssafMiron/WiFiSense-Mapper/issues/3))**:
  - Fixed client list parsing by iterating over `status.devices` instead of the non-existent `status.clients` property on `tplinkrouterc6u` `Status` dataclasses.
  - Corrected per-client attribute accesses (`device.macaddr`, `device.ipaddr`, `device.hostname`, `device.signal`, `device.frequency`).
  - Fixed AP stats collection to query `admin/device?form=device_list` via `get_firmware()` to properly populate Deco mesh nodes and calculate per-node client counts.
  - Resolved username dropping in `DecoClient` by passing the configured username and `verify_ssl=False` to `TPLinkDecoClient`.
  - Added AP node MAC resolution from custom/model names so client AP association matches coordinator spatial stats.
- **Options Flow & Compatibility**:
  - Removed deprecated `config_entry` assignment in OptionsFlow.
  - Added fallback pure-Python PNG encoder and baseline grid for empty floors.

### Added
- **Options Flow Enhancement**:
  - Added Options Flow UI for Deco hub placement and Roborock room alignment.
  - Added auto-linking of Deco hubs to HA areas with RSSI distance analysis.
- **Unit Tests**:
  - Added dedicated unit test suite in `tests/test_deco.py` covering `tplinkrouterc6u` dataclass integration, field mappings, AP stats computation, and connection error handling.
- **Version Tracking**:
  - Added `VERSION` constant in `const.py` aligned with `manifest.json`.

---

## [0.1.0] - 2026-08-29

### Added
- Initial release of **WiFiSense Mapper** on HACS.
- Router client integrations for TP-Link Deco and UniFi.
- CSI motion and presence sensing integration with ESPectre / TOMMY.
- 2D grid spatial interpolation engine and multi-layer heatmap generator.
- Robot vacuum map scale alignment and coordinate transformation.
- Floor & Area registry linking and sensor/image platforms.
