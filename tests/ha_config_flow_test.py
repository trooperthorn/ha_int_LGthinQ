"""Setup, reauthentication and reconfigure flows on the Home Assistant harness."""

from collections.abc import Generator
import hashlib
from unittest.mock import AsyncMock, patch

from aiohttp import ClientError
import pytest

from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_COUNTRY
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lg_thinq_extended.client import ThinQAPIException
from custom_components.lg_thinq_extended.const import CONF_CONNECT_CLIENT_ID, DOMAIN

DEVICE_LIST = (
    "custom_components.lg_thinq_extended.client.transport.ThinQApi.async_get_device_list"
)
FRIDGE = "a" * 64
WASHER = "b" * 64
CLIENT_ID = "home-assistant-fixed"


def _inventory(*device_ids: str) -> list[dict]:
    return [
        {
            "deviceId": device_id,
            "deviceInfo": {"deviceType": "DEVICE_REFRIGERATOR", "modelName": "test",
                           "alias": f"Appliance {index}"},
        }
        for index, device_id in enumerate(device_ids)
    ]


def _uid(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@pytest.fixture(autouse=True)
def no_setup() -> Generator[None]:
    """A successful flow reloads the entry; never reach LG from a test."""
    with (
        patch("custom_components.lg_thinq_extended.async_setup_entry", return_value=True),
        patch("custom_components.lg_thinq_extended.async_unload_entry", return_value=True),
    ):
        yield


@pytest.fixture
def entry(hass: HomeAssistant) -> MockConfigEntry:
    """An entry whose registered appliance is FRIDGE."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        title="LG ThinQ",
        unique_id=_uid("old-token"),
        data={CONF_ACCESS_TOKEN: "old-token", CONF_CONNECT_CLIENT_ID: CLIENT_ID,
              CONF_COUNTRY: "US"},
    )
    config_entry.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create_from_info(
        config_entry_id=config_entry.entry_id,
        device_info=dr.DeviceInfo(identifiers={(DOMAIN, FRIDGE)}),
    )
    return config_entry


async def test_user_creates_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    with patch(DEVICE_LIST, AsyncMock(return_value=_inventory(FRIDGE))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ACCESS_TOKEN: "token", CONF_COUNTRY: "US"}
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_ACCESS_TOKEN] == "token"
    assert result["data"][CONF_CONNECT_CLIENT_ID].startswith("home-assistant-")
    assert result["result"].unique_id == _uid("token")


@pytest.mark.parametrize(
    ("side_effect", "error"),
    [
        (ThinQAPIException("1304", "terms", {}), "not_acceptable_terms"),
        (ThinQAPIException("1103", "token", {}), "invalid_token"),
        (ThinQAPIException("1309", "api", {}), "not_allowed_api_again"),
        (ClientError(), "cannot_connect"),
        (TimeoutError(), "cannot_connect"),
    ],
)
async def test_user_errors(hass: HomeAssistant, side_effect: Exception, error: str) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    with patch(DEVICE_LIST, AsyncMock(side_effect=side_effect)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ACCESS_TOKEN: "token", CONF_COUNTRY: "US"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}


async def test_reauth_empty_form_retries_saved_token(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    """After accepting new terms in the LG app, the saved token can be retried as is."""
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    with patch(DEVICE_LIST, AsyncMock(return_value=_inventory(FRIDGE))):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_ACCESS_TOKEN] == "old-token"
    assert entry.unique_id == _uid("old-token")


async def test_reauth_new_token_keeps_client_id(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    result = await entry.start_reauth_flow(hass)
    with patch(DEVICE_LIST, AsyncMock(return_value=_inventory(FRIDGE, WASHER))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ACCESS_TOKEN: "new-token"}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_ACCESS_TOKEN] == "new-token"
    assert entry.data[CONF_CONNECT_CLIENT_ID] == CLIENT_ID
    assert entry.unique_id == _uid("new-token")


async def test_reauth_terms_error_then_success(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    result = await entry.start_reauth_flow(hass)
    with patch(DEVICE_LIST, AsyncMock(side_effect=ThinQAPIException("1304", "terms", {}))):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "not_acceptable_terms"}
    with patch(DEVICE_LIST, AsyncMock(return_value=_inventory(FRIDGE))):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"


async def test_reauth_rejects_other_account(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    result = await entry.start_reauth_flow(hass)
    with patch(DEVICE_LIST, AsyncMock(return_value=_inventory(WASHER))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ACCESS_TOKEN: "stranger-token"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert entry.data[CONF_ACCESS_TOKEN] == "old-token"


async def test_reauth_rejects_token_of_another_entry(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=_uid("other-token"), data={}).add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    with patch(DEVICE_LIST, AsyncMock(return_value=_inventory(FRIDGE))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ACCESS_TOKEN: "other-token"}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_ACCESS_TOKEN] == "old-token"


async def test_reconfigure_country_keeps_token(
    hass: HomeAssistant, entry: MockConfigEntry
) -> None:
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure"
    with patch(DEVICE_LIST, autospec=True, return_value=_inventory(FRIDGE)) as device_list:
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_COUNTRY: "CA"}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    # The token was validated against the new country's endpoint.
    api = device_list.call_args.args[0]
    assert api._country_code == "CA"
    assert api._client_id == CLIENT_ID
    assert dict(entry.data) == {CONF_ACCESS_TOKEN: "old-token", CONF_CONNECT_CLIENT_ID: CLIENT_ID,
                                CONF_COUNTRY: "CA"}


async def test_reconfigure_without_registered_devices_accepts_token(
    hass: HomeAssistant,
) -> None:
    config_entry = MockConfigEntry(
        domain=DOMAIN, unique_id=_uid("old-token"),
        data={CONF_ACCESS_TOKEN: "old-token", CONF_CONNECT_CLIENT_ID: CLIENT_ID, CONF_COUNTRY: "US"},
    )
    config_entry.add_to_hass(hass)
    result = await config_entry.start_reconfigure_flow(hass)
    with patch(DEVICE_LIST, AsyncMock(return_value=_inventory(WASHER))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_ACCESS_TOKEN: "new-token", CONF_COUNTRY: "US"}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert config_entry.data[CONF_ACCESS_TOKEN] == "new-token"
