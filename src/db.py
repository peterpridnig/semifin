"""SemiFin state database — SQLite/WAL tables and thin typed helpers ([S02]).

Implements docs/full-proposal.md §10 (data & state) for the tables owned by
writers inside the single agent runtime process:

    heartbeats, briefs, proposals, dead_letter, kv, holdings, depot_snapshot

Kraken's proposals-model tables `approvals` / `tickets` / `fills` are
deliberately dropped: nothing executes here, the user trades manually (§8).

Tables NOT created here:
- `candidates` (scout, S10c) and the R6 `events` table (earnings calendar,
  S08c) are added by the `_FUTURE_TABLES` migration hook — see
  ``init_schema``:``_FUTURE_TABLES`` (candidates is migration version 2).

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
import os
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final

from src.schemas import CandidateBrief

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
# exactly once (guarded by the kv schema_version marker). Fresh DBs are
# stamped with the base SCHEMA_VERSION (1) first, then every migration with
# version > 1 applies immediately in ascending order; existing DBs carry the
# highest applied version and skip the ones at or below it.
# [S10c] `candidates` — SCOUT shortlist rows + decision status lifecycle (§4.5:
# new → user-rejected | watchlist-added | re-examine; the user alone edits
# status — candidates are data, not config). Scores are decimal-strings
# (-1..1 ratios, never float, §11); `sources` is a JSON list of URLs.
_FUTURE_TABLES: dict[int, str] = {
    2: """
    -- S10c migration (§4.5): scout candidate briefs.
    CREATE TABLE IF NOT EXISTS candidates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT NOT NULL,
        symbol TEXT NOT NULL,
        company TEXT NOT NULL,
        exchange TEXT NOT NULL,
        currency TEXT NOT NULL,
        momentum TEXT NOT NULL,             -- decimal-string score -1..1
        news_score TEXT NOT NULL,           -- decimal-string score -1..1
        idea TEXT NOT NULL,
        bear_case TEXT NOT NULL,
        suggested_ticker TEXT NOT NULL,
        sources TEXT NOT NULL,              -- JSON list
        status TEXT NOT NULL DEFAULT 'new'
            CHECK (status IN ('new', 'user-rejected', 'watchlist-added',
                              're-examine'))
    );
    CREATE INDEX IF NOT EXISTS idx_candidates_symbol_ts ON candidates(symbol, ts);
    """,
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


def _iso_ordered(value: Any) -> str:
    """Canonical decimal-string for a score column (ISO key order, §11).

    ``CandidateBrief.model_dump(mode="json")`` already hands the scores back
    as finite decimal-strings; this re-parses through :class:`~decimal.Decimal`
    and re-formats fixed-point so no float bridge can appear even if a caller
    round-trips the payload through ``json.dumps(default=str)`` first.
    """
    d = Decimal(str(value))
    if not d.is_finite():
        raise ValueError(f"not a finite score: {value!r}")
    return format(d, "f")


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


def brief_list_rows(conn: sqlite3.Connection, kind: str, limit: int = 50) -> list[dict]:
    """Newest-first ``{"ts": ..., "payload": ...}`` rows of ``kind`` (F1).

    Like :func:`brief_list` but keeps the row ``ts`` (payloads carry only a
    coarse ``created_ts`` DATE; the §4.4 freshness gate needs the exact row
    timestamp). Used by the proposal CLI's per-symbol market-brief walk.
    """
    rows = conn.execute(
        "SELECT ts, json FROM briefs WHERE kind = ? ORDER BY id DESC LIMIT ?",
        (kind, limit),
    ).fetchall()
    return [{"ts": r["ts"], "payload": json.loads(r["json"])} for r in rows]


# --- proposals: Proposal rows + status lifecycle (§8, R3/R3b) ---------------------

# Lifecycle: open → acted | dismissed | superseded | expired (§8).
_DEFAULT_STATUS = "open"

#: Every lifecycle status the schema CHECK and §8 allow; the S13 tracking CLI
#: validates filter values against this tuple (expired comes from the
#: §8 auto-expire write, docs/pull-howto.md mirrors it).
PROPOSAL_STATUSES: Final = (
    "open",
    "acted",
    "dismissed",
    "superseded",
    "expired",
)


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
    if status is not None and status not in PROPOSAL_STATUSES:
        raise ValueError(
            f"invalid proposal status: {status!r} (one of {PROPOSAL_STATUSES})"
        )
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


def proposal_get(conn: sqlite3.Connection, proposal_id: int) -> dict | None:
    """One proposal row by id → dict, or None when missing (S13 show/mark)."""
    row = conn.execute(
        "SELECT * FROM proposals WHERE id = ?", (proposal_id,)
    ).fetchone()
    return dict(row) if row is not None else None


def proposal_set_note(conn: sqlite3.Connection, proposal_id: int, note: str) -> None:
    """Persist the S13 mark note in the row payload's ``_note`` key (§12).

    The ``json`` payload column is the only mutable slot the schema offers
    (no note column, no ALTER); the schema ``Proposal`` model is not
    round-tripped here, so the key cannot collide with its fields. The
    previous payload (gate results etc.) is preserved verbatim.
    """
    row = conn.execute(
        "SELECT json FROM proposals WHERE id = ?", (proposal_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"no proposal row with id {proposal_id}")
    payload = json.loads(row["json"]) if row["json"] else {}
    payload["_note"] = note
    conn.execute(
        "UPDATE proposals SET json = ? WHERE id = ?",
        (json.dumps(payload, default=str), proposal_id),
    )


#: §8 lifecycle expiry knob: unmarked proposals older than this auto-expire
#: to ``expired`` (docs/full-proposal.md §8.2 R3 "not counted by R3"; config/
#: risk.yaml R3 row ">72h ⇒ auto-expire"). Default 7 d ≥ the 72 h spec
#: floor and matches the weekly-review cadence; override via env
#: ``PROPOSAL_EXPIRE_MAX_AGE_DAYS`` (the §12 "X from config" affordance).
DEFAULT_EXPIRE_MAX_AGE_DAYS: Final = 7

_EXPIRE_AGE_ENV: Final = "PROPOSAL_EXPIRE_MAX_AGE_DAYS"


def expire_max_age_days() -> int:
    """§8 auto-expire age in days: env override or the 7 d default (S13)."""
    raw = os.environ.get(_EXPIRE_AGE_ENV, "").strip()
    if not raw:
        return DEFAULT_EXPIRE_MAX_AGE_DAYS
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(
            f"{_EXPIRE_AGE_ENV} must be a non-negative integer, got {raw!r}"
        ) from exc
    if value < 0:
        raise ValueError(
            f"{_EXPIRE_AGE_ENV} must be a non-negative integer, got {raw!r}"
        )
    return value


def expire_stale_proposals(
    conn: sqlite3.Connection,
    now: datetime,
    max_age_days: int = DEFAULT_EXPIRE_MAX_AGE_DAYS,
) -> list[dict]:
    """§8 auto-expire: unmarked ``open`` proposals older than the age cap.

    Pure helper for the R3 "expired, not counted by R3" lifecycle write:
    every row with ``status='open'`` whose ``ts`` is more than
    ``max_age_days`` days before ``now`` flips to ``expired`` — manual marks
    (acted/dismissed) and auto-superseded rows are never touched, and the
    horizon clause of §8 is left to the render-time wording (rows carry
    only a free-text ``horizon`` label). Deterministic: ``now`` is injected,
    returns the expired rows **as they were before** the flip (audit trail
    for the weekly review / S13 ``week`` command).

    ``max_age_days=0`` expires every still-open row strictly older than
    ``now`` (same-cadence CI use); negative values raise.
    """
    if max_age_days < 0:
        raise ValueError(f"max_age_days must be ≥ 0, got {max_age_days}")
    cutoff = (now - timedelta(days=max_age_days)).isoformat(timespec="seconds")
    # Stage-D review LOW-a: SELECT + flip under the module write lock, so
    # the read-decide-write pair is atomic against every other db.py
    # writer (connections here are autocommit; the lock is the tx barrier).
    with _WRITE_LOCK:
        stale = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM proposals WHERE status = 'open' AND ts < ?"
                " ORDER BY id ASC",
                (cutoff,),
            ).fetchall()
        ]
        for row in stale:
            conn.execute(
                "UPDATE proposals SET status = 'expired' WHERE id = ?",
                (row["id"],),
            )
    return stale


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


# --- candidates: SCOUT shortlist rows + status lifecycle (§4.5, S10c) --------------

#: Decision statuses a candidate row moves through; the user (or a §5.1
#: watchlist hook) sets them — never the scout itself, which inserts 'new'.
CANDIDATE_STATUSES: Final = (
    "new",
    "user-rejected",
    "watchlist-added",
    "re-examine",
)


def candidate_write(conn: sqlite3.Connection, ts: str, brief: CandidateBrief) -> int:
    """Insert one validated SCOUT candidate (§4.5) → row id.

    ``brief`` must be an already-schema-validated
    :class:`src.schemas.CandidateBrief` (the scout validates the hop output
    first, S10c). Scores/stamps land as decimal-strings via ``str(Decimal)``
    in ISO-key order (never float, §11); ``sources`` as a JSON list.
    """
    if not isinstance(brief, CandidateBrief):
        raise TypeError("candidate_write expects a CandidateBrief")
    payload = brief.model_dump(mode="json", by_alias=False)
    cur = conn.execute(
        "INSERT INTO candidates (ts, symbol, company, exchange, currency,"
        " momentum, news_score, idea, bear_case, suggested_ticker, sources)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            ts,
            payload["symbol"],
            payload["company"],
            payload["exchange"],
            payload["currency"],
            _iso_ordered(payload["momentum_score"]),
            _iso_ordered(payload["news_score"]),
            payload["idea"],
            payload["bear_case"],
            payload["suggested_ticker"],
            json.dumps(payload["sources"], sort_keys=True),
        ),
    )
    return cur.lastrowid  # type: ignore[return-value]


def candidate_list(
    conn: sqlite3.Connection,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Newest-first candidate rows; optionally scoped to one status.

    Rows come back as dicts with ``momentum`` / ``news_score`` still stored
    decimal-strings and ``sources`` decoded to a JSON list (S12c pull
    recipes read these); pass ``status=None`` for every candidate.
    """
    if status is not None and status not in CANDIDATE_STATUSES:
        raise ValueError(
            f"invalid candidate status: {status!r} (one of {CANDIDATE_STATUSES})"
        )
    sql = (
        "SELECT id, ts, symbol, company, exchange, currency, momentum,"
        " news_score, idea, bear_case, suggested_ticker, sources, status"
        " FROM candidates"
    )
    params: list[Any] = []
    if status is not None:
        sql += " WHERE status = ?"
        params.append(status)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
    for row in rows:
        row["sources"] = list(json.loads(row["sources"]))
    return rows


def candidate_set_status(
    conn: sqlite3.Connection, id: int, status: str  # noqa: A002 — task-contract name
) -> None:
    """Move one candidate through its lifecycle (§4.5); user-owned decision."""
    if status not in CANDIDATE_STATUSES:
        raise ValueError(
            f"invalid candidate status: {status!r} (one of {CANDIDATE_STATUSES})"
        )
    cur = conn.execute(
        "UPDATE candidates SET status = ? WHERE id = ?",
        (status, id),
    )
    if cur.rowcount != 1:
        raise ValueError(f"no candidate row with id {id}")
