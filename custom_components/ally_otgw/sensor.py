from __future__ import annotations

import logging
import typing
from datetime import datetime

from homeassistant.components.sensor import SensorEntity, SensorDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfPower, UnitOfTemperature, UnitOfTime, UnitOfVolume
from homeassistant.core import HomeAssistant, Event, EventStateChangedData
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import CONF_MODE, MODE_SERIAL, CONF_NAME, DOMAIN, COORDINATOR, CLIMATE, MODE_SIMULATOR, CONF_MINIMUM_CONSUMPTION, CONF_MAXIMUM_CONSUMPTION
from .coordinator import SatDataUpdateCoordinator
from .entity import SatEntity, SatClimateEntity, SatZoneWarmupEntity, SatZoneLearningEntity, zone_warmup_entities, zone_learning_entities
from .serial import sensor as serial_sensor
from .simulator import sensor as simulator_sensor

if typing.TYPE_CHECKING:
    pass

_LOGGER: logging.Logger = logging.getLogger(__name__)


async def async_setup_entry(_hass: HomeAssistant, _config_entry: ConfigEntry, _async_add_entities: AddEntitiesCallback):
    """
    Add sensors for the serial protocol if the integration is set to use it.
    """
    # Some sanity checks before we continue
    if any(key not in _hass.data[DOMAIN][_config_entry.entry_id] for key in (CLIMATE, COORDINATOR)):
        return

    climate = _hass.data[DOMAIN][_config_entry.entry_id][CLIMATE]
    coordinator = _hass.data[DOMAIN][_config_entry.entry_id][COORDINATOR]

    # Check if integration is set to use the serial protocol
    if _config_entry.data.get(CONF_MODE) == MODE_SERIAL:
        await serial_sensor.async_setup_entry(_hass, _config_entry, _async_add_entities)

    # Check if integration is set to use the simulator
    if _config_entry.data.get(CONF_MODE) == MODE_SIMULATOR:
        await simulator_sensor.async_setup_entry(_hass, _config_entry, _async_add_entities)

    _async_add_entities([
        SatFlameSensor(coordinator, _config_entry),
        SatBoilerSensor(coordinator, _config_entry),
        SatManufacturerSensor(coordinator, _config_entry),
        SatErrorValueSensor(coordinator, _config_entry, climate),
        SatHeatingCurveSensor(coordinator, _config_entry, climate),
        SatRequestedSetpointSensor(coordinator, _config_entry, climate),
        SatTrvsSensor(coordinator, _config_entry, climate),
    ])

    # The warm-up planning of the zones that have it
    _async_add_entities(zone_warmup_entities(_hass, _config_entry, SatWarmupTimeSensor, SatTurnOnAtSensor, SatWarmupSpeedSensor))

    # The water temperature learning of the zones that have it
    _async_add_entities(zone_learning_entities(_hass, _config_entry, SatBoostSensor))

    if coordinator.supports_relative_modulation_management:
        _async_add_entities([SatCurrentPowerSensor(coordinator, _config_entry)])

        if float(_config_entry.options.get(CONF_MINIMUM_CONSUMPTION) or 0) > 0 and float(_config_entry.options.get(CONF_MAXIMUM_CONSUMPTION) or 0) > 0:
            _async_add_entities([SatCurrentConsumptionSensor(coordinator, _config_entry)])


class SatCurrentPowerSensor(SatEntity, SensorEntity):

    @property
    def name(self) -> str:
        return f"Current Power {self._config_entry.data.get(CONF_NAME)} (Boiler)"

    @property
    def device_class(self):
        """Return the device class."""
        return SensorDeviceClass.POWER

    @property
    def native_unit_of_measurement(self):
        """Return the unit of measurement."""
        return UnitOfPower.KILO_WATT

    @property
    def available(self):
        """Return availability of the sensor."""
        return self._coordinator.boiler_power is not None

    @property
    def native_value(self) -> float:
        """Return the state of the device in native units.

        In this case, the state represents the current power of the boiler in kW.
        """
        return self._coordinator.boiler_power

    @property
    def unique_id(self) -> str:
        """Return a unique ID to use for this entity."""
        return f"{self._config_entry.data.get(CONF_NAME).lower()}-boiler-current-power"


class SatCurrentConsumptionSensor(SatEntity, SensorEntity):

    def __init__(self, coordinator: SatDataUpdateCoordinator, config_entry: ConfigEntry):
        super().__init__(coordinator, config_entry)

        self._minimum_consumption = self._config_entry.options.get(CONF_MINIMUM_CONSUMPTION)
        self._maximum_consumption = self._config_entry.options.get(CONF_MAXIMUM_CONSUMPTION)

    @property
    def name(self) -> str:
        return f"Current Consumption {self._config_entry.data.get(CONF_NAME)} (Boiler)"

    @property
    def device_class(self):
        """Return the device class."""
        return SensorDeviceClass.GAS

    @property
    def native_unit_of_measurement(self):
        """Return the unit of measurement."""
        return UnitOfVolume.CUBIC_METERS

    @property
    def available(self):
        """Return availability of the sensor."""
        return self._coordinator.relative_modulation_value is not None

    @property
    def native_value(self) -> float:
        """Return the state of the device in native units.

        In this case, the state represents the current consumption of the boiler in m³/h.
        """

        if not self._coordinator.device_active:
            return 0

        if not self._coordinator.flame_active:
            return 0

        differential_gas_consumption = self._maximum_consumption - self._minimum_consumption
        relative_modulation_value = self._coordinator.relative_modulation_value

        return round(self._minimum_consumption + ((relative_modulation_value / 100) * differential_gas_consumption), 3)

    @property
    def unique_id(self) -> str:
        """Return a unique ID to use for this entity."""
        return f"{self._config_entry.data.get(CONF_NAME).lower()}-boiler-current-consumption"


class SatHeatingCurveSensor(SatClimateEntity, SensorEntity):

    async def async_added_to_hass(self) -> None:
        async def on_state_change(_event: Event[EventStateChangedData]):
            self.async_write_ha_state()

        self.async_on_remove(
            async_track_state_change_event(
                self.hass, [self._climate.entity_id], on_state_change
            )
        )

    @property
    def name(self) -> str:
        return f"Heating Curve {self._config_entry.data.get(CONF_NAME)}"

    @property
    def device_class(self):
        """Return the device class."""
        return SensorDeviceClass.TEMPERATURE

    @property
    def native_unit_of_measurement(self):
        """Return the unit of measurement."""
        return UnitOfTemperature.CELSIUS

    @property
    def available(self):
        """Return availability of the sensor."""
        return self._climate.extra_state_attributes.get("heating_curve") is not None

    @property
    def native_value(self) -> float:
        """Return the state of the device in native units.

        In this case, the state represents the current heating curve value.
        """
        return self._climate.extra_state_attributes.get("heating_curve")

    @property
    def unique_id(self) -> str:
        """Return a unique ID to use for this entity."""
        return f"{self._config_entry.data.get(CONF_NAME).lower()}-heating-curve"


class SatRequestedSetpointSensor(SatClimateEntity, SensorEntity):
    """The flow temperature that the heating curve and PID ask for, before PWM and the demand gate."""

    async def async_added_to_hass(self) -> None:
        async def on_state_change(_event: Event[EventStateChangedData]):
            self.async_write_ha_state()

        self.async_on_remove(
            async_track_state_change_event(
                self.hass, [self._climate.entity_id], on_state_change
            )
        )

    @property
    def name(self) -> str:
        return f"Requested Setpoint {self._config_entry.data.get(CONF_NAME)}"

    @property
    def device_class(self):
        """Return the device class."""
        return SensorDeviceClass.TEMPERATURE

    @property
    def native_unit_of_measurement(self):
        """Return the unit of measurement."""
        return UnitOfTemperature.CELSIUS

    @property
    def native_value(self) -> float:
        """Return the requested setpoint."""
        return self._climate.requested_setpoint

    @property
    def unique_id(self) -> str:
        """Return a unique ID to use for this entity."""
        return f"{self._config_entry.data.get(CONF_NAME).lower()}-requested-setpoint"

class SatTrvsSensor(SatClimateEntity, SensorEntity):
    """The Danfoss Ally TRVs that Home Assistant knows about, which zone they are in, and what they are doing."""

    async def async_added_to_hass(self) -> None:
        async def on_state_change(_event: Event[EventStateChangedData]):
            self.async_write_ha_state()

        self.async_on_remove(
            async_track_state_change_event(
                self.hass, [self._climate.entity_id], on_state_change
            )
        )

    @property
    def name(self) -> str:
        return f"Danfoss Ally TRVs {self._config_entry.data.get(CONF_NAME)}"

    @property
    def icon(self) -> str:
        return "mdi:radiator"

    @property
    def native_unit_of_measurement(self):
        return "TRVs"

    @property
    def native_value(self) -> int:
        """Return how many Danfoss Ally TRVs we found."""
        return len(self._climate.areas.overview())

    @property
    def extra_state_attributes(self):
        trvs = self._climate.areas.overview()

        return {
            "in_a_zone": len([trv for trv in trvs if trv["zone"] is not None]),
            "not_in_a_zone": [trv["entity_id"] for trv in trvs if trv["zone"] is None],
            "trvs": trvs,
        }

    @property
    def unique_id(self) -> str:
        """Return a unique ID to use for this entity."""
        return f"{self._config_entry.data.get(CONF_NAME).lower()}-trvs"

class SatErrorValueSensor(SatClimateEntity, SensorEntity):

    async def async_added_to_hass(self) -> None:
        async def on_state_change(_event: Event[EventStateChangedData]):
            self.async_write_ha_state()

        self.async_on_remove(
            async_track_state_change_event(
                self.hass, [self._climate.entity_id], on_state_change
            )
        )

    @property
    def name(self) -> str:
        return f"Error Value {self._config_entry.data.get(CONF_NAME)}"

    @property
    def device_class(self):
        """Return the device class."""
        return SensorDeviceClass.TEMPERATURE

    @property
    def native_unit_of_measurement(self):
        """Return the unit of measurement."""
        return UnitOfTemperature.CELSIUS

    @property
    def available(self):
        """Return availability of the sensor."""
        return self._climate.extra_state_attributes.get("error") is not None

    @property
    def native_value(self) -> float:
        """Return the state of the device in native units.

        In this case, the state represents the current error value.
        """
        return self._climate.extra_state_attributes.get("error")

    @property
    def unique_id(self) -> str:
        """Return a unique ID to use for this entity."""
        return f"{self._config_entry.data.get(CONF_NAME).lower()}-error-value"


class SatManufacturerSensor(SatEntity, SensorEntity):
    @property
    def name(self) -> str:
        return "Boiler Manufacturer"

    @property
    def native_value(self) -> str:
        manufacturer = self._coordinator.manufacturer
        return manufacturer.friendly_name if manufacturer is not None else None

    @property
    def available(self) -> bool:
        return self._coordinator.manufacturer is not None

    @property
    def unique_id(self) -> str:
        return f"{self._config_entry.data.get(CONF_NAME).lower()}-manufacturer"


class SatFlameSensor(SatEntity, SensorEntity):
    @property
    def name(self) -> str:
        return "Flame Status"

    @property
    def native_value(self) -> str:
        return self._coordinator.flame.health_status.name

    @property
    def available(self) -> bool:
        return self._coordinator.flame.health_status is not None

    @property
    def unique_id(self) -> str:
        return f"{self._config_entry.data.get(CONF_NAME).lower()}-flame-status"


class SatBoilerSensor(SatEntity, SensorEntity):
    @property
    def name(self) -> str:
        return "Boiler Status"

    @property
    def native_value(self) -> str:
        return self._coordinator.device_status.name

    @property
    def available(self) -> bool:
        return self._coordinator.device_status is not None

    @property
    def unique_id(self) -> str:
        return f"{self._config_entry.data.get(CONF_NAME).lower()}-boiler-status"


class SatWarmupTimeSensor(SatZoneWarmupEntity, SensorEntity):
    """How long the zone takes to get from its current target to its comfort temperature, with what it learned."""
    _label = "Warm-up time"
    _key = "warmup-time"
    _attr_icon = "mdi:timer-sand"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES

    @property
    def native_value(self) -> int | None:
        return self._warmup.warmup_minutes()

    @property
    def extra_state_attributes(self) -> dict:
        warmup = self._warmup
        minutes_per_degree, source = warmup.minutes_per_degree(warmup.outside)

        return {
            "start_temperature": warmup.start_temperature(),
            "comfort_temperature": warmup.comfort_temperature,
            "setpoint_offset": warmup.offset,
            "outside_temperature": warmup.outside,
            "minutes_per_degree": minutes_per_degree,
            "based_on": source,
        }


class SatTurnOnAtSensor(SatZoneWarmupEntity, SensorEntity):
    """When to turn the zone up to its comfort temperature, to be warm at the time it should be."""
    _label = "Turn on at"
    _key = "turn-on-at"
    _attr_icon = "mdi:clock-start"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self) -> datetime | None:
        return self._warmup.turn_on_at(dt_util.utcnow())

    @property
    def extra_state_attributes(self) -> dict:
        return {"warm_at": self._warmup.warm_at.strftime("%H:%M"), "warmup_minutes": self._warmup.warmup_minutes()}


class SatWarmupSpeedSensor(SatZoneWarmupEntity, SensorEntity):
    """How many minutes a degree takes in the zone at the current outside temperature, and the warm-ups that is learned from."""
    _label = "Warm-up speed"
    _key = "warmup-speed"
    _attr_icon = "mdi:speedometer-slow"
    _attr_native_unit_of_measurement = "min/°C"

    @property
    def native_value(self) -> float:
        return self._warmup.minutes_per_degree(self._warmup.outside)[0]

    @property
    def extra_state_attributes(self) -> dict:
        warmup = self._warmup

        return {
            "based_on": warmup.minutes_per_degree(warmup.outside)[1],
            "warm_ups": len(warmup.samples),
            "warming_up": warmup.warming_up,
            "samples": [{"minutes_per_degree": sample.minutes_per_degree, "outside_temperature": sample.outside, "at": sample.at} for sample in warmup.samples],
        }


class SatBoostSensor(SatZoneLearningEntity, SensorEntity):
    """How much warmer than the heating curve the water is made while the zone calls for heat, and whether its call is on hold."""
    _label = "Water temperature boost"
    _key = "boost"
    _attr_icon = "mdi:thermometer-chevron-up"
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    @property
    def native_value(self) -> float:
        return self._boost.boost

    @property
    def extra_state_attributes(self) -> dict:
        return {"on_hold": self._boost.on_hold}
