"""Warm-up planning: learn how fast every zone warms up, and tell when to turn it up to be warm in time.

Every time a zone is turned up by at least a degree, we measure how long its TRVs take on average to reach their new target
plus the offset of the zone, in minutes per degree, together with the outside temperature. From the last of those warm-ups we
estimate how long the next one takes: the colder it is outside, the slower a room warms up.

This only reads the zones, it never changes a target or the control of the boiler.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, asdict
from datetime import datetime, time, timedelta
from statistics import median
from time import time as now_timestamp
from typing import Any, Callable, TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt

from .const import DOMAIN

if TYPE_CHECKING:
    from .area import Areas

_LOGGER = logging.getLogger(__name__)

WARMUP_STORAGE_VERSION = 1

# Until a zone has warmed up a few times, assume half an hour per degree
DEFAULT_MINUTES_PER_DEGREE = 30.0
DEFAULT_COMFORT_TEMPERATURE = 20.0
DEFAULT_WARM_AT = time(7, 0)

# A warm-up starts when the target of a zone goes up at least this much, within this time (TRVs turned up one by one)
MINIMUM_RAISE = 1.0
RAISE_WINDOW = 600

# And when the zone is at least this far below its new target, it is warm once it is within this of it
MINIMUM_DEFICIT = 0.8
REACHED_MARGIN = 0.2

# Or once its mean reading stops rising for this long, close enough to it: as warm as the zone gets, e.g. with one radiator
# that always stays behind. Rising less than PLATEAU_RISE counts as not rising
PLATEAU_TIME = 30 * 60
PLATEAU_RISE = 0.1
PLATEAU_MARGIN = 0.8
PLATEAU_MINIMUM_SHARE = 0.5

# A warm-up that takes longer than this didn't go normally: a window open, the boiler off
MAXIMUM_DURATION = 8 * 3600

# The warm-ups we keep: only the recent ones, so a change to the radiators is learned within a week or so
MAXIMUM_SAMPLES = 10
MINIMUM_MINUTES_PER_DEGREE = 2.0
MAXIMUM_MINUTES_PER_DEGREE = 240.0

# A warm-up this many times faster or slower than the usual is left out, once we know what usual is
OUTLIER_FACTOR = 3.0
MINIMUM_SAMPLES_FOR_OUTLIERS = 4

# How the outside temperature changes the warm-up speed is only estimated from enough warm-ups, far enough apart
MINIMUM_SAMPLES_FOR_FIT = 4
MINIMUM_OUTSIDE_SPREAD = 3.0

SOURCE_DEFAULT = "default"
SOURCE_MEDIAN = "median"
SOURCE_OUTSIDE = "outside_temperature"


@dataclass(frozen=True, slots=True)
class Sample:
    """One warm-up: how many minutes it took per degree, at which outside temperature, and when."""
    minutes_per_degree: float
    outside: float
    at: str


@dataclass(slots=True)
class _WarmUp:
    """A warm-up that is going on."""
    started: float
    target: float
    deficit: float
    outside: float
    reading: float
    highest: float
    highest_at: float


class ZoneWarmup:
    """What we learned about the warm-up of one zone, and the time it should be warm at."""

    def __init__(self, area_id: str, data: dict[str, Any] | None = None):
        data = data or {}

        self.area_id = area_id
        self.comfort_temperature: float = float(data.get("comfort_temperature", DEFAULT_COMFORT_TEMPERATURE))
        self.warm_at: time = _parse_time(data.get("warm_at")) or DEFAULT_WARM_AT
        self.samples: list[Sample] = [Sample(**sample) for sample in data.get("samples") or []][-MAXIMUM_SAMPLES:]

        # What the zone looked like at the last update
        self.target: float | None = None
        self.reading: float | None = None
        self.offset: float = 0.0
        self.outside: float | None = None

        self._active: _WarmUp | None = None
        self._raise: tuple[float, float] | None = None
        self._members: frozenset[str] | None = None

    @property
    def warming_up(self) -> bool:
        return self._active is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "comfort_temperature": self.comfort_temperature,
            "warm_at": self.warm_at.strftime("%H:%M"),
            "samples": [asdict(sample) for sample in self.samples],
        }

    def reset(self) -> None:
        """Forget what we learned, e.g. after the radiators were changed."""
        self.samples = []
        self._active = None

    def observe(self, now: float, target: float | None, reading: float | None, offset: float, outside: float | None, members: frozenset[str] | None = None) -> bool:
        """Follow the zone, returns True when a warm-up finished and was learned.

        The target and reading are the means of the available TRVs (the members), a TRV dropping out or coming back changes
        those means without anyone turning the zone up or down.
        """
        self.offset = offset
        self.outside = outside

        # Without any available TRV, a warm-up going on can't be measured
        if target is None or reading is None:
            if self._active is not None:
                _LOGGER.debug("Zone %s: TRVs unavailable, warm-up not measured", self.area_id)
                self._active = None

            return False

        previous, self.target, self.reading = self.target, target, reading
        if members != self._members:
            self._members, previous = members, None
        deficit = round(target + offset - reading, 2)

        if previous is not None and target > previous + 0.01:
            self._raised(now, previous, target, reading, deficit, outside)
        elif previous is not None and target < previous - 0.01 and self._active is not None:
            _LOGGER.debug("Zone %s turned down during its warm-up, not measured", self.area_id)
            self._active = None

        if self._active is None:
            return False

        if now - self._active.started > MAXIMUM_DURATION:
            _LOGGER.info("Zone %s took more than %d hours to warm up, not learned", self.area_id, MAXIMUM_DURATION // 3600)
            self._active = None
            return False

        warm_up = self._active
        if reading >= round(warm_up.highest + PLATEAU_RISE, 2):
            warm_up.highest, warm_up.highest_at = reading, now

        # Warm: within a little of the target
        if deficit <= REACHED_MARGIN:
            self._active = None
            return self._learn((now - warm_up.started) / 60, warm_up.deficit, warm_up)

        # As warm as it gets: no longer rising, close to the target and most of the way there
        risen = round(warm_up.highest - warm_up.reading, 2)
        if (
                now - warm_up.highest_at >= PLATEAU_TIME
                and target + offset - warm_up.highest <= PLATEAU_MARGIN
                and risen >= warm_up.deficit * PLATEAU_MINIMUM_SHARE
        ):
            self._active = None
            _LOGGER.debug("Zone %s stopped rising %.1f °C below its target", self.area_id, target + offset - warm_up.highest)
            return self._learn((warm_up.highest_at - warm_up.started) / 60, risen, warm_up)

        return False

    def _raised(self, now: float, previous: float, target: float, reading: float, deficit: float, outside: float | None) -> None:
        """The target went up: turned up at once, or TRV by TRV within a few minutes."""
        continuing = self._raise is not None and now - self._raise[0] <= RAISE_WINDOW
        if not continuing:
            self._raise = (now, previous)

        # Turned up further within a few minutes, while warming up already: measure to the new target
        if self._active is not None and continuing:
            self._active.target = target
            self._active.deficit = max(self._active.deficit, deficit)
            return

        if target - self._raise[1] < MINIMUM_RAISE - 0.01 or deficit < MINIMUM_DEFICIT or outside is None:
            self._active = None
            return

        self._active = _WarmUp(started=self._raise[0], target=target, deficit=deficit, outside=outside, reading=reading, highest=reading, highest_at=now)
        _LOGGER.debug("Zone %s is warming up %.1f °C at %.1f °C outside", self.area_id, deficit, outside)

    def _learn(self, minutes: float, degrees: float, warm_up: _WarmUp) -> bool:
        minutes_per_degree = round(minutes / degrees, 1)
        if not MINIMUM_MINUTES_PER_DEGREE <= minutes_per_degree <= MAXIMUM_MINUTES_PER_DEGREE:
            _LOGGER.info("Zone %s warmed up at %.1f minutes per degree, not learned", self.area_id, minutes_per_degree)
            return False

        if len(self.samples) >= MINIMUM_SAMPLES_FOR_OUTLIERS:
            usual = median(sample.minutes_per_degree for sample in self.samples)
            if not usual / OUTLIER_FACTOR <= minutes_per_degree <= usual * OUTLIER_FACTOR:
                _LOGGER.info("Zone %s warmed up at %.1f minutes per degree, usually %.1f, not learned", self.area_id, minutes_per_degree, usual)
                return False

        _LOGGER.info("Zone %s warmed up %.1f °C in %.0f minutes at %.1f °C outside", self.area_id, degrees, minutes, warm_up.outside)
        self.samples = [*self.samples, Sample(minutes_per_degree, round(warm_up.outside, 1), dt.utcnow().isoformat())][-MAXIMUM_SAMPLES:]
        return True

    def minutes_per_degree(self, outside: float | None = None) -> tuple[float, str]:
        """Return how many minutes a degree takes at the given outside temperature, and what that is based on."""
        if not self.samples:
            return DEFAULT_MINUTES_PER_DEGREE, SOURCE_DEFAULT

        values = [sample.minutes_per_degree for sample in self.samples]
        outsides = [sample.outside for sample in self.samples]

        if outside is None or len(self.samples) < MINIMUM_SAMPLES_FOR_FIT or max(outsides) - min(outsides) < MINIMUM_OUTSIDE_SPREAD:
            return round(median(values), 1), SOURCE_MEDIAN

        # A straight line through the warm-ups, which never gets faster when it gets colder
        mean_outside, mean_value = sum(outsides) / len(outsides), sum(values) / len(values)
        slope = sum((o - mean_outside) * (v - mean_value) for o, v in zip(outsides, values)) / sum((o - mean_outside) ** 2 for o in outsides)
        slope = min(slope, 0.0)

        estimate = mean_value + slope * (outside - mean_outside)
        return round(min(max(estimate, MINIMUM_MINUTES_PER_DEGREE), MAXIMUM_MINUTES_PER_DEGREE), 1), SOURCE_OUTSIDE

    def start_temperature(self) -> float | None:
        """Return where the next warm-up starts: the reading, unless that is above the current target, it cools down to that."""
        if self.target is None or self.reading is None:
            return None

        return round(min(self.reading, self.target + self.offset), 2)

    def warmup_minutes(self) -> int | None:
        """Return how many minutes it takes from the current target to the comfort temperature."""
        if (start := self.start_temperature()) is None:
            return None

        deficit = max(0.0, self.comfort_temperature + self.offset - start)
        return round(deficit * self.minutes_per_degree(self.outside)[0])

    def turn_on_at(self, now: datetime) -> datetime | None:
        """Return when to turn the zone up, to be warm at the next warm-at time."""
        if (minutes := self.warmup_minutes()) is None:
            return None

        local = dt.as_local(now)
        warm_at = local.replace(hour=self.warm_at.hour, minute=self.warm_at.minute, second=0, microsecond=0)
        if warm_at <= local:
            warm_at += timedelta(days=1)

        return warm_at - timedelta(minutes=minutes)


class WarmupPlanner:
    """The warm-up planning of every zone that has it turned on, kept across restarts."""

    def __init__(self, hass: HomeAssistant, entry_id: str, area_ids: list[str]):
        self._hass = hass
        self._store: Store = Store(hass, WARMUP_STORAGE_VERSION, storage_key(entry_id))
        self._area_ids = area_ids
        self._other: dict[str, Any] = {}
        self._listeners: list[Callable[[], None]] = []
        self._dirty = False

        self.zones: dict[str, ZoneWarmup] = {area_id: ZoneWarmup(area_id) for area_id in area_ids}

    async def async_load(self) -> None:
        data = await self._store.async_load() or {}

        # Zones without planning keep what they learned, for when it is turned on again
        self._other = {area_id: zone for area_id, zone in data.items() if area_id not in self._area_ids}
        for area_id in self._area_ids:
            try:
                self.zones[area_id] = ZoneWarmup(area_id, data.get(area_id))
            except (TypeError, ValueError) as exception:
                _LOGGER.warning("Could not read the warm-up planning of zone %s, starting over: %s", area_id, exception)

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _data(self) -> dict[str, Any]:
        return {**self._other, **{area_id: zone.as_dict() for area_id, zone in self.zones.items()}}

    @callback
    def async_save(self) -> None:
        self._dirty = True
        self._store.async_delay_save(self._data, 10)
        self.async_notify()

    async def async_flush(self) -> None:
        """Save right away what is still waiting to be saved, before the integration unloads."""
        if self._dirty:
            await self._store.async_save(self._data())
            self._dirty = False

    @callback
    def async_notify(self) -> None:
        for listener in list(self._listeners):
            listener()

    @callback
    def async_observe(self, areas: Areas, outside: float | None, now: float | None = None) -> None:
        """Follow every zone with planning, once per run of the control loop."""
        if not self.zones:
            return

        now = now_timestamp() if now is None else now
        learned = False

        for zone in areas.zones:
            if (warmup := self.zones.get(zone.area_id)) is None:
                continue

            target, reading, members = areas.temperatures(zone) or (None, None, None)
            learned |= warmup.observe(now, target, reading, zone.setpoint_offset, outside, members)

        if learned:
            self.async_save()
        else:
            self.async_notify()


def storage_key(entry_id: str) -> str:
    return f"{DOMAIN}.warmup.{entry_id}"


def _parse_time(value: Any) -> time | None:
    if not value:
        return None

    try:
        return time.fromisoformat(str(value))
    except ValueError:
        return None
