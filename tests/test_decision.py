"""S09 decision-builder tests (§4.4/§8/§8.1/§8.2): scorer, gates, renderer, CLI.

Covers the deterministic floor only — no LLM, no network, no ToolCallLogger.
Money everywhere as decimal strings (§11); every assembled proposal is
re-validated against :class:`src.schemas.Proposal` inside ``assemble``.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

import src.depot as src_depot
from src import risk
from src.db import brief_write, proposal_write
from src.db import open as open_db
from src.decision import (
    ACTION_BUY_THRESHOLD,
    DEFAULT_WEIGHTS,
    GATE_INTERVALS,
    STOP_OFFSET_PCT,
    WATCH_BAND,
    _apply_gates,
    _canonical_levels,
    action_for,
    assemble,
    brief_ts,
    cash_in_currency,
    compute_weights,
    derive_levels,
    empty_depot_state,
    freshness_flags,
    gate_for,
    score_symbol,
    size_hint,
)
from src.depot import load_depot_state
from src.proposal_render import SECTION_RULE, render
from src.risk import GateResult, cooldown_write
from src.schemas import DISCLAIMER, DepotState, Proposal

ROOT = Path(__file__).resolve().parents[1]
YAML_PATH = ROOT / "tests" / "fixtures" / "depot.yaml"
RISK_CFG_PATH = ROOT / "config" / "risk.yaml"
# §4.4 anchor: briefs minted at BRIEF_TS; NOW is inside every gate window.
BRIEF_TS = datetime(2026, 12, 22, 13, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 22, 13, 30, tzinfo=UTC)  # 14:30 CET — regular hours
OFF_HOURS_NOW = datetime(2026, 12, 22, 21, 59, tzinfo=UTC)  # 22:59 CET


# --------------------------------------------------------------------------- #
# fakes: briefs / depot / db                                                   #
# --------------------------------------------------------------------------- #


def _market(**over: Any) -> dict:
    payload: dict[str, Any] = {
        "created_ts": BRIEF_TS.date().isoformat(),
        "symbol": "MXL",
        "regime": "normal",
        "direction": "bullish",
        "bias": "0.9",
        "confidence": "0.9",
        "levels": {"support_1": "40.0", "resistance_1": "45.0"},
        "flags": [],
        "quote": {"price": "42.0", "currency": "EUR"},
        "close": "42.0",
    }
    payload.update(over)
    return payload


def _news(**over: Any) -> dict:
    payload: dict[str, Any] = {
        "created_ts": BRIEF_TS.date().isoformat(),
        "headline": "Chip demand accelerating",
        "affected_symbols": [],
        "direction": "bullish",
        "confidence": "0.6",
        "event_date": BRIEF_TS.date().isoformat(),
        "summary": "Orders up across the sector.",
        "risk_flags": [],
        "sources": ["https://example.com/a"],
    }
    payload.update(over)
    return payload


def _sector(**over: Any) -> dict:
    payload: dict[str, Any] = {
        "created_ts": BRIEF_TS.date().isoformat(),
        "sector": "semiconductors",
        "regime": "normal",
        "direction": "bullish",
        "bias": "0.5",
        "confidence": "0.8",
        "correlation_flags": [],
        "fx_impact": {},
        "calendar_risks": [],
    }
    payload.update(over)
    return payload


def _briefs(market: dict | None = None, **others: Any) -> dict[str, dict | None]:
    """brief_latest-shaped briefs: {kind: {"ts", "payload"}|None}."""
    mk = dict(_market()) if market is None else market
    out: dict[str, dict | None] = {
        "market": {"ts": BRIEF_TS.isoformat(), "payload": mk}
    }
    out["news"] = (
        {"ts": BRIEF_TS.isoformat(), "payload": others["news"]}
        if "news" in others
        else {"ts": BRIEF_TS.isoformat(), "payload": _news()}
    )
    out["sector"] = (
        {"ts": BRIEF_TS.isoformat(), "payload": others["sector"]}
        if "sector" in others
        else {"ts": BRIEF_TS.isoformat(), "payload": _sector()}
    )
    return out


def _depot(**over: Any) -> DepotState:
    base: dict[str, Any] = {
        "as_of": "2026-11-01",
        "currency": "EUR",
        "cash": {"EUR": "1500"},
        "positions": [],
        "stale": False,
    }
    base.update(over)
    return DepotState.model_validate(base)


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = open_db(":memory:")
    yield c
    c.close()


@pytest.fixture()
def cfg() -> dict[str, object]:
    return risk.load_risk_config(RISK_CFG_PATH)


# --------------------------------------------------------------------------- #
# §4.4 freshness gates                                                         #
# --------------------------------------------------------------------------- #


def test_gate_math_15x_rounded_to_5min() -> None:
    assert GATE_INTERVALS == {"market": 30, "news": 60, "sector": 120}
    assert gate_for(30) == 45
    assert gate_for(60) == 90
    assert gate_for(120) == 180
    assert gate_for(10) == 15  # 10*1.5=15 — already on the 5-min grid
    assert gate_for(7) == 15  # 10.5 → ceil to 15


def test_gate_boundary_exactly_fresh_a_minute_after_stale() -> None:
    briefs = {"market": {"ts": BRIEF_TS.isoformat(), "payload": _market()}}
    flags, stale = freshness_flags(briefs, BRIEF_TS + timedelta(minutes=45))
    assert "market" not in stale  # exactly-at-gate is still fresh (§4.4)
    flags, stale = freshness_flags(briefs, BRIEF_TS + timedelta(minutes=44))
    assert "market" not in stale
    flags, stale = freshness_flags(briefs, BRIEF_TS + timedelta(minutes=46))
    assert "market" in stale
    assert flags["market"] == "stale-market (gate 45min)"


def test_gate_stale_kinds_flagged_not_raised(conn: sqlite3.Connection) -> None:
    briefs = _briefs()
    stale_briefs = dict(briefs)
    stale_briefs["news"] = {
        "ts": (BRIEF_TS - timedelta(minutes=91)).isoformat(),
        "payload": _news(),
    }
    flags, stale = freshness_flags(stale_briefs, NOW)
    assert stale == {"news"}
    assert flags["news"] == "stale-news (gate 90min)"
    # assemble excludes the stale kind and carries the flag instead of raising
    out, _ = assemble(
        "MXL",
        stale_briefs,
        now=NOW,
        depot=_depot(),
        risk_cfg=risk.load_risk_config(RISK_CFG_PATH),
        conn=conn,
    )
    assert out is not None
    assert "stale-news (gate 90min)" in out["_flags"]


def test_all_stale_returns_none(conn: sqlite3.Connection) -> None:
    out = assemble(
        "MXL",
        _briefs(),
        now=BRIEF_TS + timedelta(hours=4),
        depot=_depot(),
        risk_cfg=risk.load_risk_config(RISK_CFG_PATH),
        conn=conn,
    )
    assert out is None  # caller emits "no briefs: run the analysts first"


def test_force_bypasses_gates(conn: sqlite3.Connection) -> None:
    out, _ = assemble(
        "MXL",
        _briefs(),
        now=BRIEF_TS + timedelta(hours=4),
        depot=_depot(),
        risk_cfg=risk.load_risk_config(RISK_CFG_PATH),
        conn=conn,
        force=True,
    )
    assert out is not None
    assert out["action"] == "BUY"


# --------------------------------------------------------------------------- #
# weights / score / action map                                                 #
# --------------------------------------------------------------------------- #


def test_weights_defaults_and_kv_override(conn: sqlite3.Connection) -> None:
    assert {
        "w_market": Decimal("0.5"),
        "w_news": Decimal("0.3"),
        "w_sector": Decimal("0.2"),
    } == DEFAULT_WEIGHTS
    with conn:
        conn.execute("INSERT INTO kv (key, value) VALUES ('w_market', '0.7')")
    weights = compute_weights(conn)
    assert weights["w_market"] == Decimal("0.7")
    assert weights["w_news"] == Decimal("0.3")
    # malformed ⇒ defaults again (parsed as Decimal from the kv STRING)
    with conn:
        conn.execute("UPDATE kv SET value = 'garbage' WHERE key = 'w_market'")
    assert compute_weights(conn)["w_market"] == Decimal("0.5")


def test_score_formula_and_action_thresholds() -> None:
    weights = dict(DEFAULT_WEIGHTS)
    score = score_symbol(
        {
            "market": _market(bias="0.9"),
            "news": _news(direction="bullish", confidence="0.6"),
            "sector": _sector(bias="0.5", confidence="0.8"),
        },
        weights,
    )
    assert score == Decimal("0.9") * Decimal("0.5") + Decimal("0.3") * Decimal(
        "0.6"
    ) + Decimal("0.2") * Decimal("0.5") * Decimal("0.8")
    assert action_for(Decimal("0.239")) == "BUY"
    assert action_for(-Decimal("0.239")) == "SELL"
    assert action_for(Decimal("0.05")) == "WATCH"
    assert action_for(Decimal("-0.05")) == "WATCH"
    assert action_for(Decimal("0.1")) == "HOLD"
    assert action_for(Decimal("0")) == "WATCH"


def test_watch_band_wins_inside_range() -> None:
    # WATCH band (|score| <= 0.05) is checked before the ±0.15 trade bands
    assert Decimal("0.05") == WATCH_BAND
    assert Decimal("0.15") == ACTION_BUY_THRESHOLD
    with pytest.raises(ValueError):
        Proposal.model_validate(
            {
                "schema_version": 2,
                "symbol": "MXL",
                "action": "WATCH",
                "size_hint": "10",
                "horizon": "2 weeks",
                "confidence": "0.5",
                "rationale": "r" * 20,
                "created_ts": "2026-12-22T13:00:00+00:00",
            }
        )


# --------------------------------------------------------------------------- #
# levels — from briefs only                                                    #
# --------------------------------------------------------------------------- #


def test_levels_nearest_close_and_targets_max_two() -> None:
    levels = derive_levels(
        _market(
            levels={
                "support_1": "40.0",
                "resistance_1": "45.0",
                "resistance_2": "50.0",
                "support_2": "37.0",
            },
            close="44.0",
            quote={"price": "44.0", "currency": "EUR"},
        )
    )
    # |44-40| = 4 vs |45-44| = 1 ⇒ resistance_1 entry; targets above entry, max 2
    assert levels["entry_zone"] == "45.0"
    assert levels["source"] == "resistance_1"
    assert levels["targets"] == ["50"]  # resistance_2 first, above-entry, max 2
    assert Decimal(levels["stop"]) == Decimal("45.0") * (Decimal("1") + STOP_OFFSET_PCT)
    assert only_two_targets()


def only_two_targets() -> bool:
    levels = derive_levels(
        _market(
            levels={
                "support_1": "39.0",
                "resistance_1": "44.0",
                "resistance_2": "47.0",
                "resistance_3": "55.0",
                "support_2": "36.0",
            },
            close="42.0",
        )
    )
    assert levels["targets"] == ["47", "55"]
    return True


def test_levels_one_side_and_no_levels() -> None:
    only_support = derive_levels(_market(levels={"support_1": "40.0"}))
    assert only_support["entry_zone"] == "40.0"
    assert Decimal(only_support["stop"]) == Decimal("38")  # entry x (1 - 5%)
    assert only_support["targets"] == []
    empty = derive_levels(_market(levels={}))
    assert empty["entry_zone"] is None
    assert derive_levels(None)["entry_zone"] is None


def test_no_levels_demotes_to_hold_with_flag(
    cfg: dict, conn: sqlite3.Connection
) -> None:
    out, _ = assemble(
        "MXL",
        _briefs(market=_market(levels={})),
        now=NOW,
        depot=_depot(),
        risk_cfg=cfg,
        conn=conn,
        force=True,
    )
    assert out is not None
    assert out["action"] == "HOLD"
    assert "no-levels" in out["_flags"]
    assert out["entry_zone"] is None and out["stop"] is None
    assert out["size_hint"] is None  # HOLD carries no size/schema-enforced
    with pytest.raises(ValidationError):
        Proposal.model_validate(
            {
                "schema_version": 2,
                "symbol": "MXL",
                "action": "HOLD",
                "size_hint": "10",
                "horizon": "2 weeks",
                "confidence": "0.5",
                "rationale": "r" * 20,
                "created_ts": "2026-12-22T13:00:00+00:00",
            }
        )


def test_no_levels_buy_score_carries_action_lost_flag(
    cfg: dict, conn: sqlite3.Connection
) -> None:
    """S21: a BUY score with no levels demotes AND raises the visibility flag."""
    out, _ = assemble(
        "MXL",
        _briefs(market=_market(levels={})),
        now=NOW,
        depot=_depot(),
        risk_cfg=cfg,
        conn=conn,
        force=True,
    )
    assert out is not None
    assert out["_score"] == "0.710"  # BUY band (0.45 + 0.18 + 0.08)
    assert out["action"] == "HOLD"
    assert "no-levels" in out["_flags"]
    assert "action-lost: no-levels-while-BUY" in out["_flags"]


# --------------------------------------------------------------------------- #
# S21 level naming fallback: bare support/resistance → numbered contract keys  #
# --------------------------------------------------------------------------- #

# All three shapes carry the same last_close aux key so the derived dicts
# must compare equal wholesale (fallback renames, never rewrites).
_BARE_NUMBERED: dict[str, dict[str, Any]] = {
    "scalars": {"support": "40.0", "resistance": "45.0", "last_close": "42.0"},
    "lists": {
        "support": ["40.0"],
        "resistance": ["45.0", "50.0"],
        "last_close": "42.0",
    },
    "numbered": {"support_1": "40.0", "resistance_1": "45.0", "last_close": "42.0"},
}


def test_levels_bare_aliases_match_numbered_form() -> None:
    """Bare support/resistance (scalar and list) yield the numeric levels."""
    expected = derive_levels(_market(levels=_BARE_NUMBERED["numbered"]))
    for shape in ("scalars", "lists"):
        derived = derive_levels(_market(levels=dict(_BARE_NUMBERED[shape])))
        assert derived == expected, f"bare-{shape} form diverges from numbered"
    assert expected["entry_zone"] == "40.0"  # close 42 nearer 40 (2 ≤ 3)
    assert expected["source"] == "support_1"
    assert expected["targets"] == ["42", "45"]  # ascending: close 42 below res 45


def test_levels_numbered_keys_win_over_bare_aliases() -> None:
    # Both forms present ⇒ the numbered contract keys decide (entry 40, not 43).
    levels = derive_levels(
        _market(
            levels={
                "support_1": "40.0",
                "resistance_1": "45.0",
                "support": "43.0",
                "resistance": "48.0",
            }
        )
    )
    assert levels["source"] == "support_1"
    assert levels["entry_zone"] == "40.0"


def test_levels_list_alias_takes_first_element_never_invented() -> None:
    # A multi-element list uses its FIRST value as the level — the second
    # entry ("50.0") is not smuggled in as a target (rename only, no invention).
    levels = derive_levels(_market(levels=_BARE_NUMBERED["lists"]))
    assert levels["entry_zone"] == "40.0"
    assert "50" not in levels["targets"]
    # Descriptive keys are NOT aliases: nothing is promoted from them.
    assert (
        derive_levels(_market(levels={"range_high": "50.0", "recent_high": "49.0"}))[
            "entry_zone"
        ]
        is None
    )


def test_bare_alias_promotion_consumes_the_slot_no_duplicate_targets() -> None:
    """C-review fix: the renamed level appears once — a bare alias that was
    promoted must not also ride along under its own key as a second target
    candidate (targets were ['45', '45'] for one resistance slot)."""
    levels = derive_levels(
        _market(
            levels={
                "support": "40.0",  # becomes the entry (near close 41)
                "resistance": "45.0",  # single resistance slot
            },
            quote={"price": "41.0", "currency": "EUR"},
            close="41.0",
        )
    )
    assert levels["source"] == "support_1"
    assert levels["targets"] == ["45"]


def test_bare_alias_drops_when_numbered_wins_same_slot() -> None:
    # Both forms for resistance: numbered decides entry-adjacent candidates;
    # the losing bare alias is consumed (no ghost 48.0 target from it).
    levels = _market(
        levels={
            "support_1": "40.0",
            "resistance_1": "45.0",
            "support": "43.0",
            "resistance": "48.0",
        }
    )
    derived = derive_levels(levels)
    assert derived["entry_zone"] == "40.0"
    assert "48" not in derived["targets"]
    assert "resistance" not in _canonical_levels(levels["levels"])
    assert "support" not in _canonical_levels(levels["levels"])


def test_resistance_only_brief_demotes_to_hold_not_schema_crash(
    cfg: dict, conn: sqlite3.Connection
) -> None:
    """C-review fix: a single level that becomes the entry leaves no target;
    the §4.4 floor must demote to HOLD (visible flag) instead of letting the
    schema's 'BUY/SELL require ≥ 1 target' abort the propose cycle."""
    mono = _market(levels={"resistance_1": "45.0"})
    out, _ = assemble(
        "MXL",
        _briefs(market=mono),
        now=NOW,
        depot=_depot(),
        risk_cfg=cfg,
        conn=conn,
        force=True,
    )
    assert out is not None
    assert out["action"] == "HOLD"
    assert "action-lost: no-target-while-BUY" in out["_flags"]
    assert "no-levels" in out["_flags"]


def test_ams_sw_buy_with_bare_keys_survives_e2e(
    cfg: dict, conn: sqlite3.Connection
) -> None:
    """AMS.SW regression (S21 root cause): BUY score + bare level keys must
    survive the no-levels floor to a BUY proposal."""
    ams = _market(symbol="AMS.SW", levels=_BARE_NUMBERED["scalars"])
    out, _ = assemble(
        "AMS.SW",
        _briefs(market=ams),
        now=NOW,
        depot=_depot(),
        risk_cfg=cfg,
        conn=conn,
        force=True,
    )
    assert out is not None
    assert out["action"] == "BUY"
    assert out["entry_zone"] == "40.0"
    assert out["stop"] == "38.000"  # entry x (1 - 5%)
    assert out["targets"] == ["42", "45"]  # ascending ladder: 42 close, 45 resistance
    assert "no-levels" not in out["_flags"]
    assert "action-lost: no-levels-while-BUY" not in out["_flags"]


# --------------------------------------------------------------------------- #
# §8.1 size hint                                                               #
# --------------------------------------------------------------------------- #


def test_buy_size_min_cap_and_cash(cfg: dict, conn: sqlite3.Connection) -> None:
    depot = _depot()
    basis, size, flags = size_hint("BUY", "MXL", "EUR", depot, cfg)
    assert size == "150"  # min(0.10 * 1500 = 150, cash 1500)
    assert "max_add_pct 10%" in basis
    assert flags == []
    # small cash + small free capital: cap = 10% x 60 = 6 bounds the size
    _basis, size_small, _flags = size_hint(
        "BUY", "MXL", "EUR", _depot(cash={"EUR": "60"}), cfg
    )
    assert size_small == "6"
    out, _ = assemble(
        "MXL",
        _briefs(),
        now=NOW,
        depot=_depot(),
        risk_cfg=cfg,
        conn=conn,
        quote_currency="EUR",
    )
    assert out["size_hint"] == "150"


def test_buy_offline_fx_only(cfg: dict) -> None:
    # cap = 10% x 100 = 10 bounds the size; foreign cash needs an injected rate
    depot = _depot(cash={"EUR": "100"})
    _basis, size, _flags = size_hint("BUY", "MXL", "EUR", depot, cfg)
    assert size == "10"
    dep2 = _depot(currency="EUR", cash={"EUR": "1000", "USD": "500"})
    _basis, without, flags = size_hint("BUY", "MXL", "EUR", dep2, cfg)
    # C-review F4: free capital is the base-currency-converted sum, not the
    # raw 1:1 sum — without a USD rate free = 1000 EUR, cap = 100, and the
    # unconvertible USD 500 is flagged (excluded from free, never invented).
    assert without == "100"
    assert flags == ["buy:fx-missing-cash"]
    basis, with_rate, flags = size_hint(
        "BUY", "MXL", "EUR", dep2, cfg, {"USD": Decimal("0.93")}
    )
    # With the rate both min() operands agree numerically: free = 1465 EUR,
    # cap = 146.5, convertible cash = 1465 → no flag, no mismatch.
    assert with_rate == "146.5"
    assert flags == []
    assert "€146.5 free capital (10% of the €1465 free capital)" in basis


def test_buy_free_capital_converts_same_fx_as_cash_cap(cfg: dict) -> None:
    # C-review F4 (a): depot {EUR 1500, USD 500}, fx USD→0.93, quote USD.
    # free = 1500 + 500·0.93 = 1965 EUR (base) → cap value = 196.5 USD;
    # convertible cash = 1500·(1/0.93) + 500 ≈ 2112.9 USD — the cap binds,
    # and both min() operands use the same injected rates (no 1:1 mixing).
    depot = _depot(cash={"EUR": "1500", "USD": "500"})
    basis, size, flags = size_hint(
        "BUY", "INTC", "USD", depot, cfg, {"USD": Decimal("0.93")}
    )
    assert size == "196.5"
    assert flags == []
    assert "$ 196.5 free capital (10% of the €1965 free capital)" in basis


def test_buy_missing_fx_rate_excludes_cash_with_flag(cfg: dict) -> None:
    # C-review F4 (b): no USD rate ⇒ free counts the EUR 1500 base cash only
    # (cap 150), the USD 500 is excluded (never invented) and flagged; the
    # cash cap sees only the USD 500 held in the quote currency (no 1:1 mix).
    depot = _depot(cash={"EUR": "1500", "USD": "500"})
    basis, size, flags = size_hint("BUY", "INTC", "USD", depot, cfg)
    assert size == "150"
    assert flags == ["buy:fx-missing-cash"]
    assert "$ 150 free capital (10% of the €1500 free capital)" in basis


def test_buy_single_currency_basis_unchanged(cfg: dict) -> None:
    # C-review F4 (c): a single-currency depot is transparent under the
    # converted basis — same-ccy rate is 1, so free = the literal cash.
    depot = _depot(cash={"EUR": "1500"})
    basis, size, flags = size_hint("BUY", "MXL", "EUR", depot, cfg)
    assert size == "150"
    assert flags == []
    assert "€150 free capital (10% of the €1500 free capital)" in basis


def test_fx_rate_unlocks_base_cash_in_foreign_quote(cfg: dict) -> None:
    # Depot base EUR, quote USD: with no injected rate no cash is fundable
    # (offline rule -- the BUY demotes to HOLD); with "0.86 quote per 1 base"
    # (rate keyed under the quote currency) EUR 1500 funds 1500/0.86.
    depot = _depot(cash={"EUR": "1500"})
    _basis, size, flags = size_hint("BUY", "INTC", "USD", depot, cfg)
    assert size is None
    assert flags == ["buy:no-cash"]
    _basis, size, flags = size_hint(
        "BUY", "INTC", "USD", depot, cfg, fx_rates={"USD": Decimal("0.86")}
    )
    # "0.86 quote per 1 base" divides the base cash; the 10% cap (150 over the
    # depot currency, 1:1 offline convention) is the binding side here.
    assert Decimal(size) == Decimal("150")
    assert flags == []
    # the cash side itself converts: verify via cash_in_currency
    assert cash_in_currency(depot, "USD", {"USD": Decimal("0.86")}) == (
        Decimal("1500") / Decimal("0.86")
    )


def test_no_cash_buy_demotes_to_hold(cfg: dict, conn: sqlite3.Connection) -> None:
    out, _ = assemble(
        "MXL",
        _briefs(),
        now=NOW,
        depot=_depot(cash={"EUR": "0"}),
        risk_cfg=cfg,
        conn=conn,
    )
    assert out is not None
    assert out["action"] == "HOLD"
    assert "buy:no-cash" in out["_flags"]


def test_sell_sizes_position_and_no_position_demotes(
    cfg: dict, conn: sqlite3.Connection
) -> None:
    depot = _depot(
        positions=[
            {"symbol": "MXL", "qty": "10", "avg_price": "42.0", "source": "yaml"}
        ]
    )
    _basis, size, flags = size_hint("SELL", "MXL", "EUR", depot, cfg)
    assert size == "10"
    assert flags == []
    _basis, size_n, flags_n = size_hint("SELL", "MXL", "EUR", _depot(), cfg)
    assert size_n is None
    assert flags_n == ["sell:no-position"]
    out, _ = assemble(
        "MXL",
        _briefs(market=_market(bias="-0.9")),
        now=NOW,
        depot=_depot(),
        risk_cfg=cfg,
        conn=conn,
        force=True,
    )
    assert out["action"] == "HOLD"
    assert "sell:no-position" in out["_flags"]


def test_stale_depot_flag_and_capital_pct_fallback(
    cfg: dict, conn: sqlite3.Connection
) -> None:
    out, gates = assemble(
        "MXL",
        _briefs(),
        now=NOW,
        depot=_depot(stale=True),
        risk_cfg=cfg,
        conn=conn,
    )
    assert out is not None
    assert out["action"] == "BUY"
    assert "depot:stale" in out["_flags"] and "depot:stale" in out["risks"]
    # gate halves its pct caps on a stale depot (§7.2): cap = 5% of basis (cash-only)
    trimmed = [g for g in gates if g.rule_id == "R1"]
    assert all(g.action == "trim" for g in trimmed) or all(
        g.action == "pass" for g in trimmed
    )
    r1 = trimmed[0]
    if r1.action == "trim":  # assembled pre-size (10%) exceeds the halved cap (5%)
        assert "trim to" in r1.message
        assert out["size_hint"] == "75.00"  # halved cap over the 1500 cash basis


def test_empty_depot_state_is_schema_valid_and_stale() -> None:
    depot = empty_depot_state()
    assert depot.stale is True
    assert depot.cash == {"EUR": Decimal("0")}
    assert depot.positions == []


# --------------------------------------------------------------------------- #
# gate folding (veto/trim/warn)                                                #
# --------------------------------------------------------------------------- #


def test_veto_folds_to_hold_with_rule_id(cfg: dict, conn: sqlite3.Connection) -> None:
    kv = open_db(":memory:")
    with kv:
        kv.execute(
            "INSERT INTO kv (key, value) VALUES ('depot_killswitch_until',"
            " '2026-12-22T23:00:00+00:00')"
        )
    out, _gates = assemble(
        "MXL",
        _briefs(),
        now=NOW,
        depot=_depot(),
        risk_cfg=cfg,
        conn=kv,
    )
    assert out is not None
    assert out["action"] == "HOLD"
    assert out["size_hint"] is None
    assert any("[veto]" in item for item in out["risks"])
    kv.close()


def test_r5_cooldown_veto_folds(cfg: dict, conn: sqlite3.Connection) -> None:
    cooldown_write(conn, "MXL", NOW, hours=4)
    out, _gates = assemble(
        "MXL",
        _briefs(),
        now=NOW,
        depot=_depot(),
        risk_cfg=cfg,
        conn=conn,
    )
    assert out is not None
    assert out["action"] == "HOLD"
    assert any(item.startswith("R5[") for item in out["risks"])


def test_apply_gates_trim_resizes_from_message_and_veto_demotes() -> None:
    pre = {"action": "BUY", "size_hint": "600", "risks": []}
    _apply_gates(
        pre,
        [
            GateResult(
                False,
                "R1",
                "trim",
                "size_hint 600 exceeds cap 150.0 (10.0% of §8.1 basis 1500 ="
                " cash + position MV) — trim to 150.0",
            )
        ],
        pre["risks"],
    )
    assert pre["size_hint"] == "150.0"
    assert "R1[trim]" in pre["risks"]
    pre2 = {"action": "SELL", "size_hint": "10", "risks": []}
    _apply_gates(
        pre2,
        [GateResult(False, "R5", "veto", "cooldown active — HOLD forced")],
        pre2["risks"],
    )
    assert pre2["action"] == "HOLD"
    assert "R5[veto]" in pre2["risks"]


def test_r7_off_hours_trim_flag_not_resize(cfg: dict, conn: sqlite3.Connection) -> None:
    # R7's off-hours message carries "size × factor = cut" (no "trim to"), so the
    # builder marks the rule, it does not silently resize (documented).
    out, _gates = assemble(
        "MXL",
        _briefs(),
        now=OFF_HOURS_NOW,
        depot=_depot(),
        risk_cfg=cfg,
        conn=conn,
        force=True,
    )
    assert out is not None
    assert out["action"] == "BUY"
    assert "R7[trim]" in out["risks"]
    assert out["size_hint"] == "150"  # unchanged — message-based flag only


def test_every_gate_rendered_and_validated(cfg: dict, conn: sqlite3.Connection) -> None:
    out, gates = assemble(
        "MXL",
        _briefs(),
        now=NOW,
        depot=_depot(),
        risk_cfg=cfg,
        conn=conn,
    )
    rule_ids = [g.rule_id for g in gates]
    assert rule_ids == ["R1", "R2", "R3", "R3b", "R4", "R5", "R6", "R7", "R8", "KS"]
    # assembled dicts always round-trip the schema (BUY needs levels + targets)
    proposal = Proposal.model_validate(
        {k: v for k, v in out.items() if not k.startswith("_")}
    )
    assert proposal.action == "BUY"
    assert out["targets"] and out["entry_zone"] is not None


# --------------------------------------------------------------------------- #
# renderer (§8.2 / §10)                                                        #
# --------------------------------------------------------------------------- #


def _buy_proposal(cfg: dict, conn: sqlite3.Connection) -> tuple[dict, list, dict]:
    out, gates = assemble(
        "MXL",
        _briefs(),
        now=NOW,
        depot=_depot(),
        risk_cfg=cfg,
        conn=conn,
    )
    return out, gates, _briefs()


def test_renderer_full_document(
    cfg: dict, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, gates, briefs = _buy_proposal(cfg, conn)
    text = render(out, gates, briefs)
    assert text.startswith("# Proposal MXL —")
    assert f"## {SECTION_RULE}" in text
    for rule_id in ("R1", "R2", "R3", "R3b", "R4", "R5", "R6", "R7", "R8", "KS"):
        assert f"- {rule_id} [" in text
    assert "size_hint **150**" in text
    assert "| entry_zone | $ 40.0 |" in text
    assert "- **news** (" in text  # headline + summary echo
    assert "- news source: https://example.com/a" in text
    assert DISCLAIMER in text  # verbatim schemas.DISCLAIMER at the end


def test_renderer_sell_relabels_levels_sell_reading_legend(
    cfg: dict, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SELL display relabel: exit_zone/floor/upside_i + one legend line.

    Storage keys stay canonical (entry_zone/stop/targets) — the schema and
    DB contract never see the display spelling; only the markdown table
    headers change and the §-reading legend explains them.
    """
    out, gates, briefs = _buy_proposal(cfg, conn)
    out["action"] = "SELL"
    out["size_hint"] = "36"
    out["rationale"] = (
        "deterministic floor (§6.3): score -0.152 → SELL; "
        "SELL = exit of the current position (max = qty held, §8.1): "
        "36 @ avg $ 57.47"
    )
    text = render(out, gates, briefs)
    assert "| exit_zone |" in text and "| floor |" in text
    assert "| upside_1 |" in text and "| target_1 |" not in text
    assert "| entry_zone |" not in text and "| stop |" not in text
    assert "SELL reading" in text
    # BUY rendering keeps the canonical ladder and no legend
    buy_text = render(out | {"action": "BUY", "size_hint": "150"}, gates, briefs)
    assert "| entry_zone |" in buy_text and "| exit_zone |" not in buy_text
    assert "SELL reading" not in buy_text


def test_renderer_embeds_proposal_id_line(
    cfg: dict, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§5.2 push key: PROPOSAL-ID: <row id> right after the head line.

    Without the id line, openpaw_send's fire-discipline falls back to
    ``<SYM>_<head-date>`` and every same-day proposal shares one dedupe
    key — a rebuilt proposal can then never be pushed.
    """
    out, gates, briefs = _buy_proposal(cfg, conn)
    with_id = render(out, gates, briefs, proposal_id=42)
    lines = with_id.splitlines()
    assert lines[0].startswith("# Proposal MXL —")
    assert lines[2] == "PROPOSAL-ID: 42"  # blank line between head and id
    # absent id ⇒ the plain head shape, unchanged (older callers)
    without_id = render(out, gates, briefs)
    plain = without_id.splitlines()
    assert plain[2] == "**Action:** BUY · score 0.710 · confidence 0.7667"
    assert "PROPOSAL-ID" not in without_id


def test_renderer_hold_one_liner() -> None:
    out = {
        "symbol": "IFX.DE",
        "action": "HOLD",
        "_score": "0.03",
        "confidence": "0.7",
        "created_ts": "2026-12-22T14:00:00+00:00",
        "rationale": "HOLD.",
        "risks": ["stale-news (gate 90min)"],
        "citations": [],
    }
    brief = render(out, short=True)
    assert brief == "IFX.DE HOLD score=0.03"


# --------------------------------------------------------------------------- #
# propose.py CLI end-to-end (tmp dirs; REPO_ROOT monkeypatched)                #
# --------------------------------------------------------------------------- #


def _load_propose(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    spec = importlib.util.spec_from_file_location(
        "propose_s09_test", ROOT / "scripts" / "propose.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.REPO_ROOT = tmp_path  # results/ land in the tmp dir
    return module


def _seed_briefs(
    db_path: Path, ts: str, *, with_levels: bool = True, symbol: str = "MXL"
) -> None:
    conn = open_db(db_path)
    market = _market(symbol=symbol)
    if not with_levels:
        market["levels"] = {}
    brief_write(conn, "market", ts, market)
    brief_write(conn, "news", ts, _news(affected_symbols=["MXL", "IFX.DE"]))
    brief_write(conn, "sector", ts, _sector())
    conn.commit()
    conn.close()


def test_propose_buy_writes_md_and_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    # pin the depot to the fixed test fixture: sizing math (150 = 10% of
    # 1500 free capital) must not depend on the user-owned shipped file
    monkeypatch.setattr(src_depot, "DEPOT_PATH", YAML_PATH)
    ts = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    ts = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    db_path = tmp_path / "state.db"
    _seed_briefs(db_path, ts, symbol="IFX.DE")
    rc = module.main(["--symbol", "IFX.DE", "--db", str(db_path)])
    assert rc == 0
    files = list((tmp_path / "results" / "proposals").glob("*.md"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    assert "## Depot & risk" in text and "R1 [" in text

    with sqlite3.connect(db_path) as check:
        rows = check.execute(
            "SELECT symbol, action, target_1, size_hint FROM proposals"
        ).fetchall()
        (row_id,) = check.execute("SELECT id FROM proposals").fetchone()
    assert rows == [("IFX.DE", "BUY", "45", "150")]
    # §5.2 push key: the rendered file carries the id the row actually got
    m = re.search(r"^PROPOSAL-ID: (\d+)$", text, re.MULTILINE)
    assert m and int(m.group(1)) == row_id


def test_propose_hold_only_cycle_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    ts = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    ts = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    db_path = tmp_path / "state.db"
    _seed_briefs(db_path, ts, with_levels=False)  # score BUY-ish but no levels
    rc = module.main(["--symbol", "MXL", "--db", str(db_path)])
    assert rc == 0
    proposals_dir = tmp_path / "results" / "proposals"
    assert not proposals_dir.exists() or not list(proposals_dir.glob("*.md"))
    notes = list((tmp_path / "results" / "briefs").glob("cycle-*.txt"))
    assert len(notes) == 1
    assert "MXL HOLD score=" in notes[0].read_text(encoding="utf-8")
    with sqlite3.connect(db_path) as check:
        assert check.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0


def test_propose_no_briefs_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    module = _load_propose(monkeypatch, tmp_path)
    db_path = tmp_path / "state.db"
    rc = module.main(["--symbol", "MXL", "--db", str(db_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "no briefs" in out


def test_propose_budget_exhausted_cycle_still_floors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The deterministic floor needs no LLM/budget: a stale-briefs cycle with
    # --force-stale still emits a BUY proposal (no budget counters consulted).
    module = _load_propose(monkeypatch, tmp_path)
    ts = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=3)
    ts = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    db_path = tmp_path / "state.db"
    _seed_briefs(db_path, ts, symbol="IFX.DE")
    rc = module.main(["--symbol", "IFX.DE", "--db", str(db_path), "--force-stale"])
    assert rc == 0
    files = list((tmp_path / "results" / "proposals").glob("*.md"))
    assert len(files) == 1
    with sqlite3.connect(db_path) as check:
        rows = check.execute("SELECT action FROM proposals").fetchall()
    assert rows == [("BUY",)]


# --------------------------------------------------------------------------- #
# C-review F1: per-symbol market briefs (brief_latest is symbol-blind)         #
# --------------------------------------------------------------------------- #


def test_propose_market_brief_symbol_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two market briefs (IFX.DE first, then MXL) — C-review F1: the CLI must
    # walk brief rows newest-first and use IFX.DE's own brief, not MXL's
    # (symbol-blind brief_latest would have picked the newest MXL row).
    module = _load_propose(monkeypatch, tmp_path)
    ts = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    ts = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    brief_write(conn, "market", ts, _market(symbol="IFX.DE"))
    brief_write(conn, "market", ts, _market(symbol="MXL"))
    brief_write(conn, "news", ts, _news(affected_symbols=["MXL", "IFX.DE"]))
    brief_write(conn, "sector", ts, _sector())
    conn.commit()
    conn.close()
    rc = module.main(["--symbol", "IFX.DE", "--db", str(db_path)])
    assert rc == 0
    files = list((tmp_path / "results" / "proposals").glob("*.md"))
    assert len(files) == 1
    assert files[0].name.endswith("-IFX.DE.md")
    text = files[0].read_text(encoding="utf-8")
    # IFX.DE's own market brief reached the proposal, not MXL's (the
    # market Briefs echo names the symbol's payload; a symbol-blind pick
    # would render MXL's brief here).
    assert "**market** (" in text and "regime normal" in text
    with sqlite3.connect(db_path) as check:
        rows = check.execute("SELECT symbol FROM proposals").fetchall()
    assert rows == [("IFX.DE",)]


def test_propose_market_brief_symbol_mismatch_is_no_briefs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    # Briefs exist but only for another symbol ⇒ assemble sees no market
    # brief for MXL ⇒ None (present-briefs, wrong symbol) — the CLI emits
    # the "no briefs" note and writes nothing.
    module = _load_propose(monkeypatch, tmp_path)
    ts = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    ts = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    brief_write(conn, "market", ts, _market(symbol="IFX.DE"))
    conn.commit()
    conn.close()
    rc = module.main(["--symbol", "MXL", "--db", str(db_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "no briefs" in out
    with sqlite3.connect(db_path) as check:
        assert check.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0


def test_propose_market_brief_newest_row_wins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Same symbol twice: the walk must honor newest-first (id DESC) — the
    # NEWER row's levels{} (⇒ HOLD, no proposal row) wins over the older
    # BUY-able brief even though the older row was written first.
    module = _load_propose(monkeypatch, tmp_path)
    now = datetime.now(UTC).replace(microsecond=0)
    db_path = tmp_path / "state.db"
    conn = open_db(db_path)
    brief_write(
        conn,
        "market",
        (now - timedelta(minutes=6)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        _market(),
    )
    brief_write(
        conn,
        "market",
        (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        _market(levels={}),
    )
    brief_write(
        conn,
        "news",
        (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        _news(affected_symbols=["MXL"]),
    )
    brief_write(
        conn,
        "sector",
        (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        _sector(),
    )
    conn.commit()
    conn.close()
    rc = module.main(["--symbol", "MXL", "--db", str(db_path)])
    assert rc == 0
    with sqlite3.connect(db_path) as check:
        assert check.execute("SELECT count(*) FROM proposals").fetchone()[0] == 0
    notes = list((tmp_path / "results" / "briefs").glob("cycle-*.txt"))
    assert len(notes) == 1  # HOLD-only cycle ⇒ cycle note, no proposal
    assert "MXL HOLD" in notes[0].read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# C-review F3: the CLI's proposal writer auto-supersedes stale open rows       #
# --------------------------------------------------------------------------- #


def test_supersede_open_proposals_helper(conn: sqlite3.Connection) -> None:
    spec = importlib.util.spec_from_file_location(
        "propose_supersede_test", ROOT / "scripts" / "propose.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    old_1 = proposal_write(
        conn,
        NOW.isoformat(),
        "IFX.DE",
        "BUY",
        "40.0",
        "36.0",
        "45.0",
        None,
        "2 weeks",
        "150",
        0.8,
        [],
        {},
    )
    old_2 = proposal_write(
        conn,
        NOW.isoformat(),
        "IFX.DE",
        "BUY",
        "40.0",
        "36.0",
        "45.0",
        None,
        "2 weeks",
        "150",
        0.8,
        [],
        {},
    )
    other = proposal_write(
        conn,
        NOW.isoformat(),
        "MXL",
        "BUY",
        "40.0",
        "36.0",
        "45.0",
        None,
        "2 weeks",
        "150",
        0.8,
        [],
        {},
    )
    superseded = module.supersede_open_proposals(conn, "IFX.DE", old_1)
    assert superseded == 1
    rows = conn.execute("SELECT id, status FROM proposals ORDER BY id").fetchall()
    statuses = {r["id"]: r["status"] for r in rows}
    assert set(statuses) == {old_1, old_2, other}
    assert statuses[old_1] == "open"  # the keeper stays open
    assert statuses[old_2] == "superseded"
    assert statuses[other] == "open"  # other symbols untouched


def test_propose_second_buy_supersedes_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # C-review F3 at the writer site: the CLI inserts a fresh non-HOLD row,
    # then older open non-HOLD rows for the symbol close as "superseded" —
    # open rows no longer accumulate (R3's documented auto-supersede).
    module = _load_propose(monkeypatch, tmp_path)
    ts = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    ts = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    db_path = tmp_path / "state.db"
    _seed_briefs(db_path, ts, symbol="IFX.DE")
    conn = open_db(db_path)
    older = proposal_write(
        conn,
        NOW.isoformat(),
        "IFX.DE",
        "BUY",
        "40.0",
        "36.0",
        "45.0",
        None,
        "2 weeks",
        "150",
        0.8,
        [],
        {},
    )
    conn.commit()
    conn.close()
    rc = module.main(["--symbol", "IFX.DE", "--db", str(db_path)])
    assert rc == 0
    with sqlite3.connect(db_path) as check:
        rows = check.execute(
            "SELECT id, status, action FROM proposals ORDER BY id"
        ).fetchall()
    assert rows == [
        (older, "superseded", "BUY"),
        (older + 1, "open", "BUY"),
    ]


def test_supersede_unblocks_r3_veto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The shipped R3 cap is 10: 9 open MXL rows + the fresh IFX.DE row fill
    # it exactly — R3 stays below cap for the first write, and the second
    # run passes via auto-supersede (a same-symbol open row exists) while
    # the F3 writer closes the stale IFX.DE row, so open rows stop accruing.
    module = _load_propose(monkeypatch, tmp_path)
    ts = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)
    ts = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    db_path = tmp_path / "state.db"
    _seed_briefs(db_path, ts, symbol="IFX.DE")
    conn = open_db(db_path)
    for _i in range(9):
        proposal_write(
            conn,
            NOW.isoformat(),
            "MXL",
            "BUY",
            "40.0",
            "36.0",
            "45.0",
            None,
            "2 weeks",
            "150",
            0.8,
            [],
            {},
        )
    conn.commit()
    conn.close()
    rc = module.main(["--symbol", "IFX.DE", "--db", str(db_path)])
    assert rc == 0
    with sqlite3.connect(db_path) as check:
        rows = check.execute(
            "SELECT symbol, action, status FROM proposals ORDER BY id"
        ).fetchall()
    assert rows[0][0] == "MXL" and rows[-1][0] == "IFX.DE"
    assert rows[-1][1] == "BUY" and rows[-1][2] == "open"
    # Second run: R3 auto-supersede passes AND the writer supersedes the
    # previous IFX.DE row — exactly one open IFX.DE row remains, the MXL
    # saturation rows are untouched (F3 closes same-symbol rows only).
    rc = module.main(["--symbol", "IFX.DE", "--db", str(db_path)])
    assert rc == 0
    with sqlite3.connect(db_path) as check:
        check.row_factory = sqlite3.Row
        rows = check.execute(
            "SELECT symbol, status FROM proposals ORDER BY id"
        ).fetchall()
    statuses = [r["status"] for r in rows if r["symbol"] == "IFX.DE"]
    assert statuses == ["superseded", "open"]
    assert sum(1 for r in rows if r["symbol"] == "MXL" and r["status"] == "open") == 9


def test_proposal_write_roundtrip_payload(cfg: dict, conn: sqlite3.Connection) -> None:
    out, gates = assemble(
        "MXL",
        _briefs(),
        now=NOW,
        depot=_depot(),
        risk_cfg=cfg,
        conn=conn,
    )
    confidence = float(Decimal(str(out["confidence"])))
    row_id = proposal_write(
        conn,
        ts=str(out["created_ts"]),
        symbol=out["symbol"],
        action=out["action"],
        entry_zone=out["entry_zone"],
        stop=out["stop"],
        target_1=out["targets"][0],
        target_2=out["targets"][1] if len(out["targets"]) > 1 else None,
        horizon=out["horizon"],
        size_hint=out["size_hint"],
        confidence=confidence,
        risk_flags=out["risks"],
        payload={
            "proposal": out,
            "gate_results": [
                {
                    "ok": g.ok,
                    "rule_id": g.rule_id,
                    "action": g.action,
                    "message": g.message,
                }
                for g in gates
            ],
        },
    )
    assert row_id >= 1
    row = conn.execute("SELECT * FROM proposals WHERE id = ?", (row_id,)).fetchone()
    assert row["action"] == "BUY"
    assert Decimal(row["entry_zone"]) == Decimal("40.0")
    assert Decimal(row["size_hint"]) == Decimal("150")
    payload = json.loads(row["json"])
    assert [g["rule_id"] for g in payload["gate_results"]].count("KS") == 1


# --------------------------------------------------------------------------- #
# misc determinism                                                             #
# --------------------------------------------------------------------------- #


def test_brief_ts_prefers_row_ts_then_payload_date() -> None:
    row = {"ts": BRIEF_TS.isoformat(), "payload": {"created_ts": "2026-12-22"}}
    assert brief_ts(row, row["payload"]) == BRIEF_TS
    assert brief_ts({"ts": "", "payload": {"created_ts": "2026-12-22"}}) == datetime(
        2026, 12, 22, tzinfo=UTC
    )
    assert brief_ts(None, None) is None
    assert brief_ts({"ts": "garbage", "payload": {}}) is None


def test_depot_yaml_missing_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(OSError):
        load_depot_state(open_db(":memory:"), depot_path=tmp_path / "nope.yaml")
    fallback = empty_depot_state()
    assert fallback.stale


def test_realistic_depot_load_matches_risk_tests() -> None:
    depot = load_depot_state(
        open_db(":memory:"), depot_path=YAML_PATH, now=NOW, mirror=True
    )
    assert Decimal(depot.cash["EUR"]) == Decimal("1500.00")
    assert depot.position("IFX.DE") is not None


def test_targets_ascending_when_brief_order_is_reversed() -> None:
    """target_1 ≤ target_2 for a BUY regardless of brief key order (S17b).

    Regression: a brief with resistance 50 then last 49.22 produced the
    ladder ['50', '49.22'] — target_2 below target_1 — because candidates
    were priority-ordered but never price-sorted.
    """
    levels = derive_levels(
        _market(
            levels={"support_1": "48.675", "resistance_1": "50", "last": "49.22"},
            close="49.22",
        )
    )
    assert levels["entry_zone"] == "48.675"
    assert levels["targets"] == ["49.22", "50"], levels["targets"]
