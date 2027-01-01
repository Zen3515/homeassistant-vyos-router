"""Set up, reconfigure and authenticate a VyOS Router."""

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Literal

from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.const import CONF_API_KEY, CONF_URL, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import (
    CONF_CONFIG_VERSION_DHCP_SERVER,
    CONF_DETECTION_TIME,
    CONF_TRACKER_INTERFACE,
    DEFAULT_CONFIG_VERSION_DHCP_SERVER,
    DEFAULT_DETECTION_TIME,
    DOMAIN,
    ENTRIES_MINOR_VERSION,
    ENTRIES_VERSION,
    MAX_DETECTION_TIME,
)
from .router import (
    create_api,
    dhcp_version,
    entry_settings,
    normalize_url,
    tracker_interfaces,
)
from .vyosapi import VyOSApiError, VyOSAuthError, VyOSResponseError

# Current HA aliases voluptuous to probatio. Older versions use voluptuous.
if TYPE_CHECKING:
    import probatio as vol
else:
    import voluptuous as vol

KEY_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _tracking_fields(defaults: Mapping[str, Any]) -> dict:
    """Use suggested values so clearing the interface list actually clears it."""
    return {
        vol.Optional(
            CONF_TRACKER_INTERFACE,
            description={"suggested_value": defaults.get(CONF_TRACKER_INTERFACE, "")},
        ): str,
        vol.Required(
            CONF_DETECTION_TIME,
            default=defaults.get(CONF_DETECTION_TIME, DEFAULT_DETECTION_TIME),
        ): vol.All(vol.Coerce(int), vol.Range(min=0, max=MAX_DETECTION_TIME)),
        vol.Required(
            CONF_CONFIG_VERSION_DHCP_SERVER,
            default=defaults.get(
                CONF_CONFIG_VERSION_DHCP_SERVER, DEFAULT_CONFIG_VERSION_DHCP_SERVER
            ),
        ): vol.All(vol.Coerce(int), vol.Range(min=1, max=2**31 - 1)),
    }


def _connection_schema(
    defaults: Mapping[str, Any], *, reconfigure: bool = False
) -> vol.Schema:
    """Share validation and defaults across the setup form and legacy imports."""
    fields = {
        vol.Required(
            CONF_URL, description={"suggested_value": defaults.get(CONF_URL, "")}
        ): str,
        vol.Required(CONF_API_KEY): KEY_SELECTOR,
        vol.Required(
            CONF_VERIFY_SSL, default=defaults.get(CONF_VERIFY_SSL, not reconfigure)
        ): bool,
    }
    if not reconfigure:
        fields.update(_tracking_fields(defaults))
    return vol.Schema(fields)


async def _validate(
    hass: HomeAssistant,
    data: Mapping[str, Any],
    *,
    mode: Literal["setup", "options", "reauth"] = "setup",
) -> str | None:
    """Return a translated error key for setup or options."""
    if mode == "options" and not data.get(CONF_TRACKER_INTERFACE):
        return None
    try:
        api = create_api(hass, data)
        interfaces = tracker_interfaces(data)
        if mode != "options":
            await api.get_present_arp_clients(interfaces)
        if interfaces:
            available = await api.list_interfaces()
            # Test interface access during key rotation, but let users fix
            # renamed interfaces separately in the tracking options.
            if mode != "reauth" and interfaces - available:
                return "invalid_interface"
        if mode != "options":
            await api.get_dhcp_lease()
            await api.get_static_mappings(dhcp_version(data))
    except ConfigEntryError:
        return "invalid_settings"
    except VyOSAuthError:
        return "invalid_auth"
    except VyOSResponseError:
        return "invalid_response"
    except VyOSApiError:
        return "cannot_connect"
    return None


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Configure the connection, keeping credentials out of entry identifiers."""

    VERSION = ENTRIES_VERSION
    MINOR_VERSION = ENTRIES_MINOR_VERSION

    async def async_step_user(self, user_input=None) -> ConfigFlowResult:
        """Handle setup."""
        return await self._connection_step("user", user_input)

    async def async_step_import(self, user_input) -> ConfigFlowResult:
        """Validate imported settings like a manual setup."""
        try:
            data = _connection_schema({})(user_input)
        except vol.Invalid:
            return self.async_abort(reason="invalid_import")
        return await self.async_step_user(data)

    async def async_step_reconfigure(self, user_input=None) -> ConfigFlowResult:
        """Replace the connection details in place."""
        return await self._connection_step(
            "reconfigure", user_input, self._get_reconfigure_entry()
        )

    def _already_configured(
        self, url: str, entry: config_entries.ConfigEntry | None
    ) -> bool:
        """Match router addresses independently of the API key."""
        return any(
            other is not entry and normalize_url(other.data.get(CONF_URL)) == url
            for other in self._async_current_entries()
        )

    async def _connection_step(
        self,
        step: str,
        user_input: dict[str, Any] | None,
        entry: config_entries.ConfigEntry | None = None,
    ) -> ConfigFlowResult:
        """Validate a new or existing router before saving changes."""
        errors = {}
        defaults = entry.data if entry else {}
        if user_input is not None:
            data = dict(user_input)
            defaults = data
            if not (url := normalize_url(data[CONF_URL])):
                errors[CONF_URL] = "invalid_url"
            elif not data[CONF_API_KEY].strip():
                errors[CONF_API_KEY] = "invalid_auth"
            elif self._already_configured(url, entry):
                return self.async_abort(reason="already_configured")
            else:
                data[CONF_URL] = url
                if entry is None:
                    data.setdefault(CONF_TRACKER_INTERFACE, "")
                settings = {**entry_settings(entry), **data} if entry else data
                if error := await _validate(self.hass, settings):
                    errors["base"] = error
                elif self._already_configured(url, entry):
                    # Another flow may have finished while the router responded.
                    return self.async_abort(reason="already_configured")
                elif entry is not None:
                    title = entry.title
                    if title == f"VyOS - {entry.data.get(CONF_URL)}":
                        title = f"VyOS - {url}"
                    return self.async_update_reload_and_abort(
                        entry, title=title, data_updates=data
                    )
                else:
                    return self.async_create_entry(title=f"VyOS - {url}", data=data)

        return self.async_show_form(
            step_id=step,
            data_schema=_connection_schema(defaults, reconfigure=entry is not None),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data) -> ConfigFlowResult:
        """Prompt for a replacement key after the router rejects one."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None) -> ConfigFlowResult:
        """Validate the new key against the saved URL."""
        errors = {}
        if user_input is not None:
            entry = self._get_reauth_entry()
            data = {**entry_settings(entry), **user_input}
            if not user_input[CONF_API_KEY].strip():
                errors[CONF_API_KEY] = "invalid_auth"
            elif error := await _validate(self.hass, data, mode="reauth"):
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates=user_input
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_API_KEY): KEY_SELECTOR}),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Manage presence settings separately from credentials."""
        return OptionsFlowHandler()


class OptionsFlowHandler(config_entries.OptionsFlowWithReload):
    """Save tracking settings and reload the entry once."""

    async def async_step_init(self, user_input=None) -> ConfigFlowResult:
        """Allow an empty filter to restore tracking across all interfaces."""
        entry = self.config_entry
        defaults = entry_settings(entry)
        errors = {}
        if user_input is not None:
            user_input.setdefault(CONF_TRACKER_INTERFACE, "")
            defaults.update(user_input)
            if error := await _validate(self.hass, defaults, mode="options"):
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title="", data={**entry.options, **user_input}
                )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(_tracking_fields(defaults)),
            errors=errors,
        )
