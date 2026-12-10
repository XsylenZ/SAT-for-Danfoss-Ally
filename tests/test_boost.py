"""The tests for the water temperature learning: how much warmer than the heating curve the water has to be for a zone."""
from unittest.mock import patch, PropertyMock

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ally_otgw.boost import ZoneBoost, BOOST_BASE, BOOST_STEP, BOOST_DECAY, BOOST_MAXIMUM, BOOST_STORAGE_VERSION, STALL_OPENING, STALL_TIME, storage_key
from custom_components.ally_otgw.const import *
from custom_components.ally_otgw.fake import SatFakeCoordinator
from custom_components.ally_otgw.switch import SatHeating
from tests.helpers import add_trv
from tests.test_heating import setup, set_trv, ZONE

MEMBERS = frozenset({"climate.radiator_1"})


def observe(zone: ZoneBoost, now: float, reading: float, target: float = 19.5, calling: bool = True, at_maximum: bool = False, offset: float = 1.0, opening: float | None = None) -> bool:
    return zone.observe(now, calling, target, reading, offset, MEMBERS, at_maximum, opening)


def test_a_zone_that_stops_getting_warmer_below_its_target_gets_warmer_water() -> None:
    zone = ZoneBoost("werkkamer")
    observe(zone, 0, 18.2)

    # Warming up nicely: nothing to learn
    assert not observe(zone, 600, 19.0)
    assert not observe(zone, 1200, 19.6)

    # Then stuck at 19.7 while it wants 20.5, for longer than the stall time
    assert not observe(zone, 1500, 19.7)
    assert not observe(zone, 1500 + STALL_TIME - 1, 19.7)
    assert observe(zone, 1500 + STALL_TIME, 19.7)
    assert zone.boost == BOOST_STEP

    # It gets time to work before the next step
    assert not observe(zone, 1500 + STALL_TIME + 60, 19.7)
    assert observe(zone, 1500 + 2 * STALL_TIME, 19.7)
    assert zone.boost == 2 * BOOST_STEP


def test_a_trv_that_holds_back_the_heat_itself_isnt_short_of_water_temperature() -> None:
    zone = ZoneBoost("werkkamer")
    observe(zone, 0, 20.2, opening=95)

    # Close to its target the TRV closes its valve to about 60%: it regulates, the water is warm enough
    assert not observe(zone, 600, 20.2, opening=60)
    assert not observe(zone, 3 * STALL_TIME, 20.2, opening=STALL_OPENING - 1)
    assert zone.boost == 0

    # Once it opens wide and still doesn't get warmer, the stall time counts from the last time it held back
    assert not observe(zone, 3 * STALL_TIME + 60, 20.2, opening=STALL_OPENING)
    assert not observe(zone, 4 * STALL_TIME - 1, 20.2, opening=100)
    assert observe(zone, 4 * STALL_TIME, 20.2, opening=100)
    assert zone.boost == BOOST_STEP


def test_close_to_the_target_is_close_enough() -> None:
    zone = ZoneBoost("werkkamer")
    observe(zone, 0, 20.3)

    assert not observe(zone, 2 * STALL_TIME, 20.3)
    assert zone.boost == 0


def test_a_zone_that_got_there_without_more_needs_a_little_less() -> None:
    zone = ZoneBoost("werkkamer", 9.0)
    observe(zone, 0, 18.5)
    observe(zone, 900, 20.4)

    # Its TRV is satisfied
    assert observe(zone, 1000, 20.5, calling=False)
    assert zone.boost == 9.0 - BOOST_DECAY

    # Never below nothing
    zone = ZoneBoost("werkkamer", 0.5)
    observe(zone, 0, 18.5)
    observe(zone, 1000, 20.5, calling=False)
    assert zone.boost == 0


def test_a_zone_that_needed_more_keeps_it() -> None:
    zone = ZoneBoost("werkkamer")
    observe(zone, 0, 19.7)
    observe(zone, STALL_TIME, 19.7)
    assert zone.boost == BOOST_STEP

    # Then got there: what it needed stays
    assert not observe(zone, STALL_TIME + 900, 20.5, calling=False)
    assert zone.boost == BOOST_STEP


def test_a_new_target_starts_over_with_what_it_learned() -> None:
    zone = ZoneBoost("werkkamer", 6.0)
    observe(zone, 0, 19.7)

    # Turned up just before it would count as stuck
    assert not observe(zone, STALL_TIME - 10, 19.7, target=20.0)
    assert not observe(zone, STALL_TIME + 10, 19.7, target=20.0)
    assert zone.boost == 6.0


def test_a_zone_that_cant_get_warmer_at_the_maximum_is_put_on_hold() -> None:
    zone = ZoneBoost("werkkamer", BOOST_MAXIMUM)
    observe(zone, 0, 19.2, at_maximum=True)
    observe(zone, 600, 19.7, at_maximum=True)

    # Stuck at 19.7 while it wants 20.5, and the water can't get warmer
    assert not observe(zone, 600 + STALL_TIME, 19.7, at_maximum=True)
    assert zone.on_hold
    assert zone.boost == BOOST_MAXIMUM

    # On hold while it stays around where it got
    assert not observe(zone, 4000, 19.5)
    assert zone.on_hold

    # Cooled down: calling for heat again
    assert not observe(zone, 5000, 19.3)
    assert not zone.on_hold

    # And the hold ends with the call, e.g. when it's turned down
    observe(zone, 5000 + STALL_TIME, 19.3, at_maximum=True)
    assert zone.on_hold
    observe(zone, 9000, 19.3, calling=False)
    assert not zone.on_hold


# The woonkamer with water temperature learning
LEARNING = [{**ZONE[0], CONF_ZONE_WATER_LEARNING: True}]


@pytest.mark.parametrize("domains, data, options, config", setup(**{CONF_ZONES: LEARNING}))
async def test_learns_through_the_control_loop_and_keeps_it(hass: HomeAssistant, entry: MockConfigEntry, heating: SatHeating, coordinator: SatFakeCoordinator, hass_storage) -> None:
    await add_trv(hass, "Woonkamer", "radiator_1")
    await coordinator.async_set_boiler_temperature(50)
    await heating.async_turn_on()

    assert hass.states.get("sensor.woonkamer_water_temperature_boost").state == "0.0"
    assert hass.states.get("button.woonkamer_reset_water_temperature_learning") is not None

    clock = 1000.0
    with patch("custom_components.ally_otgw.boost.now_timestamp", side_effect=lambda: clock):
        set_trv(hass, 19.0, 20.0, "heating")
        await heating.async_control_heating_loop()
        without = heating.requested_setpoint
        assert heating.areas.boost == 0

        # Not getting warmer for longer than the stall time: the water gets warmer for this zone
        clock += STALL_TIME + 1
        await heating.async_control_heating_loop()
        assert heating.areas.boost == BOOST_STEP
        assert heating.requested_setpoint == round(max(without, heating.minimum_setpoint_value) + BOOST_STEP, 1)
        assert heating.extra_state_attributes["zones"]["woonkamer"]["boost"] == BOOST_STEP

        # Only while it calls for heat
        set_trv(hass, 20.0, 20.0, "idle", "0")
        await heating.async_control_heating_loop()
        assert heating.areas.boost == 0

    # Kept across a reload
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass_storage[storage_key(entry.entry_id)]["data"]["woonkamer"]["boost"] == BOOST_STEP
    assert hass.data[DOMAIN][entry.entry_id][WATER_LEARNING].zones["woonkamer"].boost == BOOST_STEP

    # Until it is reset
    await hass.services.async_call("button", "press", {"entity_id": "button.woonkamer_reset_water_temperature_learning"}, blocking=True)
    assert hass.data[DOMAIN][entry.entry_id][WATER_LEARNING].zones["woonkamer"].boost == 0

    # Removing the integration removes what it learned
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert storage_key(entry.entry_id) not in hass_storage


@pytest.mark.parametrize("domains, data, options, config", setup(**{CONF_ZONES: LEARNING}))
async def test_a_zone_on_hold_doesnt_fire_the_boiler(hass: HomeAssistant, entry: MockConfigEntry, heating: SatHeating, coordinator: SatFakeCoordinator) -> None:
    await add_trv(hass, "Woonkamer", "radiator_1")
    await coordinator.async_set_boiler_temperature(50)
    await heating.async_turn_on()

    clock = 1000.0
    with (
        patch("custom_components.ally_otgw.boost.now_timestamp", side_effect=lambda: clock),
        patch.object(SatHeating, "at_maximum_setpoint", new_callable=PropertyMock, return_value=True),
    ):
        set_trv(hass, 19.0, 20.0, "heating")
        await heating.async_control_heating_loop()
        assert heating.heat_demand

        # Not getting warmer at the maximum: on hold, no heat demand while it is
        clock += STALL_TIME + 1
        await heating.async_control_heating_loop()
        assert heating.extra_state_attributes["zones"]["woonkamer"]["on_hold"]
        assert not heating.heat_demand
        assert hass.states.get("sensor.woonkamer_water_temperature_boost").attributes["on_hold"]

        # Cooled down: it calls again
        set_trv(hass, 18.6, 20.0, "heating")
        await heating.async_control_heating_loop()
        assert heating.heat_demand


@pytest.mark.parametrize("domains, data, options, config", setup())
async def test_without_learning_nothing_changes(hass: HomeAssistant, entry: MockConfigEntry, heating: SatHeating) -> None:
    assert heating.water_learning.zones == {}
    assert heating.areas.boost == 0
    assert hass.states.get("sensor.woonkamer_water_temperature_boost") is None


@pytest.mark.parametrize("domains, data, options, config", setup(**{CONF_ZONES: LEARNING}))
async def test_the_boost_counts_from_the_minimum_setpoint(hass: HomeAssistant, entry: MockConfigEntry, heating: SatHeating, coordinator: SatFakeCoordinator) -> None:
    await add_trv(hass, "Woonkamer", "radiator_1")
    await coordinator.async_set_boiler_temperature(50)
    await heating.async_turn_on()

    set_trv(hass, 20.3, 20.0, "heating")
    await heating.async_control_heating_loop()

    # Mild outside and close to the target: the heating curve and the PID ask for less than the boiler's minimum
    without = heating.requested_setpoint
    assert without < heating.minimum_setpoint_value

    # The boiler runs at its minimum anyway, so the boost goes on top of that, else it would do nothing
    heating.water_learning.zones["woonkamer"].boost = BOOST_STEP
    await heating.async_control_heating_loop()
    assert heating.requested_setpoint == round(heating.minimum_setpoint_value + BOOST_STEP, 1)


@pytest.mark.parametrize("domains, data, options, config", setup(**{CONF_ZONES: LEARNING}))
async def test_a_boost_learned_from_the_heating_curve_starts_over(hass: HomeAssistant, entry: MockConfigEntry, hass_storage) -> None:
    key = storage_key(entry.entry_id)
    hass_storage[key] = {"version": BOOST_STORAGE_VERSION, "minor_version": 1, "key": key, "data": {
        "woonkamer": {"boost": 15.0},
        "werkkamer": {"boost": 6.0, "base": BOOST_BASE},
    }}

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    # 15 on top of the minimum setpoint would be far too warm: it learns it again
    assert hass.data[DOMAIN][entry.entry_id][WATER_LEARNING].zones["woonkamer"].boost == 0

    # And saves that, while what another zone learned is kept
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass_storage[key]["data"] == {"woonkamer": {"boost": 0.0, "base": BOOST_BASE}, "werkkamer": {"boost": 6.0, "base": BOOST_BASE}}
