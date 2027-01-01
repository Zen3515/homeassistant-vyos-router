"""Constants for the VyOS Router integration."""

from datetime import timedelta

from homeassistant.const import Platform

DOMAIN = "vyos"
PLATFORMS = [Platform.DEVICE_TRACKER]

ENTRIES_VERSION = 2
ENTRIES_MINOR_VERSION = 2

CONF_CONFIG_VERSION_DHCP_SERVER = "version_dhcp_server"
DEFAULT_CONFIG_VERSION_DHCP_SERVER = 7
CONF_TRACKER_INTERFACE = "tracker_interfaces"
CONF_DETECTION_TIME = "detection_time"
DEFAULT_DETECTION_TIME = 300
MAX_DETECTION_TIME = timedelta.max // timedelta(seconds=1)
