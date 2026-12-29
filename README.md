<div align="center">

<img src="custom_components/wifisense_mapper/brand/icon.png" width="128" alt="WiFiSense Mapper Logo" />

# WiFiSense Mapper

**Custom Home Assistant integration for WiFi-based room mapping, signal heatmaps, and object/furniture anomaly detection.**

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=AssafMiron&repository=WiFiSense-Mapper&category=integration)
[![HACS](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://hacs.xyz)
[![Documentation](https://img.shields.io/badge/Documentation-WiFiSense%20Mapper-blue.svg)](https://github.com/AssafMiron/WiFiSense-Mapper#readme)
[![HA version](https://img.shields.io/badge/Home%20Assistant-2024.1%2B-blue)](https://www.home-assistant.io)
[![License](https://img.shields.io/badge/License-MIT-green)](LICENSE)

</div>


WiFiSense Mapper is a **glue layer** — it fuses telemetry from your mesh router, ESP32 CSI sensing nodes, existing Home Assistant Floors & Areas, and optional robot vacuum maps into interactive 2D heatmaps, spatial anomaly detection, and rough room-level device tracking. It does **not** replace ESPectre, TOMMY, your router integration, or Zircon3D/Floorplan. It makes them work together.

---

## Features

| Feature | Description |
|---------|-------------|
| **Device-Free RF Motion Sensing** | Detects people walking in a room even without phones by monitoring signal perturbations on Deco wireless backhaul and stationary Wi-Fi IoT links. |
| **Auto-Discovery & 1-Click Setup** | Auto-detects configured TP-Link Deco & UniFi integrations in HA for zero-credential onboarding. |
| **Router Telemetry** | Connects to TP-Link Deco (local API) or bridges via existing UniFi integrations. |
| **ESP32 CSI Sensing** | Auto-discovers ESPectre and TOMMY nodes via ESPHome or MQTT for subcarrier-level motion. |
| **HA-Native Setup** | Automatically maps to your existing Home Assistant Floors and Areas registries. |
| **2D Floor Heatmaps** | Generates 5 visual layers (Signal, Variance, Motion, Anomaly, and RF Link rays) as PNG image entities. |
| **Deco Spatial Anchors & Vacuum Fusion** | Configure physical router coordinates on floorplans with automatic Roborock/Valetudo room centroid alignment. |
| **Smart Anomaly Detection** | Learns baseline room signal patterns to detect when furniture or large objects are moved. |
| **Person & Room-Level Tracking** | Maps WiFi devices/wearables to HA Person entities with real-time room location, activity states, confidence, and dwell times. |
| **Interactive Options Flow** | Comprehensive 6-section UI menu for adjusting sensitivities, AP areas, anchors, person tags, and live diagnostics. |
| **Query Actions, WebSocket & LLM/MCP API** | `SupportsResponse` query services, live floor snapshot WebSocket subscriptions, and `homeassistant.helpers.llm` tools for HA Assist and MCP Server. |
| **HACS Ready** | Full UI configuration flow, options flow, and custom services. |

---

## What This Is Not

- ❌ A replacement for [ESPectre](https://github.com/francescopace/espectre) or TOMMY firmware
- ❌ A router management UI
- ❌ A camera or computer-vision system (100% privacy-friendly RF sensing)
- ❌ A centimeter-precise GPS tracking system
- ✅ The spatial context layer between your existing Home Assistant devices

---

## Requirements

- **Home Assistant** 2024.1 or newer
- **At least one telemetry source:**
  - **TP-Link Deco Mesh router** (supports device-free RF motion detection, wireless backhaul tracking, & client presence)
  - **ESP32 CSI nodes** running ESPectre or TOMMY (for subcarrier physical-layer CSI motion)
  - **UniFi Network** (bridges via HA UniFi integration)
- **Recommended:**
  - Floors and Areas configured in Home Assistant (**Settings → Areas & Zones**)
- **Optional:**
  - Robot vacuum with map camera/image entity (Roborock, Valetudo, Dreame)

---

## Installation & Setup

```mermaid
flowchart LR
    Install["1. Install via HACS"] --> Restart["2. Restart HA"]
    Restart --> Add["3. Add Integration"]
    Add --> Config["4. Auto-Detect Router & 1-Click Setup"]
    Config --> Ready["5. Ready! Entities Auto-Created"]
```

### 1. Install via HACS (Recommended)
1. In HACS, navigate to **Integrations** → **⋮** (top right) → **Custom repositories**.
2. Add `https://github.com/assafmiron/WiFiSense-Mapper` with category **Integration**.
3. Search for **WiFiSense Mapper** and click **Download**.
4. Restart Home Assistant.

### Manual Installation
Alternatively, copy the `custom_components/wifisense_mapper/` directory into your Home Assistant `/config/custom_components/` folder and restart Home Assistant:
```bash
cp -r custom_components/wifisense_mapper /config/custom_components/
```

### 2. Add and Configure Integration
1. Go to **Settings → Devices & Services → Add Integration**.
2. Search for **WiFiSense Mapper**.
3. Follow the setup dialog:
   * **TP-Link Deco (Detected)**: If you already have TP-Link Deco configured in Home Assistant, select the 1-click auto-setup option to connect immediately without re-entering passwords.
   * **TP-Link Deco (Manual)**: If configuring manually, your detected Deco IP is automatically pre-filled in the setup form.
   * **UniFi**: Automatically links via your existing UniFi Home Assistant integration (no credentials needed).
   * **None**: For setups using ESP32 CSI nodes or vacuum maps only.
4. All sensors, presence indicators, and heatmap images will be automatically generated based on your Home Assistant Floors and Areas.

> [!TIP]
> **Helpful Logging Tip**: If you ever need to inspect what WiFiSense Mapper is doing or troubleshoot connection issues, enable debug logging by adding this to your `configuration.yaml`:
> ```yaml
> logger:
>   default: info
>   logs:
>     custom_components.wifisense_mapper: debug
> ```

---

## 📚 Documentation & User Guides

Explore our detailed reference guides for advanced configurations and use cases:

* ⚙️ **[Configuration & Services Guide](docs/configuration.md)** — Step-by-step setup, auto-detection, options flow settings, and automation services.
* 🏷️ **[Entities Reference](docs/entities.md)** — Full list of binary sensors, sensors, image heatmaps, and device trackers.
* 🚨 **[Connecting to HA Security Alarms](docs/security-alarms.md)** — How to use WiFi sensing as an intrusion alarm for Alarmo or Manual Alarm.
* 🛠️ **[Troubleshooting & Calibration Guide](docs/troubleshooting.md)** — Searchable solutions for common issues, node placement tips, and vacuum calibration.
* 📐 **[Technical Details & Architecture](docs/technical-details.md)** — In-depth look at 2D spatial math, IDW interpolation, EWMA baseline algorithms, and Lovelace visualization.

---

## Quick Lovelace Preview

Overlay your live WiFi signal heatmap directly onto your 2D floorplan card:

```yaml
type: picture-elements
image: /local/floorplan.png
elements:
  - type: image
    entity: image.ground_floor_signal_heatmap
    style:
      left: 0%
      top: 0%
      width: 100%
      opacity: 0.6
  - type: state-badge
    entity: binary_sensor.living_room_presence
    style: {left: 30%, top: 40%}
```

---

## Contributing

Contributions, issues, and feature ideas are warmly welcomed! Please read our [Agent & Contributor Guidelines](AGENTS.md) before submitting pull requests.

```bash
pip install -r requirements_test.txt
ruff check custom_components/wifisense_mapper tests/
pytest tests/ -v
```

---

## License

Distributed under the MIT License. See [LICENSE](LICENSE) for details.
