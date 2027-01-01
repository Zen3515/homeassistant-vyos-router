"""Support for VyOS Router."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY, CONF_URL
from homeassistant.core import HomeAssistant

from .const import (
    CONF_CONFIG_VERSION_DHCP_SERVER,
    DEFAULT_CONFIG_VERSION_DHCP_SERVER,
    ENTRIES_MINOR_VERSION,
    ENTRIES_VERSION,
    PLATFORMS,
)
from .router import VyOSConfigEntry, VyOSCoordinator


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Upgrade existing entries without replacing user settings or trackers."""
    if entry.version > ENTRIES_VERSION:
        return False
    if (
        entry.version == ENTRIES_VERSION
        and entry.minor_version >= ENTRIES_MINOR_VERSION
    ):
        return True

    data = dict(entry.data)
    data.setdefault(CONF_CONFIG_VERSION_DHCP_SERVER, DEFAULT_CONFIG_VERSION_DHCP_SERVER)
    # Older flows used the URL plus the plaintext key as the unique ID.
    unique_id = entry.unique_id
    if (
        data.get(CONF_API_KEY)
        and unique_id == f"{data.get(CONF_URL)}{data[CONF_API_KEY]}"
    ):
        unique_id = None
    hass.config_entries.async_update_entry(
        entry,
        data=data,
        unique_id=unique_id,
        version=ENTRIES_VERSION,
        minor_version=ENTRIES_MINOR_VERSION,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: VyOSConfigEntry) -> bool:
    """Set up VyOS from a config entry."""
    coordinator = VyOSCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: VyOSConfigEntry) -> bool:
    """Unload VyOS and stop polling."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
