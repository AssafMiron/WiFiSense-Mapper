"""WiFiSense Mapper — Home Assistant Repair Issue Helpers.

Centralizes creation and cleanup of entry-scoped HA Repair issues so that
silent failure modes (stale router IPs, companion integration outages,
unassigned APs, offline CSI nodes, missing HA Areas) are surfaced directly
in **Settings → System → Repairs** with actionable remediation guidance.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from homeassistant.helpers import issue_registry as ir

from .const import (
    DOCS_TROUBLESHOOTING_URL,
    DOMAIN,
    ISSUE_COMPANION_UNREACHABLE,
    ISSUE_CSI_NODES_UNAVAILABLE,
    ISSUE_NO_AREAS_CONFIGURED,
    ISSUE_ROUTER_MISSING_CREDENTIALS,
    ISSUE_ROUTER_UNREACHABLE,
    ISSUE_STALE_PERSON_MAC,
    ISSUE_UNASSIGNED_APS,
    ISSUE_UNIFI_NOT_LOADED,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

ROUTER_ISSUE_KEYS: tuple[str, ...] = (
    ISSUE_ROUTER_UNREACHABLE,
    ISSUE_COMPANION_UNREACHABLE,
    ISSUE_ROUTER_MISSING_CREDENTIALS,
    ISSUE_UNIFI_NOT_LOADED,
)

ALL_ISSUE_KEYS: tuple[str, ...] = (
    *ROUTER_ISSUE_KEYS,
    ISSUE_UNASSIGNED_APS,
    ISSUE_CSI_NODES_UNAVAILABLE,
    ISSUE_NO_AREAS_CONFIGURED,
    ISSUE_STALE_PERSON_MAC,
)


def issue_id_for_entry(issue_key: str, entry_id: str) -> str:
    """Build a deterministic issue_id scoped to a config entry."""
    return f"{issue_key}_{entry_id}"


def _hass_supports_issues(hass: HomeAssistant) -> bool:
    """Return True if hass looks like a real Home Assistant instance with issue registry support."""
    return isinstance(getattr(hass, "data", None), dict)


def async_create_entry_issue(
    hass: HomeAssistant,
    entry_id: str,
    issue_key: str,
    *,
    severity: ir.IssueSeverity,
    translation_placeholders: dict[str, str] | None = None,
    learn_more_url: str | None = DOCS_TROUBLESHOOTING_URL,
) -> str:
    """Create or update an entry-scoped HA Repair issue safely."""
    issue_id = issue_id_for_entry(issue_key, entry_id)
    if not _hass_supports_issues(hass):
        return issue_id

    try:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=severity,
            translation_key=issue_key,
            translation_placeholders=translation_placeholders,
            learn_more_url=learn_more_url,
        )
    except (AttributeError, TypeError, KeyError) as exc:
        _LOGGER.debug("Skipping HA repair issue creation for %s: %s", issue_id, exc)

    return issue_id


def async_delete_entry_issue(
    hass: HomeAssistant,
    entry_id: str,
    issue_key: str,
) -> None:
    """Delete an entry-scoped HA Repair issue if present."""
    issue_id = issue_id_for_entry(issue_key, entry_id)
    if not _hass_supports_issues(hass):
        return

    try:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
    except (AttributeError, TypeError, KeyError) as exc:
        _LOGGER.debug("Skipping HA repair issue deletion for %s: %s", issue_id, exc)


def async_clear_router_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Delete all router-related Repair issues for a config entry."""
    for issue_key in ROUTER_ISSUE_KEYS:
        async_delete_entry_issue(hass, entry_id, issue_key)


def async_clear_all_entry_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Delete all WiFiSense Mapper Repair issues for a config entry."""
    for issue_key in ALL_ISSUE_KEYS:
        async_delete_entry_issue(hass, entry_id, issue_key)
