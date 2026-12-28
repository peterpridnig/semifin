"""Read-only depot-context tools for analyst prompts (§4.4, §12 [S08d]).

Analysts see the book at *quantity* granularity only: one context line per
symbol — held-or-not, the position quantity, and a rough equity share of
book — plus a whole-book summary map. That is the entire depot surface the
analyst layer gets (§4.4): "analysts get no cash figures and cannot veto".

Contract (§12 [S08d]):
- ``depot_context(conn, symbol)`` → per-symbol context line from the merged
  :class:`src.schemas.DepotState`, decimal strings, never floats. ``stale``
  is a surface flag only (§7.2): a stale depot shrinks proposals downstream,
  it never vetoes — and it does not veto here either.
- ``share_of_book`` = qty * avg_price / (sum of all position values),
  Decimal-quantized to 4 fractional digits (the market_client ``pct_change``
  pattern). A rough weight for cross-symbol context, not an account statement.
- Empty depot (no positions at all — normal early on) never raises:
  ``{"symbol": …, "held": False, "qty": "0", "share_of_book": "0", "stale": …}``.
- ``depot_summary(conn)`` → whole-book ``{"symbols": {sym: qty}, "stale": …,
  "symbol_count": n}`` — quantities only. The S09 proposal builder gets the
  full DepotState separately (§8.1); analysts never do.
- NO cash figures, NO average prices, NO veto fields in any output — enforced
  by tests (``tests/test_depot_client.py`` asserts key names recursively).

Read-only (§11): the loader runs with ``mirror=False`` — this module never
touches ``db.depot_snapshot_replace`` (supervisor-thread mirror), never
writes ``holdings``, never mirrors. The connection is passed in (single
shared connection, §6; no per-call open). Guard order: symbol is normalized
and allowlist-checked *before* any depot read — an unknown symbol raises a
concrete ``ValueError`` without touching the DB (same pre-gate shape as
``news_client.fetch_news``).

Audit: every call appends one JSONL line to ``logs/tool_calls.jsonl`` — the
market_client :class:`ToolCallLogger` pattern (ts, tool, args, latency_ms,
ok; ``default=str``; clock injectable for tests). ``ok`` is False on any
exception; the exception still propagates to the agent hop.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import IO, Any

from src.depot import load_depot_state
from src.schemas import DepotState

from . import config

__all__ = [
    "TOOLS",
    "TOOL_NAMES",
    "ToolCallLogger",
    "depot_context",
    "depot_summary",
    "set_clock",
    "set_log_path",
    "set_state_loader",
]

__tools_version__ = "0.1.0"

# --- module injectables (tests override; real defaults below) --------------------

_REPO_TOP = Path(__file__).resolve().parents[2]
LOG_PATH: Path = _REPO_TOP / "logs" / "tool_calls.jsonl"
_PERF: Callable[[], float] = time.perf_counter


def _utc_now() -> datetime:
    return datetime.now(UTC)


_CLOCK: Callable[[], datetime] = _utc_now

# cached audit writer for _timed (invalidated when LOG_PATH/_CLOCK changes;
# ToolCallLogger is defined below — referenced only inside _timed at runtime)
_LOGGER: Any = None
_LOGGER_KEY: tuple[Path, int] | None = None

# DepotState source: the real loader runs mirror=False (supervisor-thread
# mirror is not for agents, §7.2). Tests swap in a fake that serves a
# build_depot_state()-shaped DepotState without touching config/depot.yaml.
StateLoader = Callable[[Any], DepotState]


def _default_state_loader(conn: Any) -> DepotState:
    return load_depot_state(conn, mirror=False)


_STATE_LOADER: StateLoader = _default_state_loader


def set_log_path(path: Path) -> None:
    """Point the module audit log at ``path`` (tests: tmp_path)."""
    global LOG_PATH  # noqa: PLW0603 — module injectable, test-only
    LOG_PATH = path


def set_clock(fn: Callable[[], datetime]) -> None:
    """Inject a fake clock for audit timestamps (fake-clock tests)."""
    global _CLOCK  # noqa: PLW0603 — module injectable, test-only
    _CLOCK = fn


def set_state_loader(loader: StateLoader | None) -> None:
    """Swap the DepotState source (tests: yaml-free fake state)."""
    global _STATE_LOADER  # noqa: PLW0603 — module injectable, test-only
    _STATE_LOADER = _default_state_loader if loader is None else loader


# --- ToolCallLogger — sibling of the market_client audit pattern -----------------


def _log_safe(o: Any) -> Any:
    """Strip Decimal payloads from audit args — JSON, never float leaks."""
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, dict):
        return {k: _log_safe(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_log_safe(v) for v in o]
    return o


class ToolCallLogger:
    """Append-only JSONL audit writer: one line per tool call.

    Same shape as the market_client logger: ts, tool, args (JSON-safe via
    ``default=str``), latency_ms, ok. Never logs payloads or secrets — args
    echo only. Clock injectable via ``set_clock`` (fake-clock tests).
    """

    def __init__(self, path: Path, clock: Callable[[], datetime] | None = None):
        self.path = path
        self._clock = clock or (lambda: datetime.now(UTC))
        self._fh: IO[str] | None = None

    def _ensure(self) -> IO[str]:
        if self._fh is None or self._fh.closed:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = self.path.open("a", encoding="utf-8")
        return self._fh

    def log(
        self,
        tool: str,
        args: dict[str, Any],
        latency_ms: int,
        ok: bool,
        ts: datetime | None = None,
    ) -> None:
        row = {
            "ts": (ts or self._clock()).isoformat(timespec="seconds"),
            "tool": tool,
            "args": args,
            "latency_ms": int(latency_ms),
            "ok": bool(ok),
        }
        self._ensure().write(
            json.dumps(_log_safe(row), ensure_ascii=False, default=str) + "\n"
        )
        self._fh.flush()

    def close(self) -> None:
        if self._fh is not None and not self._fh.closed:
            self._fh.close()


# --- tool registry (plain functions; wrapped variants injected in S07) -----------

TOOL_NAMES: tuple[str, ...] = ("depot_context", "depot_summary")


def _cfg() -> config.WatchlistConfig:
    """Loader re-hit per call: user watchlist edits apply on the next call."""
    return config.load_watchlist_config()


def guard_symbol(symbol: str, cfg: config.WatchlistConfig | None = None) -> str:
    """§11 gate: normalized + allowlisted, or concrete ValueError pre-db."""
    normalized = config.normalize_symbol(symbol)
    if not (_cfg() if cfg is None else cfg).is_allowed(normalized):
        raise ValueError(
            "symbol not in config allowlist (watchlist + sector.index_proxies"
            f" + fx pairs): {symbol!r}"
        )
    return str(normalized)


def _timed(tool: str, args: dict[str, Any], fn: Callable[[], Any]) -> Any:
    """Run ``fn`` under the audit wrapper — one JSONL line, pass or fail.

    The writer is cached per (LOG_PATH, _CLOCK) pair: a new fd is opened
    only when the path or clock changes (tests inject both), not on every
    call (B2 nit: an fd per tool call is pure overhead).
    """
    global _LOGGER, _LOGGER_KEY  # noqa: PLW0603 — module-injectable, test-only
    key = (LOG_PATH, id(_CLOCK))
    if _LOGGER is None or key != _LOGGER_KEY:
        _LOGGER = ToolCallLogger(LOG_PATH, _CLOCK)
        _LOGGER_KEY = key
    logger = _LOGGER
    t0 = _PERF()
    ok = True
    try:
        return fn()
    except BaseException:
        ok = False
        raise
    finally:
        logger.log(tool, args, int((_PERF() - t0) * 1000), ok)


# --- math helpers (Decimal only — floats never enter, §11) ------------------------

_Q = Decimal("0.0001")  # share quantum (§12 S08d: rough, 4 fractional digits)
_ZERO = Decimal("0")


def _decimal_str(value: object, label: str) -> Decimal:
    if isinstance(value, float):
        raise ValueError(f"depot {label}: float payload rejected (§11)")
    if isinstance(value, Decimal):
        d = value
    else:
        try:
            d = Decimal(str(value).strip())
        except Exception as e:
            raise ValueError(f"depot {label}: not a decimal {value!r}") from e
    if not d.is_finite():  # NaN/Inf poison, string or Decimal
        raise ValueError(f"depot {label}: non-finite value {value!r} (§11)")
    return d


def _book_value(state: DepotState) -> Decimal:
    """sum of qty * avg_price over positions — the equity book (no cash, §4.4)."""
    total = _ZERO
    for pos in state.positions:
        total += _decimal_str(pos.qty, f"{pos.symbol}: qty") * _decimal_str(
            pos.avg_price, f"{pos.symbol}: avg_price"
        )
    return total


def _share_of_book(pos_q: Decimal, pos_a: Decimal, book: Decimal) -> str:
    """Rough equity weight, Decimal-quantized to 4 fractional digits."""
    if book <= 0:
        return str(_ZERO)  # zero/negative book guard — never raise
    return str((pos_q * pos_a / book).quantize(_Q))


# --- tools -----------------------------------------------------------------------


def depot_context(conn: Any, symbol: str) -> dict[str, Any]:
    """§4.4 context line: held-or-not, qty, rough share of book — no cash.

    Unknown/allowlist-out symbol ⇒ ``ValueError`` before any depot read
    (§11). Empty depot → not-held line with ``"0"`` quantities (never
    raises). ``stale`` rides along as a flag only (§7.2 — no veto here).
    """
    args = {"symbol": symbol}

    def run() -> dict[str, Any]:
        symbol_ok = guard_symbol(symbol)
        state = _STATE_LOADER(conn)
        pos = state.position(symbol_ok)
        if pos is None:
            return {
                "symbol": symbol_ok,
                "held": False,
                "qty": str(_ZERO),
                "share_of_book": str(_ZERO),
                "stale": bool(state.stale),
            }
        qty = _decimal_str(pos.qty, f"{pos.symbol}: qty")
        avg = _decimal_str(pos.avg_price, f"{pos.symbol}: avg_price")
        return {
            "symbol": str(pos.symbol),
            "held": True,
            "qty": str(qty),
            "share_of_book": _share_of_book(qty, avg, _book_value(state)),
            "stale": bool(state.stale),
        }

    return _timed("depot_context", args, run)


def depot_summary(conn: Any) -> dict[str, Any]:
    """Whole-book context: symbol → quantity map — no cash, no averages.

    The S09 builder gets the full DepotState (§8.1); analysts get only this
    quantity view (§4.4).
    """
    args: dict[str, Any] = {}

    def run() -> dict[str, Any]:
        state = _STATE_LOADER(conn)
        return {
            "symbols": {
                str(p.symbol): str(_decimal_str(p.qty, f"{p.symbol}: qty"))
                for p in state.positions
            },
            "symbol_count": len(state.positions),
            "stale": bool(state.stale),
        }

    return _timed("depot_summary", args, run)


TOOLS: dict[str, Callable[..., Any]] = {
    "depot_context": depot_context,
    "depot_summary": depot_summary,
}
