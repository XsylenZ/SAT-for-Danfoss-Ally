from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import SatZoneWarmupEntity, zone_warmup_entities


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities: AddEntitiesCallback):
    async_add_entities(zone_warmup_entities(hass, config_entry, SatWarmAtEntity))


class SatWarmAtEntity(SatZoneWarmupEntity, TimeEntity):
    """The time the zone should be warm at, "Turn on at" counts back from it. It doesn't change any target."""
    _label = "Warm at"
    _key = "warm-at"
    _attr_icon = "mdi:clock-check-outline"

    @property
    def native_value(self) -> time:
        return self._warmup.warm_at

    async def async_set_value(self, value: time) -> None:
        self._warmup.warm_at = value.replace(second=0, microsecond=0)
        self._planner.async_save()
