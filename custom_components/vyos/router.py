"""Combine VyOS DHCP and ARP data into one snapshot per refresh."""

import asyncio
import logging
from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY, CONF_URL, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from yarl import URL

from .const import (
    CONF_CONFIG_VERSION_DHCP_SERVER,
    CONF_DETECTION_TIME,
    CONF_TRACKER_INTERFACE,
    DEFAULT_CONFIG_VERSION_DHCP_SERVER,
    DEFAULT_DETECTION_TIME,
    MAX_DETECTION_TIME,
)
from .vyosapi import ClientRecords, VyOSApi, VyOSApiError, VyOSAuthError

_LOGGER = logging.getLogger(__name__)


def normalize_url(value: str | None) -> str | None:
    """Reject unsafe API destinations before sending any credentials."""
    if not isinstance(value, str) or any(c.isspace() for c in value.strip()):
        return None
    try:
        url = URL(value.strip())
        if (
            url.scheme != "https"
            or not url.host
            or not url.port
            or url.user is not None
            or url.password is not None
            or url.query_string
            or url.fragment
        ):
            return None
        return str(url).rstrip("/")
    except ValueError:
        return None


def create_api(hass: HomeAssistant, data: Mapping[str, Any]) -> VyOSApi:
    """Use the same TLS settings for setup, validation and polling."""
    url = normalize_url(data.get(CONF_URL))
    key = data.get(CONF_API_KEY)
    verify_ssl = data.get(CONF_VERIFY_SSL, False)
    if (
        not url
        or not isinstance(key, str)
        or not key.strip()
        or not isinstance(verify_ssl, bool)
    ):
        raise ConfigEntryError("Reconfigure VyOS Router with the HTTPS API URL and key")
    session = async_get_clientsession(hass, verify_ssl=verify_ssl)
    return VyOSApi(session, url, key)


def entry_settings(entry: ConfigEntry) -> dict[str, Any]:
    """Apply only tracking options so credentials always use the saved endpoint."""
    data = dict(entry.data)
    for key in (
        CONF_TRACKER_INTERFACE,
        CONF_DETECTION_TIME,
        CONF_CONFIG_VERSION_DHCP_SERVER,
    ):
        if key in entry.options:
            data[key] = entry.options[key]
    return data


def tracker_interfaces(data: Mapping[str, Any]) -> set[str]:
    """An empty interface filter means all interfaces."""
    value = data.get(CONF_TRACKER_INTERFACE) or ""
    if not isinstance(value, str):
        raise ConfigEntryError("Check the interface list in the VyOS tracking options")
    return {name.strip() for name in value.split(",") if name.strip()}


def dhcp_version(data: Mapping[str, Any]) -> int:
    """Validate the setting before using saved or reconfigured entries."""
    version = data.get(
        CONF_CONFIG_VERSION_DHCP_SERVER, DEFAULT_CONFIG_VERSION_DHCP_SERVER
    )
    if type(version) is not int or version < 1:
        raise ConfigEntryError("Check the DHCP version in the VyOS tracking options")
    return version


@dataclass(frozen=True)
class VyOSDevice:
    """A client's DHCP metadata and most recent ARP observation."""

    details: dict[str, str]
    last_seen: datetime | None
    connected: bool


def _client_candidates(
    leases: ClientRecords, reservations: ClientRecords
) -> ClientRecords:
    """Prefer active leases, retaining reservations and fallback names."""
    clients = {}
    for mac in leases.keys() | reservations.keys():
        static = reservations.get(mac, [])
        records = sorted(
            leases.get(mac, []),
            key=lambda row: row.get("lease_start", ""),
            reverse=True,
        )
        active = [row for row in records if row["lease_state"].lower() == "active"]
        for row in active:
            if "hostname" not in row and static:
                match = next((s for s in static if s.get("ip") == row["ip"]), static[0])
                row["hostname"] = match["hostname"]
        clients[mac] = active + static or records
    return clients


def _match_clients(
    clients: ClientRecords, arp: list[dict[str, str]]
) -> dict[str, dict[str, str]]:
    """Select a directly observed address before considering proxy ARP."""
    by_mac = {row["mac"]: row for row in arp}
    by_address = {(row["ip"], row["mac"]): row for row in arp}

    # Only infer a proxy when the MAC serves distinct addresses on one
    # interface and the IP identifies exactly one neighbor and DHCP client.
    neighbors = Counter(row["ip"] for row in arp)
    addresses = Counter((row["interface"], row["mac"]) for row in arp)
    owners: dict[str, set[str]] = defaultdict(set)
    for mac, records in clients.items():
        for record in records:
            if (
                "ip" in record
                and record.get("lease_state", "active").lower() == "active"
            ):
                owners[record["ip"]].add(mac)
    shared = {
        row["ip"]: row
        for row in arp
        if addresses[row["interface"], row["mac"]] > 1
        and neighbors[row["ip"]] == 1
        and len(owners[row["ip"]]) == 1
    }

    matches = {}
    for mac, records in clients.items():
        selected = records[0]
        sighting = None
        for record in records:
            ip = record.get("ip")
            row = by_address.get((ip, mac)) if ip else by_mac.get(mac)
            if row:
                selected, sighting = record, row
                break
            if sighting is None and ip and ip in shared and mac in owners[ip]:
                selected, sighting = record, shared[ip]
        if sighting:
            # A proxy's MAC must never replace the tracker's registry MAC.
            selected = {
                **selected,
                "ip": sighting["ip"],
                "interface": sighting["interface"],
                "arp_state": sighting["arp_state"],
            }
        matches[mac] = selected
    return matches


class VyOSCoordinator(DataUpdateCoordinator[dict[str, VyOSDevice]]):
    """Poll the router once for all trackers."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=entry.title,
            update_interval=timedelta(seconds=10),
        )
        data = entry_settings(entry)
        self.api = create_api(hass, entry.data)
        self.interfaces = tracker_interfaces(data)
        # Capture the source now. Reconfiguration changes entry.data before
        # the old entities save their state on unload.
        self.restore_scope = {
            "entry_id": entry.entry_id,
            "url": normalize_url(entry.data[CONF_URL]),
            "interfaces": sorted(self.interfaces),
        }
        self.dhcp_version = dhcp_version(data)
        delay = data.get(CONF_DETECTION_TIME, DEFAULT_DETECTION_TIME)
        if type(delay) is not int or not 0 <= delay <= MAX_DETECTION_TIME:
            raise ConfigEntryError("Check the away delay in the VyOS tracking options")
        self.detection_time = timedelta(seconds=delay)

    def _within_delay(self, last_seen: datetime, now: datetime) -> bool:
        """Ignore future sightings if the system clock moved backwards."""
        return (
            last_seen.tzinfo is not None
            and timedelta() <= now - last_seen < self.detection_time
        )

    def restore_last_seen(self, mac: str, last_seen: datetime) -> None:
        """Resume only the unused portion of an enabled tracker's away delay."""
        device = self.data.get(mac)
        if device and device.last_seen is not None:
            return
        if self._within_delay(last_seen, dt_util.utcnow()):
            self.data[mac] = VyOSDevice(
                device.details if device else {}, last_seen, True
            )

    async def _async_setup(self) -> None:
        """Check configured interfaces only at startup."""
        if not self.interfaces:
            return
        try:
            missing = self.interfaces - await self.api.list_interfaces()
        except VyOSAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except VyOSApiError as err:
            raise UpdateFailed(str(err)) from err
        if missing:
            raise ConfigEntryError(
                f"Unknown VyOS interfaces: {', '.join(sorted(missing))}. Check the tracking options."
            )

    async def _async_update_data(self) -> dict[str, VyOSDevice]:
        """Keep the last successful snapshot when the router is unavailable."""
        # Cancel and drain the other requests when one fails or the entry unloads.
        try:
            async with asyncio.TaskGroup() as group:
                reservations = group.create_task(
                    self.api.get_static_mappings(self.dhcp_version)
                )
                leases = group.create_task(self.api.get_dhcp_lease())
                neighbors = group.create_task(
                    self.api.get_present_arp_clients(self.interfaces)
                )
        except ExceptionGroup as errors:
            if auth_errors := errors.subgroup(VyOSAuthError):
                raise ConfigEntryAuthFailed(
                    "VyOS rejected the API key"
                ) from auth_errors
            if errors.subgroup(VyOSApiError) is None:
                raise
            raise UpdateFailed(str(errors.exceptions[0])) from errors

        clients = _client_candidates(leases.result(), reservations.result())
        devices = _match_clients(clients, neighbors.result())
        now = dt_util.utcnow()
        snapshot = {}
        for mac, details in devices.items():
            if "arp_state" in details:
                snapshot[mac] = VyOSDevice(details, now, True)
            else:
                snapshot[mac] = VyOSDevice(details, None, False)

        # Preserve recent sightings even when the lease has disappeared.
        for mac, device in (self.data or {}).items():
            current = snapshot.get(mac)
            if current and current.connected:
                continue
            if not device.last_seen or not self._within_delay(device.last_seen, now):
                continue
            if current:
                details = current.details
            else:
                details = {
                    k: v for k, v in device.details.items() if k in {"hostname", "ip"}
                }
            snapshot[mac] = VyOSDevice(details, device.last_seen, True)
        return snapshot


type VyOSConfigEntry = ConfigEntry[VyOSCoordinator]
