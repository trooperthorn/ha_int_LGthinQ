"""Device registry cleanup reuses the setup inventory instead of a second GET /devices."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.const import CONF_ACCESS_TOKEN, CONF_COUNTRY
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant.common import MockConfigEntry

from custom_components.lg_thinq_extended import async_cleanup_device_registry
from custom_components.lg_thinq_extended.const import CONF_CONNECT_CLIENT_ID, DOMAIN


def _entry_with_devices(hass: HomeAssistant, *device_ids: str) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ACCESS_TOKEN: "t", CONF_CONNECT_CLIENT_ID: "c", CONF_COUNTRY: "US"},
    )
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    for device_id in device_ids:
        registry.async_get_or_create_from_info(
            config_entry_id=entry.entry_id,
            device_info=dr.DeviceInfo(identifiers={(DOMAIN, device_id)}),
        )
    return entry


def _registered(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    return {
        identifier
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        for _, identifier in device.identifiers
    }


async def test_cleanup_reuses_setup_inventory(hass: HomeAssistant) -> None:
    entry = _entry_with_devices(hass, "kept", "kept_dryer", "removed")
    api = SimpleNamespace(
        inventory={"kept": "Laundry"},
        async_get_device_list=AsyncMock(),
    )

    await async_cleanup_device_registry(hass, entry, api)

    api.async_get_device_list.assert_not_awaited()
    # WashTower halves carry a location suffix on the cloud device ID.
    assert _registered(hass, entry) == {"kept", "kept_dryer"}


async def test_cleanup_fetches_when_no_snapshot(hass: HomeAssistant) -> None:
    """A client without a retained snapshot still confirms removals with LG."""
    entry = _entry_with_devices(hass, "kept", "removed")
    api = SimpleNamespace(
        inventory=None,
        async_get_device_list=AsyncMock(
            return_value=[{"deviceId": "kept", "deviceInfo": {"alias": "Fridge"}}]
        ),
    )

    await async_cleanup_device_registry(hass, entry, api)

    api.async_get_device_list.assert_awaited_once()
    assert _registered(hass, entry) == {"kept"}
