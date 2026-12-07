"""One shared LG energy schedule per property for its four period sensors.

Each period sensor used to send its own request: today every hour, and
yesterday, this month and last month once a day, which is 27 requests a day
and 4 at every start for each energy property. LG's OpenAPI export
(docs/lg-openapi.json) allows a DAILY range of up to 31 days and a MONTHLY
range of up to 12 months, and puts usedDate on every row. So one DAILY request
for yesterday and today each hour, and one MONTHLY request for last month and
this month each day, serve all four sensors: 25 requests a day and 2 at start.

Deployed energy responses have not been captured (OBSERVED_RUNS.md), so
whether LG really sends usedDate is unverified. When a response has no
usedDate on any row, this property falls back for the rest of the session to
one request per period on the old schedule, which needs no dates.
"""

import asyncio
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
import logging
import random

from aiohttp import ClientError

from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers.event import (
    async_call_later,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .client import USAGE_DAILY, USAGE_MONTHLY, ThinQAPIException
from .client.energy import energy_total
from .insight_helpers import energy_records

_LOGGER = logging.getLogger(__name__)

HOURLY_INTERVAL = timedelta(hours=1)
# Spread the first requests after a start or reload. Setup already sends a
# burst of profile, state and subscription calls for every appliance.
STARTUP_JITTER = timedelta(seconds=60)

HOURLY = "hourly"
DAILY = "daily"

_FORMATS = {USAGE_DAILY: "%Y%m%d", USAGE_MONTHLY: "%Y%m"}


def period_span(key: str, today: date) -> tuple[str, date]:
    """Return the LG period and the day or first-of-month a sensor reports."""
    first = today.replace(day=1)
    return {
        "today": (USAGE_DAILY, today),
        "yesterday": (USAGE_DAILY, today - timedelta(days=1)),
        "this_month": (USAGE_MONTHLY, first),
        "last_month": (USAGE_MONTHLY, (first - timedelta(days=1)).replace(day=1)),
    }[key]


def dated_amounts(response, prop: str, period: str) -> dict[str, float] | None:
    """Map each row's usedDate to its amount, or None when no row has a date.

    Every amount is validated first, so a missing or invalid amount raises
    instead of becoming zero. Rows that mix dated and undated entries, repeat
    a date, or exceed the requested window raise as well.
    """
    energy_total(response, prop)
    if all("usedDate" not in row for row in response["result"]["dataList"]):
        return None
    return energy_records(response, prop, period)


class EnergyUsageFetcher:
    """Fetch one energy property for the today, yesterday and month sensors."""

    def __init__(self, coordinator, property_id: str) -> None:
        self.coordinator = coordinator
        self.property_id = property_id
        self.values: dict[str, float] = {}
        self.dates: dict[str, date] = {}
        self._listeners: list[Callable[[], None]] = []
        self._unsubs: list[CALLBACK_TYPE] = []
        self._running: dict[object, asyncio.Task] = {}
        # False once LG answers without usedDate; see the module docstring.
        self._dated = True

    def status_key(self, key: str) -> str:
        """Return the monitoring key the fetch status sensors read."""
        return self.property_id + "_" + key

    @callback
    def async_add_listener(self, update_callback: Callable[[], None]) -> CALLBACK_TYPE:
        """Start the schedule with the first sensor and stop it with the last."""
        self._listeners.append(update_callback)
        if len(self._listeners) == 1:
            self._start()

        @callback
        def remove_listener() -> None:
            self._listeners.remove(update_callback)
            if not self._listeners:
                self._stop()

        return remove_listener

    def _start(self) -> None:
        coordinator = self.coordinator
        hass = coordinator.hass
        if coordinator.update_energy_at_time_of_day is None:
            # A random minute between 01:00 and 05:59, kept for the coordinator,
            # so appliances and installations do not all ask LG at once.
            coordinator.update_energy_at_time_of_day = time(
                hour=random.randint(1, 5), minute=random.randint(0, 59)
            )
        daily_at = coordinator.update_energy_at_time_of_day
        self._unsubs = [
            async_call_later(
                hass,
                random.uniform(0, STARTUP_JITTER.total_seconds()),
                self._async_startup,
            ),
            async_track_time_interval(
                hass, self._async_hourly, HOURLY_INTERVAL,
                name=f"{coordinator.name} {self.property_id} hourly energy",
            ),
            async_track_time_change(
                hass, self._async_daily,
                hour=daily_at.hour, minute=daily_at.minute, second=0,
            ),
        ]

    def _stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []
        for task in self._running.values():
            task.cancel()
        self._running = {}

    async def _async_startup(self, _now: datetime) -> None:
        await self.async_refresh(HOURLY)
        await self.async_refresh(DAILY)

    async def _async_hourly(self, _now: datetime) -> None:
        await self.async_refresh(HOURLY)

    async def _async_daily(self, _now: datetime) -> None:
        await self.async_refresh(DAILY)

    def _group_keys(self, group: str) -> tuple[str, ...]:
        if self._dated:
            return ("today", "yesterday") if group == HOURLY else ("this_month", "last_month")
        # The old per-sensor schedule: today hourly, the rest once a day.
        return ("today",) if group == HOURLY else ("yesterday", "this_month", "last_month")

    async def async_request(self, key: str) -> None:
        """Refresh one sensor's period, as homeassistant.update_entity asks.

        This never starts a timer, so manual updates cannot add fetch chains.
        """
        if self._dated:
            await self.async_refresh(HOURLY if key in ("today", "yesterday") else DAILY)
        else:
            await self._shared(("single", key), lambda: self._async_fetch_single(key))

    async def async_refresh(self, group: str) -> None:
        """Fetch one group of periods; a request already in flight is shared."""
        await self._shared(group, lambda: self._async_fetch_group(group))

    async def _shared(self, slot, factory) -> None:
        task = self._running.get(slot)
        if task is None or task.done():
            task = self._running[slot] = self.coordinator.hass.async_create_task(
                factory(), f"{self.coordinator.name} {self.property_id} energy {slot}"
            )
        # A cancelled caller (an entity update timing out) must not cancel the
        # request other sensors are waiting on.
        await asyncio.shield(task)

    async def _async_fetch_group(self, group: str) -> None:
        if not self._dated:
            for key in self._group_keys(group):
                await self._async_fetch_single(key)
            return
        keys = self._group_keys(group)
        today = dt_util.now().date()
        spans = {key: period_span(key, today) for key in keys}
        period = spans[keys[0]][0]
        fmt = _FORMATS[period]
        days = sorted(day for _, day in spans.values())
        try:
            response = await self._async_get(period, days[0].strftime(fmt), days[-1].strftime(fmt))
            amounts = dated_amounts(response, self.property_id, period)
        except (ThinQAPIException, ClientError, TimeoutError, ValueError) as exc:
            self._record_failure(keys, exc)
        else:
            if amounts is None:
                _LOGGER.info(
                    "[%s] LG energy rows carry no usedDate; requesting each period separately",
                    self.coordinator.device_name,
                )
                self._dated = False
                await self._async_fetch_group(group)
                return
            for key, (_, day) in spans.items():
                amount = amounts.get(day.strftime(fmt))
                if amount is None:
                    # No row for that day yet, for example just after midnight.
                    # Absent data stays absent rather than becoming zero.
                    self._record(key, error="no_record")
                else:
                    self._record(key, value=amount, day=day)
        self._notify()

    async def _async_fetch_single(self, key: str) -> None:
        """Fetch one period with start and end on the same day or month."""
        period, day = period_span(key, dt_util.now().date())
        stamp = day.strftime(_FORMATS[period])
        try:
            response = await self._async_get(period, stamp, stamp)
            amount = energy_total(response, self.property_id)
        except (ThinQAPIException, ClientError, TimeoutError, ValueError) as exc:
            self._record_failure((key,), exc)
        else:
            self._record(key, value=amount, day=day)
        self._notify()

    async def _async_get(self, period: str, start: str, end: str):
        device = self.coordinator.api.device
        response = await device.thinq_api.async_get_device_energy_usage(
            device.device_id, self.property_id, period, start, end
        )
        if response is None:
            raise ValueError("No energy data returned")
        return response

    def _record_failure(self, keys, exc: Exception) -> None:
        code = str(getattr(exc, "code", type(exc).__name__))
        _LOGGER.warning(
            "[%s] Failed to fetch %s energy usage (%s). reason=%s",
            self.coordinator.device_name, self.property_id, ", ".join(keys), exc,
        )
        for key in keys:
            self._record(key, error=code)

    def _record(self, key: str, *, value: float | None = None, day: date | None = None,
                error: str | None = None) -> None:
        if error is None:
            self.values[key] = value
            self.dates[key] = day
        # A failure keeps the last good value; the sensor reports unavailable.
        self.coordinator.monitoring.energy_result(self.status_key(key), error=error, value=value)

    def _notify(self) -> None:
        for update_callback in tuple(self._listeners):
            update_callback()
