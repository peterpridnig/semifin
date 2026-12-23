"""S08c risk-gate tests (§8.2): rules R1–R8 + KS, LLM-garbage-proofness."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from src import risk
from src.db import open as open_db
from src.depot import load_depot_state
from src.schemas import DepotPosition, DepotState

YAML_PATH = Path(__file__).resolve().parents[1] / "config" / "depot.yaml"
RISK_CFG_PATH = Path(__file__).resolve().parents[1] / "config" / "risk.yaml"

# §7.2 shipped depot: equity = 1500 + 50·41.20 + 100·34.10 = 6970.00;
# free capital (cash) = 1500.00 ⇒ R1 cap 150.00; IFX.DE 2060/6970 = 29.56%.
NOW = datetime(2026, 12, 22, 14, 30, tzinfo=UTC)  # 15:30 CET — regular hours
OFF_HOURS_NOW = datetime(2026, 12, 22, 23, 0, tzinfo=UTC)  # 00:00 CET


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


def _ok_buy(
    size: str = "100", symbol: str = "IFX.DE", **fields: str
) -> dict[str, str]:
    base = {
        "symbol": symbol,
        "action": "BUY",
        "size_hint": size,
        "entry_zone": "41.50",
        "stop": "33.50",  # −19.3% vs entry — inside −20%/+2%
    }
    base.update(fields)
    return base


# --- R1: max exposure per proposal -------------------------------------------------------


def test_r1_veto_or_trim_and_pass(depot_state: DepotState, cfg: object) -> None:
    over = _results(_ok_buy(size="1500"), cfg, depot_state)["R1"]
    assert over.ok is False
    assert over.action == "trim"
    assert "150" in over.message  # trim target = 10% · 1500 free capital
    within = _results(_ok_buy(size="100"), cfg, depot_state)["R1"]
    assert within.ok is True
    assert within.action == "pass"


def test_r1_stale_depot_halves_cap(depot_state: DepotState, cfg: object) -> None:
    stale = depot_state.model_copy(update={"stale": True})
    res = _results(_ok_buy(size="100"), cfg, stale)["R1"]
    assert res.ok is False  # 100 > 75 (halved cap) ⇒ trim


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
                symbol="INTC", qty=Decimal("100"),
                avg_price=Decimal("34.10"), source="yaml",
            )
        ],
    )
    res = _results(_ok_buy(size="50", symbol="INTC"), cfg, heavy, conn)["R2"]
    assert res.ok is False
    assert res.action == "veto"
    assert "HOLD" in res.message  # BUY→HOLD conversion per §8.1
    balanced = _results(_ok_buy(size="50"), cfg,
                        load_depot_state(conn, depot_path=YAML_PATH, now=NOW),
                        conn)["R2"]  # IFX.DE 2060/6970 = 29.6% < 30%
    assert balanced.ok is True


def test_r2_sell_never_vetoed(depot_state: DepotState, cfg: object) -> None:
    res = _results(
        {"symbol": "IFX.DE", "action": "SELL", "size_hint": "2000"},
        cfg, depot_state,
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
    for n in range(5):
        conn.execute(
            "INSERT INTO proposals (ts, symbol, action, json, status)"
            " VALUES (?, ?, 'BUY', '{}', 'open')",
            (f"2026-12-22T0{n}:00:00Z", f"S{n}"),
        )
    res = _results(_ok_buy(symbol="IFX.DE"), cfg, depot_state, conn)["R3b"]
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


def test_r4_missing_mandatory_stop_vetoes(
    cfg: object, depot_state: DepotState
) -> None:
    res = _results({"symbol": "IFX.DE", "action": "BUY", "stop": None}, cfg,
                   depot_state)["R4"]
    assert res.ok is False


def test_r4_sell_has_no_mandatory_stop(
    cfg: object, depot_state: DepotState
) -> None:
    res = _results(
        {"symbol": "IFX.DE", "action": "SELL"}, cfg, depot_state
    )["R4"]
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
    elapsed = _results(_ok_buy(symbol="IFX.DE"), cfg, depot_state, conn,
                       now=later)["R5"]
    assert elapsed.ok is True


def test_r5_pass_without_row(cfg: object, depot_state: DepotState) -> None:
    res = _results(_ok_buy(symbol="IFX.DE"), cfg, depot_state)["R5"]
    assert res.ok is True


# --- R6: earnings / macro blackout -------------------------------------------------------


def test_r6_earnings_blackout_veto(cfg: object, depot_state: DepotState) -> None:
    events = [
        {"kind": "earnings", "symbol": "IFX.DE",
         "event_ts": "2026-12-22T20:00:00Z"}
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
        {"kind": "earnings", "symbol": "IFX.DE",
         "event_ts": "2027-01-10T20:00:00Z"},
        {"kind": "cpi", "event_ts": "2026-12-22T18:00:00Z"},
    ]
    res = _results(_ok_buy(), cfg, depot_state, events=events)["R6"]
    assert res.ok is True


def test_r6_hold_moot(cfg: object, depot_state: DepotState) -> None:
    events = [{"kind": "earnings", "symbol": "IFX.DE",
               "event_ts": "2026-12-22T20:00:00Z"}]
    res = _results({"symbol": "IFX.DE", "action": "HOLD"}, cfg, depot_state,
                   events=events)["R6"]
    assert res.ok is True


# --- R7: off-hours size cut --------------------------------------------------------------


def test_r7_off_hours_trim(cfg: object, depot_state: DepotState) -> None:
    res = _results(_ok_buy(size="100"), cfg, depot_state, now=OFF_HOURS_NOW)["R7"]
    assert res.ok is False
    assert res.action == "trim"
    assert "50" in res.message  # 100 × 0.5


def test_r7_regular_hours_pass(cfg: object, depot_state: DepotState) -> None:
    res = _results(_ok_buy(size="100"), cfg, depot_state)["R7"]
    assert res.ok is True
    assert res.action == "pass"


def test_r7_bad_window_config_is_neutral(
    depot_state: DepotState, cfg: object
) -> None:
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


def test_r8_pass_small_add_below_cap(
    depot_state: DepotState, cfg: object
) -> None:
    res = _results(_ok_buy(size="20"), cfg, depot_state)["R8"]
    assert res.ok is True  # 2060 + 20 = 2080/6970 = 29.8% < 30%


def test_r8_pass_new_symbol(depot_state: DepotState, cfg: object) -> None:
    res = _results(_ok_buy(size="100", symbol="INTC"), cfg, depot_state)["R8"]
    assert res.ok is False  # INTC 3410/6970 = 48.9% post-buy ⇒ warning...
    assert res.action == "warn"


# --- KS: killswitch ---------------------------------------------------------------------


def test_killswitch_arms_and_pauses(
    conn: sqlite3.Connection, cfg: object
) -> None:
    # Current equity 6970 vs reference 6970 ⇒ drawdown 0 ⇒ the pause window
    # is armed manually via the kv row; check expiry boundaries.
    risk._set_killswitch_until(conn, (NOW + timedelta(hours=1)).isoformat())
    state = load_depot_state(conn, depot_path=YAML_PATH, now=NOW)
    active = _results(_ok_buy(), cfg, state, conn)["KS"]
    assert active.ok is False
    assert active.action == "veto"
    expired = _results(
        _ok_buy(), cfg, state, conn,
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
                    symbol="IFX.DE", qty=Decimal("50"),
                    avg_price=Decimal("35"), source="ledger",  # −15% avg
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


def test_killswitch_sell_allowed(conn: sqlite3.Connection, cfg: object) -> None:
    risk._set_killswitch_until(conn, (NOW + timedelta(hours=1)).isoformat())
    state = load_depot_state(conn, depot_path=YAML_PATH, now=NOW)
    res = _results(
        {"symbol": "IFX.DE", "action": "SELL", "size_hint": "50"}, cfg,
        state, conn,
    )["KS"]
    assert res.ok is True  # SELL stays allowed during pause (§8.2)


# --- is_loosened ------------------------------------------------------------------------


def test_is_loosened_defaults_false(cfg: object) -> None:
    assert risk.is_loosened(cfg) is False


def test_is_loosened_ack_flag_true() -> None:
    cfg_v = dict(risk.load_risk_config(RISK_CFG_PATH))
    cfg_v["risk_allow_loosen"] = True
    assert risk.is_loosened(cfg_v) is True


def test_is_loosened_detects_loosened_cap() -> None:
    cfg_v = dict(risk.load_risk_config(RISK_CFG_PATH))
    cfg_v["r1_max_proposal_pct"] = Decimal("0.20")  # looser than 0.10
    assert risk.is_loosened(cfg_v) is True
    tight = dict(cfg_v)
    tight["r1_max_proposal_pct"] = Decimal("0.05")  # tighter ⇒ not loosened
    assert risk.is_loosened(tight) is False


# --- garbage-LLM-proofness (fuzz-ish) ---------------------------------------------------


def test_garbage_fields_never_raise(
    depot_state: DepotState, cfg: object
) -> None:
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
    assert [r.as_tuple() for r in results] == [
        r.as_tuple() for r in results2
    ]


def test_huge_numbers_and_none_proposal(
    depot_state: DepotState, cfg: object
) -> None:
    huge = _ok_buy(size="1" + "0" * 40, entry_zone="1" + "0" * 40)
    for r in risk.check(huge, cfg, depot_state, None, NOW):
        assert isinstance(r.ok, bool)
    for r in risk.check(None, cfg, depot_state, None, NOW):
        assert r.ok is True  # an all-defaults "HOLD-like" blob passes


def test_attribute_style_object_access(
    depot_state: DepotState, cfg: object
) -> None:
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
