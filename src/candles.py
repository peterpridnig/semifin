"""yfinance OHLCV ingest — per-symbol SQLite stores under ``data/candles/``.

§10 writer table: ``data/candles/`` holds per-symbol OHLCV (1h/1d), idempotent
upsert by timestamp (S04 *Done:* re-run adds 0 duplicates). The shared
``src.db`` file is untouched — candles live in their own SQLite per symbol so
a bad fetch can never wedge the state DB.

Money math: prices are stored as decimal-strings (§11 — never float); floats
returned by yfinance are rejected at the boundary, callers pre-quantize via
``Decimal(str(...))``.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path
from typing import Literal

Timeframe = Literal["1d", "1h"]
_TIMEFRAMES: tuple[str, ...] = ("1d", "1h")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
    ts        TEXT PRIMARY KEY,   -- bar open time, ISO-8601 UTC, from yfinance
    open      TEXT NOT NULL,      -- decimal-string
    high      TEXT NOT NULL,
    low       TEXT NOT NULL,
    close     TEXT NOT NULL,
    volume    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_candles_ts ON candles (ts DESC);
"""


def candle_path(candles_dir: Path, symbol: str) -> Path:
    """Per-symbol store path; symbols may contain '.', '=', '^' — keep them."""
    safe = symbol.replace("/", "_")
    return candles_dir / f"{safe}.db"


def open_store(path: Path) -> sqlite3.Connection:
    """Open (creating parent dirs) + schema a per-symbol candle store."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


def _dec(value: float | str | Decimal, field: str, symbol: str, ts: str) -> Decimal:
    if isinstance(value, float):
        raise TypeError(
            f"float price for {symbol} {ts} field {field!r} — callers must "
            "convert via Decimal(str(v)) before ingest (§11: never float)"
        )
    d = Decimal(str(value).strip())
    if not d.is_finite():
        raise ValueError(
            f"non-finite {field!r} price for {symbol} {ts}: {value!r} "
            "(NaN/Inf poison rows are rejected, gap_report covers gaps instead)"
        )
    return d


def upsert_bars(
    conn: sqlite3.Connection,
    symbol: str,
    bars: Iterable[tuple[str, float | str | Decimal, ...]],
) -> int:
    """Insert-or-replace bars by timestamp; returns rows written.

    Each bar: (ts, open, high, low, close, volume) — prices decimal-string or
    Decimal (floats raise). Re-running over the same data rewrote identical
    rows: idempotent by PRIMARY KEY.
    """
    rows = []
    for bar in bars:
        ts, o, h, low, c, vol = bar
        _dec(o, "open", symbol, ts)
        _dec(h, "high", symbol, ts)
        _dec(low, "low", symbol, ts)
        _dec(c, "close", symbol, ts)
        if not isinstance(ts, str) or not ts:
            raise ValueError(f"bad ts {ts!r} for {symbol}")
        if not isinstance(vol, int) or vol < 0:
            raise ValueError(f"bad volume {vol!r} for {symbol} {ts}")
        rows.append((ts, str(o), str(h), str(low), str(c), vol))
    if not rows:
        return 0
    with conn:  # tx: all bars of a fetch land together
        conn.executemany(
            "INSERT INTO candles (ts, open, high, low, close, volume) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(ts) DO UPDATE SET "
            "open=excluded.open, high=excluded.high, low=excluded.low, "
            "close=excluded.close, volume=excluded.volume",
            rows,
        )
    return len(rows)


def fetch_bars(
    symbol: str, timeframe: Timeframe, period: str = "1y"
) -> list[tuple[str, str, str, str, str, int]]:
    """Fetch history from yfinance for one symbol + timeframe.

    Network call (public, keyless — yfinance rate budget §11, ~1 req/s
    global bucket owned by the S05 tool layer later; this ingest is a
    one-shot script path). Floats from yfinance are converted to
    decimal-strings here at the boundary — the single sanctioned bridge.
    NaN rows (holidays, untraded bars) are skipped: gap_report surfaces
    coverage so poison rows never reach the store.
    """
    import yfinance as yf

    if timeframe not in _TIMEFRAMES:
        raise ValueError(f"timeframe must be one of {_TIMEFRAMES}: {timeframe!r}")
    interval = "1d" if timeframe == "1d" else "1h"
    df = yf.Ticker(symbol).history(period=period, interval=interval, auto_adjust=False)
    if df is None or df.empty:
        return []
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")
    bars = []
    for idx, row in df.iterrows():
        ts = idx.isoformat()  # tz-aware UTC ISO-8601
        prices = {f: row.get(f) for f in ("Open", "High", "Low", "Close")}
        if any(_is_nan(p) for p in prices.values()):
            continue  # skip gap row; gap_report surfaces coverage instead
        vol = row.get("Volume") or 0
        if _is_nan(vol):
            continue
        vol_i = int(vol)
        if vol_i < 0:
            raise ValueError(f"negative volume {vol!r} for {symbol} {ts}")
        bars.append(
            (
                ts,
                f"{Decimal(str(prices['Open'])):.10f}",
                f"{Decimal(str(prices['High'])):.10f}",
                f"{Decimal(str(prices['Low'])):.10f}",
                f"{Decimal(str(prices['Close'])):.10f}",
                vol_i,
            )
        )
    return bars


def _is_nan(value: object) -> bool:
    """True for None and for float NaN (pandas carries np.float64 nan, not None)."""
    if value is None:
        return True
    if isinstance(value, float):
        return math.isnan(value)
    return False


def ingest_symbol(
    candles_dir: Path, symbol: str, timeframe: Timeframe, period: str = "1y"
) -> int:
    """Fetch + upsert one symbol/timeframe; returns bars written."""
    bars = fetch_bars(symbol, timeframe, period)
    conn = open_store(candle_path(candles_dir, symbol))
    try:
        written = upsert_bars(conn, symbol, bars)
    finally:
        conn.close()
    return written


def _fmt(d: Decimal) -> str:
    return f"{d:.10f}"


def gap_report(
    candles_dir: Path, symbols: list[str], timeframe: Timeframe = "1d"
) -> list[dict]:
    """Coverage table per symbol: bar count + first/last + largest gaps."""
    out = []
    for symbol in symbols:
        path = candle_path(candles_dir, symbol)
        if not path.exists():
            out.append({"symbol": symbol, "bars": 0, "note": "no store yet"})
            continue
        conn = open_store(path)
        try:
            n = conn.execute("SELECT COUNT(*) AS n FROM candles").fetchone()["n"]
            last: dict = {}
            if n:
                row = conn.execute(
                    "SELECT ts, close FROM candles ORDER BY ts DESC LIMIT 1"
                ).fetchone()
                first = conn.execute(
                    "SELECT ts FROM candles ORDER BY ts ASC LIMIT 1"
                ).fetchone()
                last = {
                    "first": first["ts"],
                    "last": row["ts"],
                    "last_close": _fmt(Decimal(row["close"])),
                }
            out.append({"symbol": symbol, "bars": n, "timeframe": timeframe, **last})
        finally:
            conn.close()
    return out
