"""Turn the times a parser read into the right instant and IANA zone.

Emails print local times. A parser that knows the zone sets it. One that
doesn't returns a naive datetime with the zone "UTC", and the zone is worked
out here from the airport, coordinates or city.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo

from trip_tracker.geo.cities import find_cities
from trip_tracker.parsers.base import ParseResult, SegmentDraft
from trip_tracker.parsers.enrich import Airport, all_airports, get_airport, haversine_km

_CODE = re.compile(r"\b[A-Z]{3}\b")
_WORD_BREAK = re.compile(r"[\s\-,/(]+")
_AIRPORT_WORDS = re.compile(r"\b(international|intl|airport)\b")

# Farther than this, the nearest airport says little about a place's zone.
_MAX_AIRPORT_KM = 300
# A same-named city this large next to the biggest one makes the name ambiguous.
_RIVAL_CITY_SHARE = 0.2


def resolve_timezones(result: ParseResult) -> tuple[ParseResult, bool]:
    """Return the result with timezone-aware times and valid zone names.

    The flag is False if some local time's zone couldn't be worked out. That
    time is then kept as UTC, which is probably wrong.
    """
    resolved = True
    arrival_zone: str | None = None
    segments = []
    for draft in result.segments:
        start_zone, end_zone = _draft_zones(draft)
        if start_zone is None and draft.type == "lodging":
            start_zone = end_zone = arrival_zone  # booked together with the way there
        start_at, start_tz = _apply(draft.start_at, draft.start_tz, start_zone)
        update: dict[str, Any] = {"start_at": start_at, "start_tz": start_tz or "UTC"}
        resolved &= start_tz is not None
        if draft.end_at is not None:
            end_at, end_tz = _apply(draft.end_at, draft.end_tz, end_zone)
            update |= {"end_at": end_at, "end_tz": end_tz or "UTC"}
            resolved &= end_tz is not None
        if draft.type in ("flight", "train"):
            arrival_zone = end_zone
        segments.append(draft.model_copy(update=update))
    return result.model_copy(update={"segments": segments}), resolved


def _draft_zones(draft: SegmentDraft) -> tuple[str | None, str | None]:
    is_station = draft.type == "train"
    start = _known_zone(draft.start_tz) or _place_zone(draft.start_location, is_station)
    end = _known_zone(draft.end_tz) or _place_zone(draft.end_location, is_station)
    if draft.type in ("flight", "train"):
        return start, end
    # Everything else starts and ends in the same area, near enough.
    return start or end, end or start


def _known_zone(tz: str | None) -> str | None:
    """The zone if it's a real one. "UTC" means the parser didn't know."""
    if not tz or tz == "UTC":
        return None
    try:
        ZoneInfo(tz)
    except (ValueError, OSError, KeyError):
        return None
    return tz


def _apply(at: datetime, tz: str | None, zone: str | None) -> tuple[datetime, str | None]:
    """The instant and the zone to show it in. None: a local time, zone unknown."""
    if at.tzinfo is None:
        if zone is None:
            return at.replace(tzinfo=UTC), None
        return at.replace(tzinfo=ZoneInfo(zone)).astimezone(UTC), zone
    # The instant is right. A parser that said UTC may have meant it.
    if tz == "UTC":
        return at, tz
    return at, zone or _offset_zone(at)


def _offset_zone(at: datetime) -> str:
    offset = at.utcoffset()
    hours = offset.total_seconds() / 3600 if offset is not None else 0.0
    if hours == 0 or not hours.is_integer() or not -12 <= hours <= 14:
        return "UTC"
    return f"Etc/GMT{-int(hours):+d}"  # POSIX: the sign is the other way round


def _place_zone(loc: dict[str, Any] | None, is_station: bool) -> str | None:
    if not loc:
        return None
    if (code := loc.get("iata")) and (airport := get_airport(str(code))):
        return airport.tz
    if isinstance(lat := loc.get("lat"), float) and isinstance(lng := loc.get("lng"), float):
        return _nearest_airport_zone(lat, lng, None)
    name, city, country = (str(loc.get(k) or "") for k in ("name", "city", "country"))
    if zone := _airport_name_zone(name):
        return zone
    if city and (zone := _city_zone(city, country)):
        return zone
    # Station names start with the city. Hotel names may start with another one.
    if is_station:
        return next((z for c in _leading_words(name) if (z := _city_zone(c, country))), None)
    return None


def _airport_name_zone(name: str) -> str | None:
    """ "JFK Airport" or "Charles de Gaulle Airport"."""
    if "airport" not in name.casefold():
        return None
    for code in _CODE.findall(name):
        if airport := get_airport(code):
            return airport.tz
    return _zones_by_airport_name().get(_bare_airport_name(name))


def _bare_airport_name(name: str) -> str:
    return " ".join(_AIRPORT_WORDS.sub(" ", name.casefold()).split())


@lru_cache(maxsize=1)
def _zones_by_airport_name() -> dict[str, str]:
    return {_bare_airport_name(a.name): a.tz for a in all_airports()}


def _leading_words(name: str) -> Iterator[str]:
    """ "New York Penn" → "New York Penn", "New York", "New"."""
    ends = [m.start() for m in _WORD_BREAK.finditer(name)]
    yield from (name[:end] for end in [len(name), *reversed(ends)] if end)


@lru_cache(maxsize=1024)
def _city_zone(city: str, country: str) -> str | None:
    cities = find_cities(city, country if len(country) == 2 else None)
    if not cities:
        # Some are only known by the airport's city: GeoNames has "New York City".
        zones = {a.tz for a in all_airports() if a.city.casefold() == city.casefold()}
        return zones.pop() if len(zones) == 1 else None
    rivals = [c for c in cities if c.population >= _RIVAL_CITY_SHARE * cities[0].population]
    zones_or_none = {_nearest_airport_zone(c.lat, c.lon, c.country_code) for c in rivals}
    return zones_or_none.pop() if len(zones_or_none) == 1 else None


@lru_cache(maxsize=1024)
def _nearest_airport_zone(lat: float, lon: float, country: str | None) -> str | None:
    def distance(a: Airport) -> float:
        return haversine_km((lat, lon), (a.lat, a.lon))

    airports = [a for a in all_airports() if country is None or a.country == country]
    nearest = min(airports, key=distance, default=None)
    return nearest.tz if nearest is not None and distance(nearest) <= _MAX_AIRPORT_KM else None
