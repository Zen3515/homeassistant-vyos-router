"""Test setup and editing through Home Assistant's flow managers."""

import asyncio

import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType

from custom_components.vyos import router as router_module
from custom_components.vyos.vyosapi import VyOSApi

from .conftest import URL


async def start(hass):
    result = await hass.config_entries.flow.async_init(
        "vyos", context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    return result["flow_id"]


async def test_create(hass, router, config):
    """A new entry can load immediately and after a restart."""
    result = await hass.config_entries.flow.async_configure(
        await start(hass), {**config, "url": URL + "/"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.data == config
    assert entry.version == 2
    assert entry.unique_id is None
    assert entry.state is ConfigEntryState.LOADED
    assert await hass.config_entries.async_reload(entry.entry_id)


async def test_duplicate_url(hass, entry, config, aioclient_mock):
    """A new API key should not create a duplicate entry."""
    result = await hass.config_entries.flow.async_configure(
        await start(hass),
        {**config, "url": URL.upper() + ":443/", "api_key": "new-key"},
    )
    assert result["reason"] == "already_configured"
    assert not aioclient_mock.mock_calls


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"url": "router"}, {"url": "invalid_url"}),
        ({"url": "https://user:secret@router.example/"}, {"url": "invalid_url"}),
        ({"tracker_interfaces": "eth1, eth2"}, {"base": "invalid_interface"}),
        ({"api_key": "   "}, {"api_key": "invalid_auth"}),
    ],
)
async def test_invalid_input(hass, router, config, changes, error):
    result = await hass.config_entries.flow.async_configure(
        await start(hass), {**config, **changes}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == error
    assert not hass.config_entries.async_entries("vyos")


@pytest.mark.parametrize(
    ("reply", "error"),
    [
        ({"status": 403}, "invalid_auth"),
        ({"status": 503}, "cannot_connect"),
        ({"json": {"success": False, "error": "Invalid API key"}}, "invalid_auth"),
        ({"json": {"success": False, "error": "Failed"}}, "cannot_connect"),
        ({"text": "<html>"}, "invalid_response"),
        ({"json": {}}, "invalid_response"),
    ],
)
async def test_api_error(hass, aioclient_mock, config, reply, error):
    aioclient_mock.post(f"{URL}/show", **reply)
    result = await hass.config_entries.flow.async_configure(await start(hass), config)
    assert result["errors"] == {"base": error}


async def test_options(hass, router, entry):
    assert await hass.config_entries.async_setup(entry.entry_id)
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    assert "api_key" not in result["data_schema"].schema
    changes = {
        "tracker_interfaces": "eth2",
        "detection_time": 10,
        "version_dhcp_server": 7,
    }
    result = await flow.async_configure(result["flow_id"], changes)
    assert result["errors"] == {"base": "invalid_interface"}
    assert not entry.options
    changes["tracker_interfaces"] = " eth1, ,eth1,"
    result = await flow.async_configure(result["flow_id"], changes)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options == changes
    assert entry.runtime_data.interfaces == {"eth1"}
    assert entry.runtime_data.detection_time.total_seconds() == 10
    assert entry.runtime_data.dhcp_version == 7
    result = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(
        result["flow_id"], {"detection_time": 0, "version_dhcp_server": 8}
    )
    await hass.async_block_till_done()
    assert not entry.runtime_data.interfaces
    assert entry.options["tracker_interfaces"] == ""


async def test_reconfigure(hass, router, entry, config):
    assert await hass.config_entries.async_setup(entry.entry_id)
    form = await entry.start_reconfigure_flow(hass)
    assert form["step_id"] == "reconfigure"
    changes = {"url": URL + "/", "api_key": "changed", "verify_ssl": True}
    result = await hass.config_entries.flow.async_configure(form["flow_id"], changes)
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.data == {**config, "api_key": "changed", "verify_ssl": True}
    assert entry.state is ConfigEntryState.LOADED


async def test_default_settings(hass, router):
    """The connection form works with only the two required credentials."""
    result = await hass.config_entries.flow.async_configure(
        await start(hass), {"url": URL, "api_key": "valid"}
    )
    await hass.async_block_till_done()
    assert result["data"] == {
        "url": URL,
        "api_key": "valid",
        "tracker_interfaces": "",
        "detection_time": 300,
        "verify_ssl": True,
        "version_dhcp_server": 7,
    }


async def test_setup_requires_dhcp_access(hass, router, config):
    router["showConfig service dhcp-server shared-network-name"] = TimeoutError()
    result = await hass.config_entries.flow.async_configure(await start(hass), config)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert not hass.config_entries.async_entries("vyos")


async def test_reconfigure_validates_interface_before_saving(hass, router, entry):
    hass.config_entries.async_update_entry(
        entry, options={"tracker_interfaces": "eth1"}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    router["show interfaces"] = router["show interfaces"].replace("eth1", "eth2")
    form = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"],
        {"url": "https://second.example", "api_key": "different", "verify_ssl": True},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_interface"}
    assert entry.data["url"] == URL
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    "url",
    [
        "https://:secret@router.example",
        "http://router.example",
        "https://router.example:0",
        "https://two hosts",
    ],
)
async def test_refuse_unsafe_url_before_sending_credentials(
    hass, config, aioclient_mock, url
):
    result = await hass.config_entries.flow.async_configure(
        await start(hass), {**config, "url": url}
    )
    assert result["errors"] == {"url": "invalid_url"}
    assert aioclient_mock.call_count == 0


async def test_wrong_type_of_table(hass, router, config):
    router["show arp"] = router["show dhcp server leases state all"]
    result = await hass.config_entries.flow.async_configure(await start(hass), config)
    assert result["errors"] == {"base": "invalid_response"}


async def test_reconfigure_generated_title(hass, router, config):
    result = await hass.config_entries.flow.async_configure(await start(hass), config)
    await hass.async_block_till_done()
    entry = result["result"]
    form = await hass.config_entries.flow.async_init(
        "vyos", context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    await hass.config_entries.flow.async_configure(
        form["flow_id"],
        {"url": "https://second.example", "api_key": "new-key", "verify_ssl": False},
    )
    await hass.async_block_till_done()
    assert entry.title == "VyOS - https://second.example"


async def test_overlapping_setup_does_not_duplicate_router(
    hass, router, config, monkeypatch
):
    """Two simultaneous forms must not create duplicate polling entries."""

    original = VyOSApi.get_present_arp_clients

    async def delayed(self, interfaces):
        await asyncio.sleep(0)
        return await original(self, interfaces)

    monkeypatch.setattr(VyOSApi, "get_present_arp_clients", delayed)
    first, second = await start(hass), await start(hass)
    results = await asyncio.gather(
        hass.config_entries.flow.async_configure(first, config),
        hass.config_entries.flow.async_configure(second, {**config, "url": URL + "/"}),
    )
    await hass.async_block_till_done()
    assert len(hass.config_entries.async_entries("vyos")) == 1
    assert {r["type"] for r in results} == {
        FlowResultType.CREATE_ENTRY,
        FlowResultType.ABORT,
    }


@pytest.mark.parametrize(
    "data", [{"url": URL}, {"url": URL, "api_key": "key", "detection_time": -1}]
)
async def test_invalid_import_does_not_create_an_entry(hass, router, data):
    result = await hass.config_entries.flow.async_init(
        "vyos", context={"source": "import"}, data=data
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "invalid_import"
    assert not hass.config_entries.async_entries("vyos")


async def test_import_defaults_match_setup(hass, router):
    result = await hass.config_entries.flow.async_init(
        "vyos", context={"source": "import"}, data={"url": URL, "api_key": "key"}
    )
    await hass.async_block_till_done()
    assert result["data"]["verify_ssl"] is True
    assert result["result"].state is ConfigEntryState.LOADED


async def test_default_tls_verification_and_legacy_opt_out(hass, router, monkeypatch):

    verify = []
    original = router_module.async_get_clientsession

    def get_session(hass, verify_ssl):
        verify.append(verify_ssl)
        return original(hass, verify_ssl=verify_ssl)

    monkeypatch.setattr(router_module, "async_get_clientsession", get_session)
    result = await hass.config_entries.flow.async_configure(
        await start(hass), {"url": URL, "api_key": "key"}
    )
    await hass.async_block_till_done()
    assert verify == [True, True]
    entry = result["result"]
    form = await hass.config_entries.flow.async_init(
        "vyos", context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    await hass.config_entries.flow.async_configure(
        form["flow_id"], {"url": URL, "api_key": "key", "verify_ssl": False}
    )
    await hass.async_block_till_done()
    assert verify == [True, True, False, False]
