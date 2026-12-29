"""S23a/S23b venue-windowing tests: venues map, proposal windows, gates.

Covers §4.1/S23: symbol→venue mapping (required), calendar timezone +
proposal_window parsing, venue_open/venue_window gating math, the supervisor
MARK venue gate and the PROPOSAL emission-window gate (with force bypass).
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from skills.semifin.config import (
    CalendarConfig,
    WatchlistConfig,
    _in_window,
    load_watchlist_config,
)

CONFIG = Path(__file__).resolve().parents[1] / "config" / "watchlist.yaml"

BERLIN = ZoneInfo("Europe/Berlin")


def _berlin(y: int, m: int, d: int, hh: int, mm: int = 0) -> dt.datetime:
    return dt.datetime(y, m, d, hh, mm, tzinfo=BERLIN)


# --- shipped config: venues + windows parse -----------------------------------


@pytest.fixture(scope="module")
def cfg() -> WatchlistConfig:
    return load_watchlist_config(CONFIG)


def test_shipped_venues_cover_watchlist(cfg: WatchlistConfig) -> None:
    assert cfg.venue_for("IFX.DE") == "XETRA"
    assert cfg.venue_for("MXL") == "NASDAQ"
    assert cfg.venue_for("AMS.SW") == "SIX"
    assert cfg.venue_for("INTC") == "NASDAQ"
    assert cfg.venue_for(" ifx.de ") == "XETRA"  # normalized access


def test_missing_venue_mapping_is_load_time_error(tmp_path: Path) -> None:
    p = tmp_path / "watchlist.yaml"
    p.write_text(
        """
watchlist: [IFX.DE, MXL]
sector: {name: s, index_proxies: [], keywords: [c]}
venues: {IFX.DE: XETRA}
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing in venues mapping: MXL"):
        load_watchlist_config(p)


def test_empty_venue_value_rejected(tmp_path: Path) -> None:
    p = tmp_path / "watchlist.yaml"
    p.write_text(
        """
watchlist: [IFX.DE]
sector: {name: s, index_proxies: [], keywords: [c]}
venues: {IFX.DE: "  "}
""",
        encoding="utf-8",
    )
    # blank venue normalizes to None ⇒ Symbol/str field rejects it (the
    # coverage validator is the second net for dropped/empty keys)
    with pytest.raises(
        ValueError, match="Input should be a valid string|missing in venues mapping"
    ):
        load_watchlist_config(p)


def test_venue_for_missing_symbol_raises(cfg: WatchlistConfig) -> None:
    with pytest.raises(ValueError, match="no venue mapping"):
        cfg.venue_for("AAPL")


# --- proposal_window parsing ---------------------------------------------------


def test_proposal_window_roundtrip_and_window_times() -> None:
    cal = CalendarConfig.model_validate(
        {
            "timezone": "Europe/Berlin",
            "TESTEX": {
                "open": "09:00",
                "close": "17:30",
                "proposal_window": "09:30-17:30",
            },
        }
    )
    hours = cal.exchanges["TESTEX"]
    assert hours.window_times() == (dt.time(9, 30), dt.time(17, 30))


def test_proposal_window_wrapping_rejected() -> None:
    with pytest.raises(ValidationError):
        CalendarConfig.model_validate(
            {
                "timezone": "Europe/Berlin",
                "T": {
                    "open": "09:00",
                    "close": "17:00",
                    "proposal_window": "22:00-02:00",
                },
            }
        )


def test_proposal_window_bad_format_rejected() -> None:
    for bad in ("09:30", "09:30 - 17:30 - 20:00", "9h-17h"):
        with pytest.raises(ValidationError):
            CalendarConfig.model_validate(
                {
                    "timezone": "Europe/Berlin",
                    "T": {"open": "09:00", "close": "17:00", "proposal_window": bad},
                }
            )


def test_unknown_timezone_rejected() -> None:
    with pytest.raises(ValidationError, match="unknown timezone"):
        CalendarConfig.model_validate(
            {"timezone": "Mars/Olympus", "T": {"open": "09:00", "close": "17:00"}}
        )


# --- venue_open / venue_window math --------------------------------------------


@pytest.fixture(scope="module")
def cal() -> CalendarConfig:
    return CalendarConfig.model_validate(
        {
            "timezone": "Europe/Berlin",
            "X": {"open": "09:00", "close": "17:30", "proposal_window": "09:30-17:30"},
            "N": {"open": "15:30", "close": "18:00", "proposal_window": "16:00-19:00"},
        }
    )


def test_venue_open_hours_and_weekend(cal: CalendarConfig) -> None:
    ok, reason = cal.venue_open("X", _berlin(2026, 1, 5, 9, 0), "IFX.DE")
    assert ok is True  # half-open: open instant included
    assert "X hours" in reason
    ok, reason = cal.venue_open("X", _berlin(2026, 1, 5, 17, 30))
    assert ok is False  # close instant is already outside [open, close)
    ok, _ = cal.venue_open("X", _berlin(2026, 1, 3, 10, 0))  # Saturday
    assert ok is False


def test_venue_open_unknown_exchange_closed(cal: CalendarConfig) -> None:
    ok, reason = cal.venue_open("NOPE", _berlin(2026, 1, 5, 10, 0), "MXL")
    assert ok is False and "no calendar block" in reason and "MXL" in reason


def test_venue_open_respects_calendar_timezone(cal: CalendarConfig) -> None:
    # 14:00 UTC == 15:00 Berlin: inside X's 09:00-17:30
    utc_at = dt.datetime(2026, 1, 5, 14, 0, tzinfo=dt.UTC)
    ok, _ = cal.venue_open("X", utc_at)
    assert ok is True
    # 15:00 UTC == 16:00 Berlin: inside N's 15:30-18:00 …
    ok, _ = cal.venue_open("N", utc_at.replace(hour=15))
    assert ok is True
    # … and 17:45 UTC == 18:45 Berlin is past N's 18:00 close
    ok, _ = cal.venue_open("N", utc_at.replace(hour=17, minute=45))
    assert ok is False


def test_venue_window_literal_half_open(cal: CalendarConfig) -> None:
    ok, _ = cal.venue_window("X", _berlin(2026, 1, 5, 9, 0))
    assert ok is False  # 09:00 before window start 09:30
    ok, reason = cal.venue_window("X", _berlin(2026, 1, 5, 9, 30))
    assert ok is True and "proposal window" in reason
    ok, _ = cal.venue_window("X", _berlin(2026, 1, 5, 17, 30))
    assert ok is False  # half-open: end instant excluded


def test_venue_window_falls_back_to_hours(cal: CalendarConfig) -> None:
    cal2 = CalendarConfig.model_validate(
        {"timezone": "Europe/Berlin", "Y": {"open": "10:00", "close": "16:00"}}
    )
    assert cal2.exchanges["Y"].proposal_window is None
    ok, _ = cal2.venue_window("Y", _berlin(2026, 1, 5, 10, 0))
    assert ok is True
    ok, _ = cal2.venue_window("Y", _berlin(2026, 1, 5, 16, 0))
    assert ok is False


def test_venue_window_weekend_closed(cal: CalendarConfig) -> None:
    ok, reason = cal.venue_window("N", _berlin(2026, 1, 4, 17, 0), "INTC")  # Sunday
    assert ok is False and "closed" in reason


def test_shipped_nasdaq_window_spans_evening_emissions() -> None:
    """MXL/INTC: 16/17/18-CET emissions all inside [16:00, 19:00)."""
    cal = load_watchlist_config(CONFIG).calendar
    assert cal is not None
    for cet_hour in (16, 17, 18):
        ok, reason = cal.venue_window("NASDAQ", _berlin(2026, 1, 5, cet_hour), "MXL")
        assert ok, f"{cet_hour}:00 CET must emit ({reason})"
    ok, _ = cal.venue_window("NASDAQ", _berlin(2026, 1, 5, 15, 59), "MXL")
    assert not ok  # before the approved evening window: suppressed


def test_in_window_unit() -> None:
    assert _in_window(dt.time(9, 30), dt.time(9, 30), dt.time(17, 30))
    assert not _in_window(dt.time(17, 30), dt.time(9, 30), dt.time(17, 30))
    assert not _in_window(dt.time(9, 29), dt.time(9, 30), dt.time(17, 30))
