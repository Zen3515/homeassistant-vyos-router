"""Shared VyOS test fixtures."""

import json

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.vyos.const import DOMAIN

URL = "https://router.example"
MAC = "00:11:22:33:44:55"


@pytest.fixture(autouse=True)
def enable_integration(enable_custom_integrations):
    """Load VyOS through Home Assistant's custom integration loader."""


@pytest.fixture
def config():
    return {
        "url": URL,
        "api_key": "test-key",
        "verify_ssl": False,
        "version_dhcp_server": 8,
        "tracker_interfaces": "",
        "detection_time": 42,
    }


@pytest.fixture
def router(aioclient_mock):
    """Serve editable router responses by VyOS operation and path."""
    replies = {
        "show arp": (
            "Address       Interface    Link layer address    State\n"
            "------------  -----------  --------------------  ---------\n"
            "192.0.2.10    eth1         00:11:22:33:44:55     REACHABLE\n"
        ),
        "show interfaces": (
            "Codes: S - State, L - Link\n"
            "Interface    IP Address     S/L  Description\n"
            "-----------  -------------  ---  -----------\n"
            "eth1         192.0.2.1/24   u/u  LAN\n"
        ),
        "show dhcp server leases state all": (
            "IP Address    MAC address        State    Lease start          Lease expiration     Remaining    Pool    Hostname    Origin\n"
            "------------  -----------------  -------  -------------------  -------------------  -----------  ------  ----------  --------\n"
            "192.0.2.10    00:11:22:33:44:55  active   2026/12/24 09:00:00  2026/12/24 10:00:00  0:30:00      LAN     mobile      local\n"
        ),
        "showConfig service dhcp-server shared-network-name": {
            "shared-network-name": {}
        },
    }

    async def respond(method, url, data):
        command = json.loads(data["data"])
        value = replies[" ".join([command["op"], *command["path"]])]
        if isinstance(value, AiohttpClientMockResponse):
            return value
        if isinstance(value, Exception):
            raise value
        return AiohttpClientMockResponse(
            method, url, json={"success": True, "data": value, "error": None}
        )

    for url in (URL, "https://second.example"):
        for endpoint in ("show", "retrieve"):
            aioclient_mock.post(f"{url}/{endpoint}", side_effect=respond)
    return replies


@pytest.fixture
def entry(hass, config):
    entry = MockConfigEntry(domain=DOMAIN, version=2, data=config)
    entry.add_to_hass(hass)
    return entry
