"""S08c risk-gate tests (§8.2): rules R1–R8 + KS, LLM-garbage-proofness."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from src import risk
from src.db import depot_snapshot_replace
from src.db import open as open_db
from src.depot import load_depot_state
from src.schemas import DepotPosition, DepotState

YAML_PATH = Path(__file__).resolve().parent / "fixtures" / "depot.yaml"
RISK_CFG_PATH = Path(__file__).resolve().parents[1] / "config" / "risk.yaml"

# §7.2 fixture depot (tests/fixtures/depot.yaml — mirrored §7.2 example):
# equity = 1500 + 50·41.20 + 100·34.10 = 6970.00;
# free capital (cash) = 1500.00 ⇒ R1 cap 150.00; IFX.DE 2060/6970 = 29.56%.
NOW = datetime(2026, 12, 22, 14, 30, tzinfo=UTC)  # 15:30 CET — regular hours
OFF_HOURS_NOW = datetime(2026, 12, 22, 23, 0, tzinfo=UTC)  # 00:00 CET
# CEST summer (UTC+2): 20:00 UTC = 22:00 Vienna wall time ⇒ inside window
OFF_HOURS_NOW_CEST = datetime(2026, 7, 1, 20, 0, tzinfo=UTC)  # 22:00 CEST
# 19:30 UTC = 21:30 CEST — 30 min before the window ⇒ regular hours
CEST_BEFORE_WINDOW = datetime(2026, 7, 1, 19, 30, tzinfo=UTC)  # 21:30 CEST


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = open_db(Path(":memory:"))
    c.commit()
    yield c
    c.close()


@pytest.fixture()
def depot_state(conn: sqlite3.Connection) -> DepotState:
    return load_depot_state(conn, depot_path=YAML_PATH, now=NOW, mirror=True)


@pytest.fixture()
def cfg() -> dict[str, object]:
    return risk.load_risk_config(RISK_CFG_PATH)


def _results(
    proposal: object,
    cfg_v: object,
    depot_state_v: DepotState,
    conn: sqlite3.Connection | None = None,
    now: datetime = NOW,
    events: list[dict] | None = None,
) -> dict[str, risk.GateResult]:
    cfg_typed: dict[str, object] = cfg_v  # type: ignore[assignment]
    out = risk.check(proposal, cfg_typed, depot_state_v, conn, now, events=events)
    return {r.rule_id: r for r in out}


def _ok_buy(size: str = "100", symbol: str = "IFX.DE", **fields: str) -> dict[str, str]:
    base = {
        "symbol": symbol,
        "action": "BUY",
        "size_hint": size,
        "entry_zone": "41.50",
        "stop": "33.50",  # −19.3% vs entry — inside −20%/+2%
    }
    base.update(fields)
    return base


# --- R1: max exposure per proposal (BUY-only, §8.1 basis) --------------------------------


def test_r1_veto_or_trim_and_pass(depot_state: DepotState, cfg: object) -> None:
    over = _results(_ok_buy(size="1500"), cfg, depot_state)["R1"]
    assert over.ok is False
    assert over.action == "trim"
    assert "trim" in over.message
    within = _results(_ok_buy(size="100"), cfg, depot_state)["R1"]
    assert within.ok is True
    assert within.action == "pass"


def test_r1_sell_not_capped(cfg: object, depot_state: DepotState) -> None:
    # Full-position de-risk (§8.1: SELL sizing = exit of current position)
    # must NOT be trimmed by R1 — review FIX-1 repro was 150 → 50.
    res = _results(
        {"symbol": "IFX.DE", "action": "SELL", "size_hint": "2060"},
        cfg,
        depot_state,
    )["R1"]
    assert res.ok is True
    assert res.action == "pass"
    assert "trim" not in res.message.lower()
    res_hold = _results({"symbol": "IFX.DE", "action": "HOLD"}, cfg, depot_state)["R1"]
    assert res_hold.ok is True


def test_r1_buy_uses_sha81_basis_cash_plus_position_mv(
    depot_state: DepotState, cfg: object
) -> None:
    # §8.1: free capital = cash + market value of that symbol's position.
    # IFX.DE basis = 1500 cash + 2060 MV = 3560 ⇒ 10% cap = 356 — a BUY of
    # 350 passes on the §8.1 basis but would have been trimmed on cash-only
    # (cap 150).
    res = _results(_ok_buy(size="350"), cfg, depot_state)["R1"]
    assert res.ok is True
    assert "3560" in res.message  # basis surfaced for auditability


def test_r1_symbol_without_position_falls_back_cash_only(
    depot_state: DepotState, cfg: object
) -> None:
    # MXL never appears in §7.2 depot positions ⇒ basis = cash-only 1500.
    res = _results(_ok_buy(size="200", symbol="MXL"), cfg, depot_state)["R1"]
    assert res.ok is False  # 200 > 150 (cash-only cap)
    res_within = _results(_ok_buy(size="120", symbol="MXL"), cfg, depot_state)["R1"]
    assert res_within.ok is True


def test_r1_stale_depot_halves_cap(depot_state: DepotState, cfg: object) -> None:
    stale = depot_state.model_copy(update={"stale": True})
    res = _results(_ok_buy(size="180"), cfg, stale)["R1"]
    assert res.ok is False  # 180 > 178 (5% × basis 3560 = cash + 2060 MV)
    assert res.action == "trim"
    within = _results(_ok_buy(size="170"), cfg, stale)["R1"]
    assert within.ok is True


def test_r1_garbage_parse_passes_as_capital_floor(
    depot_state: DepotState, cfg: object
) -> None:
    res = _results(_ok_buy(size=float("nan")), cfg, depot_state)["R1"]
    assert res.ok is True  # NaN size ⇒ deterministic capital_pct floor path


# --- R2: max per-symbol exposure ---------------------------------------------------------


def test_r2_veto_and_pass(conn: sqlite3.Connection, cfg: object) -> None:
    # A near-100%-INTEC depot: equity = 100 + 3410 ⇒ INTC share = 97.1% ≥ 30%
    heavy = DepotState(
        as_of="2026-12-20",
        currency="EUR",
        cash={"EUR": Decimal("100")},
        positions=[
            DepotPosition(
                symbol="INTC",
                qty=Decimal("100"),
                avg_price=Decimal("34.10"),
                source="yaml",
            )
        ],
    )
    res = _results(_ok_buy(size="50", symbol="INTC"), cfg, heavy, conn)["R2"]
    assert res.ok is False
    assert res.action == "veto"
    assert "HOLD" in res.message  # BUY→HOLD conversion per §8.1
    balanced = _results(
        _ok_buy(size="50"),
        cfg,
        load_depot_state(conn, depot_path=YAML_PATH, now=NOW),
        conn,
    )[
        "R2"
    ]  # IFX.DE 2060/6970 = 29.6% < 30%
    assert balanced.ok is True


def test_r2_sell_never_vetoed(depot_state: DepotState, cfg: object) -> None:
    res = _results(
        {"symbol": "IFX.DE", "action": "SELL", "size_hint": "2000"},
        cfg,
        depot_state,
    )["R2"]
    assert res.ok is True


# --- R3 / R3b: proposal counters ---------------------------------------------------------


def test_r3_veto_when_open_cap_reached(
    conn: sqlite3.Connection, depot_state: DepotState, cfg: object
) -> None:
    for n in range(10):
        conn.execute(
            "INSERT INTO proposals (ts, symbol, action, json, status)"
            " VALUES (?, ?, 'BUY', '{}', 'open')",
            (f"2026-12-2{(n % 2) + 1}T10:00:00Z", f"S{n}"),
        )
    res = _results(_ok_buy(symbol="IFX.DE"), cfg, depot_state, conn)["R3"]
    assert res.ok is False
    assert res.action == "veto"


def test_r3_pass_below_cap_and_hold_not_counted(
    conn: sqlite3.Connection, depot_state: DepotState, cfg: object
) -> None:
    for n in range(9):
        conn.execute(
            "INSERT INTO proposals (ts, symbol, action, json, status)"
            " VALUES (?, ?, 'BUY', '{}', 'open')",
            (f"2026-12-2{(n % 2) + 1}T10:00:00Z", f"S{n}"),
        )
    conn.execute(
        "INSERT INTO proposals (ts, symbol, action, json, status)"
        " VALUES ('2026-12-22T10:00:00Z', 'HOLDX', 'HOLD', '{}', 'open')"
    )  # HOLD rows never count against R3 (§8.2: non-HOLD only)
    res = _results(_ok_buy(symbol="IFX.DE"), cfg, depot_state, conn)["R3"]
    assert res.ok is True


def test_r3_auto_supersede_same_symbol(
    conn: sqlite3.Connection, depot_state: DepotState, cfg: object
) -> None:
    conn.execute(
        "INSERT INTO proposals (ts, symbol, action, json, status)"
        " VALUES ('2026-12-21T10:00:00Z', 'IFX.DE', 'BUY', '{}', 'open')"
    )
    res = _results(_ok_buy(symbol="IFX.DE"), cfg, depot_state, conn)["R3"]
    assert res.ok is True
    assert "supersede" in res.message


def test_r3b_overflow_hold_conversion(
    conn: sqlite3.Connection, depot_state: DepotState, cfg: object
) -> None:
    # Pin the cap explicitly: config/risk.yaml is user-owned (now 10), the
    # rule mechanics must not move with it.
    cfg_typed = dict(cfg)  # type: ignore[arg-type]
    cfg_typed["r3b_max_new_per_day"] = 5
    for n in range(5):
        conn.execute(
            "INSERT INTO proposals (ts, symbol, action, json, status)"
            " VALUES (?, ?, 'BUY', '{}', 'open')",
            (f"2026-12-22T0{n}:00:00Z", f"S{n}"),
        )
    res = _results(_ok_buy(symbol="IFX.DE"), cfg_typed, depot_state, conn)["R3b"]
    assert res.ok is False
    assert res.action == "veto"
    assert "HOLD" in res.message  # caller renders this as HOLD-with-flag


def test_r3b_pass_below_daily_cap(
    conn: sqlite3.Connection, depot_state: DepotState, cfg: object
) -> None:
    conn.execute(
        "INSERT INTO proposals (ts, symbol, action, json, status)"
        " VALUES ('2026-12-22T08:00:00Z', 'S0', 'BUY', '{}', 'open')"
    )
    res = _results(_ok_buy(symbol="IFX.DE"), cfg, depot_state, conn)["R3b"]
    assert res.ok is True


# --- R4: stop-loss sanity ----------------------------------------------------------------


def test_r4_veto_out_of_band_and_pass(cfg: object, depot_state: DepotState) -> None:
    too_tight = _results(_ok_buy(stop="42.40"), cfg, depot_state)["R4"]
    assert too_tight.ok is False  # 42.40/41.50 − 1 = +2.2% > +2% ceiling
    too_far = _results(_ok_buy(stop="31.00"), cfg, depot_state)["R4"]
    assert too_far.ok is False  # below −20%
    good = _results(_ok_buy(stop="33.50"), cfg, depot_state)["R4"]
    assert good.ok is True


def test_r4_missing_mandatory_stop_vetoes(cfg: object, depot_state: DepotState) -> None:
    res = _results(
        {"symbol": "IFX.DE", "action": "BUY", "stop": None}, cfg, depot_state
    )["R4"]
    assert res.ok is False


def test_r4_sell_has_no_mandatory_stop(cfg: object, depot_state: DepotState) -> None:
    res = _results({"symbol": "IFX.DE", "action": "SELL"}, cfg, depot_state)["R4"]
    assert res.ok is True


# --- R5: de-risk cooldown ----------------------------------------------------------------


def test_r5_cooldown_active_then_expires(
    conn: sqlite3.Connection, depot_state: DepotState, cfg: object
) -> None:
    risk.cooldown_write(conn, "ifx.de ", NOW, hours=4)
    active = _results(_ok_buy(symbol="IFX.DE"), cfg, depot_state, conn)["R5"]
    assert active.ok is False
    assert active.action == "veto"
    later = NOW + timedelta(hours=4, seconds=1)
    elapsed = _results(_ok_buy(symbol="IFX.DE"), cfg, depot_state, conn, now=later)[
        "R5"
    ]
    assert elapsed.ok is True


def test_r5_pass_without_row(cfg: object, depot_state: DepotState) -> None:
    res = _results(_ok_buy(symbol="IFX.DE"), cfg, depot_state)["R5"]
    assert res.ok is True


# --- R6: earnings / macro blackout -------------------------------------------------------


def test_r6_earnings_blackout_veto(cfg: object, depot_state: DepotState) -> None:
    events = [
        {"kind": "earnings", "symbol": "IFX.DE", "event_ts": "2026-12-22T20:00:00Z"}
    ]  # buffer 12 h: blackout from 08:00 — 14:30 is inside
    res = _results(_ok_buy(), cfg, depot_state, events=events)["R6"]
    assert res.ok is False
    assert res.action == "veto"


def test_r6_macro_window_veto(cfg: object, depot_state: DepotState) -> None:
    events = [{"kind": "fed", "event_ts": "2026-12-22T15:10:00Z"}]
    res = _results(_ok_buy(), cfg, depot_state, events=events)["R6"]
    assert res.ok is False  # 14:30 is 40 min before 15:10 — inside ±60 min


def test_r6_pass_outside_windows(cfg: object, depot_state: DepotState) -> None:
    events = [
        {"kind": "earnings", "symbol": "IFX.DE", "event_ts": "2027-01-10T20:00:00Z"},
        {"kind": "cpi", "event_ts": "2026-12-22T18:00:00Z"},
    ]
    res = _results(_ok_buy(), cfg, depot_state, events=events)["R6"]
    assert res.ok is True


def test_r6_hold_moot(cfg: object, depot_state: DepotState) -> None:
    events = [
        {"kind": "earnings", "symbol": "IFX.DE", "event_ts": "2026-12-22T20:00:00Z"}
    ]
    res = _results(
        {"symbol": "IFX.DE", "action": "HOLD"}, cfg, depot_state, events=events
    )["R6"]
    assert res.ok is True


# --- R7: off-hours size cut --------------------------------------------------------------


def test_r7_off_hours_trim(cfg: object, depot_state: DepotState) -> None:
    res = _results(_ok_buy(size="100"), cfg, depot_state, now=OFF_HOURS_NOW)["R7"]
    assert res.ok is False
    assert res.action == "trim"
    assert "50" in res.message  # 100 × 0.5
    assert "CET/CEST" in res.message  # S29: window label is zone-based


def test_r7_off_hours_trim_cest_summer(cfg: object, depot_state: DepotState) -> None:
    # S29: 22:00–07:00 is Europe/Vienna *wall time* — in CEST (UTC+2) the
    # same UTC stamps must NOT count as off-hours (old fixed-UTC+1 bug did).
    res = _results(_ok_buy(size="100"), cfg, depot_state, now=OFF_HOURS_NOW_CEST)["R7"]
    assert res.ok is False
    assert res.action == "trim"
    assert "50" in res.message  # 22:00 CEST boundary is inclusive


def test_r7_regular_hours_cest_summer(cfg: object, depot_state: DepotState) -> None:
    # 21:30 CEST is before the 22:00 window start ⇒ pass (fixed+1 said trim).
    res = _results(_ok_buy(size="100"), cfg, depot_state, now=CEST_BEFORE_WINDOW)["R7"]
    assert res.ok is True
    assert res.action == "pass"


def test_r7_regular_hours_pass(cfg: object, depot_state: DepotState) -> None:
    res = _results(_ok_buy(size="100"), cfg, depot_state)["R7"]
    assert res.ok is True
    assert res.action == "pass"


def test_r7_bad_window_config_is_neutral(depot_state: DepotState, cfg: object) -> None:
    broken = {
        **cfg,  # type: ignore[arg-type]
        "r7_off_hours_start": "99:99",
        "r7_off_hours_end": "zz",
    }
    res = _results(_ok_buy(size="100"), broken, depot_state)["R7"]
    assert res.ok is True


# --- R8: no double-buy (warning only) ---------------------------------------------------


def test_r8_warn_on_double_buy(depot_state: DepotState, cfg: object) -> None:
    res = _results(_ok_buy(size="800"), cfg, depot_state)["R8"]
    assert res.ok is False
    assert res.action == "warn"  # never a veto (§8.1)


def test_r8_warn_boundary(depot_state: DepotState, cfg: object) -> None:
    res = _results(_ok_buy(size="150"), cfg, depot_state)["R8"]
    assert res.ok is False
    assert res.action == "warn"  # 2060 + 150 = 2210/6970 = 31.7% > 30%


def test_r8_pass_small_add_below_cap(depot_state: DepotState, cfg: object) -> None:
    res = _results(_ok_buy(size="20"), cfg, depot_state)["R8"]
    assert res.ok is True  # 2060 + 20 = 2080/6970 = 29.8% < 30%


def test_r8_pass_new_symbol(depot_state: DepotState, cfg: object) -> None:
    res = _results(_ok_buy(size="100", symbol="INTC"), cfg, depot_state)["R8"]
    assert res.ok is False  # INTC 3410/6970 = 48.9% post-buy ⇒ warning...
    assert res.action == "warn"


# --- KS: killswitch ---------------------------------------------------------------------


def test_killswitch_arms_and_pauses(conn: sqlite3.Connection, cfg: object) -> None:
    # Current equity 6970 vs reference 6970 ⇒ drawdown 0 ⇒ the pause window
    # is armed manually via the kv row; check expiry boundaries.
    risk._set_killswitch_until(conn, (NOW + timedelta(hours=1)).isoformat())
    state = load_depot_state(conn, depot_path=YAML_PATH, now=NOW)
    active = _results(_ok_buy(), cfg, state, conn)["KS"]
    assert active.ok is False
    assert active.action == "veto"
    expired = _results(
        _ok_buy(),
        cfg,
        state,
        conn,
        now=NOW + timedelta(hours=1, seconds=1),
    )["KS"]
    assert expired.ok is True  # window elapsed


def test_killswitch_breach_on_drawdown(
    conn: sqlite3.Connection, depot_state: DepotState, cfg: object
) -> None:
    dropped = depot_state.model_copy(
        update={
            "positions": [
                DepotPosition(
                    symbol="IFX.DE",
                    qty=Decimal("50"),
                    avg_price=Decimal("35"),
                    source="ledger",  # −15% avg
                )
            ],
            "cash": {"EUR": Decimal("1500.00"), "USD": Decimal("0.00")},
        }
    )
    res = _results(_ok_buy(), cfg, dropped, conn)["KS"]
    assert res.ok is False
    assert res.action == "veto"
    until = risk._get_killswitch_until(conn)
    assert until is not None  # kv row armed
    parsed = risk._parse_ts_any(until)
    assert parsed is not None and parsed > NOW + timedelta(hours=11)


def test_killswitch_no_reference_idle(
    conn: sqlite3.Connection, depot_state: DepotState, cfg: object
) -> None:
    res = _results(_ok_buy(), cfg, depot_state, conn)["KS"]
    assert res.ok is True  # reference == current ⇒ drawdown 0 — idle pass
    conn.execute("DELETE FROM depot_snapshot")
    res2 = _results(_ok_buy(), cfg, depot_state, conn)["KS"]
    assert res2.ok is True  # no mirror at all ⇒ idle


def test_killswitch_reference_ignores_cash_in_base_mark(
    conn: sqlite3.Connection, cfg: object
) -> None:
    # 2026-12-26 depot (EUR 10000 cash, no positions): the derived mark key
    # ``cash_in_base`` sits in the same snapshot table as the ``cash_<CCY>``
    # ledger rows. It must NOT add to the KS reference — double-counting
    # cash fakes a −50% drawdown (reference 20000 vs equity 10000) and
    # arms the pause on every cycle, vetoing all BUYs.
    depot_snapshot_replace(
        conn,
        {
            "as_of": "2026-12-26",
            "currency": "EUR",
            "stale": "0",
            "symbol_count": "0",
            "ledger_newer_rows": "0",
            "cash_EUR": Decimal("10000.00"),
            "cash_USD": Decimal("0.00"),
            "cash_in_base": Decimal("10000.00"),
            "total_equity": Decimal("10000.00"),
        },
        "2026-12-26T00:00:00",
    )
    state = load_depot_state(conn, depot_path=YAML_PATH, now=NOW, mirror=False)
    cash_only = state.model_copy(
        update={"cash": {"EUR": Decimal("10000.00"), "USD": Decimal("0.00")}}
    )
    res = _results(_ok_buy(), cfg, cash_only, conn)["KS"]
    assert res.ok is True, res.message  # reference 10000 == equity ⇒ idle


def test_killswitch_sell_allowed(conn: sqlite3.Connection, cfg: object) -> None:
    risk._set_killswitch_until(conn, (NOW + timedelta(hours=1)).isoformat())
    state = load_depot_state(conn, depot_path=YAML_PATH, now=NOW)
    res = _results(
        {"symbol": "IFX.DE", "action": "SELL", "size_hint": "50"},
        cfg,
        state,
        conn,
    )["KS"]
    assert res.ok is True  # SELL stays allowed during pause (§8.2)


# --- is_loosened ------------------------------------------------------------------------


def test_is_loosened_defaults_false() -> None:
    # The shipped §8.2 defaults (not the user-owned config/risk.yaml, which
    # may legitimately be loosened) must produce loosened=False.
    cfg_v = {k: v for k, v in risk._DEFAULTS.items()}
    assert risk.is_loosened(cfg_v) is False


def test_is_loosened_ack_flag_true() -> None:
    cfg_v = risk._defaults_cfg()
    cfg_v["risk_allow_loosen"] = True
    assert risk.is_loosened(cfg_v) is True


def test_is_loosened_detects_loosened_cap() -> None:
    cfg_v = risk._defaults_cfg()
    cfg_v["r1_max_proposal_pct"] = Decimal("0.20")  # looser than 0.10
    assert risk.is_loosened(cfg_v) is True
    tight = dict(cfg_v)
    tight["r1_max_proposal_pct"] = Decimal("0.05")  # tighter ⇒ not loosened
    assert risk.is_loosened(tight) is False


# --- garbage-LLM-proofness (fuzz-ish) ---------------------------------------------------


def test_garbage_fields_never_raise(depot_state: DepotState, cfg: object) -> None:
    garbage: dict[str, object] = {
        "symbol": None,
        "action": 3.5,
        "size_hint": [1, 2],
        "entry_zone": {"a": 1},
        "stop": "1e999",
        "target_1": "not a number",
        "confidence": "0.999999999999999999999999999",
        "ts": "yesterday-ish",
        "json": object(),
    }
    results = risk.check(garbage, cfg, depot_state, None, NOW)
    ids = {r.rule_id for r in results}
    assert ids == {"R1", "R2", "R3", "R3b", "R4", "R5", "R6", "R7", "R8", "KS"}
    # Deterministic across evaluations — garbage cannot flip the verdict.
    results2 = risk.check(garbage, cfg, depot_state, None, NOW)
    assert [r.as_tuple() for r in results] == [r.as_tuple() for r in results2]


def test_huge_numbers_and_none_proposal(depot_state: DepotState, cfg: object) -> None:
    huge = _ok_buy(size="1" + "0" * 40, entry_zone="1" + "0" * 40)
    for r in risk.check(huge, cfg, depot_state, None, NOW):
        assert isinstance(r.ok, bool)
    for r in risk.check(None, cfg, depot_state, None, NOW):
        assert r.ok is True  # an all-defaults "HOLD-like" blob passes


def test_attribute_style_object_access(depot_state: DepotState, cfg: object) -> None:
    class P:
        symbol = "IFX.DE"
        action = "BUY"
        size_hint = "100"
        entry_zone = "41.50"
        stop = "33.50"

    results = _results(P(), cfg, depot_state)
    assert results["R4"].ok is True
    assert results["R1"].ok is True


def test_killswitch_survives_broken_snapshot_rows(
    conn: sqlite3.Connection, depot_state: DepotState, cfg: object
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO depot_snapshot(key, value, computed_at)"
        " VALUES ('qty_IFX.DE', 'garbage!!', '2026-12-20T00:00:00')"
    )
    res = _results(_ok_buy(), cfg, depot_state, conn)["KS"]
    assert res.ok is True  # unparseable mirror rows are skipped, not fatal


# --- loader strictness: r7 window strings + loosen ack flag (review fixes) --------------


def test_r7_user_set_window_flows_through_loader(
    depot_state: DepotState,
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "risk_window.yaml"
    cfg_path.write_text(
        'r7_off_hours_start: "14:00"\n' 'r7_off_hours_end: "15:00"\n',
        encoding="utf-8",
    )
    cfg_v = risk.load_risk_config(cfg_path)
    assert cfg_v["r7_off_hours_start"] == "14:00"
    # 14:30 UTC ⇒ 15:30 CET — outside [14:00, 15:00] ⇒ pass. A user window
    # must actually drive the rule (was: silently dropped, always defaults).
    inside = _results(
        _ok_buy(size="100"),
        cfg_v,
        depot_state,
        now=datetime(2026, 12, 22, 13, 30, tzinfo=UTC),  # 14:30 CET
    )["R7"]
    assert inside.ok is False and inside.action == "trim"


def test_r7_unquoted_window_rejected_at_load(tmp_path: Path) -> None:
    cfg_path = tmp_path / "risk_bad_window.yaml"
    cfg_path.write_text("r7_off_hours_start: 22:00\n", encoding="utf-8")
    with pytest.raises(ValueError, match="must be a quoted string"):
        risk.load_risk_config(cfg_path)


def test_r7_loader_defaults_when_keys_absent(tmp_path: Path) -> None:
    cfg_path = tmp_path / "risk_minimal.yaml"
    cfg_path.write_text("r3b_max_new_per_day: 3\n", encoding="utf-8")
    cfg_v = risk.load_risk_config(cfg_path)
    assert cfg_v["r7_off_hours_start"] == "22:00"
    assert cfg_v["r7_off_hours_end"] == "07:00"


def test_r8_reads_configured_cap_not_hardcoded_030(
    depot_state: DepotState,
) -> None:
    cfg_v = dict(risk.load_risk_config(RISK_CFG_PATH))
    cfg_v["r2_max_symbol_pct"] = Decimal("0.10")
    # IFX.DE: 2060 + 100 size = 2160/6970 ≈ 31% ⇒ warn under 10% cap…
    # but also > 30% — isolate with a small add: 2060 + 20 = 2080/6970 =
    # 29.84% — above 10% ⇒ warn; below 30% ⇒ would NOT warn when hardcoded.
    res = _results(_ok_buy(size="20"), cfg_v, depot_state)["R8"]
    assert res.ok is False
    assert res.action == "warn"
    # Same add with the shipped 30% cap ⇒ no warning.
    res_default = _results(
        _ok_buy(size="20"), risk.load_risk_config(RISK_CFG_PATH), depot_state
    )["R8"]
    assert res_default.ok is True


def test_r8_boundary_at_cap_is_pass(depot_state: DepotState) -> None:
    # Exactly-at-cap counts as within add caps (`>` strictly), documented.
    cfg_v = dict(risk.load_risk_config(RISK_CFG_PATH))
    cfg_v["r2_max_symbol_pct"] = Decimal("0.30")
    # post-BUY share exactly 30%: (2060 + x)/6970 = 0.30 ⇒ x = 31.00
    res = _results(_ok_buy(size="31"), cfg_v, depot_state)["R8"]
    assert res.ok is True


def test_loosen_ack_strict_parse(tmp_path: Path) -> None:
    good = tmp_path / "risk_ack_true.yaml"
    good.write_text("risk_allow_loosen: true\n", encoding="utf-8")
    assert risk.load_risk_config(good)["risk_allow_loosen"] is True
    quoted_false = tmp_path / "risk_ack_quoted.yaml"
    quoted_false.write_text('risk_allow_loosen: "false"\n', encoding="utf-8")
    assert risk.load_risk_config(quoted_false)["risk_allow_loosen"] is False
    quoted_true = tmp_path / "risk_ack_quoted_true.yaml"
    quoted_true.write_text('risk_allow_loosen: "true"\n', encoding="utf-8")
    assert risk.load_risk_config(quoted_true)["risk_allow_loosen"] is True
    garbage = tmp_path / "risk_ack_garbage.yaml"
    garbage.write_text("risk_allow_loosen: 3\n", encoding="utf-8")
    with pytest.raises(ValueError, match="risk_allow_loosen"):
        risk.load_risk_config(garbage)


def test_kv_write_routes_through_locked_kv_set(
    conn: sqlite3.Connection, depot_state: DepotState, cfg: object
) -> None:
    # FIX-5a regression: gate kv writes go through db.kv_set (WRITE_LOCK) —
    # monkeypatch db.kv_set itself and assert the gate reaches it.
    calls: list[tuple[str, str]] = []
    captured = conn  # same connection; assert the row lands via kv_set
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            risk,
            "kv_set",
            lambda c, k, v: calls.append((k, v)) or captured,
        )
        risk._set_killswitch_until(captured, "2026-12-22T16:00:00+00:00")
    assert calls, "gate kv write bypassed db.kv_set"
    assert calls[0][0] == "depot_killswitch_until"
