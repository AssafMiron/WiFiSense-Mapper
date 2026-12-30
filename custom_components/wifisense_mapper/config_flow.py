"""WiFiSense Mapper — Config Flow & Options Flow."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import callback

from .const import (
    CONF_ADAPTIVE_POLLING,
    CONF_ALLOW_HOSTNAME_FALLBACK,
    CONF_ANOMALY_THRESHOLD,
    CONF_AUTO_SYNC_HA_PERSONS,
    CONF_BASELINE_DAYS,
    CONF_DECO_ANCHORS,
    CONF_EXCLUDED_PERSONS,
    CONF_FAST_EVENT_PUSH,
    CONF_HEATMAP_ENABLED,
    CONF_PERSON_TAGS,
    CONF_POLL_INTERVAL,
    CONF_RF_COINCIDENCE_WINDOW_S,
    CONF_RF_OFF_DELAY,
    CONF_RF_PROXIMITY_THRESHOLD_M,
    CONF_RF_SENSING_ENABLED,
    CONF_RF_SENSITIVITY,
    CONF_RF_WALL_BLEED_SUPPRESSION,
    CONF_ROUTER_HOST,
    CONF_ROUTER_PASSWORD,
    CONF_ROUTER_TYPE,
    CONF_ROUTER_USERNAME,
    CONF_STALE_MAC_THRESHOLD_HOURS,
    CONF_STATIONARY_DEVICES,
    CONF_USE_BLE_TRACKERS,
    CONF_USE_COMPANION_APP,
    CONF_VACUUM_ENTITIES,
    DEFAULT_ADAPTIVE_POLLING,
    DEFAULT_ALLOW_HOSTNAME_FALLBACK,
    DEFAULT_ANOMALY_THRESHOLD,
    DEFAULT_AUTO_SYNC_HA_PERSONS,
    DEFAULT_BASELINE_DAYS,
    DEFAULT_FAST_EVENT_PUSH,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_RF_COINCIDENCE_WINDOW_S,
    DEFAULT_RF_OFF_DELAY,
    DEFAULT_RF_PROXIMITY_THRESHOLD_M,
    DEFAULT_RF_SENSING_ENABLED,
    DEFAULT_RF_SENSITIVITY,
    DEFAULT_RF_WALL_BLEED_SUPPRESSION,
    DEFAULT_STALE_MAC_THRESHOLD_HOURS,
    DEFAULT_USE_BLE_TRACKERS,
    DEFAULT_USE_COMPANION_APP,
    DOMAIN,
    ROUTER_TYPE_DECO,
    ROUTER_TYPE_NONE,
    ROUTER_TYPE_UNIFI,
)
from .registry_helpers import get_device_entries
from .router_discovery import (
    DiscoveredRouter,
    discover_all_routers,
    find_discovered_router,
    get_first_discovered_router_of_type,
)

try:
    import probatio as vol
except ImportError:
    import voluptuous as vol  # type: ignore[no-redef]

_LOGGER = logging.getLogger(__name__)


class WiFiSenseConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Multi-step config flow for WiFiSense Mapper.

    Steps:
      1. user   — Router type selection (with auto-detection & 1-click setup)
      2. router — Router credentials (skipped for 1-click auto setup, UniFi, or None)
      3. done   — Create entry (vacuum & area links go to Options Flow)
    """

    VERSION = 1

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._discovered_routers: list[DiscoveredRouter] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: Choose router type or select an auto-detected router integration."""
        errors: dict[str, str] = {}
        self._discovered_routers = discover_all_routers(self.hass)

        if user_input is not None:
            chosen = user_input.get(CONF_ROUTER_TYPE, ROUTER_TYPE_NONE)

            # Check if user chose an auto-detected router (1-Click Auto Setup)
            if chosen.startswith("auto_"):
                discovery_id = chosen.removeprefix("auto_")
                router = find_discovered_router(self.hass, discovery_id)
                if router:
                    self._data[CONF_ROUTER_TYPE] = router.router_type
                    self._data[CONF_ROUTER_HOST] = router.host
                    self._data[CONF_ROUTER_USERNAME] = router.username
                    self._data[CONF_ROUTER_PASSWORD] = router.password or ""

                    if router.is_bridge_only:
                        return self._create_entry()

                    # Direct API (e.g. Deco) — test connection with discovered credentials
                    if router.password:
                        from .clients.deco import DecoClient

                        client = DecoClient(
                            host=router.host,
                            username=router.username,
                            password=router.password,
                        )
                        if await client.async_connect():
                            await client.async_disconnect()
                            return self._create_entry()
                        _LOGGER.warning(
                            "Auto-connect failed for discovered %s at %s. Falling back to manual entry.",
                            router.title,
                            router.host,
                        )
                        errors["base"] = "cannot_connect"

                    # If no password was extracted or connection failed, route to manual setup with pre-filled IP
                    return await self.async_step_router(errors=errors)

            # Standard manual selections
            self._data.update(user_input)
            router_type = user_input.get(CONF_ROUTER_TYPE, ROUTER_TYPE_NONE)

            if router_type == ROUTER_TYPE_DECO:
                return await self.async_step_router()
            elif router_type == ROUTER_TYPE_UNIFI:
                # UniFi bridges via existing integration — no credentials needed
                self._data[CONF_ROUTER_HOST] = ""
                self._data[CONF_ROUTER_USERNAME] = ""
                self._data[CONF_ROUTER_PASSWORD] = ""
                return self._create_entry()
            else:
                # No router — CSI-only or vacuum-only mode
                return self._create_entry()

        # Build options dynamically including detected routers
        options: dict[str, str] = {}
        default_selection = ROUTER_TYPE_DECO

        # Add 1-Click options for discovered routers
        has_auto_option = False
        for router in self._discovered_routers:
            if router.router_type == ROUTER_TYPE_DECO:
                opt_key = f"auto_{router.discovery_id}"
                if router.is_bridge_only:
                    options[opt_key] = (
                        "TP-Link Deco (HA Bridge via existing integration — Recommended)"
                    )
                elif router.password:
                    options[opt_key] = (
                        f"TP-Link Deco (Detected at {router.host} — 1-Click Auto Setup)"
                    )
                else:
                    options[opt_key] = f"TP-Link Deco (Detected at {router.host})"
                if not has_auto_option:
                    default_selection = opt_key
                    has_auto_option = True
            elif router.router_type == ROUTER_TYPE_UNIFI:
                options[ROUTER_TYPE_UNIFI] = (
                    "UniFi (Detected — bridge via HA integration)"
                )

        # Manual / Standard options
        options[ROUTER_TYPE_DECO] = "TP-Link Deco (Manual direct connection)"
        if ROUTER_TYPE_UNIFI not in options:
            options[ROUTER_TYPE_UNIFI] = "UniFi (bridge via HA integration)"
        options[ROUTER_TYPE_NONE] = "None (CSI / vacuum only)"

        schema = vol.Schema(
            {vol.Required(CONF_ROUTER_TYPE, default=default_selection): vol.In(options)}
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_router(
        self,
        user_input: dict[str, Any] | None = None,
        errors: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Step 2: Deco router credentials with smart pre-filled defaults."""
        step_errors: dict[str, str] = errors or {}

        if user_input is not None:
            host = user_input.get(CONF_ROUTER_HOST, "").strip()
            password = user_input.get(CONF_ROUTER_PASSWORD, "")

            if not host:
                step_errors[CONF_ROUTER_HOST] = "host_required"
            elif not password:
                step_errors[CONF_ROUTER_PASSWORD] = "password_required"
            else:
                # Quick connectivity test
                from .clients.deco import DecoClient

                client = DecoClient(
                    host=host,
                    username=user_input.get(CONF_ROUTER_USERNAME, "admin"),
                    password=password,
                )
                if not await client.async_connect():
                    step_errors["base"] = "cannot_connect"
                else:
                    await client.async_disconnect()
                    self._data.update(user_input)
                    return self._create_entry()

        # Dynamic smart pre-fill: use detected Deco IP if available
        suggested_host = self._data.get(CONF_ROUTER_HOST) or ""
        suggested_username = self._data.get(CONF_ROUTER_USERNAME) or "admin"

        if not suggested_host:
            detected = get_first_discovered_router_of_type(self.hass, ROUTER_TYPE_DECO)
            if detected:
                suggested_host = detected.host
                suggested_username = detected.username or "admin"
            else:
                suggested_host = "192.168.0.1"

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_ROUTER_HOST, description={"suggested_value": suggested_host}
                ): str,
                vol.Optional(
                    CONF_ROUTER_USERNAME,
                    default=suggested_username,
                    description={"suggested_value": suggested_username},
                ): str,
                vol.Required(CONF_ROUTER_PASSWORD): str,
            }
        )
        return self.async_show_form(
            step_id="router", data_schema=schema, errors=step_errors
        )

    def _create_entry(self) -> ConfigFlowResult:
        """Create the config entry."""
        title = "WiFiSense Mapper"
        router_type = self._data.get(CONF_ROUTER_TYPE, ROUTER_TYPE_NONE)
        if router_type == ROUTER_TYPE_DECO:
            title = f"WiFiSense Mapper (Deco @ {self._data.get(CONF_ROUTER_HOST, '')})"
        elif router_type == ROUTER_TYPE_UNIFI:
            title = "WiFiSense Mapper (UniFi bridge)"

        return self.async_create_entry(title=title, data=self._data)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow users to update router type, IP/host, or credentials without removing the entry."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        current_data = dict(entry.data)

        discovered = discover_all_routers(self.hass)
        if discovered:
            detected_lines = [f"• {r.title} (`{r.host or 'auto'}`)" for r in discovered]
            detected_info = (
                "Detected router integrations in Home Assistant:\n"
                + "\n".join(detected_lines)
            )
        else:
            detected_info = "No companion router integrations auto-detected."

        if user_input is not None:
            router_type = user_input.get(
                CONF_ROUTER_TYPE, current_data.get(CONF_ROUTER_TYPE, ROUTER_TYPE_NONE)
            )
            host = str(user_input.get(CONF_ROUTER_HOST, "") or "").strip()
            username = str(
                user_input.get(CONF_ROUTER_USERNAME, "admin") or "admin"
            ).strip()
            new_password = str(user_input.get(CONF_ROUTER_PASSWORD, "") or "")
            effective_password = (
                new_password
                if new_password
                else str(current_data.get(CONF_ROUTER_PASSWORD, "") or "")
            )

            updates: dict[str, Any] = {CONF_ROUTER_TYPE: router_type}
            title = "WiFiSense Mapper"

            if router_type == ROUTER_TYPE_DECO:
                has_deco_companion = any(
                    e.domain == "tplink_deco"
                    for e in self.hass.config_entries.async_entries()
                ) or ("tplink_deco" in self.hass.config.components)

                if not has_deco_companion:
                    if not host:
                        errors[CONF_ROUTER_HOST] = "host_required"
                    elif not effective_password:
                        errors[CONF_ROUTER_PASSWORD] = "password_required"
                    else:
                        from .clients.deco import DecoClient

                        test_client = DecoClient(
                            host=host,
                            username=username,
                            password=effective_password,
                            hass=None,
                        )
                        if not await test_client.async_connect():
                            errors["base"] = "cannot_connect"
                        else:
                            await test_client.async_disconnect()

                updates[CONF_ROUTER_HOST] = host
                updates[CONF_ROUTER_USERNAME] = username
                if new_password or CONF_ROUTER_PASSWORD in current_data:
                    updates[CONF_ROUTER_PASSWORD] = effective_password
                title = (
                    f"WiFiSense Mapper (Deco @ {host})"
                    if host
                    else "WiFiSense Mapper (Deco)"
                )
            elif router_type == ROUTER_TYPE_UNIFI:
                updates[CONF_ROUTER_HOST] = ""
                updates[CONF_ROUTER_USERNAME] = ""
                updates[CONF_ROUTER_PASSWORD] = ""
                title = "WiFiSense Mapper (UniFi bridge)"
            else:
                updates[CONF_ROUTER_HOST] = ""
                updates[CONF_ROUTER_USERNAME] = ""
                updates[CONF_ROUTER_PASSWORD] = ""
                title = "WiFiSense Mapper"

            if not errors:
                return self.async_update_reload_and_abort(
                    entry,
                    title=title,
                    data_updates=updates,
                    reason="reconfigure_successful",
                )

        suggested_host = str(current_data.get(CONF_ROUTER_HOST, "") or "")
        if not suggested_host:
            detected_deco = get_first_discovered_router_of_type(
                self.hass, ROUTER_TYPE_DECO
            )
            if detected_deco and detected_deco.host:
                suggested_host = detected_deco.host

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_ROUTER_TYPE,
                    default=current_data.get(CONF_ROUTER_TYPE, ROUTER_TYPE_NONE),
                ): vol.In(
                    {
                        ROUTER_TYPE_DECO: "TP-Link Deco",
                        ROUTER_TYPE_UNIFI: "UniFi (bridge via HA integration)",
                        ROUTER_TYPE_NONE: "None (CSI / vacuum only)",
                    }
                ),
                vol.Optional(
                    CONF_ROUTER_HOST,
                    description={"suggested_value": suggested_host},
                ): str,
                vol.Optional(
                    CONF_ROUTER_USERNAME,
                    default=current_data.get(CONF_ROUTER_USERNAME, "admin") or "admin",
                ): str,
                vol.Optional(CONF_ROUTER_PASSWORD): str,
            }
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=schema,
            errors=errors,
            description_placeholders={"detected_info": detected_info},
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> WiFiSenseOptionsFlow:
        return WiFiSenseOptionsFlow()


from homeassistant.helpers import selector


class WiFiSenseOptionsFlow(config_entries.OptionsFlow):
    """Options flow for adjusting polling, thresholds, AP area mapping, vacuum alignment, and troubleshooting."""

    def __init__(self) -> None:
        self._options: dict[str, Any] = {}

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Main options menu."""
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "general",
                "deco_anchors",
                "person_tracking",
                "ap_mapping",
                "vacuum_mapping",
                "troubleshooting",
            ],
        )

    async def async_step_general(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """General settings: polling interval, anomaly threshold, heatmap toggle."""
        current = dict(self.config_entry.options)
        if user_input is not None:
            current.update(user_input)
            return self.async_create_entry(title="", data=current)

        # Build vacuum entity list for selector
        vacuum_entities = self._discover_vacuum_entity_ids()

        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_POLL_INTERVAL,
                    default=current.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL),
                ): vol.All(vol.Coerce(int), vol.Range(min=10, max=3600)),
                vol.Optional(
                    CONF_FAST_EVENT_PUSH,
                    default=current.get(CONF_FAST_EVENT_PUSH, DEFAULT_FAST_EVENT_PUSH),
                ): bool,
                vol.Optional(
                    CONF_HEATMAP_ENABLED,
                    default=current.get(CONF_HEATMAP_ENABLED, True),
                ): bool,
                vol.Optional(
                    CONF_ANOMALY_THRESHOLD,
                    default=current.get(
                        CONF_ANOMALY_THRESHOLD, DEFAULT_ANOMALY_THRESHOLD
                    ),
                ): vol.All(vol.Coerce(float), vol.Range(min=0.5, max=10.0)),
                vol.Optional(
                    CONF_BASELINE_DAYS,
                    default=current.get(CONF_BASELINE_DAYS, DEFAULT_BASELINE_DAYS),
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=30)),
                vol.Optional(
                    CONF_VACUUM_ENTITIES,
                    default=current.get(CONF_VACUUM_ENTITIES, []),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(value=eid, label=eid)
                            for eid in vacuum_entities
                        ],
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                )
                if vacuum_entities
                else selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[],
                        multiple=True,
                        custom_value=True,
                    )
                ),
                vol.Optional(
                    CONF_RF_SENSING_ENABLED,
                    default=current.get(
                        CONF_RF_SENSING_ENABLED, DEFAULT_RF_SENSING_ENABLED
                    ),
                ): bool,
                vol.Optional(
                    CONF_RF_SENSITIVITY,
                    default=current.get(CONF_RF_SENSITIVITY, DEFAULT_RF_SENSITIVITY),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=[
                            selector.SelectOptionDict(
                                value="low", label="Low (Stricter, large movement)"
                            ),
                            selector.SelectOptionDict(
                                value="medium",
                                label="Medium (Balanced everyday walking)",
                            ),
                            selector.SelectOptionDict(
                                value="high", label="High (Sensitive subtle motion)"
                            ),
                        ],
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_RF_OFF_DELAY,
                    default=current.get(CONF_RF_OFF_DELAY, DEFAULT_RF_OFF_DELAY),
                ): vol.All(vol.Coerce(int), vol.Range(min=5, max=300)),
                vol.Optional(
                    CONF_ADAPTIVE_POLLING,
                    default=current.get(
                        CONF_ADAPTIVE_POLLING, DEFAULT_ADAPTIVE_POLLING
                    ),
                ): bool,
                vol.Optional(
                    CONF_STATIONARY_DEVICES,
                    default=current.get(CONF_STATIONARY_DEVICES, []),
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=self._discover_client_options(),
                        multiple=True,
                        custom_value=True,
                    )
                ),
                vol.Optional(
                    CONF_RF_PROXIMITY_THRESHOLD_M,
                    default=current.get(
                        CONF_RF_PROXIMITY_THRESHOLD_M, DEFAULT_RF_PROXIMITY_THRESHOLD_M
                    ),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1.0,
                        max=10.0,
                        step=0.5,
                        unit_of_measurement="m",
                        mode=selector.NumberSelectorMode.SLIDER,
                    )
                ),
                vol.Optional(
                    CONF_RF_COINCIDENCE_WINDOW_S,
                    default=current.get(
                        CONF_RF_COINCIDENCE_WINDOW_S, DEFAULT_RF_COINCIDENCE_WINDOW_S
                    ),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=5,
                        max=60,
                        step=5,
                        unit_of_measurement="s",
                        mode=selector.NumberSelectorMode.SLIDER,
                    )
                ),
                vol.Optional(
                    CONF_RF_WALL_BLEED_SUPPRESSION,
                    default=current.get(
                        CONF_RF_WALL_BLEED_SUPPRESSION,
                        DEFAULT_RF_WALL_BLEED_SUPPRESSION,
                    ),
                ): bool,
            }
        )
        return self.async_show_form(step_id="general", data_schema=schema)

    async def async_step_deco_anchors(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure fixed physical coordinates / rooms for Deco mesh nodes."""
        current = dict(self.config_entry.options)
        current_anchors = dict(current.get(CONF_DECO_ANCHORS, {}))

        from homeassistant.helpers import area_registry as ar

        from .registry_helpers import auto_link_ap_to_ha_device, get_floor_for_area

        area_reg = ar.async_get(self.hass)
        area_options: dict[str, str] = {"": "Auto-detect / None"}

        # 1. Discover vacuum room mappings and vacuum segments
        vac_mappings = current.get("vacuum_room_mappings", {})
        vac_segments = self._get_vacuum_segments()

        # Build reverse mapping: area_id -> list of vacuum segment labels
        area_to_vac_labels: dict[str, list[str]] = {}
        for sid, aid in vac_mappings.items():
            if aid:
                seg_label = vac_segments.get(sid, f"Segment {sid}")
                area_to_vac_labels.setdefault(aid, []).append(seg_label)

        # Retrieve parsed vacuum features if available from coordinator
        coord = (
            self.hass.data.get(DOMAIN, {})
            .get(self.config_entry.entry_id, {})
            .get("coordinator")
        )
        vac_features = None
        if coord and hasattr(coord, "localization_engine"):
            vac_features = coord.localization_engine.get_vacuum_features(
                "default"
            ) or next(iter(coord.localization_engine.vacuum_features.values()), None)

        for area in sorted(area_reg.areas.values(), key=lambda a: a.name.lower()):
            floor = get_floor_for_area(self.hass, area.id)
            floor_tag = f" ({floor.name})" if floor and floor.name else ""

            vac_labels = list(area_to_vac_labels.get(area.id, []))
            if vac_features:
                room = vac_features.get_room_for_area(area.id)
                if room and room.name and room.name not in vac_labels:
                    vac_labels.append(room.name)

            vac_tag = f" [🧹 Vacuum: {', '.join(vac_labels)}]" if vac_labels else ""
            area_options[area.id] = f"{area.name}{floor_tag}{vac_tag}"

        # If there are vacuum segments that haven't been mapped to HA areas, offer them with a clear indicator
        for sid, sname in vac_segments.items():
            if str(sid) not in vac_mappings:
                area_options[f"vac_seg_{sid}"] = f"🧹 [Vacuum Map Room] {sname}"

        aps = self._get_known_aps()

        if user_input is not None:
            updated_anchors: dict[str, Any] = dict(current_anchors)
            for mac, label in aps.items():
                clean_mac = mac.replace(":", "_").lower()
                area_field = f"{label} — Room / Area"
                x_field = f"{label} — X Position (%)"
                y_field = f"{label} — Y Position (%)"

                chosen_area = (
                    user_input[f"area_{clean_mac}"]
                    if f"area_{clean_mac}" in user_input
                    else user_input.get(area_field)
                ) or user_input.get(mac)

                x_pct = (
                    user_input[f"x_pct_{clean_mac}"]
                    if f"x_pct_{clean_mac}" in user_input
                    else user_input.get(x_field, 50.0)
                )
                y_pct = (
                    user_input[f"y_pct_{clean_mac}"]
                    if f"y_pct_{clean_mac}" in user_input
                    else user_input.get(y_field, 50.0)
                )
                if chosen_area:
                    updated_anchors[mac] = {
                        "area_id": chosen_area,
                        "x_pct": float(x_pct),
                        "y_pct": float(y_pct),
                    }
                elif mac in updated_anchors:
                    updated_anchors.pop(mac)
            current[CONF_DECO_ANCHORS] = updated_anchors
            return self.async_create_entry(title="", data=current)

        schema_dict: dict[Any, Any] = {}
        summary_lines: list[str] = []

        for mac, label in aps.items():
            clean_mac = mac.replace(":", "_").lower()
            existing = current_anchors.get(mac, {})
            def_area = existing.get("area_id", "")
            if not def_area:
                def_area = current.get("node_area_map", {}).get(mac, "")
            if (
                not def_area
                and coord
                and mac in coord.ap_stats
                and coord.ap_stats[mac].area_id
            ):
                def_area = coord.ap_stats[mac].area_id
            if not def_area:
                auto_area, _ = auto_link_ap_to_ha_device(self.hass, mac)
                if auto_area:
                    def_area = auto_area

            def_x = float(existing.get("x_pct", 50.0))
            def_y = float(existing.get("y_pct", 50.0))

            if "x_pct" not in existing and vac_features and def_area:
                room = vac_features.get_room_for_area(def_area)
                if room and vac_features.width_m > 0 and vac_features.height_m > 0:
                    def_x = round((room.centroid_x_m / vac_features.width_m) * 100.0, 1)
                    def_y = round(
                        (room.centroid_y_m / vac_features.height_m) * 100.0, 1
                    )

            area_field = f"{label} — Room / Area"
            x_field = f"{label} — X Position (%)"
            y_field = f"{label} — Y Position (%)"

            schema_dict[
                vol.Optional(
                    area_field,
                    description={"suggested_value": def_area},
                    default=def_area,
                )
            ] = vol.In(area_options)
            schema_dict[
                vol.Optional(
                    x_field,
                    default=def_x,
                )
            ] = vol.All(vol.Coerce(float), vol.Range(min=0.0, max=100.0))
            schema_dict[
                vol.Optional(
                    y_field,
                    default=def_y,
                )
            ] = vol.All(vol.Coerce(float), vol.Range(min=0.0, max=100.0))

            assigned_display = "Auto-detect / None"
            if def_area:
                if def_area.startswith("vac_seg_"):
                    sid = def_area.replace("vac_seg_", "")
                    assigned_display = f"🧹 Vacuum Room {vac_segments.get(sid, sid)}"
                elif def_area in area_reg.areas:
                    area_obj = area_reg.areas[def_area]
                    vac_note = (
                        f" [🧹 {', '.join(area_to_vac_labels[def_area])}]"
                        if def_area in area_to_vac_labels
                        else ""
                    )
                    assigned_display = f"{area_obj.name}{vac_note}"
            summary_lines.append(
                f"• **{label}** → Room: **{assigned_display}** (📍 {def_x}% from left, {def_y}% from top)"
            )

        ap_summary = (
            "\n".join(summary_lines)
            if summary_lines
            else "*(No router units detected yet)*"
        )

        return self.async_show_form(
            step_id="deco_anchors",
            data_schema=vol.Schema(schema_dict, extra=vol.ALLOW_EXTRA),
            description_placeholders={
                "ap_count": str(len(aps)),
                "ap_summary": ap_summary,
            },
        )

    async def async_step_person_tracking(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure HA Person sync, Companion App fusion, randomized MAC options, and manual tags."""
        from .clients.base import RouterClient

        current = dict(self.config_entry.options)
        current_person_tags: dict[str, Any] = dict(current.get(CONF_PERSON_TAGS, {}))

        # Discover all HA person entities
        person_entities = self.hass.states.async_entity_ids("person")
        person_options = {"": "None (Not Tracked as Person)"}
        person_selector_options: list[selector.SelectOptionDict] = []
        for pe in person_entities:
            state = self.hass.states.get(pe)
            name = state.name if state and state.name else pe
            person_options[pe] = f"{name} ({pe})"
            person_selector_options.append(
                selector.SelectOptionDict(value=pe, label=f"{name} ({pe})")
            )

        clients = self._get_known_clients()

        def _display_label(mac: str, base_label: str) -> str:
            if RouterClient.is_randomized_mac(mac):
                return f"{base_label} ⚠️ [Randomized MAC]"
            return base_label

        if user_input is not None:
            for key in (
                CONF_AUTO_SYNC_HA_PERSONS,
                CONF_USE_COMPANION_APP,
                CONF_USE_BLE_TRACKERS,
                CONF_ALLOW_HOSTNAME_FALLBACK,
                CONF_STALE_MAC_THRESHOLD_HOURS,
                CONF_EXCLUDED_PERSONS,
            ):
                if key in user_input:
                    current[key] = user_input[key]

            updated_tags = dict(current_person_tags)
            for mac, base_label in clients.items():
                rand_label = _display_label(mac, base_label)
                val = (
                    user_input.get(rand_label)
                    or user_input.get(base_label)
                    or user_input.get(f"person_{mac.replace(':', '_')}")
                    or user_input.get(mac)
                )
                if val:
                    person_name = person_options.get(val, val).split(" (")[0]
                    updated_tags[mac] = {
                        "person_entity_id": val,
                        "person_name": person_name,
                    }
                elif mac in updated_tags and (
                    rand_label in user_input
                    or base_label in user_input
                    or f"person_{mac.replace(':', '_')}" in user_input
                    or mac in user_input
                ):
                    updated_tags.pop(mac)
            current[CONF_PERSON_TAGS] = updated_tags
            return self.async_create_entry(title="", data=current)

        schema_dict: dict[Any, Any] = {
            vol.Optional(
                CONF_AUTO_SYNC_HA_PERSONS,
                default=current.get(
                    CONF_AUTO_SYNC_HA_PERSONS, DEFAULT_AUTO_SYNC_HA_PERSONS
                ),
            ): bool,
            vol.Optional(
                CONF_USE_COMPANION_APP,
                default=current.get(CONF_USE_COMPANION_APP, DEFAULT_USE_COMPANION_APP),
            ): bool,
            vol.Optional(
                CONF_USE_BLE_TRACKERS,
                default=current.get(CONF_USE_BLE_TRACKERS, DEFAULT_USE_BLE_TRACKERS),
            ): bool,
            vol.Optional(
                CONF_ALLOW_HOSTNAME_FALLBACK,
                default=current.get(
                    CONF_ALLOW_HOSTNAME_FALLBACK, DEFAULT_ALLOW_HOSTNAME_FALLBACK
                ),
            ): bool,
            vol.Optional(
                CONF_STALE_MAC_THRESHOLD_HOURS,
                default=current.get(
                    CONF_STALE_MAC_THRESHOLD_HOURS, DEFAULT_STALE_MAC_THRESHOLD_HOURS
                ),
            ): vol.All(vol.Coerce(int), vol.Range(min=1, max=168)),
            vol.Optional(
                CONF_EXCLUDED_PERSONS,
                default=current.get(CONF_EXCLUDED_PERSONS, []),
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=person_selector_options,
                    multiple=True,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
        }

        randomized_macs: list[str] = []
        for mac, base_label in clients.items():
            existing = current_person_tags.get(mac, {})
            existing_person = (
                existing
                if isinstance(existing, str)
                else existing.get("person_entity_id", "")
            )
            label = _display_label(mac, base_label)
            if RouterClient.is_randomized_mac(mac):
                randomized_macs.append(base_label)
            schema_dict[vol.Optional(label, default=existing_person)] = vol.In(
                person_options
            )

        # Build live sync summary from coordinator if loaded
        coord = (
            self.hass.data.get(DOMAIN, {})
            .get(self.config_entry.entry_id, {})
            .get("coordinator")
        )
        sync_lines: list[str] = []
        stale_randomized_macs: list[str] = []
        stable_randomized_macs: list[str] = []
        stale_details_text = " ".join(
            getattr(coord, "_stale_person_mac_details", []) or []
        ).lower()
        router_clients = getattr(coord, "router_clients", {}) if coord else {}

        if coord and getattr(coord, "localization_engine", None):
            for tracker in coord.localization_engine.trackers.values():
                st = tracker.latest_state
                mac_txt = st.mac or "no active MAC"
                rand_badge = " (Private MAC)" if st.is_randomized_mac else ""
                if st.is_randomized_mac and st.mac:
                    label_cand = f"{tracker.person_name} ({st.mac})"
                    is_live_router = st.mac.lower() in router_clients
                    is_stale = st.mac.lower() in stale_details_text or (
                        not is_live_router
                        and not st.companion_app_linked
                        and not st.ble_room_linked
                        and bool(router_clients)
                    )
                    if is_stale:
                        rand_badge = " ⚠️ Stale Randomized"
                        if label_cand not in stale_randomized_macs:
                            stale_randomized_macs.append(label_cand)
                    elif label_cand not in stable_randomized_macs:
                        stable_randomized_macs.append(label_cand)
                ind_keys = sorted(st.companion_indicators.keys())
                comp_txt = (
                    f" | Companion: {', '.join(ind_keys)}"
                    if st.companion_app_linked and ind_keys
                    else (" | Companion linked" if st.companion_app_linked else "")
                )
                ble_area = st.ble_indicators.get("area_name")
                ble_txt = (
                    f" | BLE: {ble_area}"
                    if st.ble_room_linked and ble_area
                    else (" | BLE linked" if st.ble_room_linked else "")
                )
                sync_lines.append(
                    f"• **{tracker.person_name}** — `{mac_txt}`{rand_badge} "
                    f"(source: `{st.mac_resolution_source}`){comp_txt}{ble_txt}"
                )

        sync_summary = (
            "\n".join(sync_lines)
            if sync_lines
            else "*(No persons synced yet — add a Wi-Fi, BLE, or Companion App tracker to a Home Assistant Person)*"
        )

        # Include untagged/manual randomized client labels only as informational context
        for rlabel in randomized_macs:
            if not any(rlabel in x for x in stale_randomized_macs) and not any(
                rlabel in x for x in stable_randomized_macs
            ):
                stable_randomized_macs.append(rlabel)

        if stale_randomized_macs:
            randomized_warning = (
                "\n\n> ⚠️ **Randomized MAC rotation / stale mapping detected** on: "
                + ", ".join(stale_randomized_macs[:5])
                + (
                    f" (+{len(stale_randomized_macs) - 5} more)"
                    if len(stale_randomized_macs) > 5
                    else ""
                )
                + ". Link the **HA Companion App** (uses AP BSSID on iOS & Android) "
                "or **Private BLE Device / Bermuda** to your Home Assistant `person.*` "
                "entity, or switch your home SSID to **Fixed / Phone MAC**."
            )
        elif stable_randomized_macs:
            randomized_warning = (
                "\n\n> ℹ️ **Private (Randomized) Wi-Fi MAC in use** on: "
                + ", ".join(stable_randomized_macs[:5])
                + (
                    f" (+{len(stable_randomized_macs) - 5} more)"
                    if len(stable_randomized_macs) > 5
                    else ""
                )
                + ". Fixed per-SSID randomized MACs work normally. If a device rotates "
                "MACs periodically (e.g. iOS Rotating Private Wi-Fi Address), link the "
                "HA Companion App or Private BLE Device to the person entity."
            )
        else:
            randomized_warning = ""

        client_legend = (
            "\n".join(
                f"• {_display_label(mac, name)}"
                for mac, name in list(clients.items())[:15]
            )
            if clients
            else "*(No WiFi clients detected yet)*"
        )
        if len(clients) > 15:
            client_legend += f"\n• ... and {len(clients) - 15} more devices"

        return self.async_show_form(
            step_id="person_tracking",
            data_schema=vol.Schema(schema_dict),
            description_placeholders={
                "client_legend": client_legend,
                "client_count": str(len(clients)),
                "sync_summary": sync_summary,
                "randomized_warning": randomized_warning,
            },
        )

    async def async_step_ap_mapping(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Map discovered Deco nodes / APs to Home Assistant Areas."""
        current = dict(self.config_entry.options)
        current_node_areas: dict[str, str] = dict(current.get("node_area_map", {}))

        from homeassistant.helpers import area_registry as ar

        area_reg = ar.async_get(self.hass)
        area_options = {"": "Auto-detect / None"}
        for area in area_reg.areas.values():
            area_options[area.id] = area.name

        # Find all known APs from coordinator data or registered devices
        ap_list = self._get_known_aps()

        if user_input is not None:
            from .registry_helpers import async_sync_device_area, get_floor_for_area

            overwrite_ha = user_input.get("overwrite_ha_device_areas", False)
            current["overwrite_ha_device_areas"] = overwrite_ha
            updated_map = dict(current_node_areas)
            updated_floor_map: dict[str, str] = dict(current.get("node_floor_map", {}))
            for mac, label in ap_list.items():
                val = (
                    user_input.get(label)
                    or user_input.get(f"ap_{mac.replace(':', '_')}")
                    or user_input.get(mac)
                )
                if val:
                    updated_map[mac] = val
                    floor = get_floor_for_area(self.hass, val)
                    if floor:
                        updated_floor_map[mac] = floor.floor_id
                    async_sync_device_area(self.hass, mac, val, overwrite=overwrite_ha)
                elif mac in updated_map:
                    updated_map.pop(mac)
                    updated_floor_map.pop(mac, None)
            current["node_area_map"] = updated_map
            current["node_floor_map"] = updated_floor_map
            return self.async_create_entry(title="", data=current)

        from .registry_helpers import auto_link_ap_to_ha_device

        schema_dict: dict[Any, Any] = {}
        for mac, label in ap_list.items():
            default_area = current_node_areas.get(mac, "")
            if not default_area:
                coord = (
                    self.hass.data.get(DOMAIN, {})
                    .get(self.config_entry.entry_id, {})
                    .get("coordinator")
                )
                if coord and mac in coord.ap_stats and coord.ap_stats[mac].area_id:
                    default_area = coord.ap_stats[mac].area_id
                else:
                    auto_area, _ = auto_link_ap_to_ha_device(self.hass, mac)
                    if auto_area:
                        default_area = auto_area
            schema_dict[vol.Optional(label, default=default_area)] = vol.In(
                area_options
            )
        schema_dict[
            vol.Optional(
                "overwrite_ha_device_areas",
                default=current.get("overwrite_ha_device_areas", False),
            )
        ] = bool

        ap_legend = (
            "\n".join(f"• {name}" for name in ap_list.values())
            if ap_list
            else "*(No AP hubs detected yet)*"
        )

        return self.async_show_form(
            step_id="ap_mapping",
            data_schema=vol.Schema(schema_dict),
            description_placeholders={
                "ap_legend": ap_legend,
                "ap_count": str(len(ap_list)),
            },
        )

    async def async_step_vacuum_mapping(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Map Roborock / vacuum room segments to Home Assistant Areas."""
        current = dict(self.config_entry.options)
        current_vac_mappings: dict[str, str] = dict(
            current.get("vacuum_room_mappings", {})
        )

        from homeassistant.helpers import area_registry as ar

        area_reg = ar.async_get(self.hass)
        area_options = {"": "Auto-detect / None"}
        for area in area_reg.areas.values():
            area_options[area.id] = area.name

        # Discover vacuum room segments
        segments = self._get_vacuum_segments()

        if user_input is not None:
            updated_map = dict(current_vac_mappings)
            for seg_id, label in segments.items():
                val = (
                    user_input.get(label)
                    or user_input.get(f"vac_seg_{seg_id}")
                    or user_input.get(str(seg_id))
                )
                if val:
                    updated_map[str(seg_id)] = val
                elif str(seg_id) in updated_map:
                    updated_map.pop(str(seg_id))
            current["vacuum_room_mappings"] = updated_map
            return self.async_create_entry(title="", data=current)

        schema_dict: dict[Any, Any] = {}
        for seg_id, label in segments.items():
            default_area = current_vac_mappings.get(str(seg_id), "")
            schema_dict[vol.Optional(label, default=default_area)] = vol.In(
                area_options
            )

        seg_legend = (
            "\n".join(f"• {name}" for name in segments.values())
            if segments
            else "*(No vacuum room segments detected)*"
        )

        return self.async_show_form(
            step_id="vacuum_mapping",
            data_schema=vol.Schema(schema_dict),
            description_placeholders={
                "seg_legend": seg_legend,
                "segment_count": str(len(segments)),
            },
        )

    async def async_step_troubleshooting(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Troubleshooting: Pillow status, system health, and recent WiFiSense logs."""
        if user_input is not None:
            return self.async_show_menu(
                step_id="init",
                menu_options=[
                    "general",
                    "deco_anchors",
                    "person_tracking",
                    "ap_mapping",
                    "vacuum_mapping",
                    "troubleshooting",
                ],
            )

        pillow_installed = False
        pillow_version = ""
        try:
            import PIL  # type: ignore[import]

            pillow_installed = True
            pillow_version = getattr(PIL, "__version__", "Unknown")
        except ImportError:
            pillow_installed = False

        pillow_status = (
            f"✅ Installed (v{pillow_version})"
            if pillow_installed
            else "❌ Not Installed (Using pure-Python BMP/PNG fallback. Install via: pip install Pillow)"
        )

        entry_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        coordinator = entry_data.get("coordinator")
        recent_logs = coordinator.get_recent_logs(max_lines=25) if coordinator else []
        log_text = "\n".join(recent_logs) if recent_logs else "No logs recorded yet."

        router_client = coordinator.router_client if coordinator else None
        if router_client is None:
            router_status = "ℹ️ None (CSI / vacuum-only mode)"
        else:
            mode = (
                "HA Bridge"
                if getattr(router_client, "is_bridge_mode", False)
                else "Direct API"
            )
            host = (
                getattr(router_client, "effective_host", "")
                or self.config_entry.data.get(CONF_ROUTER_HOST, "")
                or "unknown host"
            )
            if getattr(coordinator, "router_available", True):
                router_status = f"✅ Connected ({mode}, host: {host})"
            else:
                last_err = (
                    getattr(coordinator, "router_last_error", None) or "unreachable"
                )
                failures = getattr(coordinator, "router_consecutive_failures", 0)
                router_status = (
                    f"❌ Unreachable ({mode}, host: {host}) — {last_err} "
                    f"({failures} failed poll(s))"
                )

        active_issues_set: set[str] = (
            getattr(coordinator, "active_issues", set()) if coordinator else set()
        )
        active_issues_text = (
            ", ".join(sorted(active_issues_set)) if active_issues_set else "✅ None"
        )

        coverage = coordinator.get_area_coverage_summary() if coordinator else {}
        cov_info = (
            f"{coverage.get('covered_count', 0)}/{coverage.get('total_areas', 0)} Areas Covered ({coverage.get('cross_covered_count', 0)} Cross-covered)"
            if coverage
            else "N/A"
        )

        return self.async_show_form(
            step_id="troubleshooting",
            data_schema=vol.Schema({}),
            description_placeholders={
                "pillow_status": pillow_status,
                "router_status": router_status,
                "active_issues": active_issues_text,
                "coverage_info": cov_info,
                "recent_logs": log_text,
            },
        )

    def _get_known_aps(self) -> dict[str, str]:
        """Return dict of ap_mac -> display name (matched with HA Device Registry & APStats)."""
        aps: dict[str, str] = {}
        from homeassistant.helpers import area_registry as ar
        from homeassistant.helpers import device_registry as dr

        from .clients.base import RouterClient
        from .registry_helpers import get_device_entries

        dev_reg = dr.async_get(self.hass)
        area_reg = ar.async_get(self.hass)
        mac_to_dev_name: dict[str, str] = {}
        mac_to_dev_area: dict[str, str] = {}

        devices = get_device_entries(dev_reg)
        for device in devices:
            dev_name = device.name_by_user or device.name or device.model
            if not dev_name:
                continue
            for conn in device.connections:
                if len(conn) >= 2:
                    norm = RouterClient.normalize_mac(str(conn[1]))
                    if norm:
                        mac_to_dev_name[norm] = dev_name
                        if device.area_id:
                            mac_to_dev_area[norm] = device.area_id
            for ident in device.identifiers:
                if len(ident) >= 2:
                    norm = RouterClient.normalize_mac(str(ident[1]))
                    if norm:
                        mac_to_dev_name[norm] = dev_name
                        if device.area_id:
                            mac_to_dev_area[norm] = device.area_id

        def _format_label(
            norm_mac: str, raw_name: str | None, area_id: str | None = None
        ) -> str:
            resolved_area = None
            aid = (
                area_id
                or mac_to_dev_area.get(norm_mac)
                or self.config_entry.options.get("node_area_map", {}).get(norm_mac)
                or self.config_entry.options.get(CONF_DECO_ANCHORS, {})
                .get(norm_mac, {})
                .get("area_id")
            )
            if aid and aid in area_reg.areas:
                resolved_area = area_reg.areas[aid].name

            name = (
                raw_name
                or mac_to_dev_name.get(norm_mac)
                or mac_to_dev_name.get(norm_mac.upper())
            )
            if not name or name.lower() in ("deco hub", "deco", "router", "ap"):
                if resolved_area:
                    return f"Deco — {resolved_area} ({norm_mac})"
                return f"Deco Hub ({norm_mac})"

            if resolved_area and resolved_area.lower() not in name.lower():
                return f"{name} — {resolved_area} ({norm_mac})"
            return f"{name} ({norm_mac})"

        try:
            entry_data = self.hass.data.get(DOMAIN, {}).get(
                self.config_entry.entry_id, {}
            )
            coordinator = entry_data.get("coordinator")
            if coordinator and coordinator.ap_stats:
                for mac, ap in coordinator.ap_stats.items():
                    norm_mac = RouterClient.normalize_mac(mac)
                    if not norm_mac:
                        continue
                    aps[norm_mac] = _format_label(norm_mac, ap.name, ap.area_id)
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Could not read AP stats: %s", exc)

        for mac in self.config_entry.options.get("node_area_map", {}):
            norm_mac = RouterClient.normalize_mac(mac)
            if norm_mac and norm_mac not in aps:
                aps[norm_mac] = _format_label(norm_mac, None)

        for mac in self.config_entry.options.get(CONF_DECO_ANCHORS, {}):
            norm_mac = RouterClient.normalize_mac(mac)
            if norm_mac and norm_mac not in aps:
                aps[norm_mac] = _format_label(norm_mac, None)

        return aps

    def _get_vacuum_segments(self) -> dict[str, str]:
        """Return dict of segment_id -> segment_name."""
        segments: dict[str, str] = {}
        configured_vacs = self.config_entry.options.get(CONF_VACUUM_ENTITIES, [])

        try:
            from .vacuum_helpers import discover_vacuum_maps

            sources = discover_vacuum_maps(
                self.hass, additional_entity_ids=configured_vacs
            )
            for src in sources:
                for seg in src.room_segments:
                    sid = str(seg.segment_id)
                    sname = seg.name or f"Room {sid}"
                    segments[sid] = (
                        f"{sname} (Segment {sid})" if sid not in sname else sname
                    )
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Could not read vacuum segments: %s", exc)

        for seg_id in self.config_entry.options.get("vacuum_room_mappings", {}):
            sid = str(seg_id)
            if sid not in segments:
                segments[sid] = f"Room {sid} (Segment {sid})"

        return segments

    def _discover_vacuum_entity_ids(self) -> list[str]:
        """Return entity IDs of vacuum map image/camera entities."""
        try:
            from .vacuum_helpers import discover_vacuum_maps

            sources = discover_vacuum_maps(self.hass)
            return [s.entity_id for s in sources]
        except Exception:  # noqa: BLE001
            return []

    def _get_known_clients(self) -> dict[str, str]:
        """Return dict of client_mac -> display name / hostname from coordinator, device_trackers, and registry."""
        clients: dict[str, str] = {}
        from homeassistant.helpers import device_registry as dr

        from .clients.base import RouterClient

        # 1. Read live coordinator router clients
        try:
            entry_data = self.hass.data.get(DOMAIN, {}).get(
                self.config_entry.entry_id, {}
            )
            coordinator = entry_data.get("coordinator")
            if coordinator and coordinator.router_clients:
                for mac, client in coordinator.router_clients.items():
                    norm_mac = RouterClient.normalize_mac(mac)
                    if norm_mac:
                        name_part = client.hostname or client.ip or f"Client {norm_mac}"
                        clients[norm_mac] = f"{name_part} ({norm_mac})"
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Could not read client list: %s", exc)

        # 2. Discover clients from HA device_tracker entities
        for eid in self.hass.states.async_entity_ids("device_tracker"):
            state = self.hass.states.get(eid)
            if not state:
                continue
            attrs = state.attributes
            raw_mac = (
                attrs.get("mac") or attrs.get("mac_address") or attrs.get("wifi_mac")
            )
            if raw_mac:
                norm_mac = RouterClient.normalize_mac(str(raw_mac))
                if norm_mac and norm_mac not in clients:
                    name_part = (
                        attrs.get("friendly_name")
                        or attrs.get("host_name")
                        or attrs.get("hostname")
                        or state.name
                        or eid
                    )
                    clients[norm_mac] = f"{name_part} ({norm_mac})"

        # 3. Discover network client devices from Device Registry
        dev_reg = dr.async_get(self.hass)
        dev_list = get_device_entries(dev_reg)
        for device in dev_list:
            dev_name = device.name_by_user or device.name or device.model
            if not dev_name:
                continue
            for conn in device.connections:
                if len(conn) >= 2:
                    norm = RouterClient.normalize_mac(str(conn[1]))
                    if norm and norm not in clients:
                        clients[norm] = f"{dev_name} ({norm})"

        # 4. Include configured person_tags overrides
        person_tags = self.config_entry.options.get(CONF_PERSON_TAGS, {})
        for mac, data in person_tags.items():
            norm_mac = RouterClient.normalize_mac(mac)
            if norm_mac and norm_mac not in clients:
                name = data.get("person_name") if isinstance(data, dict) else str(data)
                clients[norm_mac] = f"{name or 'Tag'} ({norm_mac})"

        return clients

    def _discover_client_options(self) -> list[selector.SelectOptionDict]:
        """Return SelectOptionDict list for known clients to select as stationary."""
        known = self._get_known_clients()
        return [
            selector.SelectOptionDict(value=mac, label=label)
            for mac, label in sorted(known.items(), key=lambda item: item[1].lower())
        ]
