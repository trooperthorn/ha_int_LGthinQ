"""Energy sensor fetch scheduling on the Home Assistant harness; no live LG calls."""

import asyncio
from datetime import datetime, time, timedelta
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from freezegun.api import FrozenDateTimeFactory

from homeassistant.const import CONF_ACCESS_TOKEN, CONF_COUNTRY
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.lg_thinq_extended.client import ThinQAPIException
from custom_components.lg_thinq_extended.client.integration.homeassistant.api import (
    _async_create_ha_bridges,
)
from custom_components.lg_thinq_extended.const import CONF_CONNECT_CLIENT_ID, DOMAIN
from custom_components.lg_thinq_extended.coordinator import DeviceDataUpdateCoordinator
from custom_components.lg_thinq_extended.energy_usage import (
    STARTUP_JITTER,
    EnergyUsageFetcher,
)
from custom_components.lg_thinq_extended.sensor import (
    ENERGY_USAGE_SENSORS,
    ThinQEnergySensorEntity,
)

FIXTURES = json.loads((Path(__file__).parent / "fixtures/appliances.json").read_text())
PROPERTY = "energyUsage"
KEYS = ("today", "yesterday", "this_month", "last_month")


def _range(period: str, start: str, end: str) -> list[datetime]:
    if period == "MONTHLY":
        first, last = datetime.strptime(start, "%Y%m"), datetime.strptime(end, "%Y%m")
        months = []
        while first <= last:
            months.append(first)
            first = (first + timedelta(days=32)).replace(day=1)
        return months
    first, last = datetime.strptime(start, "%Y%m%d"), datetime.strptime(end, "%Y%m%d")
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


def usage_response(device_id, prop, period, start, end, **_):
    """Answer like LG's documented shape: one dated row per day or month.

    Each row's amount encodes its date (YYYYMMDD or YYYYMM) so tests can tell
    which row reached which sensor.
    """
    fmt = "%Y%m" if period == "MONTHLY" else "%Y%m%d"
    rows = [{"usedDate": day.strftime(fmt), "useAmount": int(day.strftime(fmt))}
            for day in _range(period, start, end)]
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
    # Daily (MONTHLY) fetches at 03:00 local, so tests can predict them.
    coordinator.update_energy_at_time_of_day = time(3, 0)
    return coordinator, api


def _sensors(hass: HomeAssistant, coordinator) -> dict[str, ThinQEnergySensorEntity]:
    """Create the four period sensors over one shared fetcher, as the platform does."""
    fetcher = EnergyUsageFetcher(coordinator, PROPERTY)
    sensors = {}
    for description in ENERGY_USAGE_SENSORS:
        entity = ThinQEnergySensorEntity(
            coordinator, description, PROPERTY, description.key, fetcher)
        entity.hass = hass
        entity.entity_id = f"sensor.washer_energy_{description.key}"
        # State writes need a platform; the schedule under test does not.
        entity.async_write_ha_state = MagicMock()
        sensors[description.key] = entity
    return sensors


async def _advance(hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _periods(calls: AsyncMock) -> list[tuple[str, str, str]]:
    return [call.args[2:5] for call in calls.await_args_list]


async def _remove(sensors) -> None:
    """Remove the sensors as an entry unload does; on_remove callbacks run."""
    for entity in sensors.values():
        await entity.async_remove(force_remove=True)


async def _added(hass, freezer, sensors) -> None:
    with patch("custom_components.lg_thinq_extended.energy_usage.random.uniform",
               return_value=30):
        for entity in sensors.values():
            await entity.async_added_to_hass()
    await _advance(hass, freezer, timedelta(seconds=31))


async def test_four_sensors_share_one_daily_and_one_monthly_request(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to("2026-12-06 12:00:00-08:00")
    coordinator, api = await _washer(hass)
    calls = api.async_get_device_energy_usage
    sensors = _sensors(hass, coordinator)

    with patch("custom_components.lg_thinq_extended.energy_usage.random.uniform",
               return_value=30):
        for entity in sensors.values():
            await entity.async_added_to_hass()
    # Startup is jittered: nothing yet, then two requests, not four.
    await hass.async_block_till_done()
    assert calls.await_count == 0
    await _advance(hass, freezer, timedelta(seconds=31))
    assert _periods(calls) == [("DAILY", "20261205", "20261206"),
                               ("MONTHLY", "202611", "202612")]
    assert {key: sensors[key].native_value for key in KEYS} == {
        "today": 20261206, "yesterday": 20261205,
        "this_month": 202612, "last_month": 202611}
    assert all(sensors[key].available for key in KEYS)
    assert sensors["today"].last_reset == dt_util.start_of_local_day(
        datetime(2026, 12, 6).date())
    assert sensors["yesterday"].last_reset is None
    assert sensors["today"].extra_state_attributes["error"] is None

    # A full day: 24 hourly DAILY requests and one MONTHLY at 03:00.
    for _ in range(24):
        await _advance(hass, freezer, timedelta(hours=1))
    periods = _periods(calls)[2:]
    assert periods.count(("MONTHLY", "202611", "202612")) == 1
    assert len([p for p in periods if p[0] == "DAILY"]) == 24
    # After midnight the window moves with the date.
    assert ("DAILY", "20261206", "20261207") in periods
    assert sensors["today"].native_value == 20261207
    assert sensors["yesterday"].native_value == 20261206

    await _remove(sensors)


async def test_manual_update_keeps_one_fetch_chain(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """homeassistant.update_entity must not start another hourly fetch chain."""
    freezer.move_to("2026-12-06 12:00:00-08:00")
    coordinator, api = await _washer(hass)
    calls = api.async_get_device_energy_usage
    sensors = _sensors(hass, coordinator)
    await _added(hass, freezer, sensors)
    assert calls.await_count == 2

    # Two manual refreshes, as the homeassistant.update_entity action makes.
    await sensors["today"].async_update()
    await sensors["today"].async_update()
    assert calls.await_count == 4

    # One request an hour later, not three.
    await _advance(hass, freezer, timedelta(hours=1))
    assert calls.await_count == 5
    await _advance(hass, freezer, timedelta(hours=1))
    assert calls.await_count == 6

    # Removing every sensor stops the schedule.
    await _remove(sensors)
    await _advance(hass, freezer, timedelta(hours=3))
    assert calls.await_count == 6


async def test_concurrent_updates_share_one_request(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to("2026-12-06 12:00:00-08:00")
    coordinator, api = await _washer(hass)
    calls = api.async_get_device_energy_usage
    sensors = _sensors(hass, coordinator)
    await _added(hass, freezer, sensors)

    gate = asyncio.Event()

    async def slow(*args, **kwargs):
        await gate.wait()
        return usage_response(*args, **kwargs)

    calls.side_effect = slow
    pending = [hass.async_create_task(sensors[key].async_update())
               for key in ("today", "yesterday")]
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*pending)
    assert calls.await_count == 3
    await _remove(sensors)


async def test_missing_row_is_unavailable_not_zero(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to("2026-12-06 00:20:00-08:00")
    coordinator, api = await _washer(hass)

    def no_row_for_today(device_id, prop, period, start, end, **_):
        response = usage_response(device_id, prop, period, start, end)
        if period == "DAILY":
            response["result"]["dataList"] = response["result"]["dataList"][:1]
        return response

    api.async_get_device_energy_usage.side_effect = no_row_for_today
    sensors = _sensors(hass, coordinator)
    await _added(hass, freezer, sensors)

    assert sensors["yesterday"].native_value == 20261205
    assert sensors["today"].native_value is None
    assert not sensors["today"].available
    assert sensors["today"].extra_state_attributes["error"] == "no_record"
    await _remove(sensors)


async def test_failure_keeps_last_good_value_and_reports_code(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    freezer.move_to("2026-12-06 12:00:00-08:00")
    coordinator, api = await _washer(hass)
    sensors = _sensors(hass, coordinator)
    await _added(hass, freezer, sensors)

    api.async_get_device_energy_usage.side_effect = ThinQAPIException("1306", "rate", {})
    await _advance(hass, freezer, timedelta(hours=1))
    today = sensors["today"]
    assert not today.available
    assert today.extra_state_attributes["error"] == "1306"
    assert today.extra_state_attributes["last_good_value"] == 20261206
    # The monthly sensors were not part of the failed request.
    assert sensors["this_month"].available
    await _remove(sensors)


async def test_rows_without_dates_fall_back_to_one_request_per_period(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """If deployed LG rows lack usedDate, keep the old per-period requests."""
    freezer.move_to("2026-12-06 12:00:00-08:00")
    coordinator, api = await _washer(hass)

    def undated(device_id, prop, period, start, end, **_):
        days = _range(period, start, end)
        return {"result": {"dataList": [{prop: 7 * len(days)}]}}

    api.async_get_device_energy_usage.side_effect = undated
    calls = api.async_get_device_energy_usage
    sensors = _sensors(hass, coordinator)
    await _added(hass, freezer, sensors)

    assert _periods(calls) == [
        ("DAILY", "20261205", "20261206"),   # dated attempt, no usedDate
        ("DAILY", "20261206", "20261206"),
        ("DAILY", "20261205", "20261205"),
        ("MONTHLY", "202612", "202612"),
        ("MONTHLY", "202611", "202611"),
    ]
    assert {key: sensors[key].native_value for key in KEYS} == dict.fromkeys(KEYS, 7)

    # The old schedule: only today each hour.
    await _advance(hass, freezer, timedelta(hours=1))
    assert _periods(calls)[-1] == ("DAILY", "20261206", "20261206")
    assert calls.await_count == 6
    await _remove(sensors)
