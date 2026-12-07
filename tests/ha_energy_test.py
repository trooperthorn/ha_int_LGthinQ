"""Energy sensor fetch scheduling on the Home Assistant harness; no live LG calls."""

from datetime import datetime, timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from freezegun.api import FrozenDateTimeFactory

from homeassistant.const import CONF_ACCESS_TOKEN, CONF_COUNTRY
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.lg_thinq_extended.client.integration.homeassistant.api import (
    _async_create_ha_bridges,
)
from custom_components.lg_thinq_extended.const import CONF_CONNECT_CLIENT_ID, DOMAIN
from custom_components.lg_thinq_extended.coordinator import DeviceDataUpdateCoordinator
from custom_components.lg_thinq_extended.sensor import (
    ENERGY_USAGE_SENSORS,
    ThinQEnergySensorEntity,
)

FIXTURES = json.loads((Path(__file__).parent / "fixtures/appliances.json").read_text())
PROPERTY = "energyUsage"


def usage_response(device_id, prop, period, start, end, **_):
    """Answer like LG's documented shape: one dated row per day or month."""
    if period == "MONTHLY":
        first = datetime.strptime(start, "%Y%m")
        last = datetime.strptime(end, "%Y%m")
        days, fmt = [], "%Y%m"
        while first <= last:
            days.append(first)
            first = (first + timedelta(days=32)).replace(day=1)
    else:
        first = datetime.strptime(start, "%Y%m%d")
        last = datetime.strptime(end, "%Y%m%d")
        days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
        fmt = "%Y%m%d"
    rows = [{"usedDate": day.strftime(fmt), "useAmount": 100} for day in days]
    return {"resultCode": "0000", "result": {"property": [prop], "dataList": rows}}


async def _washer(hass: HomeAssistant):
    """Build a real washer coordinator whose LG calls are mocks."""
    fixture = next(item for item in FIXTURES if item["type"] == "DEVICE_WASHER")
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_ACCESS_TOKEN: "t", CONF_CONNECT_CLIENT_ID: "c", CONF_COUNTRY: "US"},
    )
    entry.add_to_hass(hass)
    api = SimpleNamespace(
        async_get_device_profile=AsyncMock(return_value=fixture["profile"]),
        async_get_device_energy_profile=AsyncMock(
            return_value={"result": {"property": [PROPERTY]}}
        ),
        async_get_device_status=AsyncMock(return_value=fixture["state"]),
        async_get_device_energy_usage=AsyncMock(side_effect=usage_response),
        states={},
    )
    info = {"deviceId": "washer", "deviceInfo": {
        "deviceType": "DEVICE_WASHER", "modelName": "test", "alias": "Washer",
        "reportable": True}}
    bridge = (await _async_create_ha_bridges(api, info))[0]
    coordinator = DeviceDataUpdateCoordinator(hass, entry, bridge)
    coordinator.monitoring.store = MagicMock(
        async_load=AsyncMock(return_value=None), async_save=AsyncMock(),
        async_delay_save=MagicMock())
    await coordinator.monitoring.load()
    coordinator.data = await coordinator._async_update_data()
    return coordinator, api


def _energy_entity(hass: HomeAssistant, coordinator, key: str) -> ThinQEnergySensorEntity:
    description = next(d for d in ENERGY_USAGE_SENSORS if d.key == key)
    entity = ThinQEnergySensorEntity(coordinator, description, PROPERTY, key)
    entity.hass = hass
    entity.entity_id = f"sensor.washer_energy_{key}"
    # State writes need a platform; the schedule under test does not.
    entity.async_write_ha_state = MagicMock()
    return entity


async def _advance(hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_manual_update_keeps_one_fetch_chain(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """homeassistant.update_entity must not start another hourly fetch chain."""
    freezer.move_to("2026-12-06 12:00:00+00:00")
    coordinator, api = await _washer(hass)
    calls = api.async_get_device_energy_usage
    entity = _energy_entity(hass, coordinator, "today")

    await entity.async_added_to_hass()
    assert calls.await_count == 1

    # Two manual refreshes, as the homeassistant.update_entity action makes.
    await entity.async_update()
    await entity.async_update()
    assert calls.await_count == 3

    # One timer fires an hour later, not three.
    await _advance(hass, freezer, timedelta(hours=1, minutes=1))
    assert calls.await_count == 4
    await _advance(hass, freezer, timedelta(hours=1, minutes=1))
    assert calls.await_count == 5

    # Removal cancels the remaining timer.
    await entity.async_will_remove_from_hass()
    await _advance(hass, freezer, timedelta(hours=3))
    assert calls.await_count == 5
