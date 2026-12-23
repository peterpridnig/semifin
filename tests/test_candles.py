"""S04 — src/candles.py: idempotent per-symbol OHLCV stores under data/candles/.

Done criteria (§12 [S04]): re-run adds 0 duplicates; gap report works; floats
never reach money columns (decimal-strings only, §11).
"""

from decimal import Decimal
from pathlib import Path

import pytest

from src import candles

# --- schema + idempotency -----------------------------------------------------------------


def test_open_store_creates_schema(tmp_path: Path) -> None:
    conn = candles.open_store(candles.candle_path(tmp_path, "IFX.DE"))
    names = {
        r["name"]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "candles" in names
    conn.close()


def test_upsert_is_idempotent_zero_duplicates(tmp_path: Path) -> None:
    """S04 Done: re-run adds 0 duplicates."""
    bars = [
        ("2026-12-01T00:00:00+00:00", "41.20", "42.00", "40.90", "41.75", 1_000_000),
        ("2026-12-02T00:00:00+00:00", "41.75", "43.10", "41.60", "43.01", 900_000),
    ]
    path = candles.candle_path(tmp_path, "IFX.DE")
    conn = candles.open_store(path)
    try:
        n1 = candles.upsert_bars(conn, "IFX.DE", bars)
        n2 = candles.upsert_bars(conn, "IFX.DE", bars)  # identical re-run
        count = conn.execute("SELECT COUNT(*) AS n FROM candles").fetchone()["n"]
    finally:
        conn.close()
    assert n1 == 2
    assert n2 == 2  # rewritten, not appended
    assert count == 2  # 0 duplicates added


def test_upsert_revised_bar_replaces_values(tmp_path: Path) -> None:
    conn = candles.open_store(candles.candle_path(tmp_path, "INTC"))
    try:
        candles.upsert_bars(
            conn,
            "INTC",
            [("2026-12-01T00:00:00+00:00", "41.20", "42", "41", "41.9", 5)],
        )
        candles.upsert_bars(
            conn,
            "INTC",
            [("2026-12-01T00:00:00+00:00", "41.20", "42", "41", "41.95", 7)],
        )
        row = conn.execute("SELECT close, volume FROM candles").fetchone()
    finally:
        conn.close()
    assert row["close"] == "41.95" and row["volume"] == 7


# --- money boundary ------------------------------------------------------------------------


def test_float_price_rejected(tmp_path: Path) -> None:
    conn = candles.open_store(candles.candle_path(tmp_path, "MXL"))
    with pytest.raises(TypeError, match="never float"):
        candles.upsert_bars(
            conn,
            "MXL",
            [("2026-12-01T00:00:00+00:00", 41.20, "42.0", "41.0", "41.9", 5)],
        )
    conn.close()


def test_decimal_and_string_prices_accepted(tmp_path: Path) -> None:
    conn = candles.open_store(candles.candle_path(tmp_path, "AMS.SW"))
    try:
        candles.upsert_bars(
            conn,
            "AMS.SW",
            [
                (
                    "2026-12-01T00:00:00+00:00",
                    Decimal("18.01"),
                    "18.10",
                    "17.95",
                    "18.05",
                    100,
                )
            ],
        )
        row = conn.execute("SELECT open FROM candles").fetchone()
    finally:
        conn.close()
    assert row["open"] == "18.01"


def test_bad_volume_or_ts_rejected(tmp_path: Path) -> None:
    conn = candles.open_store(candles.candle_path(tmp_path, "IFX.DE"))
    try:
        with pytest.raises(ValueError, match="volume"):
            candles.upsert_bars(conn, "IFX.DE", [("t1", "1", "1", "1", "1", -5)])
        with pytest.raises(ValueError, match="ts"):
            candles.upsert_bars(conn, "IFX.DE", [(123, "1", "1", "1", "1", 5)])
    finally:
        conn.close()


# --- NaN/Inf poison-row defense (S04 review blocker) ---------------------------------------


def test_non_finite_price_string_rejected_at_upsert(tmp_path: Path) -> None:
    conn = candles.open_store(candles.candle_path(tmp_path, "IFX.DE"))
    try:
        with pytest.raises(ValueError, match="non-finite"):
            candles.upsert_bars(conn, "IFX.DE", [("t1", "NaN", "42", "41", "41.9", 5)])
        with pytest.raises(ValueError, match="non-finite"):
            candles.upsert_bars(conn, "IFX.DE", [("t1", "41.2", "42", "41", "Inf", 5)])
        count = conn.execute("SELECT COUNT(*) AS n FROM candles").fetchone()["n"]
    finally:
        conn.close()
    assert count == 0  # poison never stored


def test_non_finite_dec_rejected(tmp_path: Path) -> None:
    conn = candles.open_store(candles.candle_path(tmp_path, "IFX.DE"))
    try:
        with pytest.raises(ValueError, match="non-finite"):
            candles.upsert_bars(
                conn, "IFX.DE", [("t1", Decimal("NaN"), "42", "41", "41.9", 5)]
            )
    finally:
        conn.close()


def test_nnan_bars_skipped_in_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    """NaN rows (holidays/untraded bars) are skipped, not stored or crashy."""
    import sys
    import types

    class _FakeTimestamp:
        def __init__(self, s: str) -> None:
            self._s = s

        def isoformat(self) -> str:
            return self._s

    rows = [
        {"Open": 41.2, "High": 42.0, "Low": 40.9, "Close": 41.75, "Volume": 1000},
        # NaN row: pandas carries np.float64("nan"), not None
        {
            "Open": float("nan"),
            "High": float("nan"),
            "Low": float("nan"),
            "Close": float("nan"),
            "Volume": float("nan"),
        },
        {"Open": 41.8, "High": 42.2, "Low": 41.5, "Close": 42.0, "Volume": 2000},
    ]

    class FakeTicker:
        def __init__(self, symbol: str) -> None:
            pass

        def history(self, period: str, interval: str, auto_adjust: bool):
            return _NanDF(rows)

    class _FakeIndexTZ:
        tz = None

        def tz_localize(self, tz: str):
            self.tz = tz
            return self

        tz_convert = tz_localize

        def __iter__(self):
            return iter(self.parent_rows)

    class _NanDF:
        def __init__(self, rws: list[dict]) -> None:
            self._rows = rws
            self.empty = not rws
            self.index = _FakeIndexTZ()
            self.index.parent_rows = [
                _FakeTimestamp(f"2026-12-0{i + 1}T00:00:00+00:00")
                for i in range(len(rws))
            ]

        def iterrows(self):
            return zip(self.index, self._rows, strict=True)

    fake_mod = types.ModuleType("yfinance")
    fake_mod.Ticker = FakeTicker
    monkeypatch.setitem(sys.modules, "yfinance", fake_mod)

    bars = candles.fetch_bars("IFX.DE", "1d", period="5d")
    assert len(bars) == 2  # the NaN row skipped
    assert all(not any("NaN" in s for s in b[1:5]) for b in bars)  # no poison


# --- boundary converters -------------------------------------------------------------------


def test_fetch_bars_converts_floats_to_decimal_strings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """yfinance is imported inside fetch_bars; patch its import hook surface
    by injecting a stub module into sys.modules (no network)."""
    import sys
    import types

    rows = [
        {
            "Open": 41.2,
            "High": 42.0,
            "Low": 40.9,
            "Close": 41.75,
            "Volume": 1_000,
        }
    ]

    class FakeTicker:
        def __init__(self, symbol: str) -> None:
            pass

        def history(self, period: str, interval: str, auto_adjust: bool):
            return _FakeDF(rows)

    class _FakeIndexTZ:
        tz = None

        def tz_localize(self, tz: str):
            self.tz = tz
            return self

        tz_convert = tz_localize

        def __iter__(self):
            # one fake timestamp per row (enumerated in iterrows)
            return iter(_FakeTimestamp() for _ in self.parent_rows)  # type: ignore[attr-defined]

    class _FakeTimestamp:
        def isoformat(self) -> str:
            return "2026-12-01T00:00:00+00:00"

    class _FakeDF:
        def __init__(self, rws: list[dict]) -> None:
            self._rows = rws
            self.empty = not rws
            self.index = _FakeIndexTZ()
            self.index.parent_rows = rws  # type: ignore[attr-defined]

        def iterrows(self):
            return zip(self.index, self._rows, strict=True)

    fake_mod = types.ModuleType("yfinance")
    fake_mod.Ticker = FakeTicker
    monkeypatch.setitem(sys.modules, "yfinance", fake_mod)

    bars = candles.fetch_bars("IFX.DE", "1d", period="5d")
    assert bars, "fake rows should survive the boundary conversion"
    ts, o, h, low, c, vol = bars[0]
    assert o == "41.2000000000" and c == "41.7500000000"
    assert all(not any(ch in s for ch in "eE") for s in (o, h, low, c))
    assert vol == 1_000 and ts.endswith("+00:00")


def test_fetch_bars_unknown_timeframe_rejected() -> None:
    with pytest.raises(ValueError, match="timeframe"):
        candles.fetch_bars("IFX.DE", "5m")  # type: ignore[arg-type]


# --- gap report -----------------------------------------------------------------------------


def test_gap_report_empty_and_filled(tmp_path: Path) -> None:
    bars = [("2026-12-01T00:00:00+00:00", "41.2", "42", "40.9", "41.75", 10)]
    candles.ingest_symbol  # noqa: B018  (attribute exists; network-free test path)
    conn = candles.open_store(candles.candle_path(tmp_path, "IFX.DE"))
    try:
        candles.upsert_bars(conn, "IFX.DE", bars)
    finally:
        conn.close()
    rep = candles.gap_report(tmp_path, ["IFX.DE", "MXL"])
    by = {r["symbol"]: r for r in rep}
    assert by["MXL"]["bars"] == 0 and "no store yet" in by["MXL"]["note"]
    assert by["IFX.DE"]["bars"] == 1
    assert by["IFX.DE"]["last_close"] == "41.7500000000"
