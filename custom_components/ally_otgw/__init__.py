import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform, ATTR_ENTITY_ID, SERVICE_TURN_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry
from homeassistant.helpers.storage import Store

from .const import (
    DOMAIN,
    CLIMATE,
    COORDINATOR,
    CONF_MODE,
    CONF_DEVICE,
    SERVICE_RESET_INTEGRAL,
    SERVICE_PULSE_WIDTH_MODULATION,
    CONF_ZONES,
    CONF_ZONE_AREA,
    CONF_ZONE_WARMUP_PLANNING,
    CONF_ZONE_WATER_LEARNING,
    WATER_LEARNING,
    CONF_NAME,
    WARMUP,
)
from .coordinator import SatDataUpdateCoordinatorFactory
from .helpers import float_value
from .services import async_register_services
from .switch import SatHeating
from .zones import discover_trvs
from .util import get_climate_entities
from .entity import zone_device_identifier
from .boost import WaterLearning, BOOST_STORAGE_VERSION, storage_key as boost_storage_key
from .warmup import WarmupPlanner, WARMUP_STORAGE_VERSION, storage_key

_LOGGER: logging.Logger = logging.getLogger(__name__)
PLATFORMS = [Platform.SWITCH, Platform.SENSOR, Platform.NUMBER, Platform.BINARY_SENSOR, Platform.TIME, Platform.BUTTON]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """
    Set up this integration using the UI.

    This function is called by Home Assistant when the integration is set up with the UI.
    """
    # Make sure we have our default domain property
    hass.data.setdefault(DOMAIN, {})

    # Create a new dictionary for this entry
    hass.data[DOMAIN][entry.entry_id] = {}

    # Resolve the coordinator by using the factory according to the mode
    hass.data[DOMAIN][entry.entry_id][COORDINATOR] = SatDataUpdateCoordinatorFactory().resolve(
        hass=hass, data=entry.data, options=entry.options, mode=entry.data.get(CONF_MODE), device=entry.data.get(CONF_DEVICE)
    )

    # Making sure everything is loaded
    await hass.data[DOMAIN][entry.entry_id][COORDINATOR].async_setup()

    # Create the heating controller before the platforms, the sensors of every platform depend on it
    hass.data[DOMAIN][entry.entry_id][CLIMATE] = SatHeating(hass.data[DOMAIN][entry.entry_id][COORDINATOR], entry)

    # The warm-up planning of the zones that have it turned on, with what it learned before
    warmup = WarmupPlanner(hass, entry.entry_id, [zone[CONF_ZONE_AREA] for zone in entry.options.get(CONF_ZONES) or [] if zone.get(CONF_ZONE_WARMUP_PLANNING)])
    await warmup.async_load()
    hass.data[DOMAIN][entry.entry_id][WARMUP] = hass.data[DOMAIN][entry.entry_id][CLIMATE].warmup = warmup

    # The water temperature learning of the zones that have it turned on, with what it learned before
    learning = WaterLearning(hass, entry.entry_id, [zone[CONF_ZONE_AREA] for zone in entry.options.get(CONF_ZONES) or [] if zone.get(CONF_ZONE_WATER_LEARNING)])
    await learning.async_load()
    hass.data[DOMAIN][entry.entry_id][WATER_LEARNING] = hass.data[DOMAIN][entry.entry_id][CLIMATE].water_learning = learning

    # The device of a zone without planning or learning anymore goes, with its entities
    devices = device_registry.async_get(hass)
    keep = {zone_device_identifier(entry, area_id) for area_id in [*warmup.zones, *learning.zones]}
    prefix = f"{entry.data.get(CONF_NAME)}-zone-"
    for device in device_registry.async_entries_for_config_entry(devices, entry.entry_id):
        if any(domain == DOMAIN and identifier.startswith(prefix) for domain, identifier in device.identifiers) and not device.identifiers & keep:
            devices.async_remove_device(device.id)

    # Forward entry setup for used platforms, the switch first since the sensors follow its state
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS[:1])
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS[1:])

    # Register the services
    await async_register_services(hass)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """
    Handle removal of an entry.

    This function is called by Home Assistant when the integration is being removed.
    """

    # Stop the entities first, so nothing uses the connection to the boiler anymore
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    # Then close the connection, so the gateway accepts the next one right away
    if (data := hass.data.get(DOMAIN, {}).get(entry.entry_id)) is not None:
        await data[COORDINATOR].async_will_remove_from_hass()

        # What the warm-up planning learned or was set to in the last seconds
        if (warmup := data.get(WARMUP)) is not None:
            await warmup.async_flush()

        # And what the water temperature learning learned
        if (learning := data.get(WATER_LEARNING)) is not None:
            await learning.async_flush()

    # Remove the entry from the data dictionary if all components are unloaded successfully
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id, None)

    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Handle removal of the integration: the TRVs we told no heat was available, or gave a setpoint offset, get the factory default back.

    Not on every unload, a reload would only make the TRVs switch back and forth.
    """
    # What the warm-up planning learned goes as well
    await Store(hass, WARMUP_STORAGE_VERSION, storage_key(entry.entry_id)).async_remove()
    await Store(hass, BOOST_STORAGE_VERSION, boost_storage_key(entry.entry_id)).async_remove()

    for zone in entry.options.get(CONF_ZONES) or []:
        for trv in discover_trvs(hass, zone[CONF_ZONE_AREA]):
            # The setpoint offset we wrote goes back to none
            if trv.regulation_setpoint_offset is not None and (state := hass.states.get(trv.regulation_setpoint_offset)) is not None and float_value(state.state):
                try:
                    await hass.services.async_call("number", "set_value", {ATTR_ENTITY_ID: trv.regulation_setpoint_offset, "value": 0}, blocking=True)
                except Exception as exception:
                    _LOGGER.warning("Could not set the setpoint offset of %s back to 0: %s", trv.regulation_setpoint_offset, exception)

            if trv.heat_available is None or (state := hass.states.get(trv.heat_available)) is None or state.state != "off":
                continue

            try:
                await hass.services.async_call("switch", SERVICE_TURN_ON, {ATTR_ENTITY_ID: trv.heat_available}, blocking=True)
            except Exception as exception:
                _LOGGER.warning("Could not tell %s heat is available again: %s", trv.heat_available, exception)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old entry."""
    from .config_flow import SatFlowHandler
    _LOGGER.debug("Migrating from version %s", entry.version)

    if entry.version < SatFlowHandler.VERSION:
        new_data = {**entry.data}
        new_options = {**entry.options}

        if entry.version < 2:
            if not entry.data.get("minimum_setpoint"):
                # Legacy Store
                store = Store(hass, 1, DOMAIN)
                new_data["minimum_setpoint"] = 10

                if (data := await store.async_load()) and (overshoot_protection_value := data.get("overshoot_protection_value")):
                    new_data["minimum_setpoint"] = overshoot_protection_value

            if entry.options.get("heating_system") == "underfloor":
                new_data["heating_system"] = "underfloor"
            else:
                new_data["heating_system"] = "radiators"

            if not entry.data.get("maximum_setpoint"):
                new_data["maximum_setpoint"] = 55

                if entry.options.get("heating_system") == "underfloor":
                    new_data["maximum_setpoint"] = 50

                if entry.options.get("heating_system") == "radiator_low_temperatures":
                    new_data["maximum_setpoint"] = 55

                if entry.options.get("heating_system") == "radiator_medium_temperatures":
                    new_data["maximum_setpoint"] = 65

                if entry.options.get("heating_system") == "radiator_high_temperatures":
                    new_data["maximum_setpoint"] = 75

        if entry.version < 3:
            if main_climates := entry.options.get("main_climates"):
                new_data["main_climates"] = main_climates
                new_options.pop("main_climates")

            if secondary_climates := entry.options.get("climates"):
                new_data["secondary_climates"] = secondary_climates
                new_options.pop("climates")

            if sync_with_thermostat := entry.options.get("sync_with_thermostat"):
                new_data["sync_with_thermostat"] = sync_with_thermostat
                new_options.pop("sync_with_thermostat")

        if entry.version < 4:
            if entry.data.get("window_sensor") is not None:
                new_data["window_sensors"] = [entry.data.get("window_sensor")]
                del new_options["window_sensor"]

        if entry.version < 5:
            if entry.options.get("overshoot_protection") is not None:
                new_data["overshoot_protection"] = entry.options.get("overshoot_protection")
                del new_options["overshoot_protection"]

        if entry.version < 7:
            new_options["pid_controller_version"] = 1

        if entry.version < 8:
            if entry.options.get("heating_curve_version") is not None and int(entry.options.get("heating_curve_version")) < 2:
                new_options["heating_curve_version"] = 3

        if entry.version < 9:
            if entry.data.get("heating_system") == "heat_pump":
                new_options["cycles_per_hour"] = 2

            if entry.data.get("heating_system") == "radiators":
                new_options["cycles_per_hour"] = 3

        if entry.version < 10:
            if entry.data.get("mode") == "mqtt":
                device = device_registry.async_get(hass).async_get(entry.data.get("device"))

                new_data["mode"] = "mqtt_opentherm"
                new_data["device"] = list(device.identifiers)[0][1]

        if entry.version < 11:
            if entry.data.get("sync_with_thermostat") is not None:
                new_data["push_setpoint_to_thermostat"] = entry.data.get("sync_with_thermostat")

        hass.config_entries.async_update_entry(entry, version=SatFlowHandler.VERSION, data=new_data, options=new_options)

    _LOGGER.info("Migration to version %s successful", entry.version)

    return True

