"""Regression tests for client discovery, presence and response parsing."""

from datetime import timedelta

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_HOME, STATE_NOT_HOME, STATE_UNAVAILABLE
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .conftest import MAC

CONFIG = "showConfig service dhcp-server shared-network-name"
LEASES = "show dhcp server leases state all"


def register_tracker(hass, entry, mac=MAC):
    """Simulate a tracker the user enabled and named before the upgrade."""
    return (
        er.async_get(hass)
        .async_get_or_create(
            "device_tracker",
            "vyos",
            mac,
            config_entry=entry,
            suggested_object_id="my_phone",
        )
        .entity_id
    )


async def test_presence(hass, entry, router, aioclient_mock, freezer):
    """A blank filter tracks all interfaces, using the delay from entry data."""
    entity_id = register_tracker(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert aioclient_mock.call_count == 3
    state = hass.states.get(entity_id)
    assert state.state == STATE_HOME
    assert state.attributes["host_name"] == "mobile"
    assert state.attributes["ip"] == "192.0.2.10"
    assert state.attributes["source_type"] == "router"
    assert state.attributes["lease_state"] == "active"
    assert state.attributes["interface"] == "eth1"
    assert state.attributes["arp_state"] == "REACHABLE"

    router["show arp"] = router["show arp"].replace("REACHABLE", "FAILED")
    freezer.tick(timedelta(seconds=41))
    await entry.runtime_data.async_refresh()
    assert hass.states.is_state(entity_id, STATE_HOME)
    freezer.tick(timedelta(seconds=1))
    await entry.runtime_data.async_refresh()
    assert hass.states.is_state(entity_id, STATE_NOT_HOME)
    assert "arp_state" not in hass.states.get(entity_id).attributes


async def test_disappearing_lease_and_recovery(hass, entry, router, freezer):
    entity_id = register_tracker(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    leases = router[LEASES]
    router[LEASES] = ""
    await entry.runtime_data.async_refresh()
    assert hass.states.is_state(entity_id, STATE_HOME)
    freezer.tick(timedelta(seconds=43))
    await entry.runtime_data.async_refresh()
    assert hass.states.is_state(entity_id, STATE_NOT_HOME)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.is_state(entity_id, STATE_NOT_HOME)
    router[LEASES] = TimeoutError()
    await entry.runtime_data.async_refresh()
    assert hass.states.is_state(entity_id, STATE_UNAVAILABLE)
    router[LEASES] = leases
    await entry.runtime_data.async_refresh()
    assert hass.states.is_state(entity_id, STATE_HOME)


@pytest.mark.parametrize("key", ["mac-address", "mac"])
async def test_reservations_and_discovery(hass, entry, router, key):
    """Restore old uppercase IDs, and resolve IP-less reservations by MAC."""
    address = "AA:11:22:33:44:55"
    entity_id = register_tracker(hass, entry, address)
    router["show arp"] = router["show arp"].replace(MAC, address.lower())
    router[LEASES] = ""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.is_state(entity_id, STATE_NOT_HOME)
    router[CONFIG] = {
        "shared-network-name": {
            "empty": {},
            "lan": {
                "subnet": {
                    "192.0.2.0/24": {
                        "static-mapping": {
                            "tablet": {key: address},
                            "workstation": {key: MAC, "ip-address": "192.0.2.11"},
                            "no_mac": {"ip-address": "192.0.2.12"},
                        }
                    },
                    "192.0.3.0/24": {},
                }
            },
        }
    }
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state.state == STATE_HOME
    assert state.attributes["ip"] == "192.0.2.10"
    assert state.attributes["host_name"] == "tablet"
    assert state.attributes["mac"] == address
    registry = er.async_get(hass)
    new_id = registry.async_get_entity_id(
        "device_tracker", "vyos", f"{entry.entry_id}_{MAC}"
    )
    assert registry.async_get(new_id).disabled
    assert not entry.runtime_data.data[MAC].connected
    assert len(er.async_entries_for_config_entry(registry, entry.entry_id)) == 2


async def test_legacy_arp_and_interface_filter(hass, router, entry):
    """VyOS 1.3 outputs net-tools flags. An AP may share a MAC across IPs."""
    hass.config_entries.async_update_entry(
        entry, options={"tracker_interfaces": " eth1, ,eth1", "detection_time": 0}
    )
    router["show arp"] = (
        "Address                  HWtype  HWaddress           Flags Mask            Iface\n"
        "192.0.2.10               ether   ff:11:22:33:44:55   C                     eth1\n"
        "192.0.2.11               ether   ff:11:22:33:44:55   C                     eth1\n"
        "192.0.2.12                       (incomplete)                              eth1\n"
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.data[MAC].connected
    router["show arp"] = router["show arp"].replace("eth1", "eth2")
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.data[MAC].connected


async def test_invalid_saved_interface(hass, router, entry):
    hass.config_entries.async_update_entry(
        entry, options={"tracker_interfaces": "eth9"}
    )
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert "eth9" in entry.reason


@pytest.mark.parametrize("blank", ["      ", "-     "])
async def test_blank_lease_hostname_and_expired_lease(hass, router, entry, blank):
    """Prefer an active lease and retain the configured name if DHCP has none."""
    router[CONFIG] = {
        "shared-network-name": {
            "lan": {
                "subnet": {"192.0.2.0/24": {"static-mapping": {"phone": {"mac": MAC}}}}
            }
        }
    }
    active_row = router[LEASES].splitlines()[-1]
    expired_row = active_row.replace("active ", "expired").replace(".10 ", ".11 ")
    router[LEASES] = router[LEASES].replace("mobile", blank) + expired_row + "\n"
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    details = entry.runtime_data.data[MAC].details
    assert details["hostname"] == "phone"
    assert details["ip"] == "192.0.2.10"


async def test_invalid_dhcp_data_keeps_previous_snapshot(hass, router, entry):
    """A malformed response must not mark all devices away."""
    entity_id = register_tracker(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    snapshot = entry.runtime_data.data
    router[CONFIG] = {"shared-network-name": {"lan": {"subnet": "bad"}}}
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    assert entry.runtime_data.data is snapshot
    assert hass.states.is_state(entity_id, STATE_UNAVAILABLE)


async def test_reassigned_address(hass, entry, router):
    """A new lease holder must not bring the expired lease holder home."""
    other = "00:11:22:33:44:66"
    row = router[LEASES].splitlines()[-1]
    router[LEASES] = (
        router[LEASES].replace("active ", "expired") + row.replace(MAC, other) + "\n"
    )
    router["show arp"] = router["show arp"].replace(MAC, other)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.data[other].connected
    assert not entry.runtime_data.data[MAC].connected


async def test_old_lease_does_not_supersede_reservation(hass, entry, router):
    """A reservation and an expired lease for an old address can coexist."""
    router[LEASES] = (
        router[LEASES].replace("active ", "expired").replace(".10 ", ".11 ")
    )
    router[CONFIG] = {
        "shared-network-name": {
            "lan": {
                "subnet": {
                    "192.0.2.0/24": {
                        "static-mapping": {
                            "phone": {"mac": MAC, "ip-address": "192.0.2.10"}
                        }
                    }
                }
            }
        }
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    device = entry.runtime_data.data[MAC]
    assert device.connected
    assert device.details["ip"] == "192.0.2.10"
    assert device.details["hostname"] == "phone"


async def test_single_unrelated_arp_address(hass, entry, router):
    """A mismatched MAC without evidence of a shared AP is a different client."""
    router["show arp"] = router["show arp"].replace(MAC, "aa:bb:cc:dd:ee:ff")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not entry.runtime_data.data[MAC].connected


@pytest.mark.parametrize("command", [LEASES, "show arp"])
async def test_damaged_table_preserves_snapshot(hass, entry, router, command):
    """A broken row must not be interpreted as an empty client list."""
    entity_id = register_tracker(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    snapshot = entry.runtime_data.data
    router[command] = "\n".join(
        [*router[command].splitlines()[:2], "192.0.2.10    trunca"]
    )
    await entry.runtime_data.async_refresh()
    assert hass.states.is_state(entity_id, STATE_UNAVAILABLE)
    assert entry.runtime_data.data is snapshot


async def test_routers_have_independent_trackers(hass, entry, router, config):
    """Loading a second router must not move the first router's tracker."""
    entity_id = register_tracker(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    second_url = "https://second.example"
    second = MockConfigEntry(
        domain="vyos", version=2, data={**config, "url": second_url}
    )
    second.add_to_hass(hass)
    assert await hass.config_entries.async_setup(second.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    assert registry.async_get(entity_id).config_entry_id == entry.entry_id
    (other,) = er.async_entries_for_config_entry(registry, second.entry_id)
    assert other.entity_id != entity_id
    assert other.unique_id != MAC
    registry.async_update_entity(other.entity_id, disabled_by=None)
    assert await hass.config_entries.async_reload(second.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(other.entity_id).attributes["mac"] == MAC
    assert hass.states.is_state(entity_id, STATE_HOME)


async def test_lease_layouts(hass, entry, router):
    """VyOS 1.3 and Kea differ in header names, number and order of columns."""
    router[LEASES] = (
        "IP address    Hardware address    State    Lease start          Lease expiration     Remaining    Pool    Hostname\n"
        "------------  ------------------  -------  -------------------  -------------------  -----------  ------  ---------\n"
        "192.0.2.10    00:11:22:33:44:55   active   2026/12/24 09:00:00  2026/12/24 10:00:00  0:30:00      LAN     phone\n"
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.data[MAC].details["hostname"] == "phone"
    router[LEASES] = (
        "IP Address    MAC address        State    Origin    Lease start          Lease expiration     Remaining    Pool    Hostname    Client ID\n"
        "------------  -----------------  -------  --------  -------------------  -------------------  -----------  ------  ----------  --------------------\n"
        "192.0.2.10    00:11:22:33:44:55  active   local     2026/12/24 09:00:00  2026/12/24 10:00:00  0:30:00      LAN     updated     01:00:11:22:33:44:55\n"
    )
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.data[MAC].details["hostname"] == "updated"


async def test_duplicate_ip_on_separate_interfaces(hass, entry, router):
    """Do not discard a valid ARP entry from another routing instance."""
    row = router["show arp"].splitlines()[-1]
    router["show arp"] += (
        row.replace("eth1", "eth2").replace(MAC, "aa:11:22:33:44:55") + "\n"
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.data[MAC].connected
    assert entry.runtime_data.data[MAC].details["interface"] == "eth1"


async def test_unselected_interfaces_ignore_non_ethernet_neighbors(hass, router, entry):
    hass.config_entries.async_update_entry(
        entry, options={"tracker_interfaces": "eth1"}
    )
    router["show arp"] += "192.0.2.12    tun0         -                     REACHABLE\n"
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.data[MAC].connected


async def test_new_hostname_after_restored_tracker(hass, router, entry):
    entity_id = register_tracker(hass, entry)
    leases = router[LEASES]
    router[LEASES] = ""
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    router[LEASES] = leases
    await entry.runtime_data.async_refresh()
    assert hass.states.get(entity_id).attributes["friendly_name"] == "mobile"


async def test_legacy_static_arp_flags_and_truncated_rows(hass, entry, router):
    """Legacy net-tools combines complete and permanent flags."""
    header = "Address                  HWtype  HWaddress           Flags Mask            Iface\n"
    router["show arp"] = (
        header
        + f"192.0.2.10               ether   {MAC}   CM                    eth1\n"
    )
    entity_id = register_tracker(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.is_state(entity_id, STATE_HOME)
    router["show arp"] = header + f"192.0.2.10               ether   {MAC}"
    await entry.runtime_data.async_refresh()
    assert hass.states.is_state(entity_id, STATE_UNAVAILABLE)


@pytest.mark.parametrize("state", ["STALE", "DELAY", "REACHABLE", "STALE, DELAY"])
async def test_mixed_case_mac_and_dynamic_states(hass, entry, router, state):
    mac = "aa:bb:cc:dd:ee:ff"
    router["show arp"] = (
        router["show arp"].replace(MAC, mac.upper()).replace("REACHABLE", state)
    )
    router[LEASES] = router[LEASES].replace(MAC, mac)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.data[mac].connected


@pytest.mark.parametrize("missing_lease", [True, False])
async def test_reload_preserves_original_away_deadline(
    hass, entry, router, freezer, missing_lease
):
    """A reload should neither end nor extend an ongoing away delay."""
    entity_id = register_tracker(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    router["show arp"] = ""
    if missing_lease:
        router[LEASES] = ""
    for _ in range(2):
        freezer.tick(timedelta(seconds=20))
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.states.is_state(entity_id, STATE_HOME)
        assert "arp_state" not in hass.states.get(entity_id).attributes
    freezer.tick(timedelta(seconds=2))
    await entry.runtime_data.async_refresh()
    assert hass.states.is_state(entity_id, STATE_NOT_HOME)


@pytest.mark.parametrize(
    "change",
    [
        {"url": "https://second.example"},
        {"tracker_interfaces": "eth1"},
        {"detection_time": 0},
    ],
)
async def test_reload_respects_tracking_changes(hass, entry, router, change):
    entity_id = register_tracker(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    router["show arp"] = ""
    hass.config_entries.async_update_entry(entry, data={**entry.data, **change})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.is_state(entity_id, STATE_NOT_HOME)


@pytest.mark.parametrize("static", [True, False])
async def test_multiple_addresses_for_one_mac(hass, entry, router, static):
    """The same MAC may have leases or reservations on different networks."""
    if static:
        router[LEASES] = ""
        router[CONFIG] = {
            "lan": {
                "subnet": {
                    f"192.0.{n}.0/24": {
                        "static-mapping": {
                            f"phone{n}": {"mac": MAC, "ip-address": f"192.0.{n}.10"}
                        }
                    }
                    for n in (2, 3)
                }
            }
        }
    else:
        extra = router[LEASES].splitlines()[-1].replace("0.2.10", "0.3.10")
        router[LEASES] += extra + "\n"
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for n in (2, 3):
        device = entry.runtime_data.data[MAC]
        assert device.connected
        assert device.details["ip"] == f"192.0.{n}.10"
        assert device.details["interface"] == "eth1"
        router["show arp"] = router["show arp"].replace("0.2.10", "0.3.10")
        await entry.runtime_data.async_refresh()


@pytest.mark.parametrize("collision", ["duplicate", "other_interface", "other_lease"])
async def test_ambiguous_proxy_arp(hass, entry, router, collision):
    """A proxy match requires distinct IPs and an unambiguous client."""
    other = "aa:bb:cc:dd:ee:ff"
    table = router["show arp"].replace(MAC, other)
    row = table.splitlines()[-1]
    if collision == "duplicate":
        table += row + "\n"
    else:
        table += row.replace(".10 ", ".11 ") + "\n"
        if collision == "other_interface":
            table += (
                row.replace("eth1", "eth2").replace(other, "aa:11:22:33:44:55") + "\n"
            )
        else:
            router[LEASES] += router[LEASES].splitlines()[-1].replace(MAC, other) + "\n"
    router["show arp"] = table
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert not entry.runtime_data.data[MAC].connected


@pytest.mark.parametrize("command", [LEASES, "show interfaces"])
async def test_wrong_command_table(hass, entry, router, command):
    """ARP shares fields with other tables but cannot replace them."""
    hass.config_entries.async_update_entry(
        entry, options={"tracker_interfaces": "eth1"}
    )
    router[command] = router["show arp"]
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


@pytest.mark.parametrize(
    ("command", "before", "after"),
    [
        ("show arp", "REACHABLE", "REACH"),
        (LEASES, "active", "-     "),
        (LEASES, "192.0.2.10", "192.0.2.zz"),
        ("show arp", MAC, "00:11:22:33:44:zz"),
        (LEASES, MAC, "00:11:22:33:44:zz"),
    ],
)
async def test_invalid_fields_recover_without_losing_data(
    hass, entry, router, command, before, after, caplog
):
    entity_id = register_tracker(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    snapshot = entry.runtime_data.data
    original = router[command]
    router[command] = original.replace(before, after)
    await entry.runtime_data.async_refresh()
    assert "Unexpected error" not in caplog.text
    assert hass.states.is_state(entity_id, STATE_UNAVAILABLE)
    assert entry.runtime_data.data is snapshot
    router[command] = original
    await entry.runtime_data.async_refresh()
    assert hass.states.is_state(entity_id, STATE_HOME)


@pytest.mark.parametrize(
    "invalid", [{"mac": "bad"}, {"ip-address": "bad"}, {"ip-address": 42}]
)
async def test_malformed_reservation(hass, entry, router, invalid):
    router[CONFIG] = {
        "lan": {
            "subnet": {
                "192.0.2.0/24": {"static-mapping": {"phone": {"mac": MAC, **invalid}}}
            }
        }
    }
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_valid_inactive_neighbors(hass, entry, router):
    """A missing link layer address is normal for incomplete neighbors."""
    row = router["show arp"].splitlines()[-1]
    for n, state in enumerate(
        ("FAILED", "INCOMPLETE", "NOARP", "PROBE", "PERMANENT", "NONE")
    ):
        router["show arp"] += (
            row.replace(".10 ", f".2{n} ")
            .replace(MAC, " " * len(MAC))
            .replace("REACHABLE", state)
            + "\n"
        )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.data[MAC].connected


@pytest.mark.parametrize("missing_lease", [False, True])
async def test_clock_correction_cannot_prolong_presence(
    hass, entry, router, freezer, missing_lease
):
    """Discard future observations after a backward system clock correction."""
    entity_id = register_tracker(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    router["show arp"] = ""
    if missing_lease:
        router[LEASES] = ""
    freezer.tick(timedelta(hours=-1))
    await entry.runtime_data.async_refresh()
    assert hass.states.is_state(entity_id, STATE_NOT_HOME)
    freezer.tick(timedelta(hours=1))
    await entry.runtime_data.async_refresh()
    assert hass.states.is_state(entity_id, STATE_NOT_HOME)


async def test_prefer_direct_match_over_proxy(hass, entry, router):
    """A newer lease behind a proxy must not hide a direct sighting."""
    lease = router[LEASES].splitlines()[-1]
    router[LEASES] += lease.replace(".10 ", ".11 ").replace("09:00", "09:01") + "\n"
    proxy = router["show arp"].splitlines()[-1].replace(MAC, "aa:bb:cc:dd:ee:ff")
    router["show arp"] += (
        proxy.replace(".10 ", ".11 ") + "\n" + proxy.replace(".10 ", ".12 ") + "\n"
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.data[MAC].details["ip"] == "192.0.2.10"


async def test_reload_expired_sighting(hass, entry, router, freezer):
    entity_id = register_tracker(hass, entry)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    router["show arp"] = ""
    freezer.tick(timedelta(seconds=43))
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.is_state(entity_id, STATE_NOT_HOME)
