"""Water temperature learning: learn, per zone, how much warmer than the heating curve the water has to be for it.

The heating curve and the PID are the same for every zone, while the radiators are not: a small radiator needs warmer water
to heat its room than a large one. Once a zone stops getting warmer while it is still below its target with its valve wide
open, we add a boost to the water temperature, step by step. The boost counts from the water the boiler really makes, so
never from below its minimum setpoint: below that, a warmer heating curve doesn't make warmer water. That boost is kept for the next time the zone calls for heat, and taken off a little
after every time it reached its target without needing more, so it settles at what the zone really needs.

A zone that doesn't get warmer anymore even at the maximum setpoint has a radiator that can't do more. Then the boiler would
burn for hours for nothing, so its call is put on hold at the temperature it reached, until it cools down again.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from time import time as now_timestamp
from typing import Any, Callable, TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from .const import DOMAIN

if TYPE_CHECKING:
    from .area import Areas

_LOGGER = logging.getLogger(__name__)

BOOST_STORAGE_VERSION = 1

# Stored with every boost since it counts from the minimum setpoint, before that it counted from the heating curve
BOOST_BASE = "minimum_setpoint"

# Added each time the zone stopped getting warmer below its target, and the most it can learn
BOOST_STEP = 3.0
BOOST_MAXIMUM = 30.0

# Taken off after a call that reached the target without needing more
BOOST_DECAY = 1.0

# Not rising at least this much for this long, while further than the margin below the target plus offset, is not getting warmer
STALL_TIME = 1200
STALL_RISE = 0.1
STALL_MARGIN = 0.2

# Only with a valve open at least this far: with it further closed, the TRV holds back the heat itself, the water isn't short
STALL_OPENING = 85.0

# Reached the target plus offset at the end of a call
REACHED_MARGIN = 0.2

# A zone on hold calls again once it cooled this far below the temperature it reached
HOLD_MARGIN = 0.3


@dataclass
class _Call:
    """One time the zone calls for heat, from when it starts until its TRVs are satisfied."""
    target: float
    members: frozenset[str]
    highest: float
    highest_at: float
    last_step: float
    stepped: bool = False
    hold: float | None = None


class ZoneBoost:
    """What one zone learned about the water temperature it needs, and how its current call for heat goes."""

    def __init__(self, area_id: str, boost: float = 0.0):
        self.area_id = area_id
        self.boost = min(max(round(float(boost), 1), 0.0), BOOST_MAXIMUM)
        self._call: _Call | None = None

    @property
    def on_hold(self) -> bool:
        """Return True when the zone doesn't get warmer even at the maximum setpoint, so its call doesn't count for now."""
        return self._call is not None and self._call.hold is not None

    def observe(
        self, now: float, calling: bool, target: float | None, reading: float | None, offset: float, members: frozenset[str] | None, at_maximum: bool,
        opening: float | None = None
    ) -> bool:
        """Follow the zone, returns True when its boost changed. The opening is the widest open valve of its heating TRVs, if known."""
        if target is None or reading is None:
            self._call = None
            return False

        deficit = round(target + offset - reading, 2)
        call = self._call

        # Its TRVs are satisfied (or it's no longer asking): a call that got there without more water temperature needed less
        if not calling:
            self._call = None
            if call is not None and not call.stepped and call.hold is None and deficit <= REACHED_MARGIN and self.boost > 0:
                self.boost = max(round(self.boost - BOOST_DECAY, 1), 0.0)
                _LOGGER.info("Zone %s reached its target without more water temperature, boost now %.1f °C", self.area_id, self.boost)
                return True

            return False

        # A new call, or a new target or other TRVs: follow it from here, with what we learned so far
        if call is None or call.target != target or call.members != members:
            self._call = _Call(target=target, members=members or frozenset(), highest=reading, highest_at=now, last_step=now)
            return False

        if reading >= round(call.highest + STALL_RISE, 2):
            call.highest, call.highest_at = reading, now

        if call.hold is not None:
            # Cooled down: heat it up again, with the boost it has
            if reading < call.hold - HOLD_MARGIN:
                _LOGGER.info("Zone %s cooled down to %.1f °C, calling for heat again", self.area_id, reading)
                call.hold = None
                call.highest, call.highest_at, call.last_step = reading, now, now

            return False

        # The TRV is holding back the heat itself, close to its target: not stuck, so the stall time starts over
        if opening is not None and opening < STALL_OPENING:
            call.highest_at = now
            return False

        if deficit <= STALL_MARGIN or now - call.highest_at < STALL_TIME or now - call.last_step < STALL_TIME:
            return False

        if at_maximum:
            call.hold = call.highest
            _LOGGER.warning(
                "Zone %s doesn't get warmer than %.1f °C even at the maximum setpoint, %.1f °C below its target. Putting its call on hold "
                "until it cools down, its radiators can't do more.", self.area_id, call.highest, deficit
            )
            return False

        self.boost = min(round(self.boost + BOOST_STEP, 1), BOOST_MAXIMUM)
        call.last_step, call.stepped = now, True
        _LOGGER.info("Zone %s stopped getting warmer %.1f °C below its target, boost now %.1f °C", self.area_id, deficit, self.boost)
        return True


class WaterLearning:
    """The water temperature learning of every zone that has it turned on, kept across restarts."""

    def __init__(self, hass: HomeAssistant, entry_id: str, area_ids: list[str]):
        self._store: Store = Store(hass, BOOST_STORAGE_VERSION, storage_key(entry_id))
        self._area_ids = area_ids
        self._other: dict[str, Any] = {}
        self._listeners: list[Callable[[], None]] = []
        self._dirty = False

        self.zones: dict[str, ZoneBoost] = {area_id: ZoneBoost(area_id) for area_id in area_ids}

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}

        # Zones without learning keep what they learned, for when it is turned on again
        self._other = {area_id: value for area_id, value in data.items() if area_id not in self._area_ids}
        for area_id in self._area_ids:
            stored = data.get(area_id) or {}

            # Learned when the boost still counted from the heating curve, it would be too warm now: start over
            if stored and stored.get("base") != BOOST_BASE:
                _LOGGER.info("The water temperature boost of zone %s now counts from the minimum setpoint, learning it again", area_id)
                self._dirty = True
                continue

            try:
                self.zones[area_id] = ZoneBoost(area_id, stored.get("boost", 0.0))
            except (AttributeError, TypeError, ValueError) as exception:
                _LOGGER.warning("Could not read the water temperature learning of zone %s, starting over: %s", area_id, exception)

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    @callback
    def _async_changed(self, save: bool) -> None:
        if save:
            self._dirty = True
            self._store.async_delay_save(self._data, 10)

        for listener in list(self._listeners):
            listener()

    def _data(self) -> dict[str, Any]:
        return {**self._other, **{area_id: {"boost": zone.boost, "base": BOOST_BASE} for area_id, zone in self.zones.items()}}

    async def async_flush(self) -> None:
        """Save right away what is still waiting to be saved, before the integration unloads."""
        if self._dirty:
            await self._store.async_save(self._data())
            self._dirty = False

    @callback
    def async_reset(self, area_id: str) -> None:
        """Forget what the zone learned."""
        if area_id in self.zones:
            self.zones[area_id] = ZoneBoost(area_id)
            self._async_changed(True)

    @callback
    def async_observe(self, areas: Areas, at_maximum: bool, now: float | None = None) -> None:
        """Follow every zone with learning, once per run of the control loop, and tell the zones their boost and hold."""
        now = now_timestamp() if now is None else now
        learned = held = False

        for zone in areas.zones:
            if (learning := self.zones.get(zone.area_id)) is None:
                continue

            target, reading, members = areas.temperatures(zone) or (None, None, None)
            learned |= learning.observe(now, zone.calling, target, reading, zone.setpoint_offset, members, at_maximum, zone.widest_opening)
            held |= zone.on_hold != learning.on_hold

            zone.boost = learning.boost
            zone.on_hold = learning.on_hold

        if learned or held:
            self._async_changed(learned)


def storage_key(entry_id: str) -> str:
    return f"{DOMAIN}.boost.{entry_id}"
