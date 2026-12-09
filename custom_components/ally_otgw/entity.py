from __future__ import annotations

import logging
import typing

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, NAME, CONF_NAME, COORDINATOR, WARMUP, WATER_LEARNING

_LOGGER: logging.Logger = logging.getLogger(__name__)

if typing.TYPE_CHECKING:
    from .switch import SatHeating
    from .coordinator import SatDataUpdateCoordinator
    from .boost import WaterLearning, ZoneBoost
    from .warmup import WarmupPlanner, ZoneWarmup


class SatEntity(CoordinatorEntity):
    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry):
        super().__init__(coordinator)

        self._coordinator = coordinator
        self._config_entry = config_entry

    @property
    def device_info(self):
        manufacturer = "Unknown"
        if self._coordinator.manufacturer is not None:
            manufacturer = self._coordinator.manufacturer.friendly_name

        return DeviceInfo(
            name=NAME,
            manufacturer=manufacturer,
            model=self._coordinator.device_type,
            identifiers={(DOMAIN, self._config_entry.data.get(CONF_NAME))}
        )


class SatClimateEntity(SatEntity):
    def __init__(self, coordinator, config_entry: ConfigEntry, climate: SatHeating):
        super().__init__(coordinator, config_entry)

        self._climate = climate


def zone_device_identifier(config_entry: ConfigEntry, area_id: str) -> tuple[str, str]:
    """The identifier of the device of one zone, which holds the entities of that zone in its area."""
    return DOMAIN, f"{config_entry.data.get(CONF_NAME)}-zone-{area_id}"


class SatZoneEntity(SatEntity):
    """An entity of one zone, e.g. "Woonkamer Turn on at", on a device of that zone in its area."""
    _label: str
    _key: str

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry, area_id: str):
        super().__init__(coordinator, config_entry)

        self._area_id = area_id

    @property
    def _area(self) -> area_registry.AreaEntry | None:
        return area_registry.async_get(self.hass).async_get_area(self._area_id) if self.hass is not None else None

    @property
    def _area_name(self) -> str:
        return area.name if (area := self._area) is not None else self._area_id

    @property
    def name(self) -> str:
        return f"{self._area_name} {self._label}"

    @property
    def device_info(self) -> DeviceInfo:
        # A device per zone under the one of this integration, so its entities are in the area of the zone
        return DeviceInfo(
            name=f"{NAME} {self._area_name}",
            identifiers={zone_device_identifier(self._config_entry, self._area_id)},
            via_device=(DOMAIN, self._config_entry.data.get(CONF_NAME)),
            # Only used when the device is created, so an area set by hand afterwards stays
            suggested_area=area.name if (area := self._area) is not None else None,
        )

    @property
    def unique_id(self) -> str:
        return f"{self._config_entry.data.get(CONF_NAME).lower()}-{self._area_id}-{self._key}"


class SatZoneWarmupEntity(SatZoneEntity):
    """An entity of the warm-up planning of one zone."""

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry, planner: WarmupPlanner, area_id: str):
        super().__init__(coordinator, config_entry, area_id)

        self._planner = planner

    @property
    def _warmup(self) -> ZoneWarmup:
        return self._planner.zones[self._area_id]

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._planner.async_add_listener(self.async_write_ha_state))


class SatZoneLearningEntity(SatZoneEntity):
    """An entity of the water temperature learning of one zone."""

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry, learning: WaterLearning, area_id: str):
        super().__init__(coordinator, config_entry, area_id)

        self._learning = learning

    @property
    def _boost(self) -> ZoneBoost:
        return self._learning.zones[self._area_id]

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._learning.async_add_listener(self.async_write_ha_state))


def zone_learning_entities(hass: HomeAssistant, config_entry: ConfigEntry, *classes: type[SatZoneLearningEntity]) -> list[SatZoneLearningEntity]:
    """Return the given entities for every zone with water temperature learning."""
    data = hass.data[DOMAIN][config_entry.entry_id]
    if (learning := data.get(WATER_LEARNING)) is None:
        return []

    return [cls(data[COORDINATOR], config_entry, learning, area_id) for area_id in learning.zones for cls in classes]


def zone_warmup_entities(hass: HomeAssistant, config_entry: ConfigEntry, *classes: type[SatZoneWarmupEntity]) -> list[SatZoneWarmupEntity]:
    """Return the given entities for every zone with warm-up planning."""
    data = hass.data[DOMAIN][config_entry.entry_id]
    if (planner := data.get(WARMUP)) is None:
        return []

    return [cls(data[COORDINATOR], config_entry, planner, area_id) for area_id in planner.zones for cls in classes]
