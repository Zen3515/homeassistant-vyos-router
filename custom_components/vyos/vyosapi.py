"""Asynchronous client for the read-only VyOS operations used by trackers."""

import json
import re
from collections.abc import Iterator
from ipaddress import IPv4Address
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout

PRESENCE_ARP_STATES = {"REACHABLE", "STALE", "DELAY"}
INACTIVE_ARP_STATES = {"FAILED", "INCOMPLETE", "NOARP", "PROBE", "PERMANENT", "NONE"}
MAC_PATTERN = re.compile(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}")
type ClientRecords = dict[str, list[dict[str, str]]]


class VyOSApiError(Exception):
    """The router could not complete a request."""


class VyOSAuthError(VyOSApiError):
    """The router rejected the API key."""


class VyOSResponseError(VyOSApiError):
    """The response was not a recognized VyOS result."""


# VyOS uses different labels across versions. Match column headings so
# extra columns do not shift the data or silently mark every client away.
_COLUMNS = {
    "address": "ip",
    "ip address": "ip",
    "interface": "interface",
    "s/l": "s/l",
    "link layer address": "mac",
    "hardware address": "mac",
    "mac address": "mac",
    "mac": "mac",
    "state": "state",
    "lease start": "lease_start",
    "lease expiration": "lease_expire",
    "remaining": "lease_remaining",
    "pool": "pool",
    "hostname": "hostname",
}


def _rows(table: str, required: set[str]) -> Iterator[dict[str, str]]:
    """Read a VyOS fixed-width table, preserving blanks and optional columns."""
    if not table.strip():
        return
    lines = table.splitlines()
    for index, line in enumerate(lines):
        if index and re.fullmatch(r"\s*-+(?:\s+-+)+\s*", line):
            starts = [match.start() for match in re.finditer("-+", line)]
            break
    else:
        raise VyOSResponseError("Unrecognized VyOS table")

    header = lines[index - 1]
    columns = {}
    for i, start in enumerate(starts):
        span = slice(start, starts[i + 1] if i + 1 < len(starts) else None)
        if name := _COLUMNS.get(header[span].strip().lower()):
            columns[name] = span
    if not required <= columns.keys():
        raise VyOSResponseError("Missing columns in VyOS table")

    for line in lines[index + 1 :]:
        if line.strip():
            yield {name: line[span].strip() for name, span in columns.items()}


def _validate_row(row: dict[str, str]) -> None:
    """Reject truncated rows instead of treating a damaged table as empty."""
    try:
        IPv4Address(row["ip"])
    except ValueError as err:
        raise VyOSResponseError("Invalid IPv4 address in VyOS table") from err
    if row["state"] in ("", "-") or ("interface" in row and not row["interface"]):
        raise VyOSResponseError("Incomplete VyOS table row")
    row["mac"] = row["mac"].lower()


def _arp_rows(table: str) -> Iterator[dict[str, str]]:
    """Handle both VyOS tabular output and the older net-tools arp format."""
    if "HWtype" not in table[:100]:
        yield from _rows(table, {"ip", "interface", "mac", "state"})
        return

    for line in table.strip().splitlines()[1:]:
        fields = line.split()
        if not fields or "(incomplete)" in fields:
            continue
        if len(fields) < 5:
            raise VyOSResponseError("Incomplete legacy ARP row")
        if fields[1] != "ether":
            continue
        yield {
            "ip": fields[0],
            "mac": fields[2],
            "state": fields[3],
            "interface": fields[-1],
        }


def _children(section: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    """Skip absent DHCP sections and report malformed configuration as a failed poll."""
    if section is None:
        return
    if not isinstance(section, dict):
        raise VyOSResponseError("Invalid DHCP configuration section")
    for name, value in section.items():
        if value is None:
            continue
        if not isinstance(value, dict):
            raise VyOSResponseError("Invalid DHCP configuration node")
        yield name, value


class VyOSApi:
    """Query a router using Home Assistant's shared HTTP session."""

    def __init__(self, session: ClientSession, url: str, api_key: str) -> None:
        self._session = session
        self._url = url.rstrip("/")
        self._api_key = api_key

    async def _request(self, operation: str, path: list[str]) -> Any:
        """Send a form request. Avoid including response bodies or credentials in errors."""
        endpoint = "show" if operation == "show" else "retrieve"
        payload = {
            "data": json.dumps({"op": operation, "path": path}),
            "key": self._api_key,
        }
        command = " ".join([operation, *path])
        try:
            async with self._session.post(
                f"{self._url}/{endpoint}",
                data=payload,
                allow_redirects=False,
                timeout=ClientTimeout(total=10),
            ) as response:
                if response.status in (401, 403):
                    raise VyOSAuthError("VyOS rejected the API key")
                if not 200 <= response.status < 300:
                    raise VyOSApiError(f"{command} returned HTTP {response.status}")
                result = await response.json(content_type=None)
        except (TimeoutError, ClientError) as err:
            raise VyOSApiError(f"Could not reach VyOS for {command}") from err
        except ValueError as err:
            raise VyOSResponseError(f"Invalid JSON for {command}") from err

        if not isinstance(result, dict):
            raise VyOSResponseError(f"Invalid response for {command}")
        if result.get("success") is False or result.get("error"):
            error = str(result.get("error")).lower()
            if (
                "invalid key" in error
                or "invalid api key" in error
                or "authentication" in error
            ):
                raise VyOSAuthError("VyOS rejected the API key")
            raise VyOSApiError(f"VyOS rejected {command}")
        if result.get("success") is not True:
            raise VyOSResponseError(f"Invalid success flag for {command}")
        if not isinstance(result.get("data"), str if endpoint == "show" else dict):
            raise VyOSResponseError(f"Missing or invalid data for {command}")
        return result["data"]

    async def get_present_arp_clients(
        self, interfaces: set[str]
    ) -> list[dict[str, str]]:
        """Retain ARP sightings for overlapping subnets on different interfaces."""
        table = await self._request("show", ["arp"])
        clients = []
        for row in _arp_rows(table):
            if row["interface"] and interfaces and row["interface"] not in interfaces:
                continue
            _validate_row(row)
            state = row.pop("state").upper()
            # VyOS joins neighbor states with commas. Legacy net-tools
            # combines complete, permanent and published flags without spaces.
            if not re.fullmatch("[CMP]+", state):
                states = {item.strip() for item in state.split(",")}
                if states - PRESENCE_ARP_STATES - INACTIVE_ARP_STATES:
                    raise VyOSResponseError("Unrecognized ARP state")
                if not states & PRESENCE_ARP_STATES:
                    continue
            if row["mac"] in ("", "-"):
                continue
            if not MAC_PATTERN.fullmatch(row["mac"]):
                raise VyOSResponseError("Invalid MAC address in ARP table")
            clients.append({**row, "arp_state": state})
        return clients

    async def list_interfaces(self) -> set[str]:
        """Return interface names, skipping continuation lines with extra addresses."""
        table = await self._request("show", ["interfaces"])
        interfaces = {
            row["interface"]
            for row in _rows(table, {"interface", "s/l"})
            if row["interface"]
        }
        if not interfaces:
            raise VyOSResponseError("VyOS returned no network interfaces")
        return interfaces

    async def get_dhcp_lease(self) -> ClientRecords:
        """Keep all addresses per MAC until they can be matched against ARP."""
        table = await self._request(
            "show", ["dhcp", "server", "leases", "state", "all"]
        )
        leases: ClientRecords = {}
        for row in _rows(table, {"ip", "mac", "state", "hostname"}):
            _validate_row(row)
            mac = row.pop("mac")
            if mac in ("", "-"):
                continue
            if not MAC_PATTERN.fullmatch(mac):
                raise VyOSResponseError("Invalid MAC address in DHCP lease table")
            row["lease_state"] = row.pop("state")
            leases.setdefault(mac, []).append(
                {k: v for k, v in row.items() if v and v != "-"}
            )
        return leases

    async def get_static_mappings(self, dhcp_version: int) -> ClientRecords:
        """Read static reservations, accepting both ISC and Kea MAC field names."""
        config = await self._request(
            "showConfig", ["service", "dhcp-server", "shared-network-name"]
        )
        networks = config.get("shared-network-name", config)
        key, fallback = (
            ("mac-address", "mac") if dhcp_version <= 7 else ("mac", "mac-address")
        )
        mappings: ClientRecords = {}
        for _, network in _children(networks):
            for _, subnet in _children(network.get("subnet")):
                for hostname, mapping in _children(subnet.get("static-mapping")):
                    mac = mapping.get(key) or mapping.get(fallback)
                    if mac is None:
                        continue
                    if not isinstance(mac, str) or not MAC_PATTERN.fullmatch(mac):
                        raise VyOSResponseError("Invalid DHCP reservation MAC address")
                    details = {"hostname": hostname}
                    if (ip := mapping.get("ip-address")) is not None:
                        if not isinstance(ip, str):
                            raise VyOSResponseError("Invalid DHCP reservation address")
                        try:
                            IPv4Address(ip)
                        except ValueError as err:
                            raise VyOSResponseError(
                                "Invalid DHCP reservation address"
                            ) from err
                        details["ip"] = ip
                    mappings.setdefault(mac.lower(), []).append(details)
        return mappings
