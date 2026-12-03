"""Binary sensor platform for git-ha-ppens."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import BINARY_SENSOR_SOPS_READY, DOMAIN, SOPS_STATUS_READY
from .coordinator import GitHaPpensCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up git-ha-ppens binary sensors from a config entry."""
    coordinator: GitHaPpensCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    entity_ids: dict[str, str] = hass.data[DOMAIN][entry.entry_id]["entity_ids"][
        "binary_sensor"
    ]
    entities: list[BinarySensorEntity] = [
        GitHaPpensDirtySensor(coordinator, entry, entity_ids["dirty"])
    ]
    if coordinator.git_manager.sops_enabled:
        entities.append(
            GitHaPpensSopsReadySensor(
                coordinator, entry, entity_ids[BINARY_SENSOR_SOPS_READY]
            )
        )
    else:
        _remove_sops_ready_entity(hass, entry)
    async_add_entities(entities)


def _remove_sops_ready_entity(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the SOPS readiness sensor left from when SOPS was enabled."""
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        Platform.BINARY_SENSOR, DOMAIN, f"{entry.entry_id}_{BINARY_SENSOR_SOPS_READY}"
    )
    if entity_id is not None:
        registry.async_remove(entity_id)


class GitHaPpensDirtySensor(
    CoordinatorEntity[GitHaPpensCoordinator], BinarySensorEntity
):
    """Binary sensor indicating uncommitted changes in the repository."""

    _attr_has_entity_name = True
    _attr_translation_key = "dirty"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_icon = "mdi:source-branch-check"

    def __init__(
        self,
        coordinator: GitHaPpensCoordinator,
        entry: ConfigEntry,
        entity_id: str,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator)
        self.entity_id = entity_id
        self._attr_unique_id = f"{entry.entry_id}_dirty"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "git-ha-ppens",
            "manufacturer": "git-ha-ppens",
            "model": "Git Version Control",
            "sw_version": "1.6.0",
            "entry_type": "service",
            "configuration_url": "https://github.com/manuveli/git-ha-ppens",
        }

    @property
    def is_on(self) -> bool | None:
        """Return True if the repository has uncommitted changes."""
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.dirty

    @property
    def icon(self) -> str:
        """Return icon based on state."""
        if self.is_on:
            return "mdi:source-branch-minus"
        return "mdi:source-branch-check"

    @property
    def extra_state_attributes(self) -> dict | None:
        """Return extra state attributes."""
        if self.coordinator.data is None:
            return None
        data = self.coordinator.data
        all_changes = data.changed_files + data.untracked_files + data.staged_files
        return {
            "changed_files": all_changes,
            "change_count": len(all_changes),
        }


class GitHaPpensSopsReadySensor(
    CoordinatorEntity[GitHaPpensCoordinator], BinarySensorEntity
):
    """Binary sensor that is on while SOPS can encrypt and decrypt secrets."""

    _attr_has_entity_name = True
    _attr_translation_key = BINARY_SENSOR_SOPS_READY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:shield-lock-outline"

    def __init__(
        self,
        coordinator: GitHaPpensCoordinator,
        entry: ConfigEntry,
        entity_id: str,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator)
        self.entity_id = entity_id
        self._attr_unique_id = f"{entry.entry_id}_{BINARY_SENSOR_SOPS_READY}"
        # Links to the entry's device, which the other entities describe.
        self._attr_device_info = {"identifiers": {(DOMAIN, entry.entry_id)}}

    @property
    def is_on(self) -> bool | None:
        """Return the readiness cached by the last poll, None if unchecked."""
        status = self.coordinator.sops_status
        if status is None:
            return None
        return status == SOPS_STATUS_READY
