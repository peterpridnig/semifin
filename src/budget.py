"""Spend-budget plumbing (§6.3/§6.4a, S04b).

`kv` counters + downgrade ladder + `logs/llm_calls.jsonl` writer. Pure
helpers over ``src.db`` (single-writer discipline stays with the caller);
all clock reads injectable for fake-clock tests (runtime-plan Stage A).

Ladder states (deterministic, monotone within an hour bucket):
  full → MARK_ONLY (tier-B market agents only) → NO_NEWS → FLOORS_ONLY
The builder's deterministic floor means FLOORS_ONLY still emits scored
proposals without any LLM call (§6.3).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO

from src.db import kv_get_int, kv_set, kv_set_int

# --- ladder states -------------------------------------------------

LadderState = str
FULL = "full"
MARK_ONLY = "mark_only"
NO_NEWS = "no_news"
FLOORS_ONLY = "floors_only"
LADDER: tuple[LadderState, ...] = (FULL, MARK_ONLY, NO_NEWS, FLOORS_ONLY)

# What each ladder state allows (agent kinds from §4/§6.2; kind "scout" is
# low-cadence tier-A and is cut first alongside SECTOR per §6.3).
ALLOWED: dict[LadderState, frozenset[str]] = {
    FULL: frozenset({"market", "news", "sector", "proposal", "scout"}),
    MARK_ONLY: frozenset({"market"}),
    NO_NEWS: frozenset({"market", "sector"}),
    FLOORS_ONLY: frozenset(),
}

def _utc_now() -> datetime:
    return datetime.now(UTC)


_CLOCK: Callable[[], datetime] = _utc_now


def set_clock(fn: Callable[[], datetime]) -> None:
    """Test hook: inject a fake clock (tests restore via budget._utc_now)."""
    global _CLOCK  # noqa: PLW0603 — module-level injection point, test-only
    _CLOCK = fn


def kv_counter_key(hour_bucket: str) -> tuple[str, str]:
    """Counter + window keys for one hour bucket (ISO truncation)."""
    return (f"llm_calls_used_{hour_bucket}", f"llm_calls_used_prev_{hour_bucket}")


def hour_bucket(ts: datetime | None = None) -> str:
    t = ts or _CLOCK()
    return t.strftime("%Y%m%dT%H")


def llm_calls_used(conn: sqlite3.Connection, ts: datetime | None = None) -> int:
    """Calls consumed in the current hour bucket."""
    return kv_get_int(conn, f"llm_calls_used_{hour_bucket(ts)}", 0) or 0


def max_llm_calls(conn: sqlite3.Connection) -> int:
    """Configured hourly cap (§6.3 default ~40)."""
    return kv_get_int(conn, "max_llm_calls_per_hour", 40) or 0


def try_consume(conn: sqlite3.Connection, ts: datetime | None = None) -> bool:
    """Reserve one LLM call in this hour bucket. False ⇒ ladder cuts spend.

    Counter is set-if-missing (first caller stamps 1), else incremented —
    single-writer callers (base agent per hop) keep this race-free.
    """
    key = f"llm_calls_used_{hour_bucket(ts)}"
    used = kv_get_int(conn, key, 0) or 0
    if used >= max_llm_calls(conn):
        return False
    kv_set_int(conn, key, used + 1)
    return True


def ladder_state(conn: sqlite3.Connection, ts: datetime | None = None) -> LadderState:
    """Current ladder state from consumed-vs-cap ratio (§6.3 downgrade)."""
    used = llm_calls_used(conn, ts)
    cap = max_llm_calls(conn)
    if cap <= 0 or used >= cap:
        return FLOORS_ONLY
    if used >= cap * 3 / 4:
        return NO_NEWS
    if used >= cap * 1 / 2:
        return MARK_ONLY
    return FULL


def agent_allowed(kind: str, state: LadderState) -> bool:
    """§6.3: budget hit → MARK-only → NEWS skipped → floors only."""
    return kind in ALLOWED[state]


def apply_budget_preset(conn: sqlite3.Connection, preset: str | None) -> str:
    """Named cadence preset (§6.4a, e.g. "weekly15") → kv budget settings.

    Presets here only tune the hourly cap + tier override; cadences keep
    living in the supervisor (S12). Unknown preset is a ValueError (config
    typos must not silently run full-cost).
    """
    if preset is None or preset == "":
        kv_set(conn, "budget_preset", "")
        kv_set_int(conn, "max_llm_calls_per_hour", 40)
        return "full"
    if preset == "weekly15":
        # ~115 calls/day ≈ 5/hour average; cap 6 gives the ladder headroom
        kv_set(conn, "budget_preset", "weekly15")
        kv_set_int(conn, "max_llm_calls_per_hour", 6)
        return "weekly15"
    raise ValueError(f"unknown budget_preset: {preset!r}")


# --- llm_calls.jsonl writer ----------------------------------------


class LlmCallLogger:
    """Append-only JSONL writer for every LLM call (§6.3: model, chars,
    latency). Single-process writer; rotate-by-size is the caller's concern."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: IO[str] | None = None

    def _ensure(self) -> IO[str]:
        if self._fh is None or self._fh.closed:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.path.open("a", encoding="utf-8")
        return self._fh

    def log(
        self,
        agent: str,
        model: str,
        tier: str,
        in_chars: int,
        out_chars: int,
        latency_ms: int,
        ts: datetime | None = None,
    ) -> None:
        """One line per LLM call; floats-free, secrets-free."""
        t = ts or _CLOCK()
        row = {
            "ts": t.isoformat(timespec="seconds"),
            "agent": agent,
            "model": model,
            "tier": tier,
            "in_chars": int(in_chars),
            "out_chars": int(out_chars),
            "latency_ms": int(latency_ms),
        }
        self._ensure().write(json.dumps(row, ensure_ascii=False) + "\n")
        self._fh.flush()

    def close(self) -> None:
        if self._fh is not None and not self._fh.closed:
            self._fh.close()


# --- freshness window helper (S04b-adjacent) -----------------------


def freshness_seconds(cadence_seconds: int) -> int:
    """Stale-skip gate = 1.5x cadence (proposal §5.1/§8 freshness gates)."""
    return int(cadence_seconds * 1.5) if cadence_seconds > 0 else 0


def hour_bucket_rollback(ts: datetime, hours: int = 1) -> datetime:
    return ts - timedelta(hours=hours)
