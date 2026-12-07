"""Repair issue for an access token that lacks LG API permissions (error 1309).

A Personal Access Token carries only the features chosen when it was created
on LG's PAT page. A request outside them fails with NOT_ALLOWED_API_AGAIN
(1309), which otherwise shows up only as an energy sensor or a control that
keeps failing with a code. The issue names the affected API areas and clears
itself when a request in each of them succeeds, for example after the token
is replaced.
"""

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN, THINQ_PAT_URL

# Areas from ThinQGuardedApi.api_area, named for the user. Device IDs never
# reach the issue text.
AREA_NAMES = {
    "control": "device control",
    "energy": "energy usage",
    "mqtt": "MQTT client registration",
    "status": "device list and status",
    "subscription": "push and event subscriptions",
}


def scope_issue_id(entry_id: str) -> str:
    """Return the repair issue ID for one config entry."""
    return f"pat_scope_missing_{entry_id}"


@callback
def async_update_scope_issue(hass: HomeAssistant, entry_id: str, areas: list[str]) -> None:
    """Raise the issue for the denied areas, or clear it when none remain."""
    if not areas:
        ir.async_delete_issue(hass, DOMAIN, scope_issue_id(entry_id))
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        scope_issue_id(entry_id),
        config_entry_id=entry_id,
        is_fixable=False,
        is_persistent=False,
        learn_more_url=THINQ_PAT_URL,
        severity=ir.IssueSeverity.ERROR,
        translation_key="pat_scope_missing",
        translation_placeholders={
            "areas": ", ".join(AREA_NAMES.get(area, area) for area in areas),
            "pat_url": THINQ_PAT_URL,
        },
    )


@callback
def async_watch_scopes(hass: HomeAssistant, entry_id: str, thinq_api) -> None:
    """Report the client's denied API areas as a repair issue."""

    @callback
    def changed(areas: list[str]) -> None:
        async_update_scope_issue(hass, entry_id, areas)

    thinq_api.on_scope_change = changed
