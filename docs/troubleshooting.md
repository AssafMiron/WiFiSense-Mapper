# Troubleshooting & Calibration Guide

Use this guide to diagnose and resolve common setup, connection, calibration, and accuracy issues.

---

## 🔍 Quick Diagnostics: Enable Verbose Logs

To see detailed internal logs from WiFiSense Mapper, add the following to your Home Assistant `configuration.yaml` and restart Home Assistant:

```yaml
logger:
  default: info
  logs:
    custom_components.wifisense_mapper: debug
```

View live logs via **Settings → System → Logs** or search for `wifisense_mapper` in your HA log file.

---

## Common Issues & Solutions

### 1. "Cannot connect", Stale Deco IP, or Router Authentication Errors (TP-Link Deco)
* **Symptoms**:
  * Config flow reports `cannot_connect`, Core logs show `Cannot reach router` / `Connect call failed`, or Home Assistant displays a **Repair** alert under **Settings → System → Repairs**.
  * Presence, RF motion, RSSI, and device tracker entities report **`unavailable`** (instead of silently reporting `off` / `not_home` or `unknown`).
* **Causes & Fixes**:
  * **Router IP Changed (DHCP Lease Renewal)**:
    1. Check Core logs (**Settings → System → Logs**) for connection errors mentioning the router IP (e.g., `wifisense_mapper` or `tplink_deco`).
    2. Verify the main Deco's current IP address in the **TP-Link Deco app**.
    3. Update the IP in **Settings → Devices & Services** for both the companion **`tplink_deco`** integration (if used) and **WiFiSense Mapper → ⋮ → Reconfigure**.
    4. Configure a static **DHCP reservation** for the main Deco unit on your gateway/ISP router so the IP cannot change again.
  * **Incorrect Password**: Make sure you are using the Deco web admin password (used when browsing to the router IP), not your WiFi SSID network password or TP-Link Cloud password.
  * **Concurrent Logins**: Some Deco firmware versions only allow one active web session. If logged into the web UI in a browser, log out and retry.
* **Why entities show `unavailable` instead of `off`**:
  * When WiFiSense Mapper cannot poll your router (directly or via the companion `tplink_deco` / `unifi` integration), router-dependent entities switch to `unavailable` so you can immediately distinguish *"router unreachable"* from *"nobody is home"*. Areas with an online local ESP32 CSI node continue reporting degraded CSI-only presence.

### Home Assistant Repair Alerts Reference

WiFiSense Mapper automatically creates and clears alerts in **Settings → System → Repairs** for actionable issues:

| Repair Alert | Severity | Meaning & Fix |
|---|---|---|
| **Router unreachable** | Error | Direct connection to the router host failed. Verify the IP via **⋮ → Reconfigure** and set a DHCP reservation. |
| **Companion integration unreachable** | Error | `tplink_deco` or `unifi` is failing setup or all its trackers are `unavailable`/`unknown`. Fix the companion integration's host/credentials first. |
| **Router credentials missing** | Error | Direct Deco mode has no host or password saved. Open **⋮ → Reconfigure**. |
| **UniFi Network integration not loaded** | Error | Load/repair the official `unifi` integration or switch router source via **⋮ → Reconfigure**. |
| **AP/mesh node(s) not assigned to a room** | Warning | One or more APs have no HA Area. Assign them in **Configure → Access Points & Deco Hub Placements**. |
| **CSI sensing node(s) unavailable** | Warning | One or more ESP32 CSI nodes are offline. Stale motion states were cleared; check ESP32 power/WiFi. |
| **No Home Assistant Areas configured** | Warning | Create Areas in **Settings → Areas, Labels & Zones** and reload WiFiSense Mapper. |
| **Stale person MAC mapping(s) detected** | Warning | A manually tagged MAC in `person_tags` has not been seen while the linked `person.*` is home or tracked on another MAC/device. Update or remove the old tag in **Configure → Person Tag Mapping & Wearables**. |

---

### 2. CSI Nodes Not Discovered (ESPectre / TOMMY)
* **Symptom**: `coordinator.py` reports `Found 0 CSI node(s)`.
* **Causes & Fixes**:
  * **Entity Naming**: Ensure your ESPHome or MQTT nodes expose entities with names or unique IDs containing `motion_score`, `motion_detected`, `espectre`, or `csi`.
  * **Unassigned Areas**: Ensure the ESP32 devices are assigned to an **Area** in HA (*Settings → Devices & Services → ESPHome/MQTT → click Device → Assign Area*).
  * **Manual Override**: You can link any node manually using the service:
    ```yaml
    service: wifisense_mapper.link_node_to_area
    data:
      node_id: "my_esp32_device"
      area_id: "living_room"
    ```

---

### 3. Heatmaps Are Blank, Broken, or Not Loading
* **Symptom**: `image.*` entities show broken image icons or fail to load.
* **Causes & Fixes**:
  * **Pillow Requirement & Installation**:
    * **Home Assistant OS / Supervised / Container**: Home Assistant automatically installs Pillow when WiFiSense Mapper is loaded. If it failed to install during startup, restart Home Assistant.
    * **Home Assistant Core (Python venv)**: If running HA Core directly in a virtual environment, install Pillow manually:
      ```bash
      source /path/to/homeassistant/bin/activate
      pip install Pillow>=10.0.0
      ```
    * **Pure Python Fallback**: WiFiSense Mapper includes a zero-dependency pure-Python PNG encoder and baseline grid generator so heatmaps remain valid PNG images even without Pillow.
  * **Heatmap Disabled**: Verify in **Configure** that *Enable heatmap generation* is toggled ON.
  * **Warming-Up Floor**: Floors without telemetry show a clean neutral blueprint baseline grid until devices or CSI nodes transmit signals.

---

### 4. Deco Hub Nearby but Area Presence is "Away"
* **Symptom**: You are in a room (e.g. Office) with a Deco hub, but the presence sensor stays `Away`.
* **Causes & Fixes**:
  * **Hub Area Placement Not Configured**:
    1. Go to **Settings → Devices & Services → WiFiSense Mapper → Configure**.
    2. Select **Access Points & Deco Hub Placements**.
    3. Match your Deco hub's MAC address or name to the **Office** area in Home Assistant.
    4. Alternatively, assign the Deco device directly to the Area in Home Assistant (**Settings → Devices → TP-Link Deco → Area**). WiFiSense will automatically auto-link it.
  * **Client Roaming**: Check `devices_detail` attribute on the Presence sensor to see which AP your phone/laptop is currently connected to and its estimated distance.

---

### 5. Roborock / Vacuum Room Alignment
* **Symptom**: How to align Roborock vacuum rooms with WiFiSense areas.
* **Guide**:
  1. Ensure your vacuum integration (Roborock / Valetudo / Dreame) is loaded in Home Assistant.
  2. Open **Settings → Devices & Services → WiFiSense Mapper → Configure**.
  3. Select **Vacuum Room Alignment (Roborock / Valetudo)**.
  4. Match each vacuum room segment (e.g., "Office", "Kitchen") to your Home Assistant Area.
  5. Room boundaries and cleaning zones will be used to validate spatial anomalies and occupancy.

---

### 6. Frequent False Anomaly Alerts (`binary_sensor.*_object_anomaly`)
* **Symptom**: Anomaly sensor frequently turns `on` when nothing in the room has changed.
* **Causes & Fixes**:
  * **Baseline Not Warmed Up**: The statistical learner needs 48 hours to 7 days to learn daily ambient variance. Check the `baseline_warmed_up` attribute on the sensor.
  * **Threshold Too Low**: Open **Configure** and raise the **Anomaly Threshold** from `3.0` to `4.0` or `5.0`.
  * **WiFi Channel Switching**: If your router frequently auto-switches channels, signal baselines shift. Lock your 2.4 GHz and 5 GHz channels to fixed frequencies in your router settings.
  * **Resetting Baseline**: If you recently rearranged furniture, reset the baseline:
    ```yaml
    service: wifisense_mapper.learn_baseline
    data:
      floor_id: ground_floor
    ```

---

### 5. Inaccurate Room Tracking for Devices
* **Symptom**: Phone is reported in the bedroom while you are in the kitchen.
* **Causes & Fixes**:
  * **Mesh Roaming Delay**: Phones often stay connected to a distant AP until the signal drops below a roaming threshold (-70 to -75 dBm). This is standard WiFi client roaming behavior.
  * **Device Standby / Deep Sleep**: iPhones and Android devices turn off active WiFi polling in standby to save battery. Location updates when the screen wakes or background data syncs.
  * **Access Point Area Alignment**: Ensure each mesh AP device in HA is assigned to its exact physical room Area in Home Assistant.

---

### 7. Randomized (Private) Wi-Fi MAC Addresses & Phone Replacements
* **Symptom**: A tracked person stays `Away` (`0.00, 0.00`, `Distance: unknown`) after replacing a phone, reconnecting to Wi-Fi, or rotating a private MAC address.
* **Why it happens**: Modern iOS and Android devices generate locally administered (randomized) Wi-Fi MAC addresses (second hex digit is `2`, `6`, `A`, or `E`, e.g., `8e:xx:xx:xx:xx:xx`). Static MAC tags become stale when the device rotates its address or is replaced.
* **How WiFiSense handles it automatically**:
  * **HA Person Auto-Sync** (`auto_sync_ha_persons`, enabled by default) watches Home Assistant `person.*` entities, respects non-WiFiSense trackers for home/away authority, and automatically adopts new router `device_tracker.*` MACs whenever you update a person's trackers in HA — without losing entity history.
  * **HA Companion App Fusion (iOS & Android)** (`use_companion_app_sensors`, enabled by default) uses AP `wifi_bssid` as a MAC-independent path on both iOS and Android (plus LAN IP and RSSI on Android). Learned `bssid → ap_mac` mappings persist across restarts. When a rotated randomized MAC joins the same AP reported by `wifi_bssid`, AP transition correlation can adopt it automatically if unambiguous.
  * **Private BLE Device / Bermuda Room Fusion** (`use_ble_trackers`, enabled by default) uses linked HA BLE room and distance sensors (such as Apple IRK-based `private_ble_device` + Bermuda) for cryptographically stable, MAC-independent room tracking.
  * **Opt-in Hostname Fallback** (`allow_hostname_fallback`) can optionally re-bind a newly seen randomized MAC when it shares the same known device hostname.
* **Fixed vs. Rotating Private Wi-Fi Addresses**:
  * **Fixed** per-SSID randomized MACs (default on Android and iOS 18+ *Fixed*) stay stable on your home Wi-Fi and work normally — WiFiSense no longer emits warning logs just for the locally administered bit.
  * If a device **rotates** its Wi-Fi MAC periodically, either link the **HA Companion App** / **Private BLE Device** to the `person.*` entity, or switch your home SSID to **Fixed / Phone MAC**:
    * **iOS / iPadOS**: **Settings → Wi-Fi → (i) next to your home SSID → Private Wi-Fi Address → Fixed** (or **Off**).
    * **Android / Samsung Galaxy**: **Settings → Connections → Wi-Fi → gear icon next to your home SSID → View more → MAC address type → Phone MAC**.
    * **Pixel / Stock Android**: **Settings → Network & internet → Internet → gear icon next to your home SSID → Privacy → Use device MAC**.

---

### 8. Vacuum Map Calibration Error: "Singular Matrix / Collinear Points"
* **Symptom**: Calling `calibrate_vacuum_map` logs an error about collinear points.
* **Fix**: Provide at least 3 points that form a **triangle** across the floorplan. Do NOT place all 3 calibration points along the same straight wall or hallway line.

---

## 🛠️ Calibration Guide

### ESP32 CSI Node Placement Best Practices
* **Height**: Place nodes at **chest height (~1.0–1.2 m)** for optimal human body reflection.
* **Density**: 1–2 nodes per room is ideal.
* **Avoid Shielding**: Do not place nodes directly behind metal appliances, TVs, or inside metal enclosures.
* **Frequency Bands**:
  * **2.4 GHz**: Longer range, penetrates walls better, covers wider rooms.
  * **5 GHz**: Higher resolution Doppler sensing, more confined to a single room.

### Step-by-Step Vacuum Map Alignment
To overlay WiFiSense heatmaps onto robot vacuum maps:
1. Run your vacuum (Roborock, Valetudo, Dreame) so a full map is loaded.
2. Pick 3 distinct landmarks visible in both the vacuum map and your HA floorplan (e.g. 3 room corners).
3. Find the pixel coordinates $(X, Y)$ in the vacuum map image.
4. Estimate the grid coordinates (col, row) on the 0.5 m WiFi grid.
5. Execute the calibration service:
   ```yaml
   service: wifisense_mapper.calibrate_vacuum_map
   data:
     floor_id: ground_floor
     calibration_points:
       - {vac_px: 120, vac_py: 80, grid_col: 4, grid_row: 3}
       - {vac_px: 300, vac_py: 80, grid_col: 10, grid_row: 3}
       - {vac_px: 120, vac_py: 250, grid_col: 4, grid_row: 8}
   ```
6. Check your HA logs: a residual value `< 1.0` confirms excellent spatial alignment.
