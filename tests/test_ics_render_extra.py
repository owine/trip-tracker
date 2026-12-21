"""ICS render gaps: octet-based folding with multibyte UTF-8 and the full
per-type SUMMARY/LOCATION dispatch table. RFC 5545 §3.1, spec §6.3."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from trip_tracker.ics.render import _description, _dt, _fold, _summary_and_location
from trip_tracker.models.segment import Segment

# ---------------------------------------------------------------------------
# _fold
# ---------------------------------------------------------------------------

# Mixed 1-, 2-, 3- and 4-byte UTF-8 characters, at varying offsets, so that
# the 75/74-octet cut points land in the middle of multibyte sequences.
_MULTIBYTE_LINES = [
    "SUMMARY:" + "é" * 80,  # 2-byte chars; 8 + 160 octets
    "SUMMARY:x" + "é" * 80,  # same, shifted one octet
    "DESCRIPTION:" + "日本語のテキスト" * 12,  # 3-byte chars
    "DESCRIPTION:a" + "日本語のテキスト" * 12,
    "DESCRIPTION:ab" + "日本語のテキスト" * 12,
    "SUMMARY:" + "✈🏨🚗🚆🚐🎟" * 20,  # 3- and 4-byte mix
    "SUMMARY:" + "a" * 73 + "😀" + "b" * 10,  # 4-byte char straddling octet 75
    "SUMMARY:" + "a" * 66 + "😀" * 30,  # straddles every continuation boundary
    "LOCATION:Zürich · Ōsaka · São Paulo · Kraków · Reykjavík · Αθήνα · Москва · 北京",
]


def _physical_lines(folded: str) -> list[str]:
    return folded.split("\r\n")


@pytest.mark.parametrize("line", _MULTIBYTE_LINES)
def test_fold_multibyte_lines_never_exceed_75_octets(line: str) -> None:
    assert len(line.encode("utf-8")) > 75  # precondition: folding must happen
    folded = _fold(line)
    physical = _physical_lines(folded)
    assert len(physical) > 1
    for p in physical:
        assert len(p.encode("utf-8")) <= 75, p


@pytest.mark.parametrize("line", _MULTIBYTE_LINES)
def test_fold_continuations_start_with_single_space(line: str) -> None:
    physical = _physical_lines(_fold(line))
    assert not physical[0].startswith(" ")
    for p in physical[1:]:
        assert p.startswith(" ")
        # Exactly one folding space, then real content.
        assert len(p) > 1


@pytest.mark.parametrize("line", _MULTIBYTE_LINES)
def test_fold_unfolds_to_original(line: str) -> None:
    folded = _fold(line)
    # RFC 5545 unfolding: drop every CRLF immediately followed by one WSP.
    assert folded.replace("\r\n ", "") == line
    # Round-trip through bytes too, which would expose a split codepoint.
    assert folded.encode("utf-8").replace(b"\r\n ", b"").decode("utf-8") == line


def test_fold_uses_full_octet_budget_with_two_byte_chars() -> None:
    """8 ASCII octets + 2-byte chars: 75 isn't reachable on an even boundary
    from 8, so the first line must back off to 74 octets, not split é."""
    line = "SUMMARY:" + "é" * 80
    first = _physical_lines(_fold(line))[0]
    assert len(first.encode("utf-8")) == 74
    assert first == "SUMMARY:" + "é" * 33


def test_fold_backs_off_before_four_byte_char_at_boundary() -> None:
    line = "SUMMARY:" + "a" * 65 + "😀" + "b" * 10  # emoji occupies octets 74-77
    physical = _physical_lines(_fold(line))
    assert physical[0] == "SUMMARY:" + "a" * 65
    assert physical[1] == " 😀" + "b" * 10


def test_fold_exactly_75_octets_is_untouched() -> None:
    line = "SUMMARY:" + "a" * 63 + "é" * 2  # 8 + 63 + 4 = 75 octets
    assert len(line.encode("utf-8")) == 75
    assert _fold(line) == line


# ---------------------------------------------------------------------------
# _summary_and_location
# ---------------------------------------------------------------------------


def _seg(
    type_: str,
    *,
    provider: str | None = None,
    start_location: dict[str, Any] | None = None,
    end_location: dict[str, Any] | None = None,
    details: dict[str, Any] | None = None,
    parse_source: str = "manual",
    confirmation_number: str | None = None,
) -> Segment:
    return Segment(
        id=uuid.uuid4(),
        trip_id=uuid.uuid4(),
        owner_user_id=uuid.uuid4(),
        type=type_,
        status="confirmed",
        provider=provider,
        confirmation_number=confirmation_number,
        start_at=datetime(2026, 6, 1, 13, 0, tzinfo=UTC),
        start_tz="UTC",
        start_location=start_location,
        end_location=end_location,
        details=details,
        parse_source=parse_source,
        parse_confidence=1.0,
    )


JFK = {"iata": "JFK", "city": "New York"}
CDG = {"iata": "CDG", "city": "Paris"}


@pytest.mark.parametrize(
    ("seg", "expected"),
    [
        # flight
        (
            _seg(
                "flight",
                details={"flight_number": "AF 11"},
                start_location=JFK,
                end_location=CDG,
            ),
            ("✈ AF 11 JFK → CDG", "Paris"),
        ),
        (
            _seg("flight", provider="Air France", start_location=JFK, end_location=CDG),
            ("✈ JFK → CDG", "Paris"),
        ),
        (
            _seg("flight", provider="Air France", details={"flight_number": "AF 11"}),
            ("✈ Air France", None),
        ),
        (_seg("flight"), ("✈ flight", None)),
        # lodging
        (
            _seg("lodging", provider="Hotel X", end_location={"address": "1 Rue", "city": "Paris"}),
            ("🏨 Hotel X", "1 Rue"),
        ),
        (_seg("lodging", end_location={"city": "Paris"}), ("🏨 lodging", "Paris")),
        (_seg("lodging"), ("🏨 lodging", None)),
        # car
        (
            _seg("car", provider="Hertz", start_location={"city": "Nice"}),
            ("🚗 Hertz Nice", "Nice"),
        ),
        (_seg("car", provider="Hertz"), ("🚗 Hertz", None)),
        (_seg("car", start_location={"city": "Nice"}), ("🚗 Nice", "Nice")),
        (_seg("car", end_location={"city": "Lyon"}), ("🚗 car", None)),
        # train
        (
            _seg(
                "train",
                details={"train_number": "TGV 6201"},
                start_location={"iata": "XPG", "city": "Paris"},
                end_location={"iata": "XRF", "city": "Marseille"},
            ),
            ("🚆 TGV 6201 XPG → XRF", "Marseille"),
        ),
        (
            _seg(
                "train",
                provider="SNCF",
                start_location={"iata": "XPG"},
                end_location={"iata": "XRF", "city": "Marseille"},
            ),
            ("🚆 XPG → XRF", "Marseille"),
        ),
        (
            _seg("train", provider="SNCF", end_location={"city": "Lyon"}),
            ("🚆 SNCF", "Lyon"),
        ),
        (_seg("train"), ("🚆 train", None)),
        # transfer
        (
            _seg("transfer", provider="Welcome Pickups", end_location={"city": "Rome"}),
            ("🚐 Welcome Pickups", "Rome"),
        ),
        (_seg("transfer"), ("🚐 transfer", None)),
        # activity
        (
            _seg("activity", provider="Louvre", start_location={"city": "Paris"}),
            ("🎟 Louvre", "Paris"),
        ),
        (_seg("activity", end_location={"city": "Paris"}), ("🎟 activity", None)),
        # fallback for an unrecognised type (not DB-constrained here)
        (_seg("cruise", provider="Viking"), ("📍 cruise · Viking", None)),
        (_seg("cruise"), ("📍 cruise", None)),
    ],
)
def test_summary_and_location_per_type(seg: Segment, expected: tuple[str, str | None]) -> None:
    assert _summary_and_location(seg) == expected


# ---------------------------------------------------------------------------
# _description / _dt leftovers
# ---------------------------------------------------------------------------


def test_description_flags_llm_parsed_segments() -> None:
    s = _seg("flight", provider="AF", confirmation_number="ABC123", parse_source="llm:haiku")
    assert _description(s) == "Conf: ABC123 · Provider: AF · ✨ AI-suggested (review in app)"


def test_description_omits_flag_for_non_llm() -> None:
    s = _seg("flight", provider="AF", parse_source="jsonld")
    assert _description(s) == "Provider: AF"


def test_dt_treats_naive_datetime_as_utc() -> None:
    assert _dt(datetime(2026, 6, 1, 13, 5, 9)) == "20260601T130509Z"
