"""DataUpdateCoordinator for the LG ThinQ device."""

from collections.abc import Mapping
from datetime import time
import logging
from typing import TYPE_CHECKING, Any, override

from aiohttp import ClientConnectionError, ClientSSLError

from .client import DeviceType, ThinQAPIException
from .client.integration import HABridge, NotConnectedDeviceError

from homeassistant.const import EVENT_CORE_CONFIG_UPDATE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)

if TYPE_CHECKING:
    from . import ThinqConfigEntry

from .api import AUTH_ERROR_CODES, auth_failure_key
from .const import DOMAIN, REVERSE_DEVICE_UNIT_TO_HA
from .diagnostic_redaction import device_ref
from .monitoring import Monitoring
from .insights import Insights
from .insight_helpers import merge_report

_LOGGER = logging.getLogger(__name__)

# Appliances that stay powered and online. Many washers, dryers and ovens leave
# LG's cloud when switched off or idle (the behavior varies by model), so
# NOT_CONNECTED_DEVICE is routine for them. For these types it usually means the
# appliance lost Wi-Fi or the network is blocking LG hostnames.
ALWAYS_ONLINE_DEVICE_TYPES = frozenset({
    DeviceType.REFRIGERATOR,
    DeviceType.KIMCHI_REFRIGERATOR,
    DeviceType.WINE_CELLAR,
})


def _transport_failure(err: ClientConnectionError | TimeoutError) -> UpdateFailed:
    """Classify a transport error from a status fetch.

    No answer (no connection, a dropped connection, a timeout) means the LG
    API is unreachable. A TLS failure at the handshake, certificate
    verification included, means the host answered and could not be trusted,
    so it stays an error. Only the error and its direct cause are checked.
    The message names the error type only: aiohttp timeout messages carry the
    request URL, which contains the device ID.
    """
    name = type(err).__name__
    if isinstance(err, ClientSSLError) or isinstance(err.__cause__, ClientSSLError):
        return UpdateFailed(f"TLS failure talking to the LG ThinQ API ({name})")
    return UpdateFailedUnreachable(f"Cannot reach the LG ThinQ API ({name})")


class DeviceDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """LG Device's Data Update Coordinator."""

    config_entry: ThinqConfigEntry

    def __init__(
        self, hass: HomeAssistant, config_entry: ThinqConfigEntry, ha_bridge: HABridge
    ) -> None:
        """Initialize data coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN}_{device_ref(ha_bridge.device.device_id)}",
        )

        self.data = ha_bridge.update_status(None)
        self.api = ha_bridge
        self.device_id = ha_bridge.device.device_id
        self.sub_id = ha_bridge.sub_id

        alias = ha_bridge.device.alias

        # The device name is usually set to 'alias'.
        # But, if the sub_id exists, it will be set to 'alias {sub_id}'.
        # e.g. alias='MyWashTower', sub_id='dryer' then 'MyWashTower dryer'.
        self.device_name = f"{alias} {self.sub_id}" if self.sub_id else alias

        # The unique id is usually set to 'device_id'.
        # But, if the sub_id exists, it will be set to 'device_id_{sub_id}'.
        # e.g. device_id='TQSXXXX', sub_id='dryer' then 'TQSXXXX_dryer'.
        self.unique_id = (
            f"{self.device_id}_{self.sub_id}" if self.sub_id else self.device_id
        )

        self.monitoring = Monitoring(self)
        self.insights = Insights(self)

        # Set your preferred temperature unit. This will allow us to retrieve
        # temperature values from the API in a converted value corresponding to
        # preferred unit.
        self._update_preferred_temperature_unit()

        # Add a callback to handle core config update.
        self.unit_system: str | None = None
        self.config_entry.async_on_unload(
            self.hass.bus.async_listen(
                event_type=EVENT_CORE_CONFIG_UPDATE,
                listener=self._handle_update_config,
                event_filter=self.async_config_update_filter,
            )
        )
        # Time of day for fetching the device's energy usage
        # (randomly assigned when device is first created in Home Assistant)
        self.update_energy_at_time_of_day: time | None = None

    async def _handle_update_config(self, _: Event) -> None:
        """Handle update core config."""
        self._update_preferred_temperature_unit()

        await self.async_refresh()

    @callback
    def async_config_update_filter(self, event_data: Mapping[str, Any]) -> bool:
        """Filter out unwanted events."""
        if (unit_system := event_data.get("unit_system")) != self.unit_system:
            self.unit_system = unit_system
            return True

        return False

    def _update_preferred_temperature_unit(self) -> None:
        """Update preferred temperature unit."""
        self.api.set_preferred_temperature_unit(
            REVERSE_DEVICE_UNIT_TO_HA.get(self.hass.config.units.temperature_unit)
        )

    @override
    async def _async_update_data(self) -> dict[str, Any]:
        """Request to the server to update the status from full response data."""
        try:
            data = await self.api.fetch_data()
        except NotConnectedDeviceError as e:
            # LG answered that the appliance itself is offline (1222). The
            # coordinator logs this once at info level; the repair issue is what
            # surfaces it for appliances that should never be offline.
            self._async_update_offline_issue(offline=True)
            raise UpdateFailedUnreachable(e) from e
        except ThinQAPIException as e:
            if e.code in AUTH_ERROR_CODES:
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN,
                    translation_key=auth_failure_key(e.code),
                ) from e
            raise UpdateFailed(e) from e
        except (ClientConnectionError, TimeoutError) as e:
            raise _transport_failure(e) from e
        self._async_update_offline_issue(offline=False)
        self.monitoring.observe(data, "fetch")
        self.insights.observe(getattr(self.api.device.thinq_api, "states", {}).get(self.device_id))
        return data

    @callback
    def _async_update_offline_issue(self, *, offline: bool) -> None:
        """Raise or clear a repair issue when an always-online appliance drops off LG."""
        if self.api.device.device_type not in ALWAYS_ONLINE_DEVICE_TYPES:
            return
        issue_id = f"appliance_offline_{device_ref(self.unique_id)}"
        if not offline:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="appliance_offline",
            translation_placeholders={"name": self.device_name},
        )

    @callback
    def _async_recover_from_report(self, was_failing: bool) -> None:
        """Fetch full state once after a report ends an offline period.

        A push carries only the properties that changed. When the last GET
        failed there is no baseline for the rest, so those entities would read
        unknown until the next full fetch, and with push-only updates that
        fetch would otherwise never come.
        """
        if not was_failing:
            return
        self._async_update_offline_issue(offline=False)
        self.config_entry.async_create_background_task(
            self.hass, self.async_request_refresh(), f"{self.name} recovery refresh"
        )

    def refresh_status(self) -> None:
        """Refresh current status."""
        self.async_set_updated_data(self.data)

    def handle_update_status(self, status: dict[str, Any]) -> None:
        """Handle the status received from the mqtt connection."""
        was_failing = not self.last_update_success
        cache = getattr(self.api.device.thinq_api, "states", None)
        if isinstance(cache, dict):
            cache[self.device_id] = merge_report(cache.get(self.device_id), status)
        self.insights.observe(status)
        data = self.api.update_status(status)
        if data is not None:
            self.monitoring.observe(data, "report")
            self.async_set_updated_data(data)
            self._async_recover_from_report(was_failing)

    def handle_notification_message(self, message: str | None) -> None:
        """Handle the status received from the mqtt connection."""
        was_failing = not self.last_update_success
        self.monitoring.notification(message)
        data = self.api.update_notification(message)
        if data is not None:
            self.async_set_updated_data(data)
            self._async_recover_from_report(was_failing)


async def async_setup_device_coordinator(
    hass: HomeAssistant, config_entry: ThinqConfigEntry, ha_bridge: HABridge
) -> DeviceDataUpdateCoordinator:
    """Create DeviceDataUpdateCoordinator and device_api per device."""
    coordinator = DeviceDataUpdateCoordinator(hass, config_entry, ha_bridge)
    await coordinator.monitoring.load()
    await coordinator.async_refresh()

    _LOGGER.debug(
        "Setup device's coordinator: %s, model:%s",
        coordinator.device_name,
        coordinator.api.device.model_name,
    )
    return coordinator

