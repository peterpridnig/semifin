"""[S02] tests for src/db.py — schema, helpers, WAL, single-writer discipline.

Covers the deliverables' self-checks: idempotent init (init twice OK), kv
round-trip (str/int/float/json), brief insert+fetch, proposal insert+fetch,
dead_letter insert+list, WAL active (PRAGMA journal_mode = wal).
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import pytest

from src import db


@pytest.fixture()
def conn():
    c = db.open(":memory:")
    yield c
    c.close()


# --- schema -----------------------------------------------------------------------


def test_open_creates_all_s02_tables(conn):
    names = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert {
        "heartbeats",
        "briefs",
        "proposals",
        "dead_letter",
        "kv",
        "holdings",
        "depot_snapshot",
    } <= names


def test_no_kraken_execution_tables(conn):
    names = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert not {"approvals", "tickets", "fills", "pnl", "paper_equity"} & names


def test_candidates_table_from_migration(conn):
    names = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert "candidates" in names  # [S10c] applied by the _FUTURE_TABLES hook
    idx = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'idx_candidates_symbol_ts'"
    ).fetchall()
    assert idx, "candidates(symbol, ts) index shipped by the migration"


def test_wal_mode_active(tmp_path):
    c = db.open(tmp_path / "state.db")
    try:
        mode = c.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode == "wal", "PRAGMA journal_mode must be set to WAL in open()"
        assert (tmp_path / "state.db-wal").exists()
    finally:
        c.close()


def test_journal_mode_persisted_for_second_connection(tmp_path):
    """WAL is a persistent file property — a fresh reader still sees 'wal'."""
    first = db.open(tmp_path / "state.db")
    first.close()
    plain = sqlite3.connect(tmp_path / "state.db")
    try:
        assert plain.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        plain.close()


def test_foreign_keys_pragma_on(conn):
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_schema_version_migrated_to_2(conn):
    # Fresh DBs stamp base SCHEMA_VERSION (1), then the version-2 candidates
    # migration applies immediately (task contract: don't bump the base).
    assert db.SCHEMA_VERSION == 1
    assert db._schema_version(conn) == 2


# --- idempotency: init twice OK ----------------------------------------------------


def test_reopen_is_idempotent_no_duplicate_tables(tmp_path):
    path = tmp_path / "state.db"
    c1 = db.open(path)
    db.brief_write(c1, "market", "2026-12-23T10:00:00", {"symbol": "IFX.DE"})
    schema_rows = c1.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'briefs'"
    ).fetchone()[0]
    c1.close()
    c2 = db.open(path)
    try:
        assert schema_rows == 1, "re-opening must not create duplicate tables"
        assert db.brief_latest(c2, "market")["payload"]["symbol"] == "IFX.DE"
        assert db._schema_version(c2) == 2  # base 1 + candidates migration 2
    finally:
        c2.close()


def test_init_schema_twice_on_one_connection(conn):
    db.init_schema(conn)
    db.init_schema(conn)
    n = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'kv'"
    ).fetchone()[0]
    assert n == 1


def test_future_table_migration_runs_exactly_once(tmp_path, monkeypatch):
    """Simulated S10c migration: applies once, never re-runs (BLOCKER 2 probe).

    Directly guards init_schema()'s schema_version logic — with the original
    unconditional `_set_schema_version` the marker was reset on every open and
    the "migration" table re-executed (duplicate rows) on the second open.
    """
    ddl = (
        "CREATE TABLE IF NOT EXISTS migration_probe_b9f3 (marker TEXT);"
        "INSERT INTO migration_probe_b9f3 (marker) VALUES ('x');"
    )
    monkeypatch.setattr(db, "_FUTURE_TABLES", {2: ddl})
    path = tmp_path / "state.db"
    c1 = db.open(path)
    try:
        assert db._schema_version(c1) == 2  # migration stamped its own version
        assert (
            c1.execute("SELECT COUNT(*) FROM migration_probe_b9f3").fetchone()[0] == 1
        )
    finally:
        c1.close()
    c2 = db.open(path)  # second open: migration must NOT run again
    try:
        assert db._schema_version(c2) == 2  # stays 2; no reset, no re-run
        n = c2.execute("SELECT COUNT(*) FROM migration_probe_b9f3").fetchone()[0]
        assert n == 1, "future migration must apply exactly once"
    finally:
        c2.close()


def test_open_creates_parent_dir_on_fresh_path(tmp_path):
    """BLOCKER 1 probe: fresh clone has no git-ignored data/; open() must
    create it instead of failing with 'unable to open database file'."""
    fresh = tmp_path / "deep" / "nested" / "data" / "state.db"
    c = db.open(fresh)
    try:
        assert fresh.parent.is_dir()
        assert fresh.exists()
        assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        c.close()


def test_reopen_preserves_rows(tmp_path):
    path = tmp_path / "state.db"
    c1 = db.open(path)
    db.kv_set(c1, "pause", "on")
    c1.close()
    c2 = db.open(path)
    value = db.kv_get(c2, "pause")
    c2.close()
    assert value == "on", "init_schema must never wipe existing rows"


# --- kv round-trip: str / int / float / json ----------------------------------------


def test_kv_str_roundtrip(conn):
    db.kv_set(conn, "mode", "full")
    db.kv_set(conn, "pause", "off")
    assert db.kv_get(conn, "mode") == "full"
    assert db.kv_get(conn, "pause") == "off"
    assert db.kv_get(conn, "missing", "fallback") == "fallback"


def test_kv_set_overwrites(conn):
    db.kv_set(conn, "mode", "weekly15")
    db.kv_set(conn, "mode", "full")
    assert db.kv_get(conn, "mode") == "full"
    # schema_version migrates fresh DBs to 2 (S10c candidates) over base 1
    assert db.kv_all(conn) == {"mode": "full", "schema_version": "2"}


def test_kv_delete(conn):
    db.kv_set(conn, "tmp", "x")
    db.kv_delete(conn, "tmp")
    assert db.kv_get(conn, "tmp") is None


def test_kv_int_roundtrip(conn):
    db.kv_set_int(conn, "llm_calls_used_hour", 41)
    assert db.kv_get_int(conn, "llm_calls_used_hour") == 41
    assert db.kv_get(conn, "llm_calls_used_hour") == "41"  # stored as TEXT


def test_kv_int_budget_defaults(conn):
    db.kv_set_int(conn, "max_llm_calls_per_hour", 40)
    assert db.kv_get_int(conn, "max_llm_calls_per_hour") == 40
    assert db.kv_get_int(conn, "llm_calls_used_hour", 0) == 0  # unset counter -> 0


def test_kv_float_roundtrip(conn):
    db.kv_set_float(conn, "sector.index_proxies.weight", 0.25)
    assert db.kv_get_float(conn, "sector.index_proxies.weight") == 0.25


def test_kv_float_roundtrip_precision(conn):
    value = 0.1 + 0.2  # repr() round-trips this exactly; str() would not
    db.kv_set_float(conn, "x", value)
    assert db.kv_get_float(conn, "x") == value


def test_kv_json_roundtrip(conn):
    db.kv_set_json(conn, "weights", {"market": 0.5, "news": 0.3, "sector": 0.2})
    assert db.kv_get_json(conn, "weights") == {
        "market": 0.5,
        "news": 0.3,
        "sector": 0.2,
    }
    assert db.kv_get_json(conn, "missing", {}) == {}


# --- decimal money helpers -----------------------------------------------------------


def test_to_money_and_money_roundtrip():
    assert db.to_money(Decimal("41.20")) == "41.20"
    assert db.to_money("0.005") == "0.005"
    assert db.to_money(-3) == "-3"
    assert db.money("41.20") == Decimal("41.20")
    assert db.money(None) is None


def test_to_money_rejects_nan_and_inf():
    with pytest.raises(ValueError):
        db.to_money(Decimal("nan"))  # non-finite Decimal -> is_finite() guard
    with pytest.raises(ValueError):
        db.to_money(Decimal("inf"))
    with pytest.raises(ValueError):
        db.to_money("nan")  # parses to non-finite Decimal
    with pytest.raises(ValueError):
        db.to_money("inf")
    with pytest.raises(ValueError):
        db.to_money("abc")


def test_to_money_never_scientific_notation():
    assert db.to_money(Decimal("1E+3")) == "1000"
    assert db.to_money(Decimal("1E-5")) == "0.00001"


def test_to_money_rejects_float_literal():
    # §11: binaries floats must never reach a money column — 41.20 would be
    # stored as a 52-digit artifact like '41.20000000000000284217094304040…'
    with pytest.raises(TypeError):
        db.to_money(41.20)
    with pytest.raises(TypeError):
        db.to_money(0.0)


def test_holding_write_stores_decimal_strings(conn):
    db.holding_write(
        conn, "2026-12-20T10:00:00", "IFX.DE", "BUY", "50", "41.20", "EUR", "1.90"
    )
    row = db.holdings_list(conn)[0]
    assert row["qty"] == "50" and row["price"] == "41.20" and row["fee"] == "1.90"
    with pytest.raises(ValueError):  # §7.2: loader rejects negative quantities
        db.holding_write(conn, "t", "IFX.DE", "BUY", "-5", "41.20", "EUR")


def test_holding_write_rejects_bad_side(conn):
    with pytest.raises(sqlite3.IntegrityError):
        db.holding_write(conn, "t", "IFX.DE", "SHORT", "5", "41.20", "EUR")


def test_holding_write_rejects_non_numeric_price(conn):
    with pytest.raises(ValueError):
        db.holding_write(conn, "t", "IFX.DE", "BUY", "5", "not-a-number", "EUR")


def test_holdings_oldest_first(conn):
    db.holding_write(conn, "t2", "IFX.DE", "BUY", "5", "41.20", "EUR")
    db.holding_write(conn, "t3", "INTC", "BUY", "10", "34.10", "USD")
    db.holding_write(conn, "t1", "IFX.DE", "SELL", "2", "44.00", "EUR")
    rows = db.holdings_list(conn)
    assert [r["ts"] for r in rows] == ["t2", "t3", "t1"]  # insertion order = FIFO order
    assert [r["symbol"] for r in db.holdings_list(conn, symbol="IFX.DE")] == [
        "IFX.DE",
        "IFX.DE",
    ]


# --- tx() all-or-nothing ----------------------------------------------------------------


def test_tx_rolls_back_on_error(conn):
    with pytest.raises(RuntimeError), db.tx(conn):
        db.kv_set(conn, "mode", "full")
        raise RuntimeError("boom")
    assert db.kv_get(conn, "mode") is None


def test_tx_commits_on_success(conn):
    with db.tx(conn):
        db.kv_set(conn, "mode", "full")
    assert db.kv_get(conn, "mode") == "full"


# --- briefs ------------------------------------------------------------------------


def test_brief_write_and_fetch(conn):
    payload = {"symbol": "IFX.DE", "bias": "neutral", "note": "ok"}
    id_ = db.brief_write(conn, "market", "2026-12-23T10:00:00", payload)
    assert id_ == 1
    assert db.brief_latest(conn, "market") == {
        "ts": "2026-12-23T10:00:00",
        "payload": payload,
    }
    assert db.brief_list(conn, "market") == [payload]


def test_brief_latest_returns_none_when_missing(conn):
    assert db.brief_latest(conn, "market") is None


def test_brief_latest_picks_newest_of_kind(conn):
    db.brief_write(conn, "market", "t1", {"i": 1})
    db.brief_write(conn, "news", "t2", {"i": 2})
    db.brief_write(conn, "market", "t3", {"i": 3})
    assert db.brief_latest(conn, "market")["payload"] == {"i": 3}
    assert db.brief_latest(conn, "news")["payload"] == {"i": 2}
    assert len(db.brief_list(conn, "market")) == 2


def test_brief_json_roundtrip_via_json_module(conn):
    db.brief_write(conn, "sector", "t1", {"proxies": ["^SOX"], "ts": "2026-12-23"})
    stored = conn.execute("SELECT json FROM briefs WHERE kind = 'sector'").fetchone()[
        "json"
    ]
    assert json.loads(stored) == {"proxies": ["^SOX"], "ts": "2026-12-23"}


# --- proposals -----------------------------------------------------------------------


def test_proposal_write_defaults(conn):
    id_ = db.proposal_write(conn, "2026-12-23T10:00:00", "IFX.DE", "HOLD")
    row = db.proposal_list(conn)[0]
    assert row["id"] == id_
    assert row["status"] == "open"
    assert row["action"] == "HOLD"
    assert row["symbol"] == "IFX.DE"
    assert row["entry_zone"] is None
    assert row["confidence"] == ""  # stored empty, not 0.0 — absent ≠ zero confidence
    assert json.loads(row["risk_flags"]) == []


def test_proposal_write_with_levels_fetch(conn):
    db.proposal_write(
        conn,
        ts="2026-12-23T10:00:00",
        symbol="IFX.DE",
        action="BUY",
        entry_zone="41.00-42.00",
        stop="40.10",
        target_1="45.00",
        target_2="47.50",
        horizon="2-5d",
        size_hint="5",
        confidence=0.72,
        risk_flags=["R7 size cut", "R1 max exposure"],
        payload={"rationale": "test", "citations": []},
    )
    row = db.proposal_list(conn)[0]
    assert row["entry_zone"] == "41.00-42.00" and row["stop"] == "40.10"
    assert row["confidence"] == "0.72"
    assert json.loads(row["risk_flags"]) == ["R1 max exposure", "R7 size cut"]
    assert json.loads(row["json"])["rationale"] == "test"
    assert db.proposal_list(conn, status="open")[0]["id"] == row["id"]


def test_proposal_set_status_lifecycle(conn):
    id_ = db.proposal_write(conn, "t", "IFX.DE", "BUY")
    db.proposal_set_status(conn, id_, "acted")
    row = db.proposal_list(conn)[0]
    assert row["status"] == "acted"
    assert db.proposal_list(conn, status="dismissed") == []
    assert db.proposal_list(conn, status="open") == []


def test_proposal_list_symbol_filter(conn):
    db.proposal_write(conn, "t1", "IFX.DE", "BUY")
    db.proposal_write(conn, "t2", "INTC", "HOLD")
    assert [r["symbol"] for r in db.proposal_list(conn, symbol="IFX.DE")] == ["IFX.DE"]
    assert db.proposal_list(conn, symbol="IFX.DE")[0]["action"] == "BUY"
    assert len(db.proposal_list(conn)) == 2


def test_proposal_action_check_constraint(conn):
    with pytest.raises(sqlite3.IntegrityError):
        db.proposal_write(conn, "t", "IFX.DE", "TAKE_PROFIT")


def test_proposal_status_check_constraint(conn):
    with pytest.raises(sqlite3.IntegrityError):
        db.proposal_write(conn, "t", "IFX.DE", "HOLD", status="pending-futures")


# --- dead_letter ----------------------------------------------------------------------


def test_dead_letter_insert_and_list_roundtrip(conn):
    payload = {"raw": "corrupt llm output"}
    db.dead_letter_write(
        conn, "2026-12-23T10:00:00", "market-IFX.DE", "schema:reject", payload
    )
    rows = db.dead_letter_list(conn)
    assert len(rows) == 1
    assert rows[0]["agent"] == "market-IFX.DE"
    assert rows[0]["reason"] == "schema:reject"
    assert json.loads(rows[0]["json"]) == payload


def test_dead_letter_agent_filter_and_newest_first(conn):
    db.dead_letter_write(conn, "t1", "news", "schema:reject", {"raw": "a"})
    db.dead_letter_write(conn, "t2", "market-IFX.DE", "schema:reject", {"raw": "b"})
    db.dead_letter_write(conn, "t3", "news", "schema:reject", {"raw": "c"})
    assert [r["agent"] for r in db.dead_letter_list(conn)] == [
        "news",
        "market-IFX.DE",
        "news",
    ]
    rows = db.dead_letter_list(conn, agent="news")
    assert [r["reason"] for r in rows] == ["schema:reject", "schema:reject"]
    assert [json.loads(r["json"])["raw"] for r in rows] == ["c", "a"]


# --- heartbeats -------------------------------------------------------------------------


def test_heartbeat_upsert_appends_latest_last(conn):
    db.heartbeat_write(conn, "MARK-IFX.DE", "t1", "run", None)
    db.heartbeat_write(conn, "MARK-IFX.DE", "t2", "ok", "hop 2")
    rows = db.heartbeats_recent(conn)
    assert len(rows) == 2
    assert rows[0]["ts"] == "t2"  # newest first
    assert rows[0]["detail"] == "hop 2"


def test_heartbeats_agent_filter(conn):
    db.heartbeat_write(conn, "NEWS", "t1", "run", None)
    db.heartbeat_write(conn, "MARK-IFX.DE", "t2", "ok", None)
    assert [r["agent"] for r in db.heartbeats_recent(conn, agent="NEWS")] == ["NEWS"]
    assert len(db.heartbeats_recent(conn, limit=1)) == 1


# --- depot_snapshot -----------------------------------------------------------------------


def test_depot_snapshot_replace_and_get(conn):
    db.depot_snapshot_replace(
        conn,
        {
            "equity_eur": Decimal("5000.00"),
            "cash_eur": "1500.00",
            "as_of": "2026-12-20",
        },
        computed_at="2026-12-23T10:00:00",
    )
    snap = db.depot_snapshot_get(conn)
    assert snap == {
        "as_of": "2026-12-20",
        "cash_eur": "1500.00",
        "equity_eur": "5000.00",
    }


def test_depot_snapshot_is_idempotent_replace(conn):
    db.depot_snapshot_replace(conn, {"equity_eur": "5000.00"}, "t1")
    db.depot_snapshot_replace(conn, {"equity_eur": "5100.00"}, "t2")
    assert db.depot_snapshot_get(conn) == {
        "equity_eur": "5100.00"
    }  # mirror, not history
    ids = conn.execute("SELECT COUNT(*) AS n FROM depot_snapshot").fetchone()["n"]
    assert ids == 1


def test_depot_snapshot_rejects_float_values(conn):
    # §11 contract: floats never reach the mirror — not via to_money and not
    # via a passthrough branch.
    with pytest.raises(TypeError):
        db.depot_snapshot_replace(conn, {"equity_eur": 5000.00}, "t1")
    assert db.depot_snapshot_get(conn) == {}  # nothing half-written


def test_depot_snapshot_rejects_unsupported_type(conn):
    with pytest.raises(TypeError):
        db.depot_snapshot_replace(conn, {"equity_eur": {"nested": "dict"}}, "t1")
    assert db.depot_snapshot_get(conn) == {}


def test_depot_snapshot_accepts_decimal_str_none(conn):
    db.depot_snapshot_replace(
        conn,
        {
            "equity_eur": Decimal("5000.00"),
            "cash_eur": "1500.00",
            "as_of": "2026-12-20",  # non-money string -> verbatim
            "note_eur": None,
        },
        "t1",
    )
    assert db.depot_snapshot_get(conn) == {
        "equity_eur": "5000.00",
        "cash_eur": "1500.00",
        "as_of": "2026-12-20",
        "note_eur": "",
    }
