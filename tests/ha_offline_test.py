"""Offline appliances, recovery on push, and auth failures in the device coordinator."""

import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_COUNTRY
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable
from pytest_homeassistant.common import MockConfigEntry

# Importing the flow registers the reauth handler, as loading the integration would.
from custom_components.lg_thinq_extended import config_flow  # noqa: F401
from custom_components.lg_thinq_extended.client import ThinQAPIException
from custom_components.lg_thinq_extended.client.integration.homeassistant.api import (
    _async_create_ha_bridges,
)
from custom_components.lg_thinq_extended.const import CONF_CONNECT_CLIENT_ID, DOMAIN
from custom_components.lg_thinq_extended.coordinator import DeviceDataUpdateCoordinator
from custom_components.lg_thinq_extended.diagnostic_redaction import device_ref

FIXTURES = json.loads((Path(__file__).parent / "fixtures/appliances.json").read_text())
NOT_CONNECTED = ThinQAPIException("1222", "NOT_CONNECTED_DEVICE", {})


def _fixture(device_type: str) -> dict:
    return next(item for item in FIXTURES if item["type"] == device_type)


async def _coordinator(hass: HomeAssistant, device_type: str):
    """Build a real coordinator over a fixture appliance whose GET state is mockable."""
    fixture = _fixture(device_type)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ACCESS_TOKEN: "t", CONF_CONNECT_CLIENT_ID: "c", CONF_COUNTRY: "US"},
    )
    entry.add_to_hass(hass)
    api = SimpleNamespace(
        async_get_device_profile=AsyncMock(return_value=fixture["profile"]),
        async_get_device_energy_profile=AsyncMock(return_value=None),
        async_get_device_status=AsyncMock(return_value=fixture["state"]),
        states={},
    )
    info = {"deviceId": "appliance", "deviceInfo": {
        "deviceType": device_type, "modelName": "test", "alias": "Kitchen", "reportable": True}}
    bridge = (await _async_create_ha_bridges(api, info))[0]
    coordinator = DeviceDataUpdateCoordinator(hass, entry, bridge)
    coordinator.monitoring.store = MagicMock(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock(),
        async_delay_save=MagicMock())
    await coordinator.monitoring.load()
    return coordinator, api, entry


def _issue_id(coordinator) -> str:
    return f"appliance_offline_{device_ref(coordinator.unique_id)}"


async def test_offline_fridge_is_unreachable_with_repair_issue(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    coordinator, api, _ = await _coordinator(hass, "DEVICE_REFRIGERATOR")
    api.async_get_device_status.side_effect = NOT_CONNECTED
    caplog.set_level(logging.INFO)

    await coordinator.async_refresh()

    assert not coordinator.last_update_success
    assert isinstance(coordinator.last_exception, UpdateFailedUnreachable)
    # An offline appliance is reported once at info level, never at error level.
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    issue = ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(coordinator))
    assert issue is not None
    assert issue.translation_key == "appliance_offline"
    assert issue.translation_placeholders == {"name": "Kitchen"}


async def test_push_after_outage_fetches_full_state_and_clears_issue(
    hass: HomeAssistant,
) -> None:
    coordinator, api, _ = await _coordinator(hass, "DEVICE_REFRIGERATOR")
    api.async_get_device_status.side_effect = NOT_CONNECTED
    await coordinator.async_refresh()
    assert api.async_get_device_status.await_count == 1

    # The appliance comes back: GET state works again and it pushes a partial report.
    api.async_get_device_status.side_effect = None
    report = _fixture("DEVICE_REFRIGERATOR")["state"]
    coordinator.handle_update_status(report)
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert api.async_get_device_status.await_count == 2
    assert ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(coordinator)) is None
    # Entry unload runs this; it cancels the refresh debouncer's cooldown timer.
    await coordinator.async_shutdown()


async def test_push_while_healthy_does_not_poll(hass: HomeAssistant) -> None:
    coordinator, api, _ = await _coordinator(hass, "DEVICE_REFRIGERATOR")
    await coordinator.async_refresh()
    coordinator.handle_update_status(_fixture("DEVICE_REFRIGERATOR")["state"])
    await hass.async_block_till_done()
    assert api.async_get_device_status.await_count == 1


async def test_offline_washer_raises_no_issue(hass: HomeAssistant) -> None:
    """Washers leave LG's cloud whenever they are switched off; that is not a fault."""
    coordinator, api, _ = await _coordinator(hass, "DEVICE_WASHER")
    api.async_get_device_status.side_effect = NOT_CONNECTED
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(coordinator)) is None


@pytest.mark.parametrize("code", ["1103", "1304"])
async def test_auth_codes_start_reauth(hass: HomeAssistant, code: str) -> None:
    coordinator, api, entry = await _coordinator(hass, "DEVICE_WASHER")
    api.async_get_device_status.side_effect = ThinQAPIException(code, "auth", {})
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    flows = entry.async_get_active_flows(hass, {SOURCE_REAUTH})
    assert [flow["step_id"] for flow in flows] == ["reauth_confirm"]
