# UX Spec — Randomized MAC Support & HA Person Sync

## 1. Options Flow (`person_tracking` step)

Path: **Settings → Devices & Services → WiFiSense Mapper → Configure → Person Tag Mapping & Wearables**

### Form Fields
1. **`auto_sync_ha_persons`** (`bool`, default `True`) — *Automatically sync Home Assistant person entities with Wi-Fi or Companion App trackers*
2. **`use_companion_app_sensors`** (`bool`, default `True`) — *Use HA Companion App (`mobile_app`) Wi-Fi & activity sensors*
3. **`allow_hostname_fallback`** (`bool`, default `False`) — *Allow opt-in hostname matching for rotated randomized MACs*
4. **`stale_mac_threshold_hours`** (`int`, 1–168, default `24`) — *Stale MAC warning threshold (hours)*
5. **`excluded_persons`** (multi-select dropdown of HA `person.*` entities) — *Exclude specific HA person entities from auto-sync*
6. **Manual client → person mappings** (existing dropdowns per discovered Wi-Fi client) — appends ` ⚠️ [Randomized MAC]` to the display label for any locally administered MAC.

### Description Placeholders
- `{client_legend}` & `{client_count}` — retained for backward compatibility.
- `{sync_summary}` — live markdown summary of synced persons showing active MAC, resolution source (`ha_person_sync`, `manual_tag`, `companion_ip_match`, `hostname_fallback`, `companion_direct`), `⚠️ Randomized MAC` badge when applicable, and discovered Companion App indicators (`IP`, `BSSID`, `RSSI`, `Activity`, `Charging`).
- `{randomized_warning}` — non-blocking advisory text shown whenever one or more synced/mapped MACs are locally administered, recommending setting **Phone/Device MAC** for the home SSID on iOS/Android.

---

## 2. Repair Issue (`stale_person_mac`)

- **Severity**: `WARNING` (non-fixable, entry-scoped, auto-cleared when resolved).
- **Title**: `{count} stale person MAC mapping(s) detected`
- **Description**: Lists each stale manual mapping (old MAC vs. new detected MAC/tracker), explains that phone replacements or MAC randomization can cause stale entries, and points to **Configure → Person Tag Mapping & Wearables**.
- **Hassfest rule**: No single quotes wrapping `{placeholder}` tokens.

---

## 3. Entity Attributes

Person sensors (`Location`, `Activity`, `Coordinates`, `Distance`) and `WifiSenseDeviceTracker` expose:
- `mac`: active resolved MAC address
- `known_macs`: all static, synced, and recovered MAC addresses
- `is_randomized_mac`: `bool`
- `mac_resolution_source`: active resolution tier
- `synced_device_trackers`: attached HA `device_tracker.*` entity IDs (excluding WiFiSense)
- `companion_app_linked`: `bool`
- `companion_indicators`: filtered dict of live Companion App sensor values

---

## 4. Troubleshooting Guide Copy

Add a dedicated section in `docs/troubleshooting.md` covering:
- Why randomized (private) Wi-Fi MAC addresses break static MAC presence tracking.
- How WiFiSense automatically handles phone swaps and rotated MACs via HA Person Sync and Companion App sensors.
- Exact steps to disable per-SSID randomization on **iOS** (*Private Wi-Fi Address*) and **Android / Samsung** (*MAC address type: Phone MAC*).
- Reference entry for `stale_person_mac` in the Repair Alerts table.
