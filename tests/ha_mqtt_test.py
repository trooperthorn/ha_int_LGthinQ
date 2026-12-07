"""MQTT reconnect resync, subscription retry, and certificate reissue on the HA harness."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from freezegun.api import FrozenDateTimeFactory

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.lg_thinq_extended.client import ThinQAPIException
from custom_components.lg_thinq_extended.const import (
    MQTT_REISSUE_AFTER_FAILURES,
    MQTT_RESYNC_DELAY,
    MQTT_SUBSCRIPTION_RETRY_FIRST,
)
from custom_components.lg_thinq_extended.mqtt import ThinQMQTT


def _coordinator(device_id: str, *, offline: bool = False) -> SimpleNamespace:
    """A stand-in with the coordinator attributes ThinQMQTT reads and calls."""
    monitoring = SimpleNamespace(
        mqtt_connected=False, ever_connected=False, reconnects=0, last_disconnect=None,
        history=MagicMock(), save_later=MagicMock(), notify=MagicMock(),
    )
    coordinator = SimpleNamespace(
        device_id=device_id, monitoring=monitoring, last_update_success=True,
        last_exception=None, async_refresh=AsyncMock(),
        api=SimpleNamespace(update_status=MagicMock(return_value={"state": 1})),
        async_set_updated_data=MagicMock(),
    )
    if offline:
        # The coordinator wraps the LG error; the code rides on __cause__.
        error = UpdateFailed("offline")
        error.__cause__ = ThinQAPIException("1222", "NOT_CONNECTED_DEVICE", {})
        coordinator.last_update_success = False
        coordinator.last_exception = error
    return coordinator


async def _advance(hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    # Background tasks are not awaited by async_block_till_done; let them run.
    for _ in range(10):
        await asyncio.sleep(0)


async def test_reconnect_resyncs_each_online_appliance_once(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    fridge = _coordinator("fridge")
    washer = _coordinator("washer", offline=True)
    tower_dryer, tower_washer = _coordinator("tower"), _coordinator("tower")
    mqtt = ThinQMQTT(hass, SimpleNamespace(), "client", {
        "fridge": fridge, "washer": washer,
        "tower_dryer": tower_dryer, "tower_washer": tower_washer}, "entry")

    # The first connect during setup follows a full fetch; nothing to resync.
    mqtt._connection_changed(True)
    await _advance(hass, freezer, MQTT_RESYNC_DELAY * 2)
    fridge.async_refresh.assert_not_awaited()

    mqtt._connection_changed(False)
    mqtt._connection_changed(True)
    await _advance(hass, freezer, MQTT_RESYNC_DELAY / 2)
    fridge.async_refresh.assert_not_awaited()

    for _ in range(4):
        await _advance(hass, freezer, MQTT_RESYNC_DELAY)
    fridge.async_refresh.assert_awaited_once()
    # Last GET said 1222: a fetch would only repeat it.
    washer.async_refresh.assert_not_awaited()
    # One GET for the WashTower; the other half reuses the shared device state.
    assert tower_dryer.async_refresh.await_count + tower_washer.async_refresh.await_count == 1
    tower_washer.async_set_updated_data.assert_called_once_with({"state": 1})
    assert fridge.monitoring.reconnects == 1


async def test_flapping_link_does_not_resync_until_it_holds(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    fridge = _coordinator("fridge")
    mqtt = ThinQMQTT(hass, SimpleNamespace(), "client", {"fridge": fridge}, "entry")
    mqtt._connection_changed(True)
    mqtt._connection_changed(False)
    mqtt._connection_changed(True)
    await _advance(hass, freezer, MQTT_RESYNC_DELAY / 3)
    mqtt._connection_changed(False)
    await _advance(hass, freezer, MQTT_RESYNC_DELAY * 2)
    fridge.async_refresh.assert_not_awaited()

    mqtt._connection_changed(True)
    await _advance(hass, freezer, MQTT_RESYNC_DELAY * 2)
    fridge.async_refresh.assert_awaited_once()


async def test_failed_subscription_renewal_retries_with_backoff(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    async def fridge_fails(device_id):
        if device_id == "fridge":
            raise ThinQAPIException("2000", "INTERNAL_SERVER_ERROR", {})

    subscribe = AsyncMock(side_effect=fridge_fails)
    api = SimpleNamespace(async_post_event_subscribe=subscribe)
    mqtt = ThinQMQTT(hass, api, "client", {
        "fridge": _coordinator("fridge"), "oven": _coordinator("oven")}, "entry")

    await mqtt.async_refresh_subscribe()
    assert mqtt.subscription_status == "subscription_request_failed"
    assert subscribe.await_count == 2

    # The first retry comes after 15 minutes, for the failed appliance only.
    await _advance(hass, freezer, MQTT_SUBSCRIPTION_RETRY_FIRST - timedelta(minutes=1))
    assert subscribe.await_count == 2
    await _advance(hass, freezer, timedelta(minutes=2))
    assert subscribe.await_count == 3
    assert subscribe.await_args.args == ("fridge",)

    # Still failing: the next wait doubles.
    await _advance(hass, freezer, MQTT_SUBSCRIPTION_RETRY_FIRST * 1.5)
    assert subscribe.await_count == 3
    subscribe.side_effect = None
    await _advance(hass, freezer, MQTT_SUBSCRIPTION_RETRY_FIRST)
    assert subscribe.await_count == 4
    assert mqtt.subscription_status == "subscribed"

    # Recovered: no further retries are pending.
    await _advance(hass, freezer, timedelta(hours=3))
    assert subscribe.await_count == 4


async def test_repeated_connect_failures_reissue_the_certificate_with_backoff(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    mqtt = ThinQMQTT(hass, SimpleNamespace(), "client", {}, "entry")
    mqtt.client = SimpleNamespace(async_reissue_certificate=AsyncMock(return_value=False))

    for count in range(1, MQTT_REISSUE_AFTER_FAILURES):
        mqtt._connect_failed(count)
    await hass.async_block_till_done()
    mqtt.client.async_reissue_certificate.assert_not_awaited()

    mqtt._connect_failed(MQTT_REISSUE_AFTER_FAILURES)
    await hass.async_block_till_done()
    assert mqtt.client.async_reissue_certificate.await_count == 1

    # Failures keep coming while the network is down: no new request for an hour.
    mqtt._connect_failed(MQTT_REISSUE_AFTER_FAILURES + 5)
    await hass.async_block_till_done()
    assert mqtt.client.async_reissue_certificate.await_count == 1
    freezer.tick(timedelta(hours=1, minutes=1))
    mqtt._connect_failed(MQTT_REISSUE_AFTER_FAILURES + 30)
    await hass.async_block_till_done()
    assert mqtt.client.async_reissue_certificate.await_count == 2
    # The next allowed attempt is two hours out.
    freezer.tick(timedelta(hours=1, minutes=1))
    mqtt._connect_failed(MQTT_REISSUE_AFTER_FAILURES + 40)
    await hass.async_block_till_done()
    assert mqtt.client.async_reissue_certificate.await_count == 2

    # A successful connect resets the backoff for the next outage.
    mqtt._connection_changed(True)
    assert mqtt._reissue_interval is None


async def test_reissue_failure_is_logged_not_raised(hass: HomeAssistant) -> None:
    mqtt = ThinQMQTT(hass, SimpleNamespace(), "client", {}, "entry")
    mqtt.client = SimpleNamespace(
        async_reissue_certificate=AsyncMock(side_effect=TimeoutError()))
    mqtt._connect_failed(MQTT_REISSUE_AFTER_FAILURES)
    await hass.async_block_till_done()
    assert mqtt._reissue_task.done() and mqtt._reissue_task.exception() is None


async def test_disconnect_cancels_pending_work(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    fridge = _coordinator("fridge")
    api = SimpleNamespace(
        async_post_event_subscribe=AsyncMock(side_effect=TimeoutError()),
        async_delete_push_subscribe=AsyncMock(), async_delete_event_subscribe=AsyncMock(),
        async_delete_push_devices_subscribe=AsyncMock())
    mqtt = ThinQMQTT(hass, api, "client", {"fridge": fridge}, "entry")
    await mqtt.async_refresh_subscribe()
    mqtt._connection_changed(True)
    mqtt._connection_changed(False)
    mqtt._connection_changed(True)

    await mqtt.async_disconnect()
    await _advance(hass, freezer, timedelta(hours=3))
    fridge.async_refresh.assert_not_awaited()
    assert api.async_post_event_subscribe.await_count == 1
