"""S08c depot merge tests (§7.2): ledger-over-yaml, cash, as_of, gates."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from src import candles, depot
from src.db import open as open_db
from src.depot import (
    build_depot_state,
    load_depot_state,
    load_depot_yaml,
    mirror_snapshot,
)
from src.schemas import DepotPosition, DepotState

NOW = datetime(2026, 12, 22, 14, 30, tzinfo=UTC)
#: value-pinned test fixture — the 6970-EUR §7.2 example the math below assumes
TEST_YAML = Path(__file__).resolve().parent / "fixtures" / "depot.yaml"
#: user-owned live default (shipped values change after every broker trade)
SHIPPED_YAML = Path(__file__).resolve().parents[1] / "config" / "depot.yaml"


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = open_db(Path(":memory:"))
    c.commit()
    yield c
    c.close()


def _holding(ts: str, symbol: str, side: str, qty: str, price: str) -> dict[str, str]:
    return {
        "ts": ts,
        "symbol": symbol,
        "side": side,
        "qty": qty,
        "price": price,
        "fee": "0",
        "currency": "EUR",
        "note": "test",
    }


def _holding_insert(conn: sqlite3.Connection, row: dict[str, str]) -> None:
    # db.holding_write validates side/qty/price/fee; insert directly to keep
    # the row dict → column mapping identical to what the merge consumes.
    conn.execute(
        "INSERT INTO holdings(ts, symbol, side, qty, price, fee, currency,"
        " note) VALUES (:ts, :symbol, :side, :qty, :price, :fee, :currency,"
        " :note)",
        row,
    )


def _yaml_cfg(**overrides: object) -> object:
    """A minimal depot.yaml equivalent bypassing the shipped file."""
    raw = {
        "as_of": "2026-12-20",
        "currency": "EUR",
        # §7.2d EUR-only convention: one cash key in the account currency
        "cash": {"EUR": "1500.00"},
        "positions": [
            {"symbol": "IFX.DE", "qty": "50", "avg_price": "41.20"},
            {"symbol": "INTC", "qty": "100", "avg_price": "34.10"},
        ],
    }
    raw.update(overrides)
    return depot._DepotCfg.model_validate(raw)


def _state(
    cfg: object,
    rows: list[dict[str, str]],
    now: datetime = NOW,
) -> DepotState:
    cfg_typed: depot._DepotCfg = cfg  # type: ignore[assignment]
    return build_depot_state(cfg_typed, rows, now=now)


# --- merge precedence ---------------------------------------------------------------------


def test_ledger_overrides_yaml_per_symbol_fifo(conn: sqlite3.Connection) -> None:
    # BUY 50@40 → BUY 10@45 → SELL 10@50: qty 50, FIFO avg = (50·40)/(50) = 40
    rows = [
        _holding("2026-12-21T10:00:00Z", "IFX.DE", "BUY", "50", "40.00"),
        _holding("2026-12-21T11:00:00Z", "IFX.DE", "BUY", "10", "45.00"),
        _holding("2026-12-21T12:00:00Z", "IFX.DE", "SELL", "10", "50.00"),
    ]
    state = _state(_yaml_cfg(), rows)
    pos = state.position("IFX.DE")
    assert pos is not None
    assert pos.qty == Decimal("50")
    # FIFO: 50@40 lot + 10@45 lot, sell 10 consumes the 45 lot? No — FIFO
    # sells consume the OLDEST lot: 10 from the 50@40 lot ⇒ remaining
    # 40@40 + 10@45 ⇒ avg = (40·40 + 10·45)/50 = 41.00
    assert pos.avg_price == Decimal("41.00")
    assert pos.source == "ledger"
    other = state.position("INTC")
    assert other is not None
    assert other.qty == Decimal("100")  # no ledger coverage → yaml untouched
    assert other.avg_price == Decimal("34.10")
    assert other.source == "yaml"


def test_ledger_only_symbol_surfaced_from_merge(conn: sqlite3.Connection) -> None:
    # MXL has journalled rows but NO yaml position: build_depot_state must
    # surface it as a ledger-only position (qty/avg from FIFO) instead of
    # silently dropping it (§7.2 mirror semantics).
    rows = [
        _holding("2026-12-21T10:00:00Z", "MXL", "BUY", "60", "58.00"),
        _holding("2026-12-21T11:00:00Z", "MXL", "BUY", "20", "61.00"),
        _holding("2026-12-21T12:00:00Z", "MXL", "SELL", "20", "62.00"),
    ]
    state = _state(_yaml_cfg(), rows)
    pos = state.position("MXL")
    assert pos is not None
    assert pos.qty == Decimal("60")
    # FIFO: sell 20 consumes the oldest 60@58 lot ⇒ 40@58 + 20@61
    # ⇒ qty 60, avg = (40·58 + 20·61)/60 = 59.00
    assert pos.avg_price == Decimal("59.00")
    assert pos.source == "ledger"


def test_cash_always_from_yaml(conn: sqlite3.Connection) -> None:
    rows = [
        _holding("2026-12-19T09:00:00Z", "IFX.DE", "BUY", "10", "50.00"),
        _holding("2026-12-21T10:00:00Z", "INTC", "BUY", "10", "30.00"),
    ]
    state = _state(_yaml_cfg(), rows)
    assert state.cash == {"EUR": Decimal("1500.00")}


def test_as_of_older_of_yaml_and_ledger(conn: sqlite3.Connection) -> None:
    rows = [_holding("2026-12-21T10:00:00Z", "IFX.DE", "BUY", "50", "40.00")]
    state = _state(_yaml_cfg(), rows)  # ledger newer than yaml as_of
    assert state.as_of == "2026-12-20"
    assert state.ledger_newer_rows == 1
    rows_newer_then_older = [
        _holding("2026-12-19T10:00:00Z", "IFX.DE", "BUY", "50", "40.00")
    ]
    state2 = _state(_yaml_cfg(), rows_newer_then_older)
    assert state2.as_of == "2026-12-19"  # ledger older ⇒ as_of moves back
    assert state2.ledger_newer_rows == 0


# --- strict rejection ---------------------------------------------------------------------


def test_reject_negative_qty() -> None:
    with pytest.raises(Exception, match="qty"):
        _yaml_cfg(positions=[{"symbol": "IFX.DE", "qty": "-5", "avg_price": "41.20"}])


def test_reject_duplicate_symbol_entries() -> None:
    with pytest.raises(Exception, match="duplicate"):
        _yaml_cfg(
            positions=[
                {"symbol": "IFX.DE", "qty": "50", "avg_price": "41.20"},
                {"symbol": "ifx.de ", "qty": "10", "avg_price": "40.00"},
            ]
        )


def test_reject_float_money_everywhere() -> None:
    with pytest.raises((ValueError, TypeError)):
        _yaml_cfg(cash={"EUR": 1500.50})
    with pytest.raises((ValueError, TypeError)):
        _yaml_cfg(positions=[{"symbol": "IFX.DE", "qty": "50", "avg_price": 41.20}])


def test_reject_unknown_symbol_not_in_watchlist(tmp_path: Path) -> None:
    # loader path: write a yaml with an off-watchlist symbol and load it
    tmp = tmp_path / "depot_unknown.yaml"
    tmp.write_text(
        "as_of: 2026-12-20\n"
        "currency: EUR\n"
        "cash:\n  EUR: 1000.00\n"
        "positions:\n  - symbol: NOT_A_TICKER_XYZ\n"
        "    qty: 1\n    avg_price: 1.00\n",
        encoding="utf-8",
    )
    with pytest.raises(Exception, match="allowlist"):
        load_depot_yaml(tmp)


# --- freshness gate -----------------------------------------------------------------------


def test_stale_when_as_of_older_than_freshness_days() -> None:
    state = _state(_yaml_cfg(), [], now=datetime(2027, 1, 15, tzinfo=UTC))
    assert state.stale is True  # 2026-12-20 + 7d ≪ 2027-01-15


def test_fresh_when_as_of_within_freshness_days() -> None:
    state = _state(_yaml_cfg(), [], now=datetime(2026, 12, 25, tzinfo=UTC))
    assert state.stale is False


def test_custom_freshness_days_respected() -> None:
    cfg = _yaml_cfg(freshness_days=30)
    state = _state(cfg, [], now=datetime(2027, 1, 15, tzinfo=UTC))
    assert state.stale is False  # 26 days old, freshness 30


# --- snapshot mirror ----------------------------------------------------------------------


def test_snapshot_mirror_rows_written(conn: sqlite3.Connection) -> None:
    before = conn.execute("SELECT COUNT(*) FROM holdings").fetchone()[0]
    state = load_depot_state(conn, depot_path=TEST_YAML, now=NOW)
    assert state.as_of == "2026-12-20"
    assert (
        before == conn.execute("SELECT COUNT(*) FROM holdings").fetchone()[0]
    )  # holdings untouched
    snap = {
        str(r["key"]): str(r["value"])
        for r in conn.execute("SELECT key, value FROM depot_snapshot")
    }
    assert snap["as_of"] == "2026-12-20"
    assert snap["currency"] == "EUR"
    assert snap["stale"] == "0"
    assert snap["cash_EUR"] == "1500.00"
    assert "cash_USD" not in snap  # §7.2d: EUR is the only cash key
    assert Decimal(snap["qty_IFX.DE"]) == Decimal("50.00")
    assert Decimal(snap["avg_IFX.DE"]) == Decimal("41.20")
    assert snap["src_IFX.DE"] == "yaml"
    assert snap["symbol_count"] == "2"


def test_mirror_snapshot_is_idempotent_replace(conn: sqlite3.Connection) -> None:
    state = load_depot_state(conn, depot_path=TEST_YAML, now=NOW)
    mirror_snapshot(conn, state)
    rows = conn.execute("SELECT COUNT(*) FROM depot_snapshot").fetchone()[0]
    assert rows == 12  # 5 meta + 1 cash + 3·2 per-symbol — a clean replace


def test_shipped_yaml_defaults_parse() -> None:
    # structural only: the shipped file is user-owned (§7.2) and its values
    # change after every trade — never assert them here.
    cfg = load_depot_yaml(SHIPPED_YAML)
    assert cfg.as_of
    assert cfg.currency == "EUR"
    assert cfg.freshness_days == 7
    for entry in cfg.cash:
        assert entry.amount >= 0
    for pos in cfg.positions:
        assert pos.qty >= 0


def test_foreign_cash_key_rejected() -> None:
    """§7.2d: a non-base cash key is a stale multi-currency depot.yaml —
    rejected by build_depot_state with a migration hint."""
    cfg: depot._DepotCfg = _yaml_cfg(cash={"EUR": "1500.00", "CHF": "0.00"})  # type: ignore[assignment]
    with pytest.raises(ValueError) as exc:
        build_depot_state(cfg, [], now=NOW)
    assert "non-base keys CHF" in str(exc.value)
    assert "§7.2d" in str(exc.value)


def test_yaml_dates_stay_strings_not_dates() -> None:
    cfg = load_depot_yaml(TEST_YAML)
    assert isinstance(cfg.as_of, str)  # strict loader: 2026-12-20 is a str


def test_positions_preserved_via_roundtrip() -> None:
    pos = DepotPosition(
        symbol="IFX.DE",
        qty=Decimal("50"),
        avg_price=Decimal("41.20"),
        source="yaml",
    )
    assert pos.qty == Decimal("50")
    assert DepotState.model_fields["stale"].default is False


# --- opt-in price marks (§7.2): offline candle closes → value_/total_equity ---------------


def _seed_candle(candles_dir: Path, symbol: str, ts: str, close: str) -> None:
    store = candles.open_store(candles.candle_path(candles_dir, symbol))
    try:
        candles.upsert_bars(store, symbol, [(ts, close, close, close, close, 0)])
    finally:
        store.close()


def _marks_state() -> DepotState:
    return _state(_yaml_cfg(), [])


def test_marks_absent_without_marks_dir(conn: sqlite3.Connection) -> None:
    load_depot_state(conn, depot_path=TEST_YAML, now=NOW)
    keys = [str(r["key"]) for r in conn.execute("SELECT key FROM depot_snapshot")]
    assert not any(k.startswith(("value_", "mark_ts_")) for k in keys)
    assert "total_equity" not in keys  # 13 fact rows only


def test_marks_value_and_mark_ts_written(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    candles_dir = tmp_path / "candles"
    _seed_candle(candles_dir, "IFX.DE", "2026-12-22T17:30:00Z", "49.22")
    _seed_candle(candles_dir, "INTC", "2026-12-22T21:00:00Z", "35.50")
    _seed_candle(candles_dir, "EURUSD=X", "2026-12-22T21:00:00Z", "1.0678056479")
    load_depot_state(
        conn,
        depot_path=TEST_YAML,
        now=NOW,
        marks_dir=candles_dir,
        fx_pairs={"USD": "EURUSD=X"},
    )
    snap = {
        str(r["key"]): str(r["value"])
        for r in conn.execute("SELECT key, value FROM depot_snapshot")
    }
    assert Decimal(snap["value_IFX.DE"]) == Decimal("2461.00")  # 50 × 49.22, EUR
    # 100 × 35.50 USD → EUR at stored close 1.0678 (USD per EUR ⇒ invert):
    # 3550 / 1.0678 ≈ 3324.97 EUR, exact Decimal assert via division check
    usd_value = Decimal(snap["value_INTC"])
    assert usd_value == (
        Decimal("100") * Decimal("35.50") / Decimal("1.0678056479")
    ).quantize(Decimal("0.01"))
    assert snap["mark_ts_IFX.DE"] == "2026-12-22T17:30:00Z"
    assert snap["mark_ts_INTC"] == "2026-12-22T21:00:00Z"
    assert "total_equity" in snap and "cash_in_base" in snap


def test_marks_total_equity_sums_all_legs(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    candles_dir = tmp_path / "candles"
    _seed_candle(candles_dir, "IFX.DE", "2026-12-22T17:30:00Z", "49.22")
    _seed_candle(candles_dir, "INTC", "2026-12-22T21:00:00Z", "35.50")
    _seed_candle(candles_dir, "EURUSD=X", "2026-12-22T21:00:00Z", "1.0678056479")
    load_depot_state(
        conn,
        depot_path=TEST_YAML,
        now=NOW,
        marks_dir=candles_dir,
        fx_pairs={"USD": "EURUSD=X"},
    )
    snap = {
        str(r["key"]): str(r["value"])
        for r in conn.execute("SELECT key, value FROM depot_snapshot")
    }
    expected_total = (
        Decimal("1500.00")  # EUR cash (base)
        + Decimal("2461.00")  # IFX.DE mark
        + Decimal("100") * Decimal("35.50") / Decimal("1.0678056479")
    )
    assert Decimal(snap["total_equity"]) == expected_total.quantize(Decimal("0.01"))
    assert Decimal(snap["cash_in_base"]) == Decimal("1500.00")


def test_marks_skip_total_when_price_missing(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    candles_dir = tmp_path / "candles"
    _seed_candle(candles_dir, "IFX.DE", "2026-12-22T17:30:00Z", "49.22")
    # no INTC candle: INTC mark absent, total_equity withheld
    load_depot_state(
        conn,
        depot_path=TEST_YAML,
        now=NOW,
        marks_dir=candles_dir,
        fx_pairs={"USD": "EURUSD=X"},
    )
    snap = {
        str(r["key"]): str(r["value"])
        for r in conn.execute("SELECT key, value FROM depot_snapshot")
    }
    assert "value_IFX.DE" in snap
    assert "value_INTC" not in snap
    assert "total_equity" not in snap
    assert "cash_in_base" not in snap


def test_marks_skip_total_when_fx_missing(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    candles_dir = tmp_path / "candles"
    _seed_candle(candles_dir, "IFX.DE", "2026-12-22T17:30:00Z", "49.22")
    _seed_candle(candles_dir, "INTC", "2026-12-22T21:00:00Z", "35.50")
    # no EURUSD=X candle: USD cash/position conversion unavailable ...
    load_depot_state(
        conn,
        depot_path=TEST_YAML,
        now=NOW,
        marks_dir=candles_dir,
        fx_pairs={"USD": "EURUSD=X"},
    )
    snap = {
        str(r["key"]): str(r["value"])
        for r in conn.execute("SELECT key, value FROM depot_snapshot")
    }
    assert "value_INTC" not in snap  # USD position unpriced without the pair
    assert "total_equity" not in snap


def test_marks_cash_only_depot_marks_cash_as_equity(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    # no positions, cash only: cash_in_base + total_equity (= cash) still
    # marked so the digest shows the account value (config/depot.yaml edit
    # 2026-12-26: 10,000 EUR, no holdings)
    yaml_file = tmp_path / "depot_cash_only.yaml"
    yaml_file.write_text(
        "as_of: 2026-12-26\n"
        "currency: EUR\n"
        'cash:\n  EUR: "10000.00"\n'
        "positions: []\n",
        encoding="utf-8",
    )
    state = load_depot_state(conn, depot_path=yaml_file, now=NOW, marks_dir=tmp_path)
    assert state.positions == []
    snap = {
        str(r["key"]): str(r["value"])
        for r in conn.execute("SELECT key, value FROM depot_snapshot")
    }
    assert snap["symbol_count"] == "0"
    assert Decimal(snap["cash_in_base"]) == Decimal("10000.00")
    assert Decimal(snap["total_equity"]) == Decimal("10000.00")
    assert not any(k.startswith(("value_", "mark_ts_", "qty_")) for k in snap)


def test_marks_chf_via_inverted_pair(conn: sqlite3.Connection, tmp_path: Path) -> None:
    # .SW suffix → CHF; EURCHF=X stored close is CHF per EUR ⇒ invert
    cfg_raw = {
        "as_of": "2026-12-20",
        "currency": "EUR",
        "cash": {"EUR": "1000.00"},
        "positions": [{"symbol": "AMS.SW", "qty": "10", "avg_price": "170.00"}],
    }
    state = build_depot_state(
        depot._DepotCfg.model_validate(cfg_raw), [], now=NOW  # type: ignore[arg-type]
    )
    candles_dir = tmp_path / "candles"
    _seed_candle(candles_dir, "AMS.SW", "2026-12-22T17:30:00Z", "169.50")
    _seed_candle(candles_dir, "EURCHF=X", "2026-12-22T21:00:00Z", "0.9244")
    mirror_snapshot(conn, state, candles_dir, {"CHF": "EURCHF=X"})
    snap = {
        str(r["key"]): str(r["value"])
        for r in conn.execute("SELECT key, value FROM depot_snapshot")
    }
    assert Decimal(snap["value_AMS.SW"]) == (
        Decimal("10") * Decimal("169.50") / Decimal("0.9244")
    ).quantize(Decimal("0.01"))


def test_marks_zero_cash_leg_ne_no_rate(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    # Test fixture has USD 0.00 cash — with the rate present every leg
    # prices and the total lands; a zero-amount cash leg is skipped, not
    # a completeness gap.
    candles_dir = tmp_path / "candles"
    _seed_candle(candles_dir, "IFX.DE", "2026-12-22T17:30:00Z", "49.22")
    _seed_candle(candles_dir, "INTC", "2026-12-22T21:00:00Z", "35.50")
    _seed_candle(candles_dir, "EURUSD=X", "2026-12-22T21:00:00Z", "1.0678056479")
    load_depot_state(
        conn,
        depot_path=TEST_YAML,
        now=NOW,
        marks_dir=candles_dir,
        fx_pairs={"USD": "EURUSD=X"},
    )
    snap = {
        str(r["key"]): str(r["value"])
        for r in conn.execute("SELECT key, value FROM depot_snapshot")
    }
    assert "value_INTC" in snap
    assert Decimal(snap["total_equity"]) == (
        Decimal("1500.00")
        + Decimal("2461.00")
        + Decimal("100") * Decimal("35.50") / Decimal("1.0678056479")
    ).quantize(Decimal("0.01"))


def test_marks_cash_only_state_updates_equity_keys(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    # 2026-12-26 behaviour change: a cash-only depot (no positions) marks
    # cash_in_base/total_equity (= cash) so digests show the account value;
    # the old "no positions ⇒ no marks" rule applied only to stock marks.
    cfg_raw = {
        "as_of": "2026-12-20",
        "currency": "EUR",
        "cash": {"EUR": "100.00"},
        "positions": [],
    }
    state = build_depot_state(
        depot._DepotCfg.model_validate(cfg_raw), [], now=NOW  # type: ignore[arg-type]
    )
    candles_dir = tmp_path / "candles"
    mirror_snapshot(conn, state, candles_dir, None)
    snap = {
        str(r["key"]): str(r["value"])
        for r in conn.execute("SELECT key, value FROM depot_snapshot")
    }
    assert Decimal(snap["total_equity"]) == Decimal("100.00")
    assert Decimal(snap["cash_in_base"]) == Decimal("100.00")
    assert snap["symbol_count"] == "0"
