"""Exercise config entry loading with the real Home Assistant loader."""

import asyncio
from datetime import timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMockResponse,
)

from custom_components.vyos.vyosapi import VyOSApiError

from .conftest import MAC, URL


@pytest.mark.parametrize("version", [2, 1])
async def test_setup_existing_entry(hass, router, config, version):
    """The 2024 integration wrote version 2 but advertised version 1."""
    entry = MockConfigEntry(
        domain="vyos", title="VyOS API - router", data=config, version=version
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.version == 2
    assert entry.data == config
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("version", [1, 2])
async def test_legacy_defaults_and_id(hass, router, version, caplog):
    """Keep existing options, remove only the old key-based ID, and handle missing fields."""
    data = {"url": "https://router.example", "api_key": "private-key"}
    entry = MockConfigEntry(
        domain="vyos",
        version=version,
        data=data,
        unique_id=data["url"] + data["api_key"],
        options={"detection_time": 74},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.unique_id is None
    assert entry.data == {**data, "version_dhcp_server": 7}
    assert entry.runtime_data.detection_time.total_seconds() == 74
    assert data["api_key"] not in caplog.text
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED


async def test_future_version(hass, config, aioclient_mock):
    """Never rewrite unsupported config entries."""
    entry = MockConfigEntry(domain="vyos", version=3, data=config)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR
    assert entry.version == 3
    assert aioclient_mock.call_count == 0


@pytest.mark.parametrize("reply", [TimeoutError(), None, "unrecognized table"])
async def test_temporary_error_retries(hass, entry, router, reply):
    """Transient network and data errors are retryable."""
    router["show arp"] = reply
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_reauth(hass, entry, aioclient_mock, router):
    """Authentication errors start a reauth flow for the existing entry."""
    router["show arp"] = AiohttpClientMockResponse("POST", URL, status=401)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    (flow,) = hass.config_entries.flow.async_progress_by_handler("vyos")
    assert flow["step_id"] == "reauth_confirm"
    router["show arp"] = ""
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"api_key": "new-key"}
    )
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data["api_key"] == "new-key"
    assert entry.state is ConfigEntryState.LOADED
    assert aioclient_mock.mock_calls[-1][2]["key"] == "new-key"


async def test_invalid_configuration_requires_reconfigure(hass, aioclient_mock):
    entry = MockConfigEntry(domain="vyos", version=2, data={})
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "Reconfigure" in entry.reason
    assert not aioclient_mock.mock_calls
    assert (await entry.start_reconfigure_flow(hass))["step_id"] == "reconfigure"


@pytest.mark.parametrize(
    "override",
    [
        {"url": "https://:password@router.example"},
        {"url": "http://router.example"},
        {"detection_time": 10**15},
        {"tracker_interfaces": ["eth0"]},
        {"version_dhcp_server": None},
    ],
)
async def test_bad_saved_settings(hass, config, aioclient_mock, override, caplog):
    entry = MockConfigEntry(domain="vyos", version=2, data={**config, **override})
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert aioclient_mock.call_count == 0
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "Unexpected error" not in caplog.text
    assert "password@" not in caplog.text
    assert entry.reason and ("Reconfigure" in entry.reason or "options" in entry.reason)


async def test_runtime_auth_error(hass, entry, router):
    """A rejected key on a scheduled poll must start exactly one repair flow."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    router["show arp"] = AiohttpClientMockResponse("POST", URL, status=401)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    (flow,) = hass.config_entries.flow.async_progress_by_handler("vyos")
    assert flow["step_id"] == "reauth_confirm"
    assert not entry.runtime_data.last_update_success
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"api_key": "bad"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data["api_key"] == "test-key"
    router["show arp"] = ""
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"api_key": "fixed"}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.runtime_data.last_update_success


@pytest.mark.parametrize(
    "command",
    [
        "show interfaces",
        "show dhcp server leases state all",
        "showConfig service dhcp-server shared-network-name",
    ],
)
async def test_reauth_validates_rejected_operation(hass, entry, router, command):
    """The repair flow must check the operation which caused it to start."""
    hass.config_entries.async_update_entry(
        entry, options={"tracker_interfaces": "eth1"}
    )
    original = router[command]
    router[command] = AiohttpClientMockResponse("POST", URL, status=403)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    (flow,) = hass.config_entries.flow.async_progress_by_handler("vyos")
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"api_key": "rejected"}
    )
    await hass.async_block_till_done()
    assert result.get("errors") == {"base": "invalid_auth"}
    assert entry.data["api_key"] == "test-key"
    router[command] = original
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"api_key": "replacement"}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.data["api_key"] == "replacement"
    assert entry.state is ConfigEntryState.LOADED
    assert not hass.config_entries.flow.async_progress_by_handler("vyos")


async def test_reauth_uses_saved_endpoint_and_recovers_after_outage(
    hass, entry, router, aioclient_mock
):
    """A transient failure should leave the previous key and repair flow intact."""
    hass.config_entries.async_update_entry(
        entry, options={"url": "https://second.example", "tracker_interfaces": "eth1"}
    )
    arp = router["show arp"]
    router["show arp"] = AiohttpClientMockResponse("POST", URL, status=401)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    (flow,) = hass.config_entries.flow.async_progress_by_handler("vyos")
    router["show arp"] = arp
    command = "showConfig service dhcp-server shared-network-name"
    reservations = router[command]
    router[command] = TimeoutError()
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"api_key": "replacement"}
    )
    assert result.get("errors") == {"base": "cannot_connect"}
    assert entry.data["api_key"] == "test-key"
    router[command] = reservations
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"api_key": "replacement"}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert entry.state is ConfigEntryState.LOADED
    assert all(str(call[1]).startswith(URL + "/") for call in aioclient_mock.mock_calls)


@pytest.mark.parametrize(
    "envelope",
    [
        {"data": ""},
        {"data": "", "success": 0},
        {"data": "", "success": "false"},
        {"data": "", "success": None},
    ],
)
async def test_missing_success_marker_keeps_last_snapshot(
    hass, entry, router, envelope
):
    """An invalid API envelope is not proof the client disappeared."""
    hass.config_entries.async_update_entry(entry, options={"detection_time": 0})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    snapshot = coordinator.data
    arp = router["show arp"]
    router["show arp"] = AiohttpClientMockResponse("POST", URL, json=envelope)
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert coordinator.data is snapshot
    assert coordinator.data[MAC].connected
    router["show arp"] = arp
    await coordinator.async_refresh()
    assert coordinator.last_update_success


async def test_unload_drains_active_scheduled_poll(
    hass, entry, router, freezer, monkeypatch
):
    """Reloading while a scheduled request is pending must release the old tasks."""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    old = entry.runtime_data
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def waiting():
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    monkeypatch.setattr(old.api, "get_dhcp_lease", waiting)
    freezer.tick(timedelta(seconds=15))
    async_fire_time_changed(hass, dt_util.utcnow())
    await asyncio.wait_for(started.wait(), 2)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert stopped.is_set()
    assert entry.runtime_data is not old
    assert entry.runtime_data.data[MAC].connected


async def test_unload_cancels_future_polls(
    hass, entry, router, aioclient_mock, freezer
):

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    for expected in (6, 9):
        freezer.tick(timedelta(seconds=15))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)
        assert aioclient_mock.call_count == expected
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.tick(timedelta(seconds=60))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done(wait_background_tasks=True)
    assert aioclient_mock.call_count == 9


async def test_failed_poll_drains_other_requests(hass, entry, router, monkeypatch):

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data
    started = asyncio.Event()
    finished = asyncio.Event()

    async def blocked():
        started.set()
        try:
            await asyncio.Future()
        finally:
            finished.set()

    async def failed(_):
        await started.wait()
        raise VyOSApiError("router unavailable")

    monkeypatch.setattr(coordinator.api, "get_dhcp_lease", blocked)
    monkeypatch.setattr(coordinator.api, "get_present_arp_clients", failed)
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert finished.is_set()


async def test_empty_interface_response_is_retryable(hass, entry, router):
    hass.config_entries.async_update_entry(
        entry, options={"tracker_interfaces": "eth1"}
    )
    router["show interfaces"] = ""
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_invalid_interface_credentials_trigger_reauth(hass, entry, router):
    hass.config_entries.async_update_entry(
        entry, options={"tracker_interfaces": "eth1"}
    )
    router["show interfaces"] = AiohttpClientMockResponse("POST", URL, status=401)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    (flow,) = hass.config_entries.flow.async_progress_by_handler("vyos")
    assert flow["step_id"] == "reauth_confirm"


async def test_legacy_custom_id_and_title(hass, config, router):
    entry = MockConfigEntry(
        domain="vyos", version=1, data=config, title="Home", unique_id="router-id"
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.title == "Home"
    assert entry.unique_id == "router-id"
    assert entry.version == 2
