"""Support for LG ThinQ Connect API."""

import asyncio
from datetime import datetime
import json
import logging
from time import monotonic
from typing import Any

from aiohttp import ClientError
from .client import (
    DeviceType,
    ThinQApi,
    ThinQAPIErrorCodes,
    ThinQAPIException,
    ThinQMQTTClient,
)

from homeassistant.core import Event, HomeAssistant
from homeassistant.helpers.event import async_call_later

from .const import (
    DEVICE_PUSH_MESSAGE,
    DEVICE_STATUS_MESSAGE,
    DOMAIN,
    MQTT_REISSUE_AFTER_FAILURES,
    MQTT_REISSUE_FIRST_INTERVAL,
    MQTT_REISSUE_MAX_INTERVAL,
    MQTT_RESYNC_DELAY,
    MQTT_RESYNC_STAGGER,
    MQTT_SUBSCRIPTION_RETRY_FIRST,
    MQTT_SUBSCRIPTION_RETRY_MAX,
)
from homeassistant.util import dt as dt_util
from .coordinator import DeviceDataUpdateCoordinator
from .device_inventory import device_inventory_changed, parse_device_inventory
from .diagnostic_redaction import device_ref, redact_api_data

_LOGGER = logging.getLogger(__name__)


class ThinQMQTT:
    """A class that implements MQTT connection."""

    def __init__(
        self,
        hass: HomeAssistant,
        thinq_api: ThinQApi,
        client_id: str,
        coordinators: dict[str, DeviceDataUpdateCoordinator],
        entry_id: str,
    ) -> None:
        """Initialize a mqtt."""
        self.hass = hass
        self.thinq_api = thinq_api
        self.client_id = client_id
        self.coordinators = coordinators
        self.entry_id = entry_id
        self._inventory_check_pending = False
        self._closing = False
        self._last_inventory_check = 0.0
        self._inventory_task = None
        self._known_inventory = getattr(thinq_api, "inventory", None)
        self.subscription_status = "not_checked"
        self.subscription_checked = None
        self.client: ThinQMQTTClient | None = None
        self._mqtt_connected = False
        self._mqtt_ever_connected = False
        self._resync_task = None
        self._subscription_retry = None
        self._subscription_retries = 0
        self._retry_device_ids = []
        self._reissue_task = None
        self._reissue_interval = None
        self._next_reissue = 0.0

    def _connection_changed(self, connected):
        """Called on HA's event loop by the MQTT transport."""
        if connected:
            if self._mqtt_ever_connected and not self._mqtt_connected:
                self._schedule_resync()
            self._mqtt_ever_connected = True
            self._reissue_interval = None
        elif self._resync_task is not None:
            # Dropped again before the resync ran; the next reconnect starts a new one.
            self._resync_task.cancel()
            self._resync_task = None
        self._mqtt_connected = connected
        for coordinator in self.coordinators.values():
            monitor = coordinator.monitoring
            previous = monitor.mqtt_connected
            monitor.mqtt_connected = connected
            if connected:
                if monitor.ever_connected and not previous:
                    monitor.reconnects += 1
                monitor.ever_connected = True
            else:
                monitor.last_disconnect = dt_util.now()
                monitor.history.advance(dt_util.now())
                monitor.history.gap()
            monitor.save_later()
            monitor.notify()

    def _schedule_resync(self) -> None:
        if self._closing or (self._resync_task is not None and not self._resync_task.done()):
            return
        self._resync_task = self.hass.async_create_background_task(
            self._async_resync(), f"{DOMAIN} MQTT reconnect resync"
        )

    @staticmethod
    def _reported_offline(coordinator) -> bool:
        """Return true when the last GET failed because LG has no session with the appliance.

        LG answers NOT_CONNECTED_DEVICE (1222) for those, and a fetch now would
        only repeat the error. The appliance reports again when it reconnects.
        """
        if coordinator.last_update_success:
            return False
        cause = getattr(coordinator.last_exception, "__cause__", None)
        return getattr(cause, "code", None) == ThinQAPIErrorCodes.NOT_CONNECTED_DEVICE

    async def _async_resync(self) -> None:
        """Fetch each appliance's state once after MQTT reconnects.

        Reports published while the session was down are lost unless LG's
        broker queued them, so the cached state can be stale. One GET per
        appliance, spaced out, catches up without waiting for the next change.
        """
        await asyncio.sleep(MQTT_RESYNC_DELAY.total_seconds())
        by_device: dict[str, list[DeviceDataUpdateCoordinator]] = {}
        for coordinator in list(self.coordinators.values()):
            by_device.setdefault(coordinator.device_id, []).append(coordinator)
        fetched = 0
        for first, *siblings in by_device.values():
            if self._closing or not self._mqtt_connected:
                return
            if self._reported_offline(first):
                continue
            if fetched:
                await asyncio.sleep(MQTT_RESYNC_STAGGER.total_seconds())
            fetched += 1
            await first.async_refresh()
            # WashTower halves share one appliance and one state document.
            if first.last_update_success:
                for sibling in siblings:
                    data = sibling.api.update_status(None)
                    if data is not None:
                        sibling.async_set_updated_data(data)
        _LOGGER.debug("Resynced %s LG appliances after MQTT reconnect", fetched)

    def _connect_failed(self, count: int) -> None:
        """Called on HA's event loop with the number of consecutive failed connects."""
        if (
            count < MQTT_REISSUE_AFTER_FAILURES
            or self._closing
            or self.client is None
            or (self._reissue_task is not None and not self._reissue_task.done())
            or monotonic() < self._next_reissue
        ):
            return
        interval = self._reissue_interval or MQTT_REISSUE_FIRST_INTERVAL
        self._reissue_interval = min(interval * 2, MQTT_REISSUE_MAX_INTERVAL)
        self._next_reissue = monotonic() + interval.total_seconds()
        self._reissue_task = self.hass.async_create_background_task(
            self._async_reissue_certificate(count), f"{DOMAIN} MQTT certificate reissue"
        )

    async def _async_reissue_certificate(self, count: int) -> None:
        """Replace a client certificate LG's broker may no longer accept."""
        _LOGGER.warning(
            "LG MQTT failed to connect %s times in a row; requesting a new client certificate",
            count,
        )
        try:
            if await self.client.async_reissue_certificate():
                _LOGGER.info("LG MQTT reconnected with a new client certificate")
        except (ThinQAPIException, ClientError, TimeoutError, OSError, ValueError) as exc:
            # Usually the network itself is down; Paho keeps retrying with the old certificate.
            _LOGGER.warning(
                "Could not obtain a new LG MQTT certificate (%s); next attempt in %s",
                getattr(exc, "code", type(exc).__name__),
                self._reissue_interval,
            )

    async def async_connect(self) -> bool:
        """Create a mqtt client and then try to connect."""

        self.client = await ThinQMQTTClient(
            self.thinq_api, self.client_id, self.on_message_received,
            on_connection_changed=self._connection_changed,
            on_connect_failures=self._connect_failed,
        )
        if self.client is None:
            return False

        # Connect to server and create certificate.
        return await self.client.async_prepare_mqtt()

    async def async_disconnect(self, event: Event | None = None) -> None:
        """Unregister client and disconnects handlers."""
        self._closing = True
        if self._inventory_task is not None:
            self._inventory_task.cancel()
            self._inventory_task = None
        self._cancel_subscription_retry()
        for task in (self._resync_task, self._reissue_task):
            if task is not None:
                task.cancel()
        self._resync_task = self._reissue_task = None
        await self.async_end_subscribes()

        if self.client is not None:
            try:
                await self.client.async_disconnect()
            except (ThinQAPIException, TypeError, ValueError, ClientError, TimeoutError):
                # Saying goodbye is a courtesy, never a reason to fail the unload
                _LOGGER.exception("Failed to disconnect")

    def _get_failed_device_count(
        self, results: list[dict | BaseException | None], *, ending: bool = False
    ) -> int:
        """Check if there exists errors while performing tasks and then return count."""
        # Note that result code '1207' means 'Already subscribed push'
        # and is not actually fail.
        return sum(
            isinstance(result, BaseException)
            and not (
                isinstance(result, ThinQAPIException)
                and (result.code == ThinQAPIErrorCodes.ALREADY_SUBSCRIBED_PUSH
                     or (ending and result.code in {"1204", "1205", "1206", "1211", "1212", "1213", "1217"}))
            )
            for result in results
        )

    async def async_refresh_subscribe(self, now: datetime | None = None) -> None:
        """Update event subscribes."""
        _LOGGER.debug("async_refresh_subscribe: now=%s", now)
        if self.client is not None:
            try:
                await self.client.async_refresh_certificate()
            except (ThinQAPIException, ClientError, TimeoutError, OSError, ValueError):
                _LOGGER.warning("Could not renew LG MQTT certificate; retry at next renewal")

        # WashTower halves share one cloud device and one subscription.
        await self._async_subscribe_events(
            list(dict.fromkeys(c.device_id for c in self.coordinators.values()))
        )

    def _cancel_subscription_retry(self) -> None:
        if self._subscription_retry is not None:
            self._subscription_retry()
            self._subscription_retry = None

    async def _async_subscribe_events(self, device_ids: list[str]) -> None:
        """Renew event subscriptions; retry only the failures, with backoff."""
        self._cancel_subscription_retry()
        if not device_ids:
            return
        results = await asyncio.gather(
            *(self.thinq_api.async_post_event_subscribe(device_id) for device_id in device_ids),
            return_exceptions=True,
        )
        failed = [
            device_id for device_id, result in zip(device_ids, results)
            if self._get_failed_device_count([result])
        ]
        self.subscription_status = "subscription_request_failed" if failed else "subscribed"
        self.subscription_checked = dt_util.now()
        if not failed:
            if self._subscription_retries:
                _LOGGER.info("LG event subscriptions renewed after %s retries",
                             self._subscription_retries)
            self._subscription_retries = 0
            return
        if self._closing:
            return
        delay = min(MQTT_SUBSCRIPTION_RETRY_FIRST * 2 ** self._subscription_retries,
                    MQTT_SUBSCRIPTION_RETRY_MAX)
        # Log once per outage; HA's guidance is one line down and one line back up.
        log = _LOGGER.warning if not self._subscription_retries else _LOGGER.debug
        log("Failed to renew LG event subscription on %s devices; retrying in %s",
            len(failed), delay)
        self._subscription_retries += 1
        self._retry_device_ids = failed
        self._subscription_retry = async_call_later(
            self.hass, delay, self._async_retry_subscriptions
        )

    async def _async_retry_subscriptions(self, _now: datetime) -> None:
        self._subscription_retry = None
        loaded = {c.device_id for c in self.coordinators.values()}
        await self._async_subscribe_events(
            [device_id for device_id in self._retry_device_ids if device_id in loaded]
        )

    async def async_start_subscribes(self) -> None:
        """Start push/event subscribes."""
        _LOGGER.debug("async_start_subscribes")

        if self.client is None:
            _LOGGER.error("Failed to start subscription: No client")
            return

        tasks = [
            self.hass.async_create_task(
                self.thinq_api.async_post_push_subscribe(coordinator.device_id)
            )
            for coordinator in self.coordinators.values()
        ]
        tasks.extend(
            self.hass.async_create_task(
                self.thinq_api.async_post_event_subscribe(coordinator.device_id)
            )
            for coordinator in self.coordinators.values()
        )
        tasks.append(self.hass.async_create_task(self.thinq_api.async_post_push_devices_subscribe()))
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            count = self._get_failed_device_count(results)
            self.subscription_status = "subscription_request_failed" if count else "subscribed"
            self.subscription_checked = dt_util.now()
            if count:
                _LOGGER.error("Failed to start subscription on %s devices", count)

        await self.client.async_connect_mqtt()

    async def async_end_subscribes(self) -> None:
        """Start push/event unsubscribes."""
        _LOGGER.debug("async_end_subscribes")

        tasks = [
            self.hass.async_create_task(
                self.thinq_api.async_delete_push_subscribe(coordinator.device_id)
            )
            for coordinator in self.coordinators.values()
        ]
        tasks.extend(
            self.hass.async_create_task(
                self.thinq_api.async_delete_event_subscribe(coordinator.device_id)
            )
            for coordinator in self.coordinators.values()
        )
        tasks.append(self.hass.async_create_task(self.thinq_api.async_delete_push_devices_subscribe()))
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            if (count := self._get_failed_device_count(results, ending=True)) > 0:
                _LOGGER.error("Failed to end subscription on %s devices", count)

    def on_message_received(
        self,
        topic: str,
        payload: bytes,
        dup: bool,
        qos: Any,
        retain: bool,
        **kwargs: dict,
    ) -> None:
        """Handle the received message that matching the topic."""
        try:
            message = json.loads(payload.decode())
        except (UnicodeDecodeError, ValueError):
            _LOGGER.error("Failed to parse LG device message")
            return
        if not isinstance(message, dict):
            _LOGGER.warning("Ignoring malformed LG device message")
            return

        # Do not block Paho's network thread while HA might be unloading MQTT.
        self.hass.loop.call_soon_threadsafe(self._schedule_device_event, message)

    def _schedule_device_event(self, message):
        if not self._closing:
            self.hass.async_create_task(self.async_handle_device_event(message))

    async def async_handle_device_event(self, message: dict) -> None:
        """Handle received mqtt message."""
        # The official event schema also permits an event envelope.
        if "pushType" not in message and isinstance(message.get("event"), dict):
            message = message["event"]
        push_type = message.get("pushType")
        if push_type not in (DEVICE_STATUS_MESSAGE, DEVICE_PUSH_MESSAGE):
            if push_type in {"DEVICE_REGISTERED", "DEVICE_UNREGISTERED", "DEVICE_ALIAS_CHANGED"}:
                self._schedule_inventory_check()
            return
        if not isinstance(message.get("deviceId"), str):
            _LOGGER.warning("Ignoring malformed LG device message")
            return
        report = message.get("report")
        if push_type == DEVICE_STATUS_MESSAGE and not (
            isinstance(report, dict) or
            (isinstance(report, list) and report and all(isinstance(item, dict) for item in report))
        ):
            _LOGGER.warning("Ignoring unsupported LG status report shape: %s", type(report).__name__)
            return
        if push_type == DEVICE_STATUS_MESSAGE and message.get("deviceType") == DeviceType.WASHTOWER and not isinstance(report, dict):
            _LOGGER.warning("Ignoring LG WashTower status without component mapping")
            return
        coordinators = [c for c in self.coordinators.values() if c.device_id == message["deviceId"]]
        if not coordinators:
            _LOGGER.debug("Ignoring event for an unloaded LG device; checking inventory")
            self._schedule_inventory_check()
            return
        for coordinator in coordinators:
            _LOGGER.debug("async_handle_device_event: device=%s, message=%s",
                device_ref(coordinator.device_id), redact_api_data(message))
            if push_type == DEVICE_STATUS_MESSAGE:
                # LG laundry/oven status is location-tagged list data, also used
                # by GET state. The device mapper already understands this shape.
                coordinator.handle_update_status(report)
            else:
                coordinator.handle_notification_message(message.get("pushCode"))

    def _schedule_inventory_check(self) -> None:
        """Coalesce bursts without dropping the final inventory change."""
        if self._closing:
            return
        self._inventory_check_pending = True
        if self._inventory_task is None:
            self._inventory_task = self.hass.async_create_task(self._async_check_device_inventory())

    async def _async_check_device_inventory(self) -> None:
        """Refresh authoritative inventory after LG app additions/removals."""
        try:
            while self._inventory_check_pending:
                await asyncio.sleep(max(2, 60 - (monotonic() - self._last_inventory_check)))
                self._inventory_check_pending = False
                self._last_inventory_check = monotonic()
                registered = await self.thinq_api.async_get_device_list()
                loaded = self._known_inventory
                if loaded is None:
                    loaded = {c.device_id: c.api.device.alias for c in self.coordinators.values()}
                if device_inventory_changed(registered, loaded):
                    current = parse_device_inventory(registered)
                    self._known_inventory = current
                    self.hass.bus.async_fire(DOMAIN + "_inventory_changed", {
                        "config_entry_id": self.entry_id,
                        "added": sorted(set(current)-set(loaded)),
                        "removed": sorted(set(loaded)-set(current)),
                        "renamed": sorted(k for k in current.keys() & loaded.keys() if current[k] != loaded[k]),
                        "managed_in": "LG ThinQ app"})
                    _LOGGER.info("LG app device inventory changed; refreshing integration")
                    # Unload must not cancel the task that requested its own reload.
                    self._inventory_task = None
                    await self.hass.config_entries.async_reload(self.entry_id)
                    return
        except (ThinQAPIException, ClientError, TimeoutError, ValueError):
            _LOGGER.warning("Could not refresh LG device inventory after notification")
        finally:
            self._inventory_task = None

    async def async_check_subscription_health(self):
        """Explicit audit; do not label a removed LG device as a broken appliance."""
        self.subscription_checked = dt_util.now()
        try:
            inventory = await self.thinq_api.async_get_device_list()
            current = parse_device_inventory(inventory)
            if current is None:
                raise ValueError("Invalid inventory")
            pushes = await self.thinq_api.async_get_push_list()
            events = await self.thinq_api.async_get_event_list()
            def ids(response):
                if not isinstance(response, list) or any(not isinstance(x, dict) or not isinstance(x.get("deviceId"), str) for x in response):
                    raise ValueError("Invalid subscription list")
                return {x["deviceId"] for x in response}
            expected = {c.device_id for c in self.coordinators.values()} & current.keys()
            self.subscription_status = "OK" if expected <= ids(pushes) and expected <= ids(events) else "missing_subscription"
            if self._known_inventory is not None and current != self._known_inventory:
                self._schedule_inventory_check()
        except (ThinQAPIException, ClientError, TimeoutError, ValueError) as exc:
            self.subscription_status = "check_failed:" + str(getattr(exc, "code", type(exc).__name__))
        for c in self.coordinators.values():
            c.monitoring.notify()
