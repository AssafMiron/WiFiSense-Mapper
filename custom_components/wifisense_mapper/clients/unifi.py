"""WiFiSense Mapper — UniFi Router Client.

Design principle: bridge through the existing HA ``unifi`` integration's
entity states rather than duplicating credentials or implementing a
separate UniFi controller API client.

This avoids:
  - Re-authentication / credential duplication.
  - Breaking when the UniFi controller updates its API.
  - Conflicting with HA's official UniFi integration.

How it works:
  1. We scan the entity registry for ``device_tracker.*`` entities
     belonging to the ``unifi`` platform.
  2. Each tracker entity represents a known WiFi client; we read its
     state (home/not_home/room) and attributes (ip, mac, ssid, etc.)
     from ``hass.states``.
  3. AP-level stats (if available) are read from ``sensor.*`` entities
     on the same UniFi platform.

If the unifi integration is not loaded, this client returns empty lists
and logs a warning — it does NOT fall back to direct HTTP to avoid
credential duplication.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from ..const import ISSUE_COMPANION_UNREACHABLE, ISSUE_UNIFI_NOT_LOADED
from .base import APStats, ClientInfo, RouterClient

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


class UniFiClient(RouterClient):
    """Reads UniFi client data by bridging the existing unifi HA integration."""

    def __init__(self, hass: HomeAssistant) -> None:
        # No credentials needed — we read from HA state machine
        super().__init__(host="", username="", password="")
        self._hass = hass
        self._companion_host: str = ""

    @property
    def is_bridge_mode(self) -> bool:
        """Return True because UniFi always operates in HA Bridge mode."""
        return True

    @property
    def companion_integration(self) -> str | None:
        """Return the companion HA integration domain."""
        return "unifi"

    @property
    def effective_host(self) -> str:
        """Return the effective UniFi controller host/IP from HA config entry."""
        return self._companion_host or self.host

    def _get_companion_host_and_failed_entries(self) -> tuple[str, list]:
        """Inspect HA unifi config entries for host and setup error states."""
        from homeassistant.config_entries import ConfigEntryState

        from ..router_discovery import clean_host

        failed_states = {
            ConfigEntryState.SETUP_RETRY,
            ConfigEntryState.SETUP_ERROR,
            ConfigEntryState.MIGRATION_ERROR,
        }
        host = ""
        failed_entries: list = []
        config_entries = getattr(self._hass, "config_entries", None)
        if config_entries is None or not hasattr(config_entries, "async_entries"):
            return ("", [])
        for entry in config_entries.async_entries("unifi"):
            data = entry.data or {}
            cleaned = clean_host(data.get("host") or entry.title or "")
            if cleaned and not host:
                host = cleaned
            if entry.state in failed_states:
                failed_entries.append(entry)
        return (host, failed_entries)

    async def async_connect(self) -> bool:
        """Check that the unifi integration is loaded."""
        if "unifi" not in self._hass.config.components:
            self.connection_issue_type = ISSUE_UNIFI_NOT_LOADED
            self.last_error = (
                "UniFi Network integration is not loaded in Home Assistant. "
                "Install and configure the UniFi integration first."
            )
            _LOGGER.warning("%s", self.last_error)
            self._connected = False
            return False
        companion_host, _failed = self._get_companion_host_and_failed_entries()
        if companion_host:
            self._companion_host = companion_host
        self._connected = True
        self.last_error = None
        self.connection_issue_type = None
        _LOGGER.debug("UniFi bridge active — reading from HA entity states.")
        return True

    async def async_get_clients(self) -> list[ClientInfo]:
        """Return WiFi clients by reading unifi device_tracker entities."""
        if not self._connected and not await self.async_connect():
            return []

        from homeassistant.helpers import entity_registry as er

        from ..registry_helpers import get_entity_entries

        result: list[ClientInfo] = []
        entity_registry = er.async_get(self._hass)
        total_trackers = 0
        available_trackers = 0
        unavailable_trackers = 0

        for entry in get_entity_entries(entity_registry):
            if entry.platform != "unifi" or entry.domain != "device_tracker":
                continue
            total_trackers += 1
            state = self._hass.states.get(entry.entity_id)
            if state is None:
                continue
            if state.state in ("unavailable", "unknown"):
                unavailable_trackers += 1
                continue

            available_trackers += 1
            attrs = state.attributes
            mac_raw = attrs.get("mac") or entry.unique_id or ""
            if not mac_raw:
                continue

            norm_mac = self.normalize_mac(mac_raw)
            if not norm_mac:
                continue

            result.append(
                ClientInfo(
                    mac=norm_mac,
                    ip=attrs.get("ip"),
                    hostname=attrs.get("hostname") or attrs.get("friendly_name"),
                    # UniFi tracker entities may include rssi in attributes
                    rssi=attrs.get("rssi") or attrs.get("signal"),
                    ap_mac=self.normalize_mac(attrs.get("ap_mac", "") or "") or None,
                    ssid=attrs.get("ssid") or attrs.get("network"),
                    band=attrs.get("band"),
                    extra={
                        "via_unifi": True,
                        "is_home": state.state == "home",
                        "entity_id": entry.entity_id,
                        "vlan": attrs.get("vlan"),
                    },
                )
            )

        companion_host, failed_entries = self._get_companion_host_and_failed_entries()
        if companion_host:
            self._companion_host = companion_host

        if available_trackers == 0 and (total_trackers > 0 or failed_entries):
            host_label = self._companion_host or "configured controller"
            self._connected = False
            self.connection_issue_type = ISSUE_COMPANION_UNREACHABLE
            if failed_entries and total_trackers == 0:
                entry_states = ", ".join(str(e.state) for e in failed_entries)
                self.last_error = (
                    f"Companion integration 'unifi' at {host_label} failed setup "
                    f"(state: {entry_states})."
                )
            else:
                self.last_error = (
                    f"All {unavailable_trackers}/{total_trackers} 'unifi' "
                    f"device_tracker entities are unavailable/unknown "
                    f"(controller: {host_label})."
                )
            return []

        self._connected = True
        self.last_error = None
        self.connection_issue_type = None
        _LOGGER.debug("UniFi bridge returned %d clients", len(result))
        return result

    async def async_get_ap_stats(self) -> list[APStats]:
        """Return AP stats by reading unifi sensor entities (if available).

        UniFi exposes per-AP sensor entities for some controller versions;
        we read them opportunistically and return empty list if absent.
        """
        if "unifi" not in self._hass.config.components:
            return []

        from homeassistant.helpers import device_registry as dr
        from homeassistant.helpers import entity_registry as er

        from ..registry_helpers import get_entity_entries

        result: list[APStats] = []
        entity_registry = er.async_get(self._hass)
        device_registry = dr.async_get(self._hass)

        # Collect sensor entities from the unifi platform that look AP-like
        ap_entities: dict[str, list] = {}
        for entry in get_entity_entries(entity_registry):
            if entry.platform != "unifi" or entry.domain != "sensor":
                continue
            if entry.device_id:
                ap_entities.setdefault(entry.device_id, []).append(entry)

        for device_id, entries in ap_entities.items():
            device = device_registry.async_get(device_id)
            if device is None:
                continue

            # Extract MAC from device identifiers (unifi uses MAC as identifier)
            mac_raw = ""
            for domain, identifier in device.identifiers:
                if domain == "unifi":
                    mac_raw = identifier
                    break
            if not mac_raw:
                continue

            norm_mac = self.normalize_mac(mac_raw)
            if not norm_mac:
                continue

            ap = APStats(
                mac=norm_mac,
                name=device.name,
                extra={"via_unifi": True, "device_id": device_id},
            )
            # Pull channel/client count from sensor states
            for entry in entries:
                state = self._hass.states.get(entry.entity_id)
                if state is None:
                    continue
                name_lower = (entry.name or entry.entity_id).lower()
                try:
                    val = float(state.state)
                except ValueError:
                    continue
                if "channel" in name_lower:
                    ap.channel = int(val)
                elif "client" in name_lower:
                    ap.client_count = int(val)
                elif "noise" in name_lower:
                    ap.noise_floor = int(val)

            result.append(ap)

        return result

    async def async_disconnect(self) -> None:
        """No resources to clean up — we only read HA state machine."""
        self._connected = False
