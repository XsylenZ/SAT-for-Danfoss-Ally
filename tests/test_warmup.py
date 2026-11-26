"""The tests for the warm-up planning: learning how fast a zone warms up, and when to turn it up to be warm in time."""
from datetime import datetime, time, timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry, device_registry, entity_registry
from homeassistant.setup import async_setup_component
from homeassistant.util import dt
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ally_otgw.const import *
from custom_components.ally_otgw.fake import SatFakeCoordinator
from custom_components.ally_otgw.switch import SatHeating
from tests.const import DEFAULT_USER_DATA
from custom_components.ally_otgw.warmup import ZoneWarmup, Sample, DEFAULT_MINUTES_PER_DEGREE, SOURCE_DEFAULT, SOURCE_MEDIAN, SOURCE_OUTSIDE, storage_key
from tests.helpers import add_trv
from tests.test_heating import setup, set_trv, ZONE

MEMBERS = frozenset({"climate.radiator_1"})


def warm_up(zone: ZoneWarmup, minutes: float, start: float = 18.0, end: float = 20.0, offset: float = 1.0, outside: float = 5.0, now: float = 1000.0) -> bool:
    """Turn the zone up from start to end, and let it reach end plus the offset after the given minutes."""
    zone.observe(now, start, start + offset, offset, outside, MEMBERS)
    zone.observe(now + 60, end, start + offset, offset, outside, MEMBERS)
    zone.observe(now + 60 + minutes * 30, end, start + offset + 0.5, offset, outside, MEMBERS)
    return zone.observe(now + 60 + minutes * 60, end, end + offset - 0.1, offset, outside, MEMBERS)


def test_learns_minutes_per_degree_from_a_warm_up() -> None:
    zone = ZoneWarmup("woonkamer")

    # Turned up 2 °C, warm after 80 minutes: 40 minutes per degree
    assert warm_up(zone, 80)
    assert zone.samples[0].minutes_per_degree == 40.0
    assert zone.samples[0].outside == 5.0
    assert zone.minutes_per_degree(5.0) == (40.0, SOURCE_MEDIAN)
    assert not zone.warming_up


def test_without_warm_ups_it_uses_the_default() -> None:
    assert ZoneWarmup("woonkamer").minutes_per_degree(5.0) == (DEFAULT_MINUTES_PER_DEGREE, SOURCE_DEFAULT)


def test_trvs_turned_up_one_by_one_are_one_warm_up() -> None:
    zone = ZoneWarmup("woonkamer")
    zone.observe(1000, 18.0, 19.0, 1.0, 5.0, MEMBERS)

    # Five TRVs turned up one by one: the mean target goes up 0.4 at a time
    for step in range(1, 6):
        zone.observe(1000 + step * 30, 18.0 + step * 0.4, 19.0, 1.0, 5.0, MEMBERS)

    assert zone.warming_up
    assert zone.observe(1000 + 30 + 60 * 60, 20.0, 20.9, 1.0, 5.0, MEMBERS)

    # From the first TRV turned up, 2 °C in an hour
    assert zone.samples[0].minutes_per_degree == 30.0


def test_a_small_raise_or_a_warm_room_is_not_a_warm_up() -> None:
    zone = ZoneWarmup("woonkamer")
    zone.observe(1000, 19.5, 20.5, 1.0, 5.0, MEMBERS)
    zone.observe(1060, 20.0, 20.5, 1.0, 5.0, MEMBERS)
    assert not zone.warming_up

    # Turned up 2 °C, but the room is still warm from before
    zone.observe(5000, 18.0, 20.8, 1.0, 5.0, MEMBERS)
    zone.observe(5060, 20.0, 20.8, 1.0, 5.0, MEMBERS)
    assert not zone.warming_up


def test_turned_down_during_a_warm_up_is_not_learned() -> None:
    zone = ZoneWarmup("woonkamer")
    zone.observe(1000, 18.0, 19.0, 1.0, 5.0, MEMBERS)
    zone.observe(1060, 20.0, 19.0, 1.0, 5.0, MEMBERS)
    assert zone.warming_up

    zone.observe(2000, 18.0, 19.5, 1.0, 5.0, MEMBERS)
    assert not zone.observe(3000, 18.0, 18.9, 1.0, 5.0, MEMBERS)
    assert zone.samples == []


def test_a_zone_that_stops_rising_close_to_its_target_is_as_warm_as_it_gets() -> None:
    zone = ZoneWarmup("woonkamer")
    zone.observe(1000, 18.0, 19.0, 1.0, 5.0, MEMBERS)
    zone.observe(1060, 20.0, 19.0, 1.0, 5.0, MEMBERS)

    # One radiator stays behind: the mean rises 1.6 °C in 80 minutes, to 0.4 below the target plus the offset, and stays there
    for minute in range(10, 81, 10):
        zone.observe(1060 + minute * 60, 20.0, 19.0 + minute / 50, 1.0, 5.0, MEMBERS)

    assert not zone.observe(1060 + 100 * 60, 20.0, 20.6, 1.0, 5.0, MEMBERS)
    assert zone.observe(1060 + 111 * 60, 20.0, 20.62, 1.0, 5.0, MEMBERS)

    # Learned up to where it stopped rising: 80 minutes for 1.6 °C
    assert zone.samples[0].minutes_per_degree == 50.0


def test_a_zone_that_stops_rising_far_below_its_target_is_not_learned() -> None:
    zone = ZoneWarmup("woonkamer")
    zone.observe(1000, 18.0, 19.0, 1.0, 5.0, MEMBERS)
    zone.observe(1060, 20.0, 19.0, 1.0, 5.0, MEMBERS)

    # The boiler isn't heating: the mean only rises to 19.6 and stays there, 1.4 below the target plus the offset
    zone.observe(1060 + 30 * 60, 20.0, 19.6, 1.0, 5.0, MEMBERS)
    assert not zone.observe(1060 + 120 * 60, 20.0, 19.6, 1.0, 5.0, MEMBERS)
    assert zone.warming_up
    assert zone.samples == []


def test_a_warm_up_that_takes_too_long_is_not_learned() -> None:
    zone = ZoneWarmup("woonkamer")
    assert not warm_up(zone, 9 * 60)
    assert zone.samples == []


def test_a_trv_dropping_out_is_not_a_raise() -> None:
    zone = ZoneWarmup("woonkamer")
    zone.observe(1000, 18.4, 19.4, 1.0, 5.0, frozenset({"climate.a", "climate.b"}))

    # The TRV at 16 drops out, the mean target jumps from 18.4 to 20.8
    zone.observe(1060, 20.8, 19.4, 1.0, 5.0, frozenset({"climate.a"}))
    assert not zone.warming_up


def test_unavailable_trvs_stop_a_warm_up() -> None:
    zone = ZoneWarmup("woonkamer")
    zone.observe(1000, 18.0, 19.0, 1.0, 5.0, MEMBERS)
    zone.observe(1060, 20.0, 19.0, 1.0, 5.0, MEMBERS)

    zone.observe(2000, None, None, 1.0, 5.0, None)
    assert not zone.warming_up


def test_an_unusual_warm_up_is_left_out_once_it_knows_what_is_usual() -> None:
    zone = ZoneWarmup("woonkamer")
    for i in range(4):
        assert warm_up(zone, 60, now=10000 * (i + 1))

    # A window open: 4 hours for 2 °C, four times slower than usual
    assert not warm_up(zone, 240, now=100000)
    assert len(zone.samples) == 4


def test_colder_outside_warms_up_slower() -> None:
    zone = ZoneWarmup("woonkamer")
    zone.samples = [Sample(20.0, 10.0, ""), Sample(25.0, 6.0, ""), Sample(30.0, 2.0, ""), Sample(35.0, -2.0, "")]

    assert zone.minutes_per_degree(-2.0) == (35.0, SOURCE_OUTSIDE)
    assert zone.minutes_per_degree(10.0) == (20.0, SOURCE_OUTSIDE)

    # Never faster when it gets colder, even if the warm-ups say so
    zone.samples = [Sample(35.0, 10.0, ""), Sample(30.0, 6.0, ""), Sample(25.0, 2.0, ""), Sample(20.0, -2.0, "")]
    assert zone.minutes_per_degree(-2.0) == (27.5, SOURCE_OUTSIDE)


def test_only_the_last_warm_ups_are_kept() -> None:
    zone = ZoneWarmup("woonkamer", {"samples": [{"minutes_per_degree": 30.0, "outside": 5.0, "at": ""}] * 10})

    assert warm_up(zone, 70)
    assert len(zone.samples) == 10
    assert zone.samples[-1].minutes_per_degree == 35.0


def test_turn_on_at_counts_back_from_the_next_warm_at() -> None:
    zone = ZoneWarmup("woonkamer", {"comfort_temperature": 20.0, "warm_at": "07:30", "samples": [{"minutes_per_degree": 40.0, "outside": 5.0, "at": ""}]})

    # In the evening, set back to 18, the room still warm: it cools down to 19 (18 plus the offset) by the morning
    zone.observe(1000, 18.0, 20.6, 1.0, 5.0, MEMBERS)
    assert zone.start_temperature() == 19.0
    assert zone.warmup_minutes() == 80

    evening = dt.as_local(datetime(2026, 11, 26, 22, 0, tzinfo=dt.get_default_time_zone()))
    assert zone.turn_on_at(evening) == evening.replace(hour=6, minute=10) + timedelta(days=1)

    # At comfort already, it takes nothing
    zone.observe(2000, 20.0, 21.0, 1.0, 5.0, MEMBERS)
    assert zone.warmup_minutes() == 0


# The woonkamer with warm-up planning, the werkkamer without
PLANNING = [{**ZONE[0], CONF_ZONE_WARMUP_PLANNING: True}, {CONF_ZONE_AREA: "werkkamer"}]


@pytest.mark.parametrize("domains, data, options, config", setup(**{CONF_ZONES: PLANNING}))
async def test_learns_through_the_control_loop_and_keeps_it(hass: HomeAssistant, entry: MockConfigEntry, heating: SatHeating, coordinator: SatFakeCoordinator, hass_storage) -> None:
    await add_trv(hass, "Woonkamer", "radiator_1")
    await add_trv(hass, "Werkkamer", "werkkamer")
    await coordinator.async_set_boiler_temperature(57)
    await heating.async_turn_on()

    # Only the zone with planning has its entities
    assert hass.states.get("sensor.woonkamer_warm_up_time") is not None
    assert hass.states.get("sensor.woonkamer_turn_on_at") is not None
    assert hass.states.get("number.woonkamer_comfort_temperature").state == "20.0"
    assert hass.states.get("time.woonkamer_warm_at").state == "07:00:00"
    assert hass.states.get("button.woonkamer_reset_warm_up_learning") is not None
    assert hass.states.get("sensor.werkkamer_warm_up_time") is None

    clock = 1000.0
    with patch("custom_components.ally_otgw.warmup.now_timestamp", side_effect=lambda: clock):
        set_trv(hass, 19.0, 18.0, "idle", "0")
        await heating.async_control_heating_loop()
        assert hass.states.get("sensor.woonkamer_warm_up_time").state == "60"
        assert hass.states.get("sensor.woonkamer_warm_up_speed").attributes["based_on"] == SOURCE_DEFAULT

        # Turned up 2 °C, warm after 90 minutes
        clock += 60
        set_trv(hass, 18.0, 20.0, "heating")
        await heating.async_control_heating_loop()

        clock += 90 * 60
        set_trv(hass, 19.9, 20.0, "idle", "10")
        await heating.async_control_heating_loop()

    assert hass.states.get("sensor.woonkamer_warm_up_speed").state == "45.0"
    assert hass.states.get("sensor.woonkamer_warm_up_speed").attributes["warm_ups"] == 1

    # Planning for 21 at 08:00, and it is kept
    await hass.services.async_call("number", "set_value", {"entity_id": "number.woonkamer_comfort_temperature", "value": 21}, blocking=True)
    await hass.services.async_call("time", "set_value", {"entity_id": "time.woonkamer_warm_at", "time": time(8, 0)}, blocking=True)
    assert hass.states.get("sensor.woonkamer_turn_on_at").attributes["warm_at"] == "08:00"

    # Kept across a reload, also when it was changed just before
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    stored = hass_storage[storage_key(entry.entry_id)]["data"]["woonkamer"]
    assert stored["comfort_temperature"] == 21.0
    assert stored["warm_at"] == "08:00"
    assert stored["samples"][0]["minutes_per_degree"] == 45.0

    warmup = hass.data[DOMAIN][entry.entry_id][WARMUP].zones["woonkamer"]
    assert warmup.comfort_temperature == 21.0
    assert warmup.warm_at == time(8, 0)
    assert len(warmup.samples) == 1

    # Until it is reset
    await hass.services.async_call("button", "press", {"entity_id": "button.woonkamer_reset_warm_up_learning"}, blocking=True)
    assert hass.data[DOMAIN][entry.entry_id][WARMUP].zones["woonkamer"].samples == []

    # Removing the integration removes what it learned
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert storage_key(entry.entry_id) not in hass_storage


@pytest.mark.parametrize("domains, data, options, config", setup())
async def test_without_planning_there_are_no_warm_up_entities(hass: HomeAssistant, entry: MockConfigEntry, heating: SatHeating) -> None:
    assert hass.states.async_entity_ids("time") == []
    assert hass.states.async_entity_ids("button") == []
    assert not [entity_id for entity_id in hass.states.async_entity_ids("sensor") if "warm_up" in entity_id]


@pytest.mark.parametrize("domains, data, options, config", setup(**{CONF_ZONES: PLANNING}))
async def test_the_entities_of_a_zone_are_in_its_area(hass: HomeAssistant, domains: list, data: dict, options: dict, config: dict) -> None:
    # The rooms exist before the integration is set up, like at home
    areas = area_registry.async_get(hass)
    woonkamer = areas.async_create("Woonkamer")
    hallway = areas.async_create("Gang")
    for domain, _count in domains:
        assert await async_setup_component(hass, domain, config)
    await hass.async_block_till_done()

    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULT_USER_DATA, **data}, options=options)
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()

    devices = device_registry.async_get(hass)
    entities = entity_registry.async_get(hass)
    main = devices.async_get_device(identifiers={(DOMAIN, entry.data[CONF_NAME])})
    zone = devices.async_get_device(identifiers={(DOMAIN, f"{entry.data[CONF_NAME]}-zone-woonkamer")})

    # A device for the zone, under the one of the integration, in the area of the zone
    assert zone is not None and zone.area_id == woonkamer.id
    assert zone.via_device_id == main.id
    assert zone.name == f"{NAME} Woonkamer"
    for entity_id in ("sensor.woonkamer_turn_on_at", "number.woonkamer_comfort_temperature", "time.woonkamer_warm_at", "button.woonkamer_reset_warm_up_learning"):
        assert entities.async_get(entity_id).device_id == zone.id

    # The rest stays on the device of the integration, and the werkkamer without planning gets no device
    assert [e.device_id for e in entity_registry.async_entries_for_config_entry(entities, entry.entry_id) if e.domain == "switch"] == [main.id]
    assert devices.async_get_device(identifiers={(DOMAIN, f"{entry.data[CONF_NAME]}-zone-werkkamer")}) is None

    # An area set by hand stays
    devices.async_update_device(zone.id, area_id=hallway.id)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert devices.async_get(zone.id).area_id == hallway.id

    # With planning turned off, the device of the zone goes with its entities
    hass.config_entries.async_update_entry(entry, options={**options, CONF_ZONES: [ZONE[0], PLANNING[1]]})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert devices.async_get(zone.id) is None
    assert entities.async_get("sensor.woonkamer_turn_on_at") is None
    assert devices.async_get(main.id) is not None
