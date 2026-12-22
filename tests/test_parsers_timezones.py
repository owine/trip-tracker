"""resolve_timezones: local times from parsers become the right instant and zone."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from email import message_from_bytes
from email.policy import default as email_policy_default
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from tests.test_parsers_vendors import _find_parser, _fixture_pairs
from trip_tracker.parsers.base import ParseResult, SegmentDraft
from trip_tracker.parsers.dispatch import dispatch_parse
from trip_tracker.parsers.llm import LLMOutcome
from trip_tracker.parsers.timezones import resolve_timezones

NY, LA, PARIS = "America/New_York", "America/Los_Angeles", "Europe/Paris"

# Start and end of each segment, as printed in the fixture email.
_EXPECTED: dict[str, list[tuple[str, str, str | None, str | None]]] = {
    "air_france/confirmation": [("2026-06-01 09:00", NY, None, None)],
    "american/confirmation": [("2026-07-15 08:30", NY, None, None)],
    "amtrak/confirmation": [("2026-08-10 09:30", NY, None, None)],
    "avis/confirmation": [("2026-07-15 14:00", NY, "2026-07-20 12:00", NY)],
    # The hotel isn't in the airport data, the other end of the ride is.
    "blacklane/receipt": [("2026-09-10 06:00", PARIS, None, None)],
    "chase_travel/multi_segment": [
        ("2026-09-15 08:30", NY, None, None),
        # Zone of the flight's destination.
        ("2026-09-15 15:00", LA, "2026-09-18 11:00", LA),
        ("2026-09-15 14:00", LA, "2026-09-18 10:00", LA),
    ],
    "national/confirmation": [("2026-08-10 10:00", LA, "2026-08-15 18:00", LA)],
    "sncf/confirmation": [("2026-09-05 08:00", PARIS, None, None)],
    "trainline/confirmation": [("2026-06-14 09:15", PARIS, None, None)],
    "uber/receipt": [("2026-07-15 14:30", NY, None, None)],
    "united/confirmation": [("2026-08-20 14:15", LA, None, None)],
}
# Nothing in the email says where it is.
_UNRESOLVED = {"fairmont/confirmation"}


def _parse_fixture(name: str) -> ParseResult:
    [path] = [eml for n, eml, _ in _fixture_pairs() if n == name]
    msg = message_from_bytes(path.read_bytes(), policy=email_policy_default)
    return _find_parser(name.split("/")[0])().parse(msg)


def test_every_vendor_fixture_has_an_expected_time() -> None:
    assert {n for n, _, _ in _fixture_pairs()} == set(_EXPECTED) | _UNRESOLVED


@pytest.mark.parametrize("name", sorted(_EXPECTED))
def test_vendor_times_are_local(name: str) -> None:
    result, resolved = resolve_timezones(_parse_fixture(name))

    def printed(at: datetime | None, tz: str | None) -> tuple[str | None, str | None]:
        if at is None or tz is None:
            return None, None
        assert at.tzinfo is not None
        return at.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M"), tz

    assert resolved
    actual = [
        (*printed(s.start_at, s.start_tz), *printed(s.end_at, s.end_tz)) for s in result.segments
    ]
    assert actual == _EXPECTED[name]


def test_unknown_place_is_kept_but_not_trusted() -> None:
    result, resolved = resolve_timezones(_parse_fixture("fairmont/confirmation"))
    assert not resolved
    [seg] = result.segments
    assert (seg.start_at, seg.start_tz) == (datetime(2026, 7, 20, 15, tzinfo=UTC), "UTC")


def _resolve(**kw: Any) -> tuple[SegmentDraft, bool]:
    fields: dict[str, Any] = {
        "type": "train",
        "start_at": datetime(2026, 6, 1, 10, 0),
        "start_tz": "UTC",
    }
    result, resolved = resolve_timezones(
        ParseResult(segments=[SegmentDraft(**(fields | kw))], confidence=0.9, source="t")
    )
    return result.segments[0], resolved


@pytest.mark.parametrize(
    ("station", "country", "tz"),
    [
        ("Bordeaux St-Jean", None, PARIS),
        ("London Kings Cross", None, "Europe/London"),
        ("New York Penn", None, NY),
        ("Boston-Back Bay", "US", NY),
        ("Chicago Union Station", None, "America/Chicago"),
        ("Birmingham", None, "Europe/London"),
        ("Birmingham", "US", "America/Chicago"),
        # Two similar-sized cities in different zones.
        ("Springfield", "US", None),
        ("Albany-Rensselaer", "US", None),
        ("St Pancras International", None, None),
    ],
)
def test_station_names(station: str, country: str | None, tz: str | None) -> None:
    seg, resolved = _resolve(start_location={"name": station, "country": country})
    assert (seg.start_tz, resolved) == (tz or "UTC", tz is not None)


@pytest.mark.parametrize(
    ("location", "tz"),
    [
        ({"lat": 48.84, "lng": 2.32}, PARIS),
        ({"lat": -48.0, "lng": -123.0}, None),  # the middle of the Pacific
        ({"name": "Grand Hotel", "city": "Lyon"}, PARIS),
        ({"name": "ABQ Airport"}, "America/Denver"),
        ({"name": "Charles de Gaulle Airport"}, PARIS),
        ({"name": "Nowhere Airport"}, None),
        ({"iata": "ZZZ"}, None),
        ({}, None),
    ],
)
def test_other_places(location: dict[str, Any], tz: str | None) -> None:
    seg, resolved = _resolve(type="activity", start_location=location)
    assert (seg.start_tz, resolved) == (tz or "UTC", tz is not None)


def test_a_hotel_name_is_not_read_as_a_city() -> None:
    """There's a Fairmont in West Virginia."""
    assert _resolve(type="lodging", start_location={"name": "Fairmont Le Château"})[1] is False


def test_the_parsers_zone_wins_over_the_place() -> None:
    seg, resolved = _resolve(start_tz=PARIS, start_location={"name": "London"})
    assert resolved
    assert (seg.start_at, seg.start_tz) == (datetime(2026, 6, 1, 8, 0, tzinfo=UTC), PARIS)


def test_train_arrives_in_its_own_zone() -> None:
    seg, _ = _resolve(
        start_location={"name": "London"},
        end_location={"name": "Paris Nord"},
        end_at=datetime(2026, 6, 1, 13, 20),
    )
    assert (seg.start_at, seg.end_at) == (
        datetime(2026, 6, 1, 9, 0, tzinfo=UTC),
        datetime(2026, 6, 1, 11, 20, tzinfo=UTC),
    )
    assert (seg.start_tz, seg.end_tz) == ("Europe/London", PARIS)


@pytest.mark.parametrize(
    ("offset", "tz", "location", "expected"),
    [
        (0, "UTC", {"name": "Paris Nord"}, "UTC"),
        (2, PARIS, None, PARIS),
        (2, "UTC+02:00", {"name": "Paris Nord"}, PARIS),
        (2, "UTC+02:00", None, "Etc/GMT-2"),
        (-5, "UTC-05:00", None, "Etc/GMT+5"),
        (5.5, "UTC+05:30", None, "UTC"),
    ],
)
def test_time_with_an_offset_keeps_its_instant_and_gets_a_real_zone_name(
    offset: float, tz: str, location: dict[str, Any] | None, expected: str
) -> None:
    """The page can't show a zone called "UTC+02:00", which JSON-LD gave."""
    at = datetime(2026, 6, 1, 10, 0, tzinfo=timezone(timedelta(hours=offset)))
    seg, resolved = _resolve(start_at=at, start_tz=tz, start_location=location)
    assert resolved
    assert (seg.start_at, seg.start_tz) == (at, expected)
    ZoneInfo(seg.start_tz)


# ─── In the dispatcher ───────────────────────────────────────────────


async def _dispatch(name: str, llm: ParseResult) -> tuple[ParseResult, AsyncMock]:
    [path] = [eml for n, eml, _ in _fixture_pairs() if n == name]
    msg = message_from_bytes(path.read_bytes(), policy=email_policy_default)
    call = AsyncMock(return_value=LLMOutcome(result=llm, input_tokens=1, output_tokens=1))
    with (
        patch("trip_tracker.parsers.dispatch.parse_with_llm", new=call),
        patch("trip_tracker.parsers.dispatch.is_over_budget", new=AsyncMock(return_value=False)),
    ):
        outcome = await dispatch_parse(msg, llm_client=MagicMock(), db=MagicMock(), cap_cents=100)
    return outcome.result, call


_NOTHING = ParseResult(segments=[], confidence=0.0, source="llm:test")


@pytest.mark.asyncio
async def test_dispatch_resolves_vendor_times_without_the_llm() -> None:
    result, call = await _dispatch("sncf/confirmation", _NOTHING)
    call.assert_not_awaited()
    assert result.confidence == 0.9
    assert result.segments[0].start_at == datetime(2026, 9, 5, 6, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_dispatch_asks_the_llm_when_the_zone_is_unknown() -> None:
    draft = SegmentDraft(
        type="lodging", start_at=datetime(2026, 7, 20, 15, 0), start_tz="America/Toronto"
    )
    result, call = await _dispatch(
        "fairmont/confirmation", ParseResult(segments=[draft], confidence=0.85, source="llm:test")
    )
    call.assert_awaited_once()
    assert result.source == "llm:test"
    assert result.segments[0].start_at == datetime(2026, 7, 20, 19, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_dispatch_leaves_an_unknown_zone_for_review_if_the_llm_fails() -> None:
    """Below LLM_CONFIDENCE_FLOOR (0.7), so the worker marks it for review."""
    result, _ = await _dispatch("fairmont/confirmation", _NOTHING)
    assert result.source == "rules:fairmont"
    assert result.confidence < 0.7
