"""Read-only brief reader for the chat CLI (B2 follow-up: ``read_brief``).

Exposes the supervisor briefs table (data/state.db ``briefs``) to the
§9/§11 read-only tool layer: the assistant can quote the latest
market/news/sector/scout briefs — or the newest N rows of one kind —
without any write path. Shapes mirror ``src.db.brief_list_rows``
(``{"ts": ..., "payload": {…}}``) with ts rendered in the user-facing
local clock (S20 contract; storage stays UTC).

Args are secrets-free by construction (kind is a fixed enum, limit is a
small int); the audit line follows the market_client ToolCallLogger
pattern (ts, tool, args, latency_ms, ok) via ``_timed``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any

from src.db import brief_list_rows
from src.display_time import ts_local

KINDS: tuple[str, ...] = ("market", "news", "sector", "scout")
"""§5 brief kinds — anything else is a ValueError before any read."""

TOOL_NAMES: tuple[str, ...] = ("read_brief",)
DEFAULT_LIMIT = 20
MAX_LIMIT = 50

_PERF: Callable[[], float] = perf_counter


def _timed(tool: str, args: dict[str, Any], fn: Callable[[], Any]) -> Any:
    """Screener-local audit wrapper pattern — one JSONL line, pass or fail."""
    t0 = _PERF()
    ok = True
    try:
        return fn()
    except BaseException:
        ok = False
        raise
    finally:
        _log_call(tool, args, ok, (_PERF() - t0) * 1000)


def read_brief(conn: Any, kind: str, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """Newest ``limit`` briefs of ``kind`` (ts local, payload verbatim).

    Unknown kind ⇒ ``ValueError`` before any read (§11). ``limit`` is
    capped at :data:`MAX_LIMIT`; the result echoes both the kind and the
    effective limit so an LLM caller can't mistake truncation for
    completeness. Payloads cross verbatim (they are already
    decimal-string shaped by the writer side in src/db.brief_write).
    """
    kind = str(kind)
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}, got {kind!r}")
    try:
        limit = int(limit)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"limit must be an integer ≥ 1, got {limit!r}") from exc
    if limit < 1:
        raise ValueError(f"limit must be ≥ 1, got {limit}")
    limit = min(limit, MAX_LIMIT)
    args = {"kind": kind, "limit": limit}

    def run() -> dict[str, Any]:
        rows = brief_list_rows(conn, kind, limit)
        return {
            "kind": kind,
            "limit": limit,
            "count": len(rows),
            "briefs": [
                {"ts": _local_ts(str(r["ts"])), "payload": r["payload"]} for r in rows
            ],
        }

    return _timed("read_brief", args, run)


def _local_ts(ts: str) -> str:
    """Row ts ISO-localized label via S20 ``ts_local`` (verbatim fallback)."""
    return ts_local(ts)


def _log_call(tool: str, args: dict[str, Any], ok: bool, ms: float) -> None:
    """One JSONL audit line (market_client pattern; no fd kept open)."""
    from src.agent import _append_jsonl  # noqa: PLC0415 — avoids import cycle

    _append_jsonl(
        Path("logs/tool_calls.jsonl"),
        {
            "ts": datetime.now(UTC).isoformat(timespec="seconds"),
            "tool": tool,
            "args": args,
            "latency_ms": int(ms),
            "ok": ok,
        },
    )
