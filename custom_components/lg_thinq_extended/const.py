"""Constants for LG ThinQ."""

from datetime import timedelta
from typing import Final

from homeassistant.const import UnitOfTemperature

# Config flow
DOMAIN = "lg_thinq_extended"
COMPANY = "LGE"
DEFAULT_COUNTRY: Final = "US"
THINQ_DEFAULT_NAME: Final = "LG ThinQ"
THINQ_PAT_URL: Final = "https://connect-pat.lgthinq.com"
CLIENT_PREFIX: Final = "home-assistant"
CONF_CONNECT_CLIENT_ID: Final = "connect_client_id"

# MQTT
MQTT_SUBSCRIPTION_INTERVAL: Final = timedelta(hours=12)
# A failed event-subscription renewal is retried sooner than the next 12 h
# renewal, doubling from the first delay up to the cap. LG event subscriptions
# last 24 h, so two missed renewals would otherwise let them lapse.
MQTT_SUBSCRIPTION_RETRY_FIRST: Final = timedelta(minutes=15)
MQTT_SUBSCRIPTION_RETRY_MAX: Final = timedelta(hours=2)
# After a reconnect, wait before fetching state: a flapping link often drops
# again within seconds, and messages the broker queued arrive first. Then
# space the fetches so a broker-wide outage does not end in a burst.
MQTT_RESYNC_DELAY: Final = timedelta(seconds=45)
MQTT_RESYNC_STAGGER: Final = timedelta(seconds=3)
# Consecutive failed connects before the client certificate is issued again.
# Paho waits 1, 2, 4 ... 120 s between attempts, so eight failures span about
# four minutes. Reissues then back off from one hour up to a day.
MQTT_REISSUE_AFTER_FAILURES: Final = 8
MQTT_REISSUE_FIRST_INTERVAL: Final = timedelta(hours=1)
MQTT_REISSUE_MAX_INTERVAL: Final = timedelta(hours=24)

# MQTT: Message types
DEVICE_PUSH_MESSAGE: Final = "DEVICE_PUSH"
DEVICE_STATUS_MESSAGE: Final = "DEVICE_STATUS"

# Unit conversion map
DEVICE_UNIT_TO_HA: dict[str, str] = {
    "F": UnitOfTemperature.FAHRENHEIT,
    "C": UnitOfTemperature.CELSIUS,
}
REVERSE_DEVICE_UNIT_TO_HA = {v: k for k, v in DEVICE_UNIT_TO_HA.items()}


