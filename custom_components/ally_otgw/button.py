from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import SatZoneWarmupEntity, SatZoneLearningEntity, zone_warmup_entities, zone_learning_entities


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, async_add_entities: AddEntitiesCallback):
    async_add_entities(zone_warmup_entities(hass, config_entry, SatResetWarmupEntity))
    async_add_entities(zone_learning_entities(hass, config_entry, SatResetBoostEntity))


class SatResetWarmupEntity(SatZoneWarmupEntity, ButtonEntity):
    """Forget the warm-ups learned for the zone, e.g. after its radiators were changed. It starts from the default again."""
    _label = "Reset warm-up learning"
    _key = "reset-warmup"
    _attr_icon = "mdi:restore"
    _attr_entity_category = EntityCategory.CONFIG

    async def async_press(self) -> None:
        self._warmup.reset()
        self._planner.async_save()


class SatResetBoostEntity(SatZoneLearningEntity, ButtonEntity):
    """Forget the boost learned for the zone, e.g. after its radiators were changed. It starts from the heating curve again."""
    _label = "Reset water temperature learning"
    _key = "reset-boost"
    _attr_icon = "mdi:restore"
    _attr_entity_category = EntityCategory.CONFIG

    async def async_press(self) -> None:
        self._learning.async_reset(self._area_id)
