"""Error 1309 raises a repair issue naming the denied API areas, and clears it."""

import json
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lg_thinq_extended.api import ThinQGuardedApi
from custom_components.lg_thinq_extended.client import ThinQAPIException
from custom_components.lg_thinq_extended.const import DOMAIN
from custom_components.lg_thinq_extended.scope_issue import (
    async_update_scope_issue,
    async_watch_scopes,
    scope_issue_id,
)


class Response:
    def __init__(self, status=200, body=None, error=None):
        self.status = status
        self.body = json.dumps({"error": error} if error else {"response": body})
        self.headers = {}

    async def text(self):
        return self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


NOT_ALLOWED = Response(400, error={"code": "1309"})


def _entry(hass: HomeAssistant) -> str:
    """Issues link to their config entry, which must exist."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="entry")
    entry.add_to_hass(hass)
    return entry.entry_id


def _api(hass: HomeAssistant) -> tuple[ThinQGuardedApi, AsyncMock]:
    _entry(hass)
    session = type("Session", (), {})()
    session.request = AsyncMock(return_value=Response(body={}))
    api = ThinQGuardedApi(session=session, access_token="t", country_code="US", client_id="c")
    async_watch_scopes(hass, "entry", api)
    return api, session.request


def _issue(hass: HomeAssistant):
    return ir.async_get(hass).async_get_issue(DOMAIN, scope_issue_id("entry"))


async def test_denied_areas_raise_one_issue_and_clear_by_area(hass: HomeAssistant) -> None:
    api, request = _api(hass)

    request.return_value = NOT_ALLOWED
    with pytest.raises(ThinQAPIException):
        await api.async_get_device_energy_usage("secret-id", "energyUsage", "DAILY", "20261205", "20261206")
    with pytest.raises(ThinQAPIException):
        await api.async_post_device_control("secret-id", {"operation": {}})

    issue = _issue(hass)
    assert issue is not None
    assert issue.translation_key == "pat_scope_missing"
    assert issue.severity == ir.IssueSeverity.ERROR
    assert issue.translation_placeholders["areas"] == "device control, energy usage"
    # Device IDs never reach the issue text.
    assert "secret-id" not in json.dumps(issue.translation_placeholders)

    # A state read succeeding says nothing about energy or control.
    request.return_value = Response(body={})
    await api.async_get_device_status("secret-id")
    assert _issue(hass).translation_placeholders["areas"] == "device control, energy usage"

    request.return_value = Response(body={"resultCode": "0000", "result": {"dataList": []}})
    await api.async_get_device_energy_usage("secret-id", "energyUsage", "DAILY", "20261205", "20261206")
    assert _issue(hass).translation_placeholders["areas"] == "device control"

    request.return_value = Response(body={})
    await api.async_post_device_control("secret-id", {"operation": {}})
    assert _issue(hass) is None


async def test_other_errors_raise_no_issue(hass: HomeAssistant) -> None:
    api, request = _api(hass)
    request.return_value = Response(400, error={"code": "1222"})
    with pytest.raises(ThinQAPIException):
        await api.async_get_device_status("one")
    assert _issue(hass) is None


async def test_unload_clears_the_issue(hass: HomeAssistant) -> None:
    _entry(hass)
    async_update_scope_issue(hass, "entry", ["energy"])
    assert _issue(hass) is not None
    async_update_scope_issue(hass, "entry", [])
    assert _issue(hass) is None


@pytest.mark.parametrize(("endpoint", "area"), [
    ("devices", "status"),
    ("devices/abc/state", "status"),
    ("devices/abc/profile", "status"),
    ("devices/abc/control", "control"),
    ("devices/energy/abc/usage", "energy"),
    ("devices/energy/abc/profile", "energy"),
    ("push/abc/subscribe", "subscription"),
    ("event/abc/subscribe", "subscription"),
    ("push/devices", "subscription"),
    ("client/certificate", "mqtt"),
    ("route", "mqtt"),
])
def test_api_areas(endpoint: str, area: str) -> None:
    assert ThinQGuardedApi.api_area(endpoint) == area
