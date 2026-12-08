"""Config flow for LG ThinQ Extended."""

from collections.abc import Mapping
import hashlib
import logging
from typing import Any, override
import uuid

from aiohttp import ClientError
import probatio
from .client import ThinQAPIErrorCodes, ThinQAPIException
from .client.country import Country

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_COUNTRY
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import CountrySelector, CountrySelectorConfig

from .const import (
    CLIENT_PREFIX,
    CONF_CONNECT_CLIENT_ID,
    DEFAULT_COUNTRY,
    DOMAIN,
    THINQ_DEFAULT_NAME,
    THINQ_PAT_URL,
)
from .api import ThinQGuardedApi

SUPPORTED_COUNTRIES = [country.value for country in Country]
THINQ_ERRORS = {
    ThinQAPIErrorCodes.INVALID_TOKEN: "invalid_token",
    ThinQAPIErrorCodes.NOT_ACCEPTABLE_TERMS: "not_acceptable_terms",
    ThinQAPIErrorCodes.NOT_ALLOWED_API_AGAIN: "not_allowed_api_again",
    ThinQAPIErrorCodes.NOT_SUPPORTED_COUNTRY: "not_supported_country",
    ThinQAPIErrorCodes.EXCEEDED_API_CALLS: "exceeded_api_calls",
}

_LOGGER = logging.getLogger(__name__)


def _token_unique_id(access_token: str) -> str:
    """Identify an entry by its token without storing the token twice."""
    return hashlib.sha256(access_token.encode()).hexdigest()


class ThinQFlowHandler(ConfigFlow, domain=DOMAIN):
    """Handle a config flow."""

    VERSION = 1

    def _get_default_country_code(self) -> str:
        """Get the default country code based on config."""
        country = self.hass.config.country
        if country is not None and country in SUPPORTED_COUNTRIES:
            return country

        return DEFAULT_COUNTRY

    async def _async_fetch_inventory(
        self, access_token: str, country_code: str, client_id: str,
        errors: dict[str, str],
    ) -> dict[str, str] | None:
        """Prove the token works and return the account's appliances, or set an error."""
        api = ThinQGuardedApi(
            session=async_get_clientsession(self.hass),
            access_token=access_token,
            country_code=country_code,
            client_id=client_id,
        )
        try:
            await api.async_get_device_list()
        except ThinQAPIException as exc:
            errors["base"] = THINQ_ERRORS.get(exc.code, "token_unauthorized")
            _LOGGER.error("LG ThinQ PAT validation failed with code %s", exc.code)
            return None
        except (ClientError, TimeoutError, ValueError):
            # ValueError is the guard's verdict on a malformed device list.
            errors["base"] = "cannot_connect"
            return None
        return api.inventory

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle a flow initiated by the user."""
        errors: dict[str, str] = {}

        if user_input is not None:
            access_token = user_input[CONF_ACCESS_TOKEN]
            country_code = user_input[CONF_COUNTRY]

            # Check if PAT is already configured.
            await self.async_set_unique_id(_token_unique_id(access_token))
            self._abort_if_unique_id_configured()

            connect_client_id = f"{CLIENT_PREFIX}-{uuid.uuid4()!s}"
            if await self._async_fetch_inventory(
                access_token, country_code, connect_client_id, errors
            ) is not None:
                return self.async_create_entry(
                    title=THINQ_DEFAULT_NAME,
                    data={
                        CONF_ACCESS_TOKEN: access_token,
                        CONF_CONNECT_CLIENT_ID: connect_client_id,
                        CONF_COUNTRY: country_code,
                    },
                )

        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_ACCESS_TOKEN): cv.string,
                    probatio.Required(
                        CONF_COUNTRY, default=self._get_default_country_code()
                    ): CountrySelector(
                        CountrySelectorConfig(countries=SUPPORTED_COUNTRIES)
                    ),
                }
            ),
            description_placeholders={"pat_url": THINQ_PAT_URL},
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start when LG rejects the token or asks for new terms to be accepted."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a token; an empty field retries the saved one."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            result = await self._async_update_credentials(
                entry,
                user_input.get(CONF_ACCESS_TOKEN) or entry.data[CONF_ACCESS_TOKEN],
                entry.data[CONF_COUNTRY],
                errors,
            )
            if result is not None:
                return result

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=probatio.Schema(
                {probatio.Optional(CONF_ACCESS_TOKEN): cv.string}
            ),
            description_placeholders={"pat_url": THINQ_PAT_URL},
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Replace the token or country of an existing entry, keeping its entities."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            result = await self._async_update_credentials(
                entry,
                user_input.get(CONF_ACCESS_TOKEN) or entry.data[CONF_ACCESS_TOKEN],
                user_input[CONF_COUNTRY],
                errors,
            )
            if result is not None:
                return result

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=probatio.Schema(
                {
                    # Never echo the saved token back into the form.
                    probatio.Optional(CONF_ACCESS_TOKEN): cv.string,
                    probatio.Required(
                        CONF_COUNTRY, default=entry.data[CONF_COUNTRY]
                    ): CountrySelector(
                        CountrySelectorConfig(countries=SUPPORTED_COUNTRIES)
                    ),
                }
            ),
            description_placeholders={"pat_url": THINQ_PAT_URL},
            errors=errors,
        )

    async def _async_update_credentials(
        self,
        entry: ConfigEntry,
        access_token: str,
        country_code: str,
        errors: dict[str, str],
    ) -> ConfigFlowResult | None:
        """Validate new credentials against the same LG account, then reload the entry.

        The MQTT client ID is kept so LG keeps one client registration per entry.
        Returns None, with errors set, when the form should be shown again.
        """
        inventory = await self._async_fetch_inventory(
            access_token, country_code, entry.data[CONF_CONNECT_CLIENT_ID], errors
        )
        if inventory is None:
            return None

        unique_id = _token_unique_id(access_token)
        if any(
            other.unique_id == unique_id and other.entry_id != entry.entry_id
            for other in self._async_current_entries(include_ignore=False)
        ):
            return self.async_abort(reason="already_configured")

        if not self._inventory_matches_entry(entry, inventory):
            return self.async_abort(reason="wrong_account")

        return self.async_update_reload_and_abort(
            entry,
            unique_id=unique_id,
            data_updates={
                CONF_ACCESS_TOKEN: access_token,
                CONF_COUNTRY: country_code,
            },
        )

    def _inventory_matches_entry(
        self, entry: ConfigEntry, inventory: Mapping[str, str]
    ) -> bool:
        """Return False when the token reaches none of this entry's appliances.

        LG exposes no account ID to a token, so appliance IDs are the account
        check: a token for a different LG account would orphan every entity.
        An entry with no registered appliances accepts any token.
        """
        registry = dr.async_get(self.hass)
        registered = {
            identifier
            for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
            for domain, identifier in device.identifiers
            if domain == DOMAIN
        }
        if not registered:
            return True
        # WashTower parts carry a location suffix on the cloud device ID.
        return any(
            identifier == cloud_id or identifier.startswith(cloud_id + "_")
            for identifier in registered
            for cloud_id in inventory
        )
