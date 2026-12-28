"""SemiFin read-only market tools (§4.1, §12 [S05]) — proposals-only.

Plain sync functions registered in ``TOOLS`` (``dict[str, Callable]``) for
the S07 agent hop; no LLM, no orders, no broker contact (§11: tool
whitelist only — anything order-like does not exist in this workspace).

Capital-safety contract (§11):
- every symbol argument passes ``WatchlistConfig.is_allowed()`` — allowlist
  = watchlist ∪ ``sector.index_proxies`` ∪ fx pairs; rejects raise concrete
  ``ValueError`` *before* any network call, never silently pass;
- money crosses the yfinance boundary exactly once, via :func:`_to_decimal`
  (floats → ``Decimal(str(v))``; NaN/±Inf/None rejected — the same poison
  defense as ``src.candles._dec`` from the S04 review);
- the read path never ingests: :func:`get_history` serves the per-symbol
  candle stores (``data/candles/<symbol>.db``, S04), capped at the 720 most
  recent bars; an empty/missing store returns the structured
  ``{"error": "no data; run ingest"}`` instead of touching yfinance.
- cadence seam (known debt — S08c/S04 contract owner to resolve):
  ``candle_path()`` is timeframe-blind, so one per-symbol store can hold
  both 1d and 1h rows (the S04 schema has no timeframe column). Store
  reads never claim a single cadence: ``get_history`` output and MoM
  rows carry ``"timeframes"`` (distinct UTC times-of-day seen, sorted)
  plus ``"mixed_cadence"`` (true when more than one) so callers see the
  mixing instead of a silently wrong daily/hourly assumption.

Audit trail: every tool call appends one JSONL line to
``logs/tool_calls.jsonl`` via :class:`ToolCallLogger` (ts, tool, args,
latency_ms, ok — no secrets), the sibling of ``src.budget.LlmCallLogger``.

Done check (§12 [S05]): "compare IFX.DE vs INTC month-over-month" works —
see :func:`compare_month_over_month` (store-backed; no writes anywhere).
"""

from __future__ import annotations

import json
import math
import socket
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import IO, Any

from src.candles import candle_path, open_store

from . import config

__all__ = [
    "TOOLS",
    "TOOL_NAMES",
    "ToolCallLogger",
    "compare_month_over_month",
    "get_fx_rate",
    "get_history",
    "get_profile",
    "get_quote",
    "list_watchlist",
    "set_candles_dir",
    "set_clock",
    "set_log_path",
]

# --- module injectables (tests override; real defaults below) --------------------

_REPO_TOP = Path(__file__).resolve().parents[2]
LOG_PATH: Path = _REPO_TOP / "logs" / "tool_calls.jsonl"
CANDLES_DIR: Path = _REPO_TOP / "data" / "candles"
_PERF: Callable[[], float] = time.perf_counter


def _utc_now() -> datetime:
    return datetime.now(UTC)


_CLOCK: Callable[[], datetime] = _utc_now

# cached audit writer for _timed (invalidated when LOG_PATH/_CLOCK changes;
# classes are referenced only inside _timed, which runs long after import)
_LOGGER: Any = None
_LOGGER_KEY: tuple[Path, int] | None = None


def set_log_path(path: Path) -> None:
    """Point the module audit log at ``path`` (tests: tmp_path)."""
    global LOG_PATH  # noqa: PLW0603 — module injectable, test-only
    LOG_PATH = path


def set_candles_dir(path: Path) -> None:
    """Point the history/mom read path at ``path`` (tests: tmp_path)."""
    global CANDLES_DIR  # noqa: PLW0603 — module injectable, test-only
    CANDLES_DIR = path


def set_clock(fn: Callable[[], datetime]) -> None:
    """Inject a fake clock for audit timestamps (fake-clock tests)."""
    global _CLOCK  # noqa: PLW0603 — module injectable, test-only
    _CLOCK = fn


# --- decimal boundary: the single sanctioned bridge (§11) ------------------------


def _to_decimal(value: object, field: str, symbol: str) -> Decimal:
    """yfinance float/str/None → Decimal or raise; NaN/Inf are poison.

    Floats cross as ``Decimal(str(v))`` exactly once, at the boundary.
    Missing and non-finite values raise: poison prices must surface as a
    tool error, never silently feed downstream money math. Mirrors
    ``src.candles._dec`` (S04) — money math is decimal-only everywhere.
    """
    if value is None:
        raise TypeError(f"{symbol}: missing {field!r} — no value to expose")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(
            f"{symbol}: non-finite {field!r} {value!r} — NaN/Inf rejected at "
            "the decimal boundary (§11)"
        )
    if isinstance(value, float):
        # yfinance floats (fast_info) are IEEE-754 doubles: e.g. EURCHF=X
        # rates arrive with 16 fractional digits of binary noise. Normalize
        # once at the boundary (repr-round-trip + 10dp quantize) so the §11
        # rejection below keeps targeting real payload sloppiness, not
        # double precision (§11 never rounds *payload* decimals; floats
        # are the one format where str() is already the rounding).
        value = float(format(value, ".10f"))
    d = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    if not d.is_finite():  # NaN/Inf poison arriving as strings
        raise ValueError(f"{symbol}: non-finite {field!r} {value!r} (§11)")
    return d


def _dec_str(value: object, field: str, symbol: str) -> str:
    """Decimal-convert then canonical 10-decimal fixed-point string.

    Canonical form (§11 posture): exactly 10 fractional digits, no exponent,
    sign-cleaned zero — matching the S04 store format (``f"{d:.10f}"``).
    Values carrying more than 10 fractional digits are rejected, not
    silently rounded away.
    """
    d = _to_decimal(value, field, symbol)
    exp = d.as_tuple().exponent
    if not isinstance(exp, int) or exp < _MAX_FRAC_SCALE_NEG:
        raise ValueError(
            f"{symbol}: {field!r} {value!r} exceeds 10 decimal places (§11)"
        )
    s = format(d, "f")  # already carries any minus sign
    whole, _, frac = s.partition(".")
    return f"{whole}.{frac:<010s}"


# --- ToolCallLogger — sibling of src.budget.LlmCallLogger (S04b) -----------------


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
    """Append-only JSONL audit writer: one line per tool call (§12 [S05]).

    Fields: ts, tool, args (JSON-safe, secrets-free), latency_ms, ok.
    ``args`` is the raw-input echo, str-coerced via ``default=str`` (the
    ``src.agent._safe_args``/news_client contract): odd non-JSON values
    (set, datetime, …) must never break the audit line.
    Clock injectable via ``set_clock`` — same fake-clock pattern as
    ``src.budget``.
    """

    def __init__(self, path: Path, clock: Callable[[], datetime] | None = None) -> None:
        self.path = path
        self._clock = clock or (lambda: datetime.now(UTC))
        self._fh: IO[str] | None = None

    def set_clock(self, fn: Callable[[], datetime]) -> None:
        self._clock = fn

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
        """One JSONL line per call; floats-free, secrets-free."""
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


# --- tool registry (plain functions; wrapped variants injected in S07) ----------

TOOL_NAMES: tuple[str, ...] = (
    "list_watchlist",
    "get_quote",
    "get_history",
    "get_fx_rate",
    "get_profile",
)


def _cfg() -> config.WatchlistConfig:
    """Loader re-hit per call: user watchlist edits apply on the next call."""
    return config.load_watchlist_config()


def guard_symbol(symbol: str, cfg: config.WatchlistConfig | None = None) -> str:
    """§11 gate: normalized-allowlisted or concrete ValueError, pre-API."""
    normalized = config.normalize_symbol(symbol)
    if not (_cfg() if cfg is None else cfg).is_allowed(normalized):
        raise ValueError(
            f"symbol not in config allowlist (watchlist ∪ sector.index_proxies"
            f" ∪ fx pairs): {normalized}"
        )
    return str(normalized)


#: Hard ceiling for any single yfinance network read (§S04): a hung TLS
#: socket must become a failed tool call, not a frozen supervisor.
_YF_SOCKET_TIMEOUT_S = 30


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


def _yf_module() -> Any:
    """Return the yfinance module (stubbed into sys.modules by tests).

    Sets a process-wide socket default timeout first: yfinance reads can
    otherwise idle forever on a dead connection (observed as CLOSE-WAIT
    to Yahoo with 0% CPU, freezing the whole supervisor tick). The
    timeout makes any such read fail fast and land in the cycle's
    error/dead-letter path instead.
    """
    if "yfinance" in sys.modules:
        yf = sys.modules["yfinance"]
    else:
        import yfinance as yf

    if socket.getdefaulttimeout() is None:
        socket.setdefaulttimeout(_YF_SOCKET_TIMEOUT_S)
    return yf


def _read_info_attr(info: dict[str, Any] | object, attr: str) -> Any:
    if isinstance(info, dict):
        return info.get(attr)
    return getattr(info, attr, None)


def _fi_attr(fi: object, attr: str, default: object) -> object:
    """Read a FastInfo attr; dict-like shapes use subscript, objects attrs."""
    if fi is None:
        return default
    if isinstance(fi, dict):
        return fi.get(attr, default)
    return getattr(fi, attr, default)


def _clean_ms(v: object) -> str | None:
    """marketState → 'REGULAR'/'CLOSED'/... (None when absent/unshaped)."""
    return v.strip().upper() if isinstance(v, str) and v.strip() else None


# --- tools -----------------------------------------------------------------------


def list_watchlist() -> dict[str, Any]:
    """Watchlist symbols + the full §11 allowlist + fx pair map (§4.1).

    Reads config only — no network. The ``fx_pairs`` map lets the caller
    translate quote currencies to yfinance pairs before :func:`get_fx_rate`.
    """
    return _timed("list_watchlist", {}, _list_watchlist_impl)


def _list_watchlist_impl() -> dict[str, Any]:
    cfg = _cfg()
    return {
        "watchlist": [str(s) for s in cfg.symbols],
        "allowed": sorted(cfg.allowlist()),
        "fx_pairs": {
            str(k): str(v) for k, v in (cfg.fx.pairs.items() if cfg.fx else [])
        },
    }


def get_quote(symbol: str) -> dict[str, Any]:
    """Fast quote for an allowlisted symbol (yfinance ``Ticker.fast_info``).

    Guarded pre-API (§11); money values cross :func:`_to_decimal`; price
    fields are decimal-strings, never floats. ``market_state`` reflects the
    listing venue when the payload carries it (CLOSED/REGULAR/...),
    ``unknown`` otherwise. Unavailable price ⇒ structured error payload,
    never a fabricated value.
    """
    return _timed("get_quote", {"symbol": symbol}, lambda: _get_quote_impl(symbol))


def _get_quote_impl(symbol: str) -> dict[str, Any]:
    allowed_symbol = guard_symbol(symbol)
    yf = _yf_module()
    ticker = yf.Ticker(allowed_symbol)
    fi = getattr(ticker, "fast_info", None)
    raw: dict[str, Any] = {}
    if fi is not None:
        keys = fi.keys() if callable(getattr(fi, "keys", None)) else ()
        for key in keys:
            try:
                raw[str(key)] = fi[key]
            except Exception:  # per-key payload holes are fine
                continue
    # camelCase fast_info keys → snake_case payload keys; money-only
    # fields convert through the boundary (strings may name a currency).
    # Attr-style fallback path for dict-less FastInfo stubs (yfinance's
    # FastInfo exposes pythonic attrs; absent ⇒ sentinel, not None, so
    # a genuine None payload value is distinguishable from unset).
    missing = object()
    src = raw or {
        "lastPrice": _fi_attr(fi, "last_price", missing),
        "currency": _fi_attr(fi, "currency", missing),
        "exchange": _fi_attr(fi, "exchange", missing),
        "previousClose": _fi_attr(fi, "previous_close", missing),
        "yearHigh": _fi_attr(fi, "year_high", missing),
        "yearLow": _fi_attr(fi, "year_low", missing),
        "marketCap": _fi_attr(fi, "market_cap", missing),
    }
    money_fields = {
        "lastPrice": "last_price",
        "previousClose": "previous_close",
        "yearHigh": "year_high",
        "yearLow": "year_low",
        "marketCap": "market_cap",
    }
    result: dict[str, Any] = {"symbol": allowed_symbol}
    for camel, snake in money_fields.items():
        v = src.get(camel)
        if v is not None and v is not missing:
            result[snake] = _dec_str(v, snake, allowed_symbol)
    for attr in ("currency", "exchange"):
        v = src.get(attr)
        if v is not None and v is not missing:
            result[attr] = str(v)
    if "last_price" not in result:
        return {"symbol": allowed_symbol, "error": "no quote data"}
    info = getattr(ticker, "info", None) or {}
    result["market_state"] = (
        _clean_ms(_read_info_attr(info, "marketState"))
        or _clean_ms(getattr(ticker, "market_state", None))
        or _clean_ms(raw.get("marketState"))
        or "unknown"
    )
    return result


def get_history(symbol: str, timeframe: str = "1d", limit: int = 720) -> dict[str, Any]:
    """Capped OHLCV read from the per-symbol candle store (data/candles/).

    Serve-from-store only — a read tool never ingests and never calls
    yfinance (S04 writers own that path). Missing or empty store ⇒
    ``{"error": "no data; run ingest"}``. Prices are decimal-strings read
    from the S04 schema; volume stays int. At most 720 most-recent bars,
    oldest → newest, with ``newest_ts``/``oldest_ts`` echoed so callers
    (LLMs included) cannot mistake the oldest row for current data.
    """
    return _timed(
        "get_history",
        {"symbol": symbol, "timeframe": timeframe, "limit": limit},
        lambda: _get_history_impl(symbol, timeframe, limit),
    )


_HISTORY_CAP = 720
# Values carrying more than 10 fractional digits are rejected, not rounded.
_MAX_FRAC_SCALE_NEG = -10


def _get_history_impl(symbol: str, timeframe: str, limit: int) -> dict[str, Any]:
    if timeframe not in ("1d", "1h"):
        raise ValueError(f"timeframe must be '1d' or '1h', got {timeframe!r}")
    if limit < 1:
        raise ValueError(f"limit must be ≥ 1, got {limit}")
    allowed_symbol = guard_symbol(symbol)
    limit = min(limit, _HISTORY_CAP)
    path = candle_path(CANDLES_DIR, allowed_symbol)
    if not path.exists():
        return {"symbol": allowed_symbol, "error": "no data; run ingest"}
    conn = open_store(path)
    try:
        rows = conn.execute(
            "SELECT ts, open, high, low, close, volume FROM candles "
            "ORDER BY ts DESC LIMIT ?",
            (limit,),
        ).fetchall()
    finally:
        conn.close()
    bars = [
        {
            "ts": str(r["ts"]),
            "open": _dec_str(r["open"], "open", allowed_symbol),
            "high": _dec_str(r["high"], "high", allowed_symbol),
            "low": _dec_str(r["low"], "low", allowed_symbol),
            "close": _dec_str(r["close"], "close", allowed_symbol),
            "volume": int(r["volume"]),
        }
        for r in rows
    ]
    if not bars:
        return {
            "symbol": allowed_symbol,
            "timeframe": timeframe,
            "error": "no data; run ingest",
        }
    bars.reverse()  # oldest → newest
    # cadence honesty for the store seam: one store can hold 1d + 1h rows
    # (no timeframe column in the S04 schema) — tag what was actually read
    return {
        "symbol": allowed_symbol,
        "timeframe": timeframe,
        "bars": bars,
        "count": len(bars),
        "capped": len(bars) == _HISTORY_CAP,
        "newest_ts": bars[-1]["ts"],
        "oldest_ts": bars[0]["ts"],
        **_cadence_tags([b["ts"] for b in bars]),
    }


def get_fx_rate(pair: str) -> dict[str, Any]:
    """Latest single-row FX rate for a config-listed yfinance pair.

    The pair argument must itself be allowlisted (fx-pairs live in the §11
    domain, e.g. ``EURUSD=X`` from ``config.watchlist.yaml``, §7). Rate
    crosses :func:`_to_decimal`; unavailable ⇒ structured error payload.
    """
    return _timed("get_fx_rate", {"pair": pair}, lambda: _get_fx_rate_impl(pair))


def _get_fx_rate_impl(pair: str) -> dict[str, Any]:
    allowed_pair = guard_symbol(pair)
    yf = _yf_module()
    ticker = yf.Ticker(allowed_pair)
    fi = getattr(ticker, "fast_info", None)
    rate: object | None = None
    if fi is not None:
        for key in ("last_price", "lastPrice", "previous_close", "previousClose"):
            v = _fast_info_get(fi, key)
            if v is not None:
                rate = v
                break
    if rate is None:
        return {"pair": allowed_pair, "error": "no fx rate"}
    return {"pair": allowed_pair, "rate": _dec_str(rate, "rate", allowed_pair)}


def _fast_info_get(fi: object, key: str) -> object | None:
    """Read one FastInfo value — dict-subscript or attribute, both shapes."""
    if fi is None:
        return None
    if isinstance(fi, dict):
        return fi.get(key)
    if callable(getattr(fi, "__getitem__", None)):
        try:
            return fi[key]  # type: ignore[index]
        except (KeyError, IndexError, TypeError):
            pass
        except Exception:  # defensive; payload shapes vary
            return None
    return getattr(fi, key, None)


def get_profile(symbol: str) -> dict[str, Any]:
    """Static company profile for an allowlisted symbol (yfinance ``info``).

    Read-only metadata: name, sector, industry, exchange, quote currency,
    optional marketCap (decimal-string when present). Guarded pre-API.
    """
    return _timed("get_profile", {"symbol": symbol}, lambda: _get_profile_impl(symbol))


def _get_profile_impl(symbol: str) -> dict[str, Any]:
    allowed_symbol = guard_symbol(symbol)
    yf = _yf_module()
    ticker = yf.Ticker(allowed_symbol)
    info = getattr(ticker, "info", None)
    if callable(info):  # yfinance >=0.2.x may expose info as a method
        try:
            info = info()
        except Exception:  # info failures yield an empty profile, not a raise
            info = {}
    if callable(getattr(ticker, "get_info", None)):
        try:
            fallback = ticker.get_info()
        except Exception:
            fallback = {}
        # prefer whichever mapping actually carries data
        info = fallback if (fallback and not (info or {})) else (info or fallback or {})
    payload: dict[str, Any] = {"symbol": allowed_symbol}
    for field in (
        "name",
        "sector",
        "industry",
        "exchange",
        "currency",
        "website",
    ):
        key = {"name": "longName"}.get(field, field)
        v = _read_info_attr(info, key)
        if v is None and field == "name":
            v = _read_info_attr(info, "shortName")
        payload[field] = v
    mc = _read_info_attr(info, "marketCap")
    payload["market_cap"] = (
        _dec_str(mc, "market_cap", allowed_symbol) if mc is not None else None
    )
    # exchange: yfinance may name the venue differently per feed — carry
    # it verbatim; MARK gating is config-calendar based, not venue-string.
    return payload


TOOLS: dict[str, Callable[..., Any]] = {
    "list_watchlist": list_watchlist,
    "get_quote": get_quote,
    "get_history": get_history,
    "get_fx_rate": get_fx_rate,
    "get_profile": get_profile,
}


# --- Done check (§12 [S05]): "compare IFX.DE vs INTC month-over-month" -----------


def compare_month_over_month(
    symbols: str | list[str], cfg: Any = None
) -> dict[str, Any]:
    """MoM close comparison across allowlisted symbols — store-only.

    "compare IFX.DE vs INTC month-over-month" (§12 [S05] *Done:*): for each
    symbol take the latest stored close and the close ≥ 30 days earlier
    (exact-or-earlier bar), return the Decimal ``pct_change``; ties break to
    the **newer** bar (latest-in-window). Reads only the candle stores —
    no yfinance, no ingest, no writes. Missing/short stores yield the
    structured ``{"error": "no data; run ingest"}`` row instead of failing
    the whole comparison. Not financial advice — proposals-only research.
    """
    args = {"symbols": [symbols] if isinstance(symbols, str) else list(symbols)}

    def run() -> dict[str, Any]:
        checked = [guard_symbol(s, cfg) for s in args["symbols"]]
        return {"symbols": checked, "rows": {s: _mom_row(s) for s in checked}}

    return _timed("compare_month_over_month", args, run)


_MIN_BARS_FOR_MOM = 2


def _timeframes_of(tss: list[str]) -> set[str]:
    """Distinct UTC times-of-day (HH:MM) in the given bar timestamps.

    Cadence honesty for the store seam (docstring): ``candle_path()`` is
    timeframe-blind, so one store may hold 1d *and* 1h rows; the marker
    exposes what was actually read instead of a silently assumed cadence.
    """
    out: set[str] = set()
    for ts in tss:
        h, mm, _ = datetime.fromisoformat(ts).strftime("%H:%M:%S").split(":")
        out.add(f"{h}:{mm}")
    return out


def _cadence_tags(tss: list[str]) -> dict[str, Any]:
    """Store-mixing marker: ``timeframes`` list + ``mixed_cadence`` flag."""
    tfs = sorted(_timeframes_of(tss))
    return {"timeframes": tfs, "mixed_cadence": len(tfs) > 1}


def _mom_row(symbol: str) -> dict[str, Any]:
    path = candle_path(CANDLES_DIR, symbol)
    if not path.exists():
        return {"error": "no data; run ingest"}
    conn = open_store(path)
    try:
        pairs = [
            (str(r["ts"]), str(r["close"]))
            for r in conn.execute(
                "SELECT ts, close FROM candles ORDER BY ts ASC"
            ).fetchall()
        ]
    finally:
        conn.close()
    if len(pairs) < _MIN_BARS_FOR_MOM:
        return {"error": "no data; run ingest"}
    latest_ts, latest_close = pairs[-1]
    target = datetime.fromisoformat(latest_ts) - timedelta(days=30)
    prev_ts, prev_close = pairs[0]
    for ts, close in pairs:
        if datetime.fromisoformat(ts) > target:
            break
        prev_ts, prev_close = ts, close
    a = _to_decimal(latest_close, "close", symbol)
    b = _to_decimal(prev_close, "close", symbol)
    if b == 0:
        # invalid data, not missing data — a distinct tag for callers
        return {"error": "invalid data: zero close"}
    return {
        "last_ts": latest_ts,
        "last_close": _dec_str(a, "close", symbol),
        "prev_ts": prev_ts,
        "prev_close": _dec_str(b, "close", symbol),
        "pct_change": str((a / b - 1).quantize(Decimal("0.0001"))),
        **_cadence_tags([ts for ts, _ in pairs]),
    }
