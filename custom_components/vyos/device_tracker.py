"""Device trackers for VyOS DHCP clients."""

from datetime import datetime

from homeassistant.components.device_tracker import ScannerEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoredExtraData, RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .router import VyOSConfigEntry, VyOSCoordinator
from .vyosapi import MAC_PATTERN

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: VyOSConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Restore known clients and discover new leases on each refresh."""
    coordinator = entry.runtime_data
    # Pre-upgrade trackers use the bare MAC. New IDs include the router
    # because the entity registry is shared by every entry of this domain.
    prefix = f"{entry.entry_id}_"
    registered = {}
    for entity in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        if entity.domain != "device_tracker" or entity.platform != DOMAIN:
            continue
        mac = entity.unique_id.removeprefix(prefix)
        if MAC_PATTERN.fullmatch(mac):
            registered[mac.lower()] = entity
    tracked: set[str] = set()

    @callback
    def discover() -> None:
        new = (coordinator.data.keys() | registered.keys()) - tracked
        if new:
            tracked.update(new)
            entities = []
            for mac in sorted(new):
                existing = registered.get(mac)
                unique_id = existing.unique_id if existing else prefix + mac
                entities.append(
                    VyOSTracker(
                        coordinator,
                        unique_id,
                        unique_id.removeprefix(prefix),
                        existing.original_name if existing else None,
                    )
                )
            async_add_entities(entities)

    entry.async_on_unload(coordinator.async_add_listener(discover))
    discover()


class VyOSTracker(CoordinatorEntity[VyOSCoordinator], ScannerEntity, RestoreEntity):
    """Track a MAC while preserving the registry's original capitalization."""

    _unrecorded_attributes = frozenset({"lease_remaining"})

    def __init__(
        self,
        coordinator: VyOSCoordinator,
        unique_id: str,
        mac: str,
        previous_name: str | None,
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = unique_id
        self._attr_mac_address = mac
        self._mac = mac.lower()
        self._attr_name = self.hostname or previous_name or mac
        # Newer HA requires this. Older ScannerEntity versions ignore it and
        # annotate the inherited attribute as None.
        self._attr_device_info = DeviceInfo(  # type: ignore[assignment]
            connections={(CONNECTION_NETWORK_MAC, mac)}, name=self._attr_name
        )

    @property
    def unique_id(self) -> str | None:
        """Keep the physical MAC separate from the router-specific ID."""
        return self._attr_unique_id

    @property
    def extra_restore_state_data(self) -> RestoredExtraData | None:
        """Save the sighting time separately from public state attributes."""
        device = self.coordinator.data.get(self._mac)
        if not device or not device.connected or not device.last_seen:
            return None
        return RestoredExtraData(
            {
                "source": self.coordinator.restore_scope,
                "mac": self._mac,
                "last_seen": device.last_seen.isoformat(),
            }
        )

    async def async_added_to_hass(self) -> None:
        """Recover a recent sighting from the same router and interface filter."""
        await super().async_added_to_hass()
        if self.is_connected or not (stored := await self.async_get_last_extra_data()):
            return
        data = stored.as_dict()
        if (
            not isinstance(data, dict)
            or data.get("mac") != self._mac
            or data.get("source") != self.coordinator.restore_scope
        ):
            return
        try:
            last_seen = datetime.fromisoformat(data["last_seen"])
        except (KeyError, TypeError, ValueError):
            return
        self.coordinator.restore_last_seen(self._mac, last_seen)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Pick up a name after restoring a client with no lease at startup."""
        if hostname := self.hostname:
            self._attr_name = hostname
        super()._handle_coordinator_update()

    @property
    def is_connected(self) -> bool:
        """Return the latest presence including the configured away delay."""
        device = self.coordinator.data.get(self._mac)
        return device is not None and device.connected

    @property
    def hostname(self) -> str | None:
        """Return the DHCP hostname, if known."""
        device = self.coordinator.data.get(self._mac)
        return device.details.get("hostname") if device else None

    @property
    def ip_address(self) -> str | None:
        """Return the current IPv4 address."""
        device = self.coordinator.data.get(self._mac)
        return device.details.get("ip") if device else None

    @property
    def extra_state_attributes(self) -> dict[str, str] | None:
        """Expose lease and ARP metadata for connected clients."""
        if not self.is_connected:
            return None
        return {
            key: value
            for key, value in self.coordinator.data[self._mac].details.items()
            if key not in {"ip", "hostname"}
        }
