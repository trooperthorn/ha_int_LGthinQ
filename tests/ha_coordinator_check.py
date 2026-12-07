"""Run in CI with real Home Assistant: which status fetch failures mean LG is unreachable.

Core 2026.12 logs the first UpdateFailedUnreachable once at INFO instead of
ERROR. No answer (no connection, a dropped connection, a timeout) and an
appliance LG reports offline (1222) convert. An LG error code and a TLS
failure, certificate verification included, mean LG answered, so they stay
UpdateFailed and log at ERROR. All appliance calls are mocked.
"""
import asyncio
import json
import logging
from pathlib import Path
import ssl
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiohttp import (
    ClientConnectorCertificateError,
    ClientConnectorError,
    ClientOSError,
    ServerDisconnectedError,
)
from aiohttp.client_reqrep import ConnectionKey

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import (
    UpdateFailed,
    UpdateFailedUnreachable,
)

from custom_components.lg_thinq_extended.client import ThinQAPIException
from custom_components.lg_thinq_extended.client.integration.homeassistant.api import (
    _async_create_ha_bridges,
)
from custom_components.lg_thinq_extended.coordinator import DeviceDataUpdateCoordinator

LOGGER_NAME = "custom_components.lg_thinq_extended.coordinator"
KEY = ConnectionKey("api-aic.lgthinq.com", 443, True, True, None, None, None)


def _dropped_after_handshake() -> ClientOSError:
    """What aiohttp raises when TLS fails on an open connection: a dropped connection."""
    cause = ssl.SSLError(1, "[SSL: DECRYPTION_FAILED_OR_BAD_RECORD_MAC] decryption failed")
    err = ClientOSError(*cause.args)
    err.__cause__ = cause
    return err


UNREACHABLE = {
    "dns": ClientConnectorError(KEY, OSError(-2, "Name or service not known")),
    "refused": ClientConnectorError(KEY, ConnectionRefusedError(111, "Connection refused")),
    "timeout": TimeoutError(),
    "disconnected": ServerDisconnectedError(),
    "tls-after-handshake": _dropped_after_handshake(),
    "appliance-offline": ThinQAPIException("1222", "NOT_CONNECTED_DEVICE", {}),
}
ANSWERED = {
    "certificate": ClientConnectorCertificateError(
        KEY, ssl.SSLCertVerificationError(1, "certificate verify failed: unable to get local issuer certificate")
    ),
    "server-error": ThinQAPIException("2000", "INTERNAL_SERVER_ERROR", {}),
    "rate-limited": ThinQAPIException("1306", "LG request rate exceeded", {}),
}


class Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.records = []

    def emit(self, record):
        self.records.append(record)


async def _refresh(hass, fixture, error):
    """Refresh a fresh coordinator whose status GET raises error; return it and its log."""
    api = SimpleNamespace(
        async_get_device_profile=AsyncMock(return_value=fixture["profile"]),
        async_get_device_energy_profile=AsyncMock(return_value=None),
        async_get_device_status=AsyncMock(side_effect=error),
    )
    bridge = (await _async_create_ha_bridges(api, {"deviceId": "test", "deviceInfo": {
        "deviceType": fixture["type"], "modelName": "test", "alias": "test", "reportable": True}}))[0]
    entry = SimpleNamespace(entry_id="test", async_on_unload=lambda _: None, pref_disable_polling=False)
    coordinator = DeviceDataUpdateCoordinator(hass, entry, bridge)
    coordinator.monitoring.store = MagicMock(async_load=AsyncMock(return_value=None), async_save=AsyncMock())
    handler = Records()
    logger = logging.getLogger(LOGGER_NAME)
    logger.addHandler(handler)
    try:
        await coordinator.async_refresh()
        await coordinator.async_refresh()
    finally:
        logger.removeHandler(handler)
    await coordinator.monitoring.close()
    return coordinator, [(r.levelno, r.getMessage()) for r in handler.records]


async def main():
    logging.getLogger(LOGGER_NAME).setLevel(logging.INFO)
    with tempfile.TemporaryDirectory() as temp:
        hass = HomeAssistant(temp)
        fixture = json.loads((Path(__file__).parent / "fixtures/appliances.json").read_text())[0]
        for case, error in UNREACHABLE.items():
            coordinator, records = await _refresh(hass, fixture, error)
            err = coordinator.last_exception
            assert isinstance(err, UpdateFailedUnreachable), (case, err)
            assert coordinator.last_update_success is False, case
            # One INFO line for the outage, none for the second failed refresh.
            [(level, message)] = records
            assert level == logging.INFO and "is unavailable" in message, (case, records)
            assert "/devices/" not in message, (case, message)
        # The MQTT reconnect resync skips an offline appliance by the LG code on __cause__.
        coordinator, _ = await _refresh(hass, fixture, UNREACHABLE["appliance-offline"])
        assert coordinator.last_exception.__cause__.code == "1222"
        for case, error in ANSWERED.items():
            coordinator, records = await _refresh(hass, fixture, error)
            err = coordinator.last_exception
            assert type(err) is UpdateFailed, (case, err)
            [(level, message)] = records
            assert level == logging.ERROR and message.startswith("Error fetching"), (case, records)
        coordinator, records = await _refresh(hass, fixture, ANSWERED["certificate"])
        assert records == [(logging.ERROR, f"Error fetching {coordinator.name} data: TLS failure talking"
                            " to the LG ThinQ API (ClientConnectorCertificateError)")], records
        await hass.async_stop()
    print(f"{len(UNREACHABLE)} unreachable cases log once at INFO; {len(ANSWERED)} answered cases log at ERROR")


asyncio.run(main())
