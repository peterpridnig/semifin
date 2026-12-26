"""S05 — skills/semifin/market_client.py: registry, guard, store reads, audit.

Done criteria (§12 [S05]): "compare IFX.DE vs INTC month-over-month" works
(the fakes-based equivalent runs below); §11 guard rejects pre-API; money
crosses the boundary decimal-only (NaN/Inf rejected); the read path never
ingests; every tool call leaves one audit JSONL line.

All yfinance access is stubbed via ``sys.modules["yfinance"]`` (same pattern
as ``tests/test_candles.py`` — no network); candle stores are faked into
``tmp_path`` (S04 schema, decimal-strings); audit timestamps use the
``tests/fakes/fake_clock.py`` pattern.
"""

from __future__ import annotations

import json
import sys
import tempfile
import types
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

import skills.semifin.market_client as mc
from skills.semifin import config
from skills.semifin.config import load_watchlist_config
from src import candles
from tests.fakes.fake_clock import fake_clock

_Q = Decimal("0.0001")  # pct_change quantum (market_client._pct)


# --- fixtures ----------------------------------------------------------------------


@pytest.fixture()
def cfg() -> config.WatchlistConfig:
    return load_watchlist_config()


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point audit log + candle reads at tmp_path; deterministic clock."""
    mc.set_log_path(tmp_path / "logs" / "tool_calls.jsonl")
    mc.set_candles_dir(tmp_path / "data" / "candles")
    mc.set_clock(fake_clock())
    yield tmp_path
    mc.set_clock(lambda: datetime.now(UTC))


def write_bars(
    tmp_path: Path,
    symbol: str,
    bars: list[tuple[str, str, str, str, str, int]],
) -> None:
    """Shape a real S04 candle store under the tmp candles dir."""
    conn = candles.open_store(mc.candle_path(mc.CANDLES_DIR, symbol))
    try:
        candles.upsert_bars(conn, symbol, bars)
    finally:
        conn.close()


def audit_lines(tmp_path: Path) -> list[dict]:
    p = tmp_path / "logs" / "tool_calls.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]


def stub_yfinance(
    monkeypatch: pytest.MonkeyPatch, ticker: object | None = None
) -> dict[str, int]:
    """Minimal yfinance stub module in sys.modules; records Ticker() calls."""
    calls = {"ticker": 0}

    class StubTicker:
        def __init__(self, symbol: str) -> None:
            calls["ticker"] += 1

        def __getattr__(self, name: str) -> object:
            if ticker is not None:
                return getattr(ticker, name)
            raise AttributeError(name)

    module = types.ModuleType("yfinance")
    module.Ticker = StubTicker  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yfinance", module)
    return calls


def stub_yfinance_dict_fi(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, object]
) -> dict[str, int]:
    """yfinance stub whose Ticker exposes a dict-shaped FastInfo + info."""

    class StubFI:
        def __init__(self, data: dict[str, object]) -> None:
            self._d = data

        def keys(self) -> tuple[str, ...]:
            return tuple(self._d)

        def __getitem__(self, key: str) -> object:
            return self._d[key]

    class StubTicker:
        def __init__(self, symbol: str) -> None:
            calls["ticker"] += 1
            self.info = payload.get("_info", {})  # type: ignore[attr-defined]
            fi = {k: v for k, v in payload.items() if not k.startswith("_")}
            self.fast_info = StubFI(fi)  # type: ignore[attr-defined]
            for extra in ("market_state",):
                if extra in payload:
                    setattr(self, extra, payload[extra])

    calls = {"ticker": 0}
    module = types.ModuleType("yfinance")
    module.Ticker = StubTicker  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yfinance", module)
    return calls


# --- registry -----------------------------------------------------------------------


def test_registry_shape_matches_s07_hop_contract() -> None:
    """Plain-function registry: the five §4.1 read tools, dict[str, callable]."""
    assert set(mc.TOOLS) == set(mc.TOOL_NAMES)
    assert mc.TOOL_NAMES == (
        "list_watchlist",
        "get_quote",
        "get_history",
        "get_fx_rate",
        "get_profile",
    )
    assert all(callable(v) for v in mc.TOOLS.values())
    assert all(not hasattr(v, "__await__") for v in mc.TOOLS.values())  # sync


def test_list_watchlist_reads_config_only(env: Path) -> None:
    """No network, no yfinance: config is the sole source (S01 loader)."""
    out = mc.list_watchlist()
    assert out["watchlist"] == ["IFX.DE", "MXL", "AMS.SW", "INTC"]
    assert "IFX.DE" in out["allowed"] and "EURUSD=X" in out["allowed"]
    assert out["fx_pairs"] == {"USD": "EURUSD=X", "CHF": "EURCHF=X"}
    assert audit_lines(env)[-1]["tool"] == "list_watchlist"


# --- §11 allowlist guard --------------------------------------------------------------


def test_get_quote_rejects_unknown_symbol_pre_api(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TSLA is not allowlisted ⇒ ValueError *before* any yfinance call (§11)."""
    calls = stub_yfinance(monkeypatch)
    with pytest.raises(ValueError, match="not in config allowlist"):
        mc.get_quote("TSLA")
    assert calls["ticker"] == 0  # rejected pre-API — no network reachable
    lines = audit_lines(env)
    assert len(lines) == 1 and lines[0]["ok"] is False  # rejects are audited too


def test_guard_normalizes_but_never_silently_passes(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Case/whitespace normalize; empties/unknowns still raise (concrete)."""
    stub_yfinance_dict_fi(
        monkeypatch, {"lastPrice": 41.75, "_info": {"marketState": "REGULAR"}}
    )
    assert mc.get_quote(" ifx.de ")["symbol"] == "IFX.DE"  # normalized passes
    for bad in ("", "tsla", "INTC/X"):
        with pytest.raises(ValueError, match="not in config allowlist"):
            mc.get_quote(bad)


def test_fx_pairs_guard_requires_config_membership(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """get_fx_rate guard: config fx pairs pass, any other pair is rejected."""
    calls = stub_yfinance_dict_fi(monkeypatch, {"lastPrice": 1.12})
    ok = mc.get_fx_rate("EURUSD=X")
    assert ok["pair"] == "EURUSD=X" and ok["rate"] == "1.1200000000"
    with pytest.raises(ValueError, match="not in config allowlist"):
        mc.get_fx_rate("GBPUSD=X")
    assert calls["ticker"] == 1  # only the allowlisted pair reached the stub


# --- get_quote: fast_info → decimal boundary -----------------------------------------


def test_get_quote_decimal_boundary_and_market_state(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Floats cross _to_decimal exactly once; prices land as decimal-strings."""
    stub_yfinance_dict_fi(
        monkeypatch,
        {
            "lastPrice": 41.75,
            "previousClose": 41.20,
            "yearHigh": 45.5,
            "currency": "EUR",
            "exchange": "DLX",
            "_info": {"marketState": "REGULAR"},
        },
    )
    q = mc.get_quote("IFX.DE")
    assert q["symbol"] == "IFX.DE"
    assert q["last_price"] == "41.7500000000"
    assert Decimal(q["last_price"]) == Decimal("41.75")
    assert q["previous_close"] == "41.2000000000"
    assert q["year_high"] == "45.5000000000"
    assert q["currency"] == "EUR" and q["market_state"] == "REGULAR"
    line = audit_lines(env)[-1]
    assert line["tool"] == "get_quote" and line["ok"] is True


def test_get_quote_attr_shaped_fast_info_also_works(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """yfinance FastInfo also exposes pythonic attrs — both shapes served."""

    class StubFI:
        last_price = 41.75
        currency = "EUR"

    module = types.ModuleType("yfinance")
    module.Ticker = lambda symbol: types.SimpleNamespace(  # type: ignore[misc]
        fast_info=StubFI(), info={"marketState": "CLOSED"}
    )
    monkeypatch.setitem(sys.modules, "yfinance", module)
    q = mc.get_quote("IFX.DE")
    assert q["last_price"] == "41.7500000000"  # attr-path fallback worked
    assert q["market_state"] == "CLOSED"


def test_get_quote_nan_rejected_at_boundary(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NaN/Inf payloads are poison (S04-review pattern): ValueError, no quote."""
    stub_yfinance_dict_fi(monkeypatch, {"lastPrice": float("nan")})
    with pytest.raises(ValueError, match="non-finite"):
        mc.get_quote("INTC")
    stub_yfinance_dict_fi(monkeypatch, {"lastPrice": float("inf")})
    with pytest.raises(ValueError, match="non-finite"):
        mc.get_quote("INTC")
    lines = audit_lines(env)
    assert len(lines) == 2 and all(x["ok"] is False for x in lines)


def test_get_quote_missing_price_returns_structured_error(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Absent price ⇒ ``{"error": ...}`` payload — nothing is fabricated."""
    stub_yfinance_dict_fi(monkeypatch, {"currency": "USD", "exchange": "NMS"})
    out = mc.get_quote("MXL")
    assert out == {"symbol": "MXL", "error": "no quote data"}
    assert audit_lines(env)[-1]["ok"] is True  # a clean structured answer


# --- get_history: store reads, 720-cap, no-ingest -------------------------------------


def test_get_history_reads_store_decimal_strings_no_floats(env: Path) -> None:
    """Store-backed history: decimal-strings (§11), oldest → newest."""
    write_bars(
        env,
        "IFX.DE",
        [
            ("2026-12-01T00:00:00+00:00", "41.20", "42.00", "40.90", "41.75", 1000),
            ("2026-12-02T00:00:00+00:00", "41.75", "43.10", "41.60", "43.01", 900),
        ],
    )
    out = mc.get_history("IFX.DE")
    assert out["symbol"] == "IFX.DE" and out["count"] == 2
    assert out["timeframe"] == "1d"
    assert out["bars"][0]["ts"] == "2026-12-01T00:00:00+00:00"  # oldest first
    assert out["oldest_ts"] == "2026-12-01T00:00:00+00:00"
    assert out["newest_ts"] == "2026-12-02T00:00:00+00:00"
    assert out["bars"][-1]["close"] == "43.0100000000"
    assert all(isinstance(b["volume"], int) for b in out["bars"])
    assert all(
        Decimal(b[f]) == Decimal(str(b[f]))
        for b in out["bars"]
        for f in ("open", "high", "low", "close")
    )


def test_get_history_capped_at_720_most_recent(env: Path) -> None:
    """§12/§4.1 cap: 750 bars in → newest 720 out, capped=True."""
    start = datetime(2024, 1, 1, tzinfo=UTC)
    bars = [
        ((start + timedelta(days=i)).isoformat(), "41", "42", "40", "41.5", 10)
        for i in range(750)
    ]
    write_bars(env, "INTC", bars)
    out = mc.get_history("INTC", limit=100_000)
    assert out["count"] == mc._HISTORY_CAP == 720
    assert out["capped"] is True
    assert out["newest_ts"] == bars[-1][0]
    assert out["bars"][0]["ts"] == (start + timedelta(days=30)).isoformat()
    assert out["bars"][-1]["ts"] == (start + timedelta(days=749)).isoformat()
    under = mc.get_history("INTC", limit=50)
    assert under["count"] == 50 and under["capped"] is False
    assert under["bars"][-1]["ts"] == out["bars"][-1]["ts"]  # newest retained


def test_get_history_missing_or_empty_store_never_ingests(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read tool never ingests: structured error, zero yfinance contact."""
    monkeypatch.setitem(sys.modules, "yfinance", None)  # import would explode
    out = mc.get_history("IFX.DE")
    assert out == {"symbol": "IFX.DE", "error": "no data; run ingest"}
    empty = candles.open_store(mc.candle_path(mc.CANDLES_DIR, "MXL"))
    empty.close()
    out2 = mc.get_history("MXL")
    assert out2["error"] == "no data; run ingest"


def test_get_history_hourly_timeframe_reads_hour_store(env: Path) -> None:
    """1h rows live in the same per-symbol store (S04 schema) and read back."""
    write_bars(
        env, "IFX.DE", [("2026-12-01T09:00:00+00:00", "41.2", "42", "41", "41.9", 5)]
    )
    out = mc.get_history("IFX.DE", timeframe="1h")
    assert out["timeframe"] == "1h" and out["count"] == 1


def test_get_history_bad_args_rejected(env: Path) -> None:
    """Bad timeframe/limit/symbol are concrete ValueErrors; no yfinance."""
    with pytest.raises(ValueError, match="timeframe"):
        mc.get_history("IFX.DE", timeframe="5m")
    with pytest.raises(ValueError, match="limit"):
        mc.get_history("IFX.DE", limit=0)
    with pytest.raises(ValueError, match="not in config allowlist"):
        mc.get_history("TSLA")


# --- get_fx_rate / get_profile ----------------------------------------------------------


def test_get_fx_rate_single_decimal_row(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_yfinance_dict_fi(monkeypatch, {"lastPrice": 0.8825})
    out = mc.get_fx_rate("EURCHF=X")
    assert out["pair"] == "EURCHF=X"
    assert out["rate"] == "0.8825000000"
    assert Decimal(out["rate"]) == Decimal("0.8825")


def test_get_fx_rate_falls_back_to_previous_close(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Weekend/illiquid feeds: last_price missing → previousClose serves."""
    stub_yfinance_dict_fi(monkeypatch, {"previousClose": 1.05})
    out = mc.get_fx_rate("EURUSD=X")
    assert out == {"pair": "EURUSD=X", "rate": "1.0500000000"}


def test_get_fx_rate_failure_is_structured(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_yfinance_dict_fi(monkeypatch, {"unrelated": True})
    out = mc.get_fx_rate("EURUSD=X")
    assert out == {"pair": "EURUSD=X", "error": "no fx rate"}


def test_get_profile_static_company_info(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_yfinance_dict_fi(
        monkeypatch,
        {
            "_info": {
                "longName": "Intel Corporation",
                "sector": "Technology",
                "industry": "Semiconductors",
                "exchange": "NMS",
                "currency": "USD",
                "marketCap": 132_500_000_000.0,
            }
        },
    )
    out = mc.get_profile("INTC")
    assert out["symbol"] == "INTC"
    assert out["sector"] == "Technology" and out["industry"] == "Semiconductors"
    assert out["exchange"] == "NMS" and out["currency"] == "USD"
    assert Decimal(out["market_cap"]) == Decimal("132500000000")


def test_get_profile_tolerates_sparse_info(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub_yfinance_dict_fi(monkeypatch, {"_info": {"shortName": "INFINEON"}})
    out = mc.get_profile("IFX.DE")
    assert out["name"] == "INFINEON"  # shortName fallback
    assert out["sector"] is None and out["market_cap"] is None


# --- audit log: one JSONL line per call, success or failure -----------------------------


def test_audit_line_written_per_call(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every tool call appends one JSONL line (ts/tool/args/latency_ms/ok)."""
    stub_yfinance_dict_fi(monkeypatch, {"lastPrice": 1.2345})
    before = len(audit_lines(env))
    mc.get_fx_rate("EURUSD=X")  # success → ok=True line
    with pytest.raises(ValueError):
        mc.get_quote("TSLA")  # guarded reject → ok=False line
    lines = audit_lines(env)
    assert len(lines) == before + 2
    ok_line, fail_line = lines[-2], lines[-1]
    assert ok_line["tool"] == "get_fx_rate" and ok_line["ok"] is True
    assert ok_line["args"] == {"pair": "EURUSD=X"}
    assert fail_line["tool"] == "get_quote" and fail_line["ok"] is False
    assert fail_line["args"] == {"symbol": "TSLA"}
    for line in (ok_line, fail_line):
        assert line["ts"] == "2026-01-05T14:00:00+00:00"  # fake clock stamp
        assert isinstance(line["latency_ms"], int) and line["latency_ms"] >= 0
        blob = json.dumps(line)
        assert not any(k in blob for k in ("api_key", "secret", "token"))


def test_audit_lines_accumulate_across_calls(env: Path) -> None:
    """One line per call — five calls, five lines (no sampling/dedup)."""
    mc.list_watchlist()
    mc.get_history("IFX.DE")
    for _ in range(3):
        mc.list_watchlist()
    lines = audit_lines(env)
    assert len(lines) == 5
    assert [line["tool"] for line in lines[2:]] == ["list_watchlist"] * 3
    assert all("ts" in line and "latency_ms" in line for line in lines)


def test_tool_call_logger_direct_usage() -> None:
    """LlmCallLogger sibling API: standalone, injectable clock, close()."""
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "tool_calls.jsonl"
        logger = mc.ToolCallLogger(p, fake_clock())
        logger.log("t1", {"a": 1}, 5, False)
        logger.log("t2", {}, 7, True, datetime(2026, 2, 1, tzinfo=UTC))
        logger.close()
        rows = [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]
        assert rows[0]["ts"].startswith("2026-01-05T14:00")  # injected clock
        assert rows[1]["ts"] == "2026-02-01T00:00:00+00:00"  # explicit ts wins
        assert rows[0]["ok"] is False and rows[1]["ok"] is True


# --- Done check (§12 [S05]): "compare IFX.DE vs INTC month-over-month" -----------------


def test_compare_month_over_month_done_check(env: Path) -> None:
    """§12 [S05] Done — "compare IFX.DE vs INTC month-over-month" works.

    Docstring-equivalent of the MoM usage (store-backed; run the S04
    ingest first in a live session)::

        out = compare_month_over_month(["IFX.DE", "INTC"])
        # out["rows"]["IFX.DE"]["pct_change"] is a Decimal quantized to 1e-4

    IFX.DE trends up, INTC trends down over the same window; ``pct_change``
    is the Decimal-quantized return of the newest close vs the newest bar
    ≥ 30 days older (ties → the newer bar). Store-only: no yfinance.
    """
    base = datetime(2026, 10, 15, tzinfo=UTC)
    ifx_bars: list[tuple[str, str, str, str, str, int]] = []
    intc_bars: list[tuple[str, str, str, str, str, int]] = []
    for i in range(61):  # daily bars: 61 days covers the 30-day lookback
        ts = (base + timedelta(days=i)).isoformat()
        c_ifx = Decimal("40.0") + Decimal(i) * Decimal("0.10")  # 40.0 → 46.0
        c_intc = Decimal("50.0") - Decimal(i) * Decimal("0.05")  # 50.0 → 47.0
        ifx_bars.append((ts, str(c_ifx), "41", "39", str(c_ifx), 10))
        intc_bars.append((ts, str(c_intc), "51", "46", str(c_intc), 10))
    write_bars(env, "IFX.DE", ifx_bars)
    write_bars(env, "INTC", intc_bars)
    out = mc.compare_month_over_month(["IFX.DE", "INTC"])
    rows = out["rows"]
    # IFX: (46.0 / 43.0 - 1) ≈ 0.0698 up; INTC: (47.0 / 48.5 - 1) ≈ -0.0309 down
    assert Decimal(rows["IFX.DE"]["pct_change"]) == Decimal("0.0698")
    assert Decimal(rows["INTC"]["pct_change"]) == Decimal("-0.0309")
    assert rows["IFX.DE"]["last_ts"] == (base + timedelta(days=60)).isoformat()
    assert rows["IFX.DE"]["last_close"] == "46.0000000000"  # canonical 10-frac
    # prev = newest bar with ts > (last - 30d) → day 30 (tie → newer)
    assert rows["IFX.DE"]["prev_ts"] == (base + timedelta(days=30)).isoformat()
    assert rows["IFX.DE"]["prev_close"] == "43.0000000000"
    # percentage arithmetic is pure decimal
    pct = (Decimal("46.0") / Decimal("43.0") - 1).quantize(_Q)
    assert Decimal(rows["IFX.DE"]["pct_change"]) == pct
    # decimal string in, no float formatting markers anywhere
    assert "e" not in rows["IFX.DE"]["last_close"].lower()


def test_compare_month_over_month_mixed_symbols(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One covered, one uncovered symbol: row errors don't sink the rest."""
    base = datetime(2026, 10, 1, tzinfo=UTC)
    bars = [
        (
            (base + timedelta(days=i)).isoformat(),
            "40",
            "41",
            "39",
            str(Decimal("40") + i),
            5,
        )
        for i in range(40)
    ]
    write_bars(env, "IFX.DE", bars)
    monkeypatch.setitem(sys.modules, "yfinance", None)  # import would explode
    out = mc.compare_month_over_month(["IFX.DE", "INTC"])
    assert "error" not in out["rows"]["IFX.DE"]
    assert out["rows"]["INTC"]["error"] == "no data; run ingest"


def test_compare_month_over_month_rejects_outside_allowlist(env: Path) -> None:
    with pytest.raises(ValueError, match="not in config allowlist"):
        mc.compare_month_over_month(["IFX.DE", "TSLA"])
    with pytest.raises(ValueError, match="not in config allowlist"):
        mc.compare_month_over_month("GBPUSD=X")
    assert audit_lines(env)[-1]["ok"] is False  # the rejected call is audited


# --- review round: cadence markers, zero-close tag, audit json safety ---------------


def test_mom_rows_carry_cadence_marker_single_cadence(env: Path) -> None:
    """One distinct time-of-day → ``mixed_cadence`` False, timeframes listed."""
    base = datetime(2026, 10, 1, tzinfo=UTC)
    bars = [
        (
            (base + timedelta(days=i)).isoformat(),
            "40",
            "41",
            "39",
            str(Decimal("40") + i),
            5,
        )
        for i in range(40)
    ]
    write_bars(env, "IFX.DE", bars)
    row = mc.compare_month_over_month(["IFX.DE"])["rows"]["IFX.DE"]
    # daily bars at 00:00 UTC — a single cadence was read, and it is said
    assert row["timeframes"] == ["00:00"]
    assert row["mixed_cadence"] is False
    assert Decimal(row["pct_change"]) == (Decimal("79") / Decimal("49") - 1).quantize(
        _Q
    )


def test_mom_rows_flag_mixed_cadence_store(env: Path) -> None:
    """A store mixing 1d and 1h rows (S04 seam) must say so — never lie."""
    bars = [
        ("2026-10-01T00:00:00+00:00", "40", "41", "39", "40.5", 5),
        ("2026-11-14T00:00:00+00:00", "44", "45", "43", "44.5", 5),
        ("2026-11-15T00:00:00+00:00", "44", "45", "43", "45.0", 5),
        ("2026-11-15T04:00:00+00:00", "45", "46", "44", "45.5", 5),  # hourly row
        ("2026-11-15T05:00:00+00:00", "45", "46", "44", "46.0", 5),  # hourly row
    ]
    write_bars(env, "IFX.DE", bars)
    row = mc.compare_month_over_month(["IFX.DE"])["rows"]["IFX.DE"]
    assert row["mixed_cadence"] is True  # the silent-mixing seam made loud
    assert row["timeframes"] == ["00:00", "04:00", "05:00"]
    # MoM math stays decimal-correct on the mixed store
    assert Decimal(row["pct_change"]) == (Decimal("46") / Decimal("40.5") - 1).quantize(
        _Q
    )
    # no floats in the payload
    assert "e" not in row["pct_change"].lower() and "." in row["pct_change"]


def test_get_history_flags_mixed_cadence_store(env: Path) -> None:
    """get_history tags the cadences of the bars it actually returned."""
    bars = [
        ("2026-10-01T00:00:00+00:00", "40", "41", "39", "40.5", 5),
        ("2026-10-02T00:00:00+00:00", "40", "41", "39", "40.7", 5),
        ("2026-10-02T04:00:00+00:00", "40", "41", "39", "40.8", 5),
    ]
    write_bars(env, "MXL", bars)
    out = mc.get_history("MXL")
    assert out["mixed_cadence"] is True
    assert out["timeframes"] == ["00:00", "04:00"]
    single = mc.get_history("MXL", limit=1)
    assert single["mixed_cadence"] is False  # only the newest bar served
    assert single["timeframes"] == ["04:00"]
    assert single["count"] == 1


def test_mom_zero_close_is_invalid_data_not_no_data(env: Path) -> None:
    """Zero prev close is a distinct 'invalid data' row error — not ingest."""
    bars = [
        ("2026-11-14T00:00:00+00:00", "0", "0", "0", "0", 5),
        ("2026-11-15T00:00:00+00:00", "9", "10", "8", "9.5", 5),
        ("2026-11-16T00:00:00+00:00", "9", "10", "8", "9.8", 5),
    ]
    write_bars(env, "INTC", bars)
    row = mc.compare_month_over_month(["INTC"])["rows"]["INTC"]
    assert row == {"error": "invalid data: zero close"}
    # absent-store keeps the established tag
    assert mc.compare_month_over_month(["IFX.DE"])["rows"]["IFX.DE"] == {
        "error": "no data; run ingest"
    }


def test_tool_call_logger_log_survives_odd_arg_values(env: Path) -> None:
    """Audit line never breaks on non-JSON args (set/datetime) — str-coerced."""
    p = env / "logs" / "tool_calls.jsonl"
    logger = mc.ToolCallLogger(p)
    odd = datetime(2026, 3, 4, tzinfo=UTC)
    logger.log("get_quote", {"symbols": {"IFX.DE", "INTC"}, "at": odd}, 3, True)
    logger.close()
    line = json.loads(p.read_text(encoding="utf-8").splitlines()[-1])
    # raw-input echo: set → str, datetime → str; line parsed, nothing raised
    assert line["ok"] is True and line["latency_ms"] == 3
    assert line["args"]["at"] == str(odd)  # default=str coercion
    assert "IFX.DE" in line["args"]["symbols"]
