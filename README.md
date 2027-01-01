![VyOS Router](img/logo.png)

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/integration)
[![License](https://img.shields.io/github/license/zen3515/homeassistant-vyos-router.svg?style=for-the-badge&color=yellow)](LICENSE)
![GitHub all releases](https://img.shields.io/github/downloads/zen3515/homeassistant-vyos-router/total?style=for-the-badge&logo=appveyor)

# VyOS Router for Home Assistant

VyOS Router provides `device_tracker` entities for IPv4 clients known to your router's DHCP server. It polls the local [VyOS HTTP API](https://docs.vyos.io/en/latest/automation/vyos-api.html) every 10 seconds. The integration reads DHCP reservations, leases and the ARP table. It makes no router configuration changes.

## Upgrading an existing installation

If you see **Config entry … has version 2 which is higher than the current version 1**, update the integration files and restart Home Assistant. **Keep your existing entry.** You do not need to remove the router, re-enable your trackers or edit `.storage`.

The previous release could save version 2 entries while declaring support for version 1. This release accepts both, preserves your settings and removes the old URL-plus-key identifier if present. Your config entry ID and tracker IDs stay the same.

**The API URL must use HTTPS.** If an older entry used plain HTTP, use **Reconfigure** to enter its HTTPS URL and key. The integration will not send a key over plain HTTP or follow a redirect. The [VyOS API key](https://docs.vyos.io/en/rolling/configuration/service/https.html) grants full access to the router API.

Home Assistant also logs a warning when loading custom integrations. That warning can still appear after a successful upgrade. Check **Settings → Devices & services → VyOS Router** to verify that the router loaded.

## Installation

Use Home Assistant **2025.8.0 or later**. Enable the [VyOS HTTP API](https://docs.vyos.io/en/latest/configuration/service/https.html) and make sure Home Assistant can reach the router. The router must provide DHCP lease and reservation data.

- **HACS** — Add `https://github.com/Zen3515/homeassistant-vyos-router` as a custom repository of type **Integration**, then install or update **VyOS Router**.
- **Manual** — Download `vyos-manual.zip` from [GitHub Releases](https://github.com/Zen3515/homeassistant-vyos-router/releases) and extract it beside `configuration.yaml`. If using the HACS archive `vyos.zip`, extract it directly into `/config/custom_components/vyos/`. Both methods put the manifest at `/config/custom_components/vyos/manifest.json`.

Restart Home Assistant after installation or upgrade.

## Setup

For a new installation, open [Add VyOS Router](https://my.home-assistant.io/redirect/config_flow_start/?domain=vyos) or go to **Settings → Devices & services → Add integration** and search for **VyOS Router**.

| Setting | What to enter |
| --- | --- |
| VyOS API URL | Use the final HTTPS base URL, for example `https://router.example:8443`. Omit `/show` and `/retrieve`. |
| API key | Enter the key configured on the router. |
| Verify TLS certificate | Enabled by default for new installations. Use a trusted certificate matching the router URL. Existing installations retain their setting. |
| Interfaces to track | Leave blank for all interfaces or list names such as `eth1, eth2.10`. This filters ARP sightings. |
| Away delay | Seconds since the last matching ARP entry before reporting away. Defaults to 300. Set to 0 to report away on the first missed poll. |
| DHCP server configuration version | Both `mac-address` and `mac` are detected. If a reservation has both fields, versions up to 7 prefer `mac-address` and higher versions prefer `mac`. Leave the default unless you need to change that preference. |

Open the integration's **Entities** list and enable the trackers you need. New trackers are typically disabled by default. A device with only an ARP entry needs a DHCP lease or static reservation to be discovered. If two routers see the same client, each router has its own tracker.

If a client has multiple leases or reservations, a matching IP and MAC in the ARP table take priority. Enabled trackers keep the remaining away delay through reloads and clean Home Assistant restarts. Changing the router URL or interface filter clears the previous sighting.

Use **Configure** to change tracking options. Use **Reconfigure** to change the URL, key or certificate setting. If the router rejects its credentials, Home Assistant prompts for a replacement key. The integration checks the new key against each required operation before saving it.

## Troubleshooting

- **Unavailable** — Home Assistant retries temporary connection failures and malformed responses. Check the URL and certificate, then verify that the API can run `show arp`, `show dhcp server leases state all` and retrieve `service dhcp-server shared-network-name`. If you filter by interface, also check `show interfaces`.
- **Always away** — Check the selected interface names with `show interfaces`. Compare the client's DHCP address and MAC with `show arp`. Reservations without an IP use the MAC address alone. If a bridge substitutes its own MAC, the integration can match by IP when that MAC appears at multiple addresses on one interface. The IP must identify one neighbor and one client with an active lease or reservation. A single client behind such a bridge may appear away.
- **Stays home** — ARP is a cache. The integration counts `REACHABLE`, `STALE` and `DELAY` as present, along with legacy flags `C`, `M` and `P`. The away delay starts at the last matching poll.

[Report an issue](https://github.com/Zen3515/homeassistant-vyos-router/issues) with your Home Assistant and VyOS versions. Remove API keys and private network details from any logs or samples.

## Development

Run the tests with Python 3.14. They load the custom integration into Home Assistant with simulated router responses.

```sh
python3.14 -m venv .venv
.venv/bin/python -m pip install -r requirements-test.txt
.venv/bin/python -m pytest -q
.venv/bin/ruff check custom_components tests tools
.venv/bin/ruff format --check custom_components tests tools
```

## Releases

Pushing a calendar tag such as `v2027.01.2` starts **Check and release VyOS Router**. Months can be padded or unpadded. The workflow uses the tag to set the Home Assistant version, so `v2027.01.2` produces `2027.1.2`. Once HACS, Hassfest and the tests pass, it creates a GitHub release with generated notes and both ZIPs.

For an existing tag such as `v2027.01.1`, open **Actions → Check and release VyOS Router → Run workflow** on `main` and enter the tag. The builder reads the tagged files. For `v2027.01.1` only, it also removes a literal example URL from the setup help to satisfy Hassfest.

To build both installers locally in `dist/` without publishing, run `python3 tools/build_release.py v2027.01.1` from a checkout containing the tag.
