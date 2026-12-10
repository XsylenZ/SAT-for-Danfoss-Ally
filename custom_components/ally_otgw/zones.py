import logging
from dataclasses import dataclass
from time import monotonic
from typing import Any, TYPE_CHECKING

from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
from homeassistant.components.number import DOMAIN as NUMBER_DOMAIN
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import STATE_UNKNOWN, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry, device_registry, entity_registry
from homeassistant.util import dt

from .const import *
from .helpers import float_value

if TYPE_CHECKING:
    from .area import Area

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Trv:
    """A Danfoss Ally TRV, with the entities of its device that we use."""
    climate: str
    pi_heating_demand: str | None = None
    load_estimate: str | None = None
    load_room_mean: str | None = None
    area_id: str | None = None
    heat_available: str | None = None
    regulation_setpoint_offset: str | None = None


def is_ally(device: device_registry.DeviceEntry) -> bool:
    """Return True when the device is a Danfoss Ally TRV."""
    if device.manufacturer != ALLY_MANUFACTURER:
        return False

    return device.model_id in ALLY_MODEL_IDS or device.model == ALLY_MODEL


def discover_trvs(hass: HomeAssistant, area_id: str | None = None) -> list[Trv]:
    """Find the Danfoss Ally TRVs in the given area, or in all areas when none is given."""
    entities = entity_registry.async_get(hass)
    devices = device_registry.async_get(hass)

    trvs = []
    for climate in list(entities.entities.values()):
        if climate.domain != CLIMATE_DOMAIN or climate.disabled or climate.device_id is None:
            continue

        if (device := devices.async_get(climate.device_id)) is None or device.disabled or not is_ally(device):
            continue

        device_entities = [entry for entry in entity_registry.async_entries_for_device(entities, device.id) if not entry.disabled]

        # An area assigned to the entity itself takes precedence over the area of its device
        trv_area_id = climate.area_id or device.area_id
        if area_id is not None and trv_area_id != area_id:
            continue

        trvs.append(Trv(
            climate=climate.entity_id,
            pi_heating_demand=_find_entity(device_entities, SENSOR_DOMAIN, "pi_heating_demand"),
            load_estimate=_find_entity(device_entities, SENSOR_DOMAIN, "load_estimate"),
            load_room_mean=_find_entity(device_entities, NUMBER_DOMAIN, "load_room_mean"),
            area_id=trv_area_id,
            heat_available=_find_entity(device_entities, SWITCH_DOMAIN, "heat_available"),
            regulation_setpoint_offset=_find_entity(device_entities, NUMBER_DOMAIN, "regulation_setpoint_offset"),
        ))

    return sorted(trvs, key=lambda trv: trv.climate)


def _find_entity(entries: list[entity_registry.RegistryEntry], domain: str, key: str) -> str | None:
    """Find the entity of a device that exposes the given Zigbee2MQTT property."""
    for entry in entries:
        if entry.domain != domain:
            continue

        if entry.entity_id.endswith(f"_{key}") or entry.unique_id.endswith(f"_{key}") or f"_{key}_" in entry.unique_id:
            return entry.entity_id

    return None


class Zone:
    """A Home Assistant area, whose Danfoss Ally TRVs call for heat as one."""

    def __init__(self, settings: dict[str, Any]):
        settings = {**ZONE_DEFAULTS, **settings}

        self.area_id: str = settings[CONF_ZONE_AREA]
        self.mode: str = settings[CONF_ZONE_MODE]
        self.minimum_open: int = int(settings[CONF_ZONE_MINIMUM_OPEN])
        self.minimum_demand: float = float(settings[CONF_ZONE_MINIMUM_DEMAND])
        self.maximum_wait: float = float(settings[CONF_ZONE_MAXIMUM_WAIT]) * 60
        self.load_balancing: bool = bool(settings[CONF_ZONE_LOAD_BALANCING])
        self.minimum_opening: float = float(settings[CONF_ZONE_MINIMUM_OPENING])
        self.minimum_difference: float = float(settings[CONF_ZONE_MINIMUM_DIFFERENCE])
        self.boiler_mode: bool = bool(settings[CONF_ZONE_BOILER_MODE])
        self.setpoint_offset: float = round(float(settings[CONF_ZONE_SETPOINT_OFFSET]), 1)
        self.warmup_planning: bool = bool(settings[CONF_ZONE_WARMUP_PLANNING])
        self.water_learning: bool = bool(settings[CONF_ZONE_WATER_LEARNING])
        self.load_room_mean: int | None = None

        self.trvs: list[Trv] = []
        self.calling: bool = False
        self.available: bool = False
        self.heating: list[str] = []
        self.waiting: list[str] = []
        self.opening: float = 0.0

        # How far the widest open valve of its heating TRVs is, None when none of them tells us
        self.widest_opening: float | None = None

        # Set by the water temperature learning: how much warmer the water has to be for this zone, and whether its call is on hold
        self.boost: float = 0.0
        self.on_hold: bool = False

        self._waiting_since: float | None = None
        self._asking: set[str] = set()

    @property
    def wants_boiler(self) -> bool:
        """Return True when this zone calls for heat, and its call isn't on hold."""
        return self.calling and not self.on_hold

    def update(self, areas: dict[str, "Area"], hass: HomeAssistant | None) -> None:
        """Determine whether this zone is calling for heat."""
        available = [areas[trv.climate] for trv in self.trvs if areas[trv.climate].available]
        wanting = [trv for trv in self.trvs if areas[trv.climate] in available and (error := areas[trv.climate].error) is not None and error.value > 0]
        heating = [trv for trv in wanting if self._asks_for_heat(hass, trv, areas[trv.climate])]
        self._asking = {trv.climate for trv in heating}

        # TRVs that still want a little heat, but whose valve is too far closed to fire the boiler for
        self.waiting = [trv.climate for trv in wanting if trv not in heating]

        self.available = len(available) > 0
        self.heating = [trv.climate for trv in heating]
        self.opening = sum(opening(hass, trv) for trv in heating)
        self.widest_opening = max((valve for trv in heating if (valve := valve_opening(hass, trv)) is not None), default=None)

        # Nobody in this zone wants heat (anymore)
        if not heating:
            self.calling = False
            self._waiting_since = None
            return

        # Once calling, the zone keeps calling until all of its TRVs are satisfied, so it doesn't flap
        if self.mode == ZONE_MODE_INDEPENDENT or self.calling:
            self.calling = True
            return

        if len(heating) >= self.minimum_open or (self.minimum_demand > 0 and self.opening >= self.minimum_demand):
            _LOGGER.info("Zone %s is calling for heat (%d TRVs heating, %.0f%% open)", self.area_id, len(heating), self.opening)
            self.calling = True
            return

        # Don't let a single TRV wait forever for the others
        if self._waiting_since is None:
            self._waiting_since = monotonic()

        if monotonic() - self._waiting_since >= self.maximum_wait:
            _LOGGER.info("Zone %s waited %.0f minutes for more TRVs, calling for heat", self.area_id, self.maximum_wait / 60)
            self.calling = True

    def _asks_for_heat(self, hass: HomeAssistant | None, trv: Trv, area: "Area") -> bool:
        """Return True when a heating TRV really needs the boiler.

        It starts asking when its valve is open far enough to take heat, and its room is far enough below the target. A
        nearly closed valve hardly lets any water through, and a room a tenth of a degree below its target has reached it
        in practice: the TRV regulates that with the heat that is already there, firing the boiler only makes it overshoot.

        Once asking, it keeps asking until the TRV itself is satisfied, or its valve closes, so the room does reach its target.
        """
        asking = trv.climate in self._asking

        if not asking and not self._far_enough_below_target(area):
            return False

        # TRVs that don't report how far their valve is open always count
        if trv.pi_heating_demand is None:
            return True

        # A TRV that does, but hasn't yet (e.g. right after a restart), doesn't start asking before it does
        if (valve := valve_opening(hass, trv)) is None:
            return asking

        # Once it counts, keep counting a little below the minimum, so a valve around it doesn't switch the boiler on and off
        if asking:
            return valve >= self.minimum_opening - ZONE_MINIMUM_OPENING_HYSTERESIS

        return valve >= self.minimum_opening

    def _far_enough_below_target(self, area: "Area") -> bool:
        """Return True when the room of the TRV is at least the minimum difference below its target."""
        if self.minimum_difference <= 0:
            return True

        if (target := area.target_temperature) is None or (current := area.current_temperature) is None:
            return True

        return round(target - current, 2) >= self.minimum_difference

    def summary(self, hass: HomeAssistant | None) -> dict[str, Any]:
        """Return the state of this zone, for the attributes of the climate entity."""
        area = area_registry.async_get(hass).async_get_area(self.area_id) if hass is not None else None

        return {
            "name": area.name if area is not None else self.area_id,
            "mode": self.mode,
            "calling": self.calling,
            "trvs": [trv.climate for trv in self.trvs],
            "heating": self.heating,
            "opening": round(self.opening, 1),
            "boiler_mode": self.boiler_mode,
            "setpoint_offset": self.setpoint_offset,
            "load_balancing": self.load_balancing,
            "load_room_mean": self.load_room_mean,
            "water_temperature_learning": self.water_learning,
            "boost": self.boost,
            "on_hold": self.on_hold,
        }

    def setpoint_offsets(self, areas: dict[str, "Area"], hass: HomeAssistant) -> dict[str, float]:
        """Return the regulation setpoint offset to write to the TRVs of this zone, only where it differs from what they have.

        A TRV measures right next to its radiator, which is warmer than the room. With an offset, it regulates to its target
        plus the offset, so the room itself reaches the target.
        """
        writes = {}
        for trv in self.trvs:
            if trv.regulation_setpoint_offset is None or not areas[trv.climate].available:
                continue

            if (state := hass.states.get(trv.regulation_setpoint_offset)) is None or (current := float_value(state.state)) is None:
                continue

            if round(current, 1) != self.setpoint_offset:
                writes[trv.regulation_setpoint_offset] = self.setpoint_offset

        return writes

    def load_balance(self, areas: dict[str, "Area"], hass: HomeAssistant) -> dict[str, int]:
        """Return the load room mean to write to the TRVs of this zone, only where it differs from what they have.

        With load balancing, the TRVs of a room share the mean of their load estimates, so they divide the work instead of
        each regulating on its own. Without it, or without enough TRVs to share with, they get "undefined" again.
        """
        trvs = [trv for trv in self.trvs if trv.load_room_mean is not None and areas[trv.climate].available]

        estimates = [estimate for trv in trvs if (estimate := load_estimate(hass, trv)) is not None] if self.load_balancing else []
        mean = round(sum(estimates) / len(estimates)) if len(estimates) >= 2 else LOAD_UNDEFINED
        self.load_room_mean = mean if mean != LOAD_UNDEFINED else None

        writes = {}
        for trv in trvs:
            if (state := hass.states.get(trv.load_room_mean)) is None or (current := float_value(state.state)) is None:
                continue

            if round(current) != mean:
                writes[trv.load_room_mean] = mean

        return writes


def load_estimate(hass: HomeAssistant | None, trv: Trv) -> int | None:
    """Return the load estimate of the TRV, when it reported a real and recent one."""
    if hass is None or trv.load_estimate is None or (state := hass.states.get(trv.load_estimate)) is None:
        return None

    if (value := float_value(state.state)) is None or value == LOAD_UNDEFINED:
        return None

    if (dt.utcnow() - state.last_reported).total_seconds() > AREA_STATE_MAX_AGE:
        return None

    return round(value)


def load_room_mean(hass: HomeAssistant | None, trv: Trv) -> int | None:
    """Return the load room mean the TRV currently has, or None when it is undefined."""
    if hass is None or trv.load_room_mean is None or (state := hass.states.get(trv.load_room_mean)) is None:
        return None

    if (value := float_value(state.state)) is None or value == LOAD_UNDEFINED:
        return None

    return round(value)


def valve_opening(hass: HomeAssistant | None, trv: Trv) -> float | None:
    """Return how far the valve of the TRV is open, in percent, or None when it doesn't tell us."""
    if hass is None or trv.pi_heating_demand is None or (state := hass.states.get(trv.pi_heating_demand)) is None:
        return None

    if state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None

    return float_value(state.state)


def opening(hass: HomeAssistant | None, trv: Trv) -> float:
    """Return how far the valve of the TRV is open, in percent."""
    if hass is None or trv.pi_heating_demand is None:
        return 0.0

    if (state := hass.states.get(trv.pi_heating_demand)) is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return 0.0

    return float_value(state.state) or 0.0
