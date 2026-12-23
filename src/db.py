"""SemiFin state database — SQLite/WAL tables and thin typed helpers ([S02]).

Implements docs/full-proposal.md §10 (data & state) for the tables owned by
writers inside the single agent runtime process:

    heartbeats, briefs, proposals, dead_letter, kv, holdings, depot_snapshot

Kraken's proposals-model tables `approvals` / `tickets` / `fills` are
deliberately dropped: nothing executes here, the user trades manually (§8).

Tables NOT created here:
- `candidates` (scout, S10c) and the R6 `events` table (earnings calendar,
  S08c) are added by a later migration hook — see ``init_schema``.

Discipline (docs/agent-runtime-plan.md §6): one process ⇒ one writer. WAL
mode, foreign keys on, autocommit per statement. All agents write only
through these helpers, never bare ``sqlite3``. Money columns are stored as
TEXT decimal-strings and must be decoded with ``decimal.Decimal`` in callers
— never as float (§11).

Timestamps are stored as ISO-8601 UTC text ("YYYY-MM-DDTHH:MM:SSZ", no
``Z`` suffix) so SQLite lexical ordering equals chronological ordering.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

_DEFAULT_PATH = Path(__file__).resolve().parent.parent / "data" / "state.db"

# Columns per docs/full-proposal.md §10 "Data & state". §10 names the tables
# but not their columns; decisions taken where the doc is silent are marked
# with (decision).
SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS heartbeats (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    agent  TEXT NOT NULL,
    ts     TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_heartbeats_agent_ts ON heartbeats(agent, ts);

CREATE TABLE IF NOT EXISTS briefs (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    ts   TEXT NOT NULL,
    json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_briefs_kind_ts ON briefs(kind, ts);

CREATE TABLE IF NOT EXISTS proposals (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    symbol     TEXT NOT NULL,
    action     TEXT NOT NULL CHECK (action IN ('BUY', 'SELL', 'HOLD', 'WATCH')),
    entry_zone TEXT,
    stop       TEXT,
    target_1   TEXT,
    target_2   TEXT,
    horizon    TEXT,
    size_hint  TEXT,
    confidence TEXT,
    risk_flags TEXT,
    json       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'open'
               CHECK (status IN ('open', 'acted', 'dismissed', 'superseded', 'expired'))
);
CREATE INDEX IF NOT EXISTS idx_proposals_symbol_status_ts
    ON proposals(symbol, status, ts);

CREATE TABLE IF NOT EXISTS dead_letter (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts     TEXT NOT NULL,
    agent  TEXT NOT NULL,
    reason TEXT NOT NULL,
    json   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dead_letter_agent_ts ON dead_letter(agent, ts);

CREATE TABLE IF NOT EXISTS holdings (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    symbol    TEXT NOT NULL,
    side      TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    qty       TEXT NOT NULL,
    price     TEXT NOT NULL,
    fee       TEXT NOT NULL DEFAULT '0',
    currency  TEXT NOT NULL,
    note      TEXT
);
CREATE INDEX IF NOT EXISTS idx_holdings_symbol_ts ON holdings(symbol, ts);

CREATE TABLE IF NOT EXISTS depot_snapshot (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    computed_at TEXT NOT NULL
);
"""

# Migrations: later steps append rows here and init_schema() applies each
# exactly once (guarded by the kv schema_version marker).
# [S10c] `candidates` (scout rows + status lifecycle) is created by a future
# migration — deliberately not part of the S02 schema.
_FUTURE_TABLES: dict[int, str] = {
    # 2: """
    # -- S10c migration example:
    # CREATE TABLE IF NOT EXISTS candidates (
    #     ...
    # );
    # """,
}


def default_path() -> Path:
    """DB file path; ``data/`` is git-ignored."""
    return _DEFAULT_PATH


_WRITE_LOCK = threading.Lock()


def open(
    path: Path | str | None = None, *, check_same_thread: bool = True
) -> sqlite3.Connection:
    """Open the state DB: WAL on, foreign keys on, schema initialized.

    Idempotent — safe to call on every run and concurrently in tests.
    `check_same_thread=False` opts into cross-thread use (agent worker
    threads share the single-writer connection; calls are serialized by the
    supervisor, runtime plan §6).
    """
    path = Path(path) if path else default_path()
    path.parent.mkdir(parents=True, exist_ok=True)  # data/ is git-ignored (§9)
    conn = sqlite3.connect(
        path, isolation_level=None, check_same_thread=check_same_thread
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    """Create all tables + indexes if absent; idempotent (CREATE IF NOT EXISTS)."""
    conn.executescript(SCHEMA)
    if _schema_version(conn) < SCHEMA_VERSION:
        # Fresh DB, or a pre-marker DB whose base tables already exist — stamp
        # without re-running anything; _FUTURE_TABLES below stays untouched.
        _set_schema_version(conn)
    for version, ddl in sorted(_FUTURE_TABLES.items()):
        if _schema_version(conn) < version:
            conn.executescript(ddl)
            _set_schema_version(conn, version)


def _set_schema_version(conn: sqlite3.Connection, version: int | None = None) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO kv (key, value) VALUES ('schema_version', ?)",
        (str(version if version is not None else SCHEMA_VERSION),),
    )


def _schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM kv WHERE key = 'schema_version'").fetchone()
    return int(row["value"]) if row else 0


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """All-or-nothing write block (single writer; runtime-plan §6)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


# --- kv: mode / pause / budget flags and counters (§5, §6.3, S04b) ---------------

# Budget counters used by src/llm.py (S04b): "llm_calls_used_hour",
# "max_llm_calls_per_hour". Kept via kv_set_int / kv_get_int on integer rows
# so the supervisor's ladder logic never parses floats.


def _kv_set_unlocked(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)", (key, value))


def _kv_incr_if_below_unlocked(
    conn: sqlite3.Connection, key: str, ceiling: int
) -> int | None:
    """Check-and-increment while the lock is already held (kv_incr_if_below)."""
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    current = int(row["value"]) if row else 0  # counter set-if-missing
    if current >= ceiling:
        return None
    new_value = current + 1
    _kv_set_unlocked(conn, key, str(new_value))
    return new_value


def kv_get(
    conn: sqlite3.Connection, key: str, default: str | None = None
) -> str | None:
    """Locked read: agent worker threads read the shared connection."""
    with _WRITE_LOCK:
        row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default


def kv_set_int(conn: sqlite3.Connection, key: str, value: int) -> None:
    kv_set(conn, key, str(int(value)))


def kv_get_int(
    conn: sqlite3.Connection, key: str, default: int | None = None
) -> int | None:
    raw = kv_get(conn, key)
    return default if raw is None else int(raw)


def kv_set_float(conn: sqlite3.Connection, key: str, value: float) -> None:
    kv_set(conn, key, repr(float(value)))


def kv_get_float(
    conn: sqlite3.Connection, key: str, default: float | None = None
) -> float | None:
    raw = kv_get(conn, key)
    return default if raw is None else float(raw)


def kv_set_json(conn: sqlite3.Connection, key: str, value: Any) -> None:
    kv_set(conn, key, json.dumps(value, sort_keys=True, default=str))


def kv_get_json(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    raw = kv_get(conn, key)
    return json.loads(raw) if raw is not None else default


def kv_rmw_json(
    conn: sqlite3.Connection, key: str, update: Callable[[Any], Any], default: Any
) -> Any:
    """Locked read-modify-write of a JSON kv row (atomic on the lock).

    The read, ``update`` and write all happen while holding ``_WRITE_LOCK``,
    so concurrent worker threads sharing the connection never interleave and
    never hit the raw connection outside the lock. ``update`` receives the
    current value (or ``default``) and returns the next one."""
    with _WRITE_LOCK:
        raw = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        current = json.loads(raw["value"]) if raw else default
        nxt = update(current)
        conn.execute(
            "INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)",
            (key, json.dumps(nxt, sort_keys=True, default=str)),
        )
        return nxt


def kv_delete(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM kv WHERE key = ?", (key,))


def kv_all(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute("SELECT key, value FROM kv ORDER BY key").fetchall()
    return {r["key"]: r["value"] for r in rows}


def kv_int_roundtrip(conn: sqlite3.Connection, key: str, value: int) -> int:
    """Store and read back an integer kv counter (S04b uses this pattern)."""
    kv_set_int(conn, key, value)
    return int(kv_get_int(conn, key, 0) or 0)


# --- money helpers: decimal-strings in, decimal out; never float (§11) ----------


def to_money(value: Decimal | str | int) -> str:
    """Canonical TEXT form for money columns (decimal-strings, never float)."""
    if isinstance(value, float):
        # No implicit float bridge: binary-float artifacts must never reach a
        # money column (§11). Callers convert deliberately via str(...).
        raise TypeError(f"float is not a money value (§11): {value!r}")
    if isinstance(value, Decimal):
        d = value
    else:
        try:
            d = Decimal(value)
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(f"not a decimal money value: {value!r}") from exc
    if not d.is_finite():  # rejects NaN / Infinity
        raise ValueError(f"not a finite money value: {value!r}")
    return format(d, "f")


def money(text: str | None) -> Decimal | None:
    """Decode a stored money column back to Decimal (§11: never float)."""
    if text is None:
        return None
    return Decimal(text)


# --- heartbeats: supervisor freezes an agent after 2 misses (runtime-plan §4) ----


def _heartbeat_write_unlocked(
    conn: sqlite3.Connection,
    agent: str,
    ts: str,
    status: str,
    detail: str | None = None,
) -> None:
    """Append a heartbeat row (called after every LLM hop, runtime-plan §4)."""
    conn.execute(
        "INSERT INTO heartbeats (agent, ts, status, detail) VALUES (?, ?, ?, ?)",
        (agent, ts, status, detail),
    )


def heartbeats_recent(
    conn: sqlite3.Connection, agent: str | None = None, limit: int = 50
) -> list[dict]:
    """Latest heartbeats, newest first; optionally scoped to one agent."""
    if agent is None:
        rows = conn.execute(
            "SELECT agent, ts, status, detail FROM heartbeats ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT agent, ts, status, detail FROM heartbeats WHERE agent = ?"
            " ORDER BY id DESC LIMIT ?",
            (agent, limit),
        ).fetchall()
    return [dict(r) for r in rows]


# --- briefs: MarketBrief/NewsBrief/SectorBrief JSON rows (§10) -------------------


def _brief_write_unlocked(
    conn: sqlite3.Connection, kind: str, ts: str, payload: dict
) -> int:
    """Insert a validated brief (pydantic-checked by the caller, S03)."""
    cur = conn.execute(
        "INSERT INTO briefs (kind, ts, json) VALUES (?, ?, ?)",
        (kind, ts, json.dumps(payload, default=str)),
    )
    return cur.lastrowid  # type: ignore[return-value]


def brief_latest(conn: sqlite3.Connection, kind: str) -> dict | None:
    """Newest brief of ``kind`` → {"ts": ..., "payload": ...}; None if none."""
    row = conn.execute(
        "SELECT ts, json FROM briefs WHERE kind = ? ORDER BY id DESC LIMIT 1", (kind,)
    ).fetchone()
    if row is None:
        return None
    return {"ts": row["ts"], "payload": json.loads(row["json"])}


def brief_list(conn: sqlite3.Connection, kind: str, limit: int = 50) -> list[dict]:
    """Newest-first briefs of ``kind`` (S12c pull recipes read these)."""
    rows = conn.execute(
        "SELECT ts, json FROM briefs WHERE kind = ? ORDER BY id DESC LIMIT ?",
        (kind, limit),
    ).fetchall()
    return [json.loads(r["json"]) for r in rows]


# --- proposals: Proposal rows + status lifecycle (§8, R3/R3b) ---------------------

# Lifecycle: open → acted | dismissed | superseded | expired (§8).
_DEFAULT_STATUS = "open"


def proposal_write(
    conn: sqlite3.Connection,
    ts: str,
    symbol: str,
    action: str,
    entry_zone: str | None = None,
    stop: str | None = None,
    target_1: str | None = None,
    target_2: str | None = None,
    horizon: str | None = None,
    size_hint: str | None = None,
    confidence: float | None = None,
    risk_flags: list[str] | None = None,
    payload: dict | None = None,
    status: str = _DEFAULT_STATUS,
) -> int:
    """Insert a proposal; money/levels as decimal-strings, R3 lifecycle 'open'.

    ``confidence`` is stored as TEXT "0.0-1.0" (never float in the DB).
    """
    cur = conn.execute(
        "INSERT INTO proposals ("
        "ts, symbol, action, entry_zone, stop, target_1, target_2, horizon,"
        " size_hint, confidence, risk_flags, json, status"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            ts,
            symbol,
            action,
            entry_zone,
            stop,
            target_1,
            target_2,
            horizon,
            size_hint,
            "" if confidence is None else format(confidence, ".2f"),
            json.dumps(sorted(risk_flags) if risk_flags else [], default=str),
            json.dumps(payload, default=str) if payload is not None else "{}",
            status,
        ),
    )
    return cur.lastrowid  # type: ignore[return-value]


def proposal_set_status(
    conn: sqlite3.Connection, proposal_id: int, status: str
) -> None:
    """Manual/user transition (S13) or auto-supersede/auto-expire write (§8)."""
    conn.execute("UPDATE proposals SET status = ? WHERE id = ?", (status, proposal_id))


def proposal_list(
    conn: sqlite3.Connection,
    symbol: str | None = None,
    status: str | None = None,
    limit: int = 100,
    newest_first: bool = True,
) -> list[dict]:
    """Read-only query for R3 counting (status='open') and S13 listing."""
    sql = "SELECT * FROM proposals"
    conds, params = [], []
    if symbol is not None:
        conds.append("symbol = ?")
        params.append(symbol)
    if status is not None:
        conds.append("status = ?")
        params.append(status)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY id " + ("DESC" if newest_first else "ASC") + " LIMIT ?"
    params.append(limit)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


# --- dead_letter: schema-rejected LLM outputs (incl. injection strings) -----------


def _dead_letter_write_unlocked(
    conn: sqlite3.Connection, ts: str, agent: str, reason: str, payload: dict
) -> int:
    """Store the rejected output verbatim for later inspection; never rendered."""
    cur = conn.execute(
        "INSERT INTO dead_letter (ts, agent, reason, json) VALUES (?, ?, ?, ?)",
        (ts, agent, reason, json.dumps(payload, default=str)),
    )
    return cur.lastrowid  # type: ignore[return-value]


def dead_letter_list(
    conn: sqlite3.Connection, agent: str | None = None, limit: int = 100
) -> list[dict]:
    """Newest-first rejected outputs (inspection only; never re-parsed live)."""
    if agent is None:
        rows = conn.execute(
            "SELECT ts, agent, reason, json FROM dead_letter ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT ts, agent, reason, json FROM dead_letter WHERE agent = ?"
            " ORDER BY id DESC LIMIT ?",
            (agent, limit),
        ).fetchall()
    return [dict(r) for r in rows]


# --- holdings: user-recorded trade journal (S08c) ---------------------------------
# Users append broker trades here; src/depot.py recomputes qty + FIFO price.


def holding_write(
    conn: sqlite3.Connection,
    ts: str,
    symbol: str,
    side: str,
    qty: str,
    price: str,
    currency: str,
    fee: str = "0",
    note: str | None = None,
) -> int:
    """Append one user-recorded trade. qty/price/fee are decimal-strings."""
    qty_s, price_s, fee_s = to_money(qty), to_money(price), to_money(fee)
    _assert_positive(qty_s, "qty")
    _assert_non_negative(price_s, "price")
    _assert_non_negative(fee_s, "fee")
    cur = conn.execute(
        "INSERT INTO holdings (ts, symbol, side, qty, price, currency, fee, note)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (ts, symbol, side, qty_s, price_s, currency, fee_s, note),
    )
    return cur.lastrowid  # type: ignore[return-value]


def holdings_list(
    conn: sqlite3.Connection, symbol: str | None = None, limit: int = 500
) -> list[dict]:
    """Chronological trades (oldest first, FIFO-friendly); rows are dicts."""
    sql = "SELECT * FROM holdings"
    params: list[Any] = []
    if symbol is not None:
        sql += " WHERE symbol = ?"
        params.append(symbol)
    sql += " ORDER BY id ASC LIMIT ?"
    params.append(limit)
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _assert_non_negative(text: str, name: str) -> None:
    if money(text) < 0:
        raise ValueError(f"{name} must be >= 0, got {text!r}")


def _assert_positive(text: str, name: str) -> None:
    if money(text) <= 0:
        raise ValueError(f"{name} must be > 0, got {text!r}")


# --- depot_snapshot: read-only computed mirror for §5.3 pulls (§7.2) ---------------


def depot_snapshot_replace(
    conn: sqlite3.Connection,
    snapshot: dict[str, str | Decimal | None],
    computed_at: str,
) -> None:
    """Atomically replace the computed DepotState mirror (depot loader = writer).

    Money values may be passed as Decimal (formatted by ``to_money``); plain
    strings (dates like ``as_of``, flags) are stored verbatim, ``None`` is
    stored as empty string. A float is rejected outright — no binary-float
    artifacts in the mirror (§11). Read-only for everything else (§5.3).
    """
    rows: list[tuple[str, str]] = []
    for key, value in snapshot.items():
        if isinstance(value, float):
            raise TypeError(
                f"depot_snapshot[{key!r}]: float is not a money value (§11);"
                " pass Decimal or an exact decimal-string"
            )
        if value is None:
            rows.append((key, ""))
        elif isinstance(value, Decimal):
            rows.append((key, to_money(value)))
        elif isinstance(value, str):
            rows.append((key, value))
        else:
            raise TypeError(
                f"depot_snapshot[{key!r}]: unsupported type {type(value).__name__};"
                " expected Decimal, str or None"
            )
    with tx(conn):
        conn.execute("DELETE FROM depot_snapshot")
        conn.executemany(
            "INSERT INTO depot_snapshot (key, value, computed_at) VALUES (?, ?, ?)",
            [(key, value, computed_at) for key, value in rows],
        )


def depot_snapshot_get(conn: sqlite3.Connection) -> dict[str, str]:
    rows = conn.execute("SELECT key, value FROM depot_snapshot ORDER BY key").fetchall()
    return {r["key"]: r["value"] for r in rows}


# --- cross-thread write serialization ------------------------------------------------------
# Agents write from asyncio.to_thread workers sharing one single-writer
# connection (runtime plan §6). sqlite3 Connection.isolation_level=None +
# shared prepared-statement cache is not reliably thread-safe; serialize all
# helper writes on one lock. Callers needing multi-statement atomicity use
# the existing `tx` context manager on the supervisor thread only.


def heartbeat_write(
    conn: sqlite3.Connection,
    agent: str,
    ts: str,
    status: str,
    detail: str | None = None,
) -> None:
    with _WRITE_LOCK:
        _heartbeat_write_unlocked(conn, agent, ts, status, detail)


def brief_write(conn: sqlite3.Connection, kind: str, ts: str, payload: dict) -> int:
    with _WRITE_LOCK:
        return _brief_write_unlocked(conn, kind, ts, payload)


def dead_letter_write(
    conn: sqlite3.Connection, ts: str, agent: str, reason: str, payload: dict
) -> int:
    with _WRITE_LOCK:
        return _dead_letter_write_unlocked(conn, ts, agent, reason, payload)


def kv_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    with _WRITE_LOCK:
        _kv_set_unlocked(conn, key, value)


def kv_incr_if_below(conn: sqlite3.Connection, key: str, ceiling: int) -> int | None:
    """Locked check-and-increment for budget counters (§6.3): new value or None.

    Read, cap-compare and write share one _WRITE_LOCK hold, so concurrent
    callers can never both slip past the cap (the separate kv_get_int →
    compare → kv_set_int dance was racy — try_consume overspend, S07).
    """
    with _WRITE_LOCK:
        return _kv_incr_if_below_unlocked(conn, key, ceiling)
