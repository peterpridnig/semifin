"""S10b — skills/semifin/screener.py: external-universe screen_candidates().

Done criteria (§12 [S10b]): fixture run returns a filtered symbol list
within the §4.5 limits (≤ 3 pages, ≤ 100 symbols, ~1 req/s); the guard
exemption cannot leak into market/news tools (their §11 allowlist gate
still rejects a screened symbol pre-API). All yfinance access is stubbed
via the ``set_yfinance`` seam (market_client pattern — no network); audit
logs land in ``tmp_path`` (never the real ``logs/``) and every assertion
is decimal/float-free where money appears.

Cap semantics (design B, asserted in ``test_cap_semantics_page_vs_symbol``):
a *page* is one yfinance batch fetch for a universe seed (≤ 3/run); a
*symbol* fetch is one per-symbol Ticker metadata call (≤ 100/run, ~1 req/s).
Seed snapshots (or skips) cost zero pages, so the ≤ 3 budget is only spent
on genuine live seed pages; the stub module exposes per-test counters.
"""

from __future__ import annotations

import json
import sys
import types
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

import skills.semifin.market_client as mc
import skills.semifin.screener as scr
from skills.semifin.config import WatchlistConfig
from tests.fakes.fake_clock import fake_clock

# --- fixtures ----------------------------------------------------------------------


def _screen_cfg(
    seeds: list[str] | None = None, keywords: list[str] | None = None
) -> WatchlistConfig:
    return WatchlistConfig.model_validate(
        {
            "watchlist": ["IFX.DE", "MXL", "AMS.SW", "INTC"],
            "venues": {
                "IFX.DE": "XETRA",
                "MXL": "NASDAQ",
                "AMS.SW": "SIX",
                "INTC": "NASDAQ",
            },
            "sector": {
                "name": "semiconductors",
                "index_proxies": ["^SOX", "SOXX"],
                "keywords": keywords
                or ["semiconductor", "SOX", "chip", "foundry", "fab", "EDA", "wafer"],
                "universe_seeds": (
                    seeds if seeds is not None else ["^SOX", "NASDAQ-100", "DAX/MDAX"]
                ),
            },
        }
    )


class _NoYF:
    """Sentinel injected by the ``env`` fixture instead of the real yfinance.

    Any attribute access fails loudly, so an unwired test can never reach
    the real yfinance — neither through a stale ``sys.modules`` import nor
    through the screener's lazy import (the screen then fails fast instead
    of silently fetching live pages).
    """

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"test reached live yfinance: .{name}")


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Audit log → tmp_path (never the real logs/), deterministic clock."""
    scr.set_log_path(tmp_path / "logs" / "tool_calls.jsonl")
    scr.set_clock(fake_clock())
    scr.set_sleeper(lambda _s: None)  # tests never really sleep
    # Hermetic seam default: without an explicit per-test ``set_yfinance``,
    # screens fail fast instead of lazily importing the real yfinance —
    # both seam branches (injected stub and sys.modules fallback) raise.
    monkeypatch.setattr(scr, "_YF", _NoYF())
    monkeypatch.setitem(sys.modules, "yfinance", _NoYF())
    yield tmp_path
    scr.set_clock(lambda: datetime.now(UTC))
    scr.set_sleeper(__import__("time").sleep)


class _StubMetaTicker:
    """Base ticker: per-symbol ``.info`` map, dict ``fast_info``, counted."""

    def __init__(self, tickers: dict[str, dict[str, object]], symbol: str) -> None:
        self.calls["ticker"] += 1
        payload = tickers.get(symbol, {})
        self.info = payload
        self.fast_info = {"currency": payload.get("currency")}


def _meta_module(tickers: dict[str, dict[str, object]]) -> types.ModuleType:
    """yfinance stub: empty seed pages (snapshot path) + per-symbol .info map."""
    counter = {"ticker": 0}

    class StubTicker(_StubMetaTicker):
        calls = counter

        def __init__(self, symbol: str) -> None:
            super().__init__(tickers, symbol)

    module = types.ModuleType("yfinance")
    module.Ticker = StubTicker  # type: ignore[attr-defined]
    module.calls = counter  # type: ignore[attr-defined]
    return module


def _pool_module(
    pool: dict[str, dict[str, object]], seed: str = "SCREENPOOL"
) -> types.ModuleType:
    """yfinance stub whose seed page lists exactly ``pool`` (a closed universe)."""
    counter = {"ticker": 0}

    class StubTicker:
        def __init__(self, symbol: str) -> None:
            counter["ticker"] += 1
            if symbol == seed:
                self.constituents = list(pool)  # live shape 1: plain list
            else:
                payload = pool.get(symbol, {})
                self.info = payload
                self.fast_info = {"currency": payload.get("currency")}

    module = types.ModuleType("yfinance")
    module.Ticker = StubTicker  # type: ignore[attr-defined]
    module.calls = counter  # type: ignore[attr-defined]
    return module


def audit_lines(tmp_path: Path) -> list[dict]:
    p = tmp_path / "logs" / "tool_calls.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()]


# --- result schema + happy path -----------------------------------------------------


def test_result_schema_shape(env: Path) -> None:
    """Contract shape: candidates[] with decimal-string market_cap + stats + run_ts."""
    scr.set_yfinance(
        _meta_module(
            {
                "NVDA": {
                    "longName": "NVIDIA Corporation",
                    "industry": "Semiconductors & Semiconductor Equipment",
                    "currency": "USD",
                    "marketCap": 3_000_000_000_000,
                }
            }
        )
    )
    out = scr.screen_candidates(_screen_cfg(seeds=["^SOX"]))
    assert set(out) == {"candidates", "stats", "run_ts"}
    assert set(out["stats"]) == {
        "seeds_queried",
        "pages_used",
        "symbols_fetched",
        "filtered_out",
        "skipped_seeds",
    }
    candidate = out["candidates"][0]
    assert set(candidate) == {
        "symbol",
        "name",
        "currency",
        "market_cap",
        "source_seed",
        "matched_keyword",
    }
    assert candidate["market_cap"] == str(Decimal("3000000000000"))  # decimal-str
    assert not isinstance(candidate["market_cap"], float)
    assert candidate["symbol"] == "NVDA"
    assert candidate["currency"] == "USD"
    assert candidate["name"] == "NVIDIA Corporation"
    assert candidate["source_seed"] == "^SOX"
    assert candidate["matched_keyword"] == "industry:semiconductor"
    assert out["run_ts"].startswith("2026-") and "T" in out["run_ts"]  # fake clock
    # stats: the seed's live try against the empty-page stub failed, so the
    # snapshot fed all 23 SOXX symbols; 22 rows had no usable stub metadata
    # and were filtered out, NVDA (the one row the stub carries) was kept.
    assert out["stats"]["seeds_queried"] == 1
    assert out["stats"]["pages_used"] == 1  # the failed live seed try
    assert out["stats"]["symbols_fetched"] == 23  # snapshot symbols fetched
    assert out["stats"]["filtered_out"] == 22
    assert out["stats"]["skipped_seeds"] == []
    assert audit_lines(env)[-1]["tool"] == "screen_candidates"
    assert audit_lines(env)[-1]["ok"] is True


def test_full_screen_over_real_shaped_seeds(env: Path) -> None:
    """One run over real-shaped seeds: dedupe, filter, caps — schema honest."""
    module = types.ModuleType("yfinance")
    counter = {"ticker": 0}
    meta = {
        "NVDA": {
            "longName": "NVIDIA Corporation",
            "industry": "Semiconductors",
            "currency": "USD",
        },
        "AVGO": {
            "longName": "Broadcom Inc.",
            "industry": "Semiconductors",
            "currency": "USD",
        },
        "IFX.DE": {
            "longName": "Infineon Technologies AG",
            "industry": "Semiconductors",
            "currency": "EUR",
        },
        "AIXA.DE": {
            "longName": "Aixtron SE",
            "industry": "Semiconductor Materials & Equipment",
            "currency": "EUR",
        },
        "INTC": {
            "longName": "Intel Corporation",
            "industry": "Semiconductors",
            "currency": "USD",
        },
    }

    class StubTicker:
        info: dict[str, object]
        constituents: list[str] | None = None

        def __init__(self, symbol: str) -> None:
            counter["ticker"] += 1
            self.info = dict(meta.get(symbol, {}))
            if symbol == "^SOX":
                self.info = {"holdings": [{"symbol": "NVDA"}, {"symbol": "AVGO"}]}
            elif symbol == "DAX/MDAX":
                self.constituents = ["IFX.DE", "AIXA.DE"]
            elif symbol == "NASDAQ-100":
                self.info = {}  # live unavailable ⇒ snapshot feeds the seed

        def __getattr__(self, name: str) -> object:
            raise AttributeError(name)

    module.Ticker = StubTicker  # type: ignore[attr-defined]
    scr.set_yfinance(module)
    out = scr.screen_candidates(_screen_cfg())
    syms = [c["symbol"] for c in out["candidates"]]
    assert "NVDA" in syms and "AVGO" in syms  # live ^SOX page (shape 2)
    assert "AIXA.DE" in syms  # live DAX/MDAX page (shape 1)
    assert "INTC" in syms  # NASDAQ-100 snapshot feed (industry signal)
    # no candidate repeats a symbol; every kept row matched a keyword/industry
    assert len(syms) == len(set(syms))
    assert all(c["matched_keyword"] for c in out["candidates"])
    # one live try per known seed (NASDAQ-100's empty shape ⇒ snapshot feed),
    # capped per-symbol metadata fetches, nothing skipped
    assert out["stats"]["seeds_queried"] == 3
    assert out["stats"]["pages_used"] == 3
    assert out["stats"]["symbols_fetched"] <= 100
    assert out["stats"]["skipped_seeds"] == []


# --- caps ---------------------------------------------------------------------------


def test_cap_semantics_page_vs_symbol() -> None:
    """Design B: pages count seed batch fetches; symbols count metadata calls."""
    run = scr.ScreenerRun()
    assert run.max_pages == 3 and run.max_symbols == 100
    # 3 seed pages are allowed, then spend_page refuses *before* any call:
    for _ in range(3):
        run.spend_page("seed page")
    with pytest.raises(scr.UniversePagesExceeded, match="page budget"):
        run.spend_page("4th seed page")
    # symbol fetches are a separate budget: 100 allowed, then refusal pre-call
    for i in range(100):
        run.take_symbol(f"S{i}")
    assert run.symbols_fetched == 100
    with pytest.raises(scr.UniverseSymbolsExceeded, match="symbol budget"):
        run.take_symbol("S100")


def test_symbols_cap_truncates_over_big_universe(env: Path) -> None:
    """> 100 symbols in the folded universe: capped at 100 fetched/returned."""
    counter = {"ticker": 0}
    names = [f"S{i:03d}" for i in range(120)]

    class BigStub:
        def __init__(self, symbol: str) -> None:
            counter["ticker"] += 1
            self.info = {"longName": f"{symbol} Chip Works", "currency": "USD"}
            if symbol == "BIGSEED":
                self.constituents = names  # 120 names in one live page

    module = types.ModuleType("yfinance")
    module.Ticker = BigStub  # type: ignore[attr-defined]
    scr.set_yfinance(module)
    out = scr.screen_candidates(_screen_cfg(seeds=["BIGSEED"]))
    assert counter["ticker"] == 1 + 100  # 1 seed page + exactly 100 symbol fetches
    assert out["stats"]["symbols_fetched"] == 100  # capped, not 120
    assert len(out["candidates"]) == 100  # all 120 matched, truncated by the cap
    assert out["stats"]["pages_used"] == 1
    assert all(c["symbol"] in names for c in out["candidates"])


def test_pages_cap_aborts_live_seed_try(env: Path) -> None:
    """A page budget already spent ⇒ seeds resolve from snapshots, no live try."""
    called: list[str] = []

    class CountingStub:
        def __init__(self, symbol: str) -> None:
            called.append(symbol)
            if symbol == "^SOX":  # the seed page must never be attempted
                raise AssertionError("live seed fetch despite spent page budget")
            self.info = {"longName": f"{symbol} Semiconductor Works", "currency": "USD"}

    module = types.ModuleType("yfinance")
    module.Ticker = CountingStub  # type: ignore[attr-defined]
    scr.set_yfinance(module)
    run = scr.ScreenerRun(max_pages=1)
    run.spend_page("pre-spent page")  # simulate a budget fully spent up front
    out = scr.screen_candidates(_screen_cfg(seeds=["^SOX"]), run=run)
    assert "^SOX" not in called  # the live seed try was refused, pre-call
    assert len(called) == len(scr.SOXX_FALLBACK)  # only snapshot metadata fetches
    src = {c["symbol"]: c["source_seed"] for c in out["candidates"]}
    assert set(src.values()) == {"^SOX"}  # snapshot symbols, attributed fine
    assert out["stats"]["pages_used"] == 1  # still only the pre-spent page
    assert out["stats"]["symbols_fetched"] == len(scr.SOXX_FALLBACK)
    assert out["stats"]["skipped_seeds"] == []


def test_rate_limit_sleeper_called_between_symbols(env: Path) -> None:
    """~1 req/s: the injected sleeper sleeps between consecutive fetches."""

    sleeps: list[float] = []
    scr.set_sleeper(sleeps.append)
    scr.set_yfinance(
        _pool_module(
            {
                "A1": {
                    "longName": "Alpha Chip Works",
                    "industry": "Semiconductors",
                    "currency": "USD",
                },
                "B2": {
                    "longName": "Beta Chip Works",
                    "industry": "Semiconductors",
                    "currency": "USD",
                },
                "C3": {
                    "longName": "Gamma Chip Works",
                    "industry": "Semiconductors",
                    "currency": "USD",
                },
            }
        )
    )
    out = scr.screen_candidates(_screen_cfg(seeds=["SCREENPOOL"]))
    assert sleeps == [
        scr.RATE_LIMIT_SECONDS,
        scr.RATE_LIMIT_SECONDS,
    ]  # 3 fetches ⇒ 2 gaps
    assert out["stats"]["symbols_fetched"] == 3


# --- seed shapes --------------------------------------------------------------------


def test_holdings_list_shape_used_when_constituents_missing(env: Path) -> None:
    """Live shape 2: ``info['holdings']`` list-of-maps wins when .constituents is empty."""
    module = types.ModuleType("yfinance")

    class StubTicker:
        info: dict | None = None

        def __init__(self, symbol: str) -> None:
            if symbol == "^SOX":
                self.info = {
                    "holdings": [
                        {"symbol": "NVDA", "holdingPercent": 0.09},
                        {"symbol": "AVGO", "holdingPercent": 0.07},
                    ]
                }
            else:  # per-symbol metadata rows
                self.info = {
                    "longName": f"{symbol} Semiconductor Corp",
                    "industry": "Semiconductors",
                    "currency": "USD",
                }

    module.Ticker = StubTicker  # type: ignore[attr-defined]
    scr.set_yfinance(module)
    out = scr.screen_candidates(_screen_cfg(seeds=["^SOX"]))
    syms = [c["symbol"] for c in out["candidates"]]
    assert syms == ["NVDA", "AVGO"]  # from the live holdings page, not the snapshot
    src = {c["symbol"]: c["source_seed"] for c in out["candidates"]}
    assert src["NVDA"] == "^SOX"


def test_constituents_property_shape(env: Path) -> None:
    """Live shape 1: a plain ``.constituents`` list is honored directly."""
    module = types.ModuleType("yfinance")

    class StubTicker:
        info: dict

        def __init__(self, symbol: str) -> None:
            if symbol == "DAX/MDAX":
                self.constituents = ["IFX.DE", "MXL"]
            else:
                self.info = {"longName": f"{symbol} Chip Works", "currency": "USD"}

        def __getattr__(self, name: str):
            raise AttributeError(name)

    module.Ticker = StubTicker  # type: ignore[attr-defined]
    scr.set_yfinance(module)
    out = scr.screen_candidates(
        _screen_cfg(seeds=["DAX/MDAX"], keywords=["chip", "semiconductor"])
    )
    syms = [c["symbol"] for c in out["candidates"]]
    assert syms == ["IFX.DE", "MXL"]


def test_fallback_when_live_seed_shape_empty(env: Path) -> None:
    """An empty/unavailable live seed shape is not fatal: its snapshot feeds it."""
    scr.set_yfinance(_meta_module({}))  # every live payload empty
    out = scr.screen_candidates(_screen_cfg(seeds=["^SOX"]))
    assert out["stats"]["pages_used"] == 1  # the failed live try
    assert out["candidates"] == []  # snapshot symbols, but no metadata to keep
    assert out["stats"]["symbols_fetched"] == len(scr.SOXX_FALLBACK)
    assert out["stats"]["filtered_out"] == len(scr.SOXX_FALLBACK)


def test_unknown_seed_skipped_not_raised(env: Path) -> None:
    """An unknown seed key never raises the run; it lands in skipped_seeds."""
    out = scr.screen_candidates(_screen_cfg(seeds=["NOT-A-SEED"]))
    assert out["candidates"] == []
    assert out["stats"]["skipped_seeds"] == ["NOT-A-SEED"]
    assert out["stats"]["seeds_queried"] == 1
    assert out["stats"]["pages_used"] == 1  # the live try that found nothing


# --- keyword / industry filtering ---------------------------------------------------


def test_keyword_filter_exact_and_case_insensitive(env: Path) -> None:
    """§7.1 keywords filter on name/sector; case-insensitive; long name match."""
    tickers = {
        "CHIPCO": {"longName": "ChipCo Systems", "currency": "USD", "marketCap": 1000},
        "WAFER": {"longName": "Wafer Works", "currency": "USD"},
        "GenericCo": {"longName": "Generic Logistics Corp", "currency": "USD"},
    }
    scr.set_yfinance(_pool_module(tickers))
    out = scr.screen_candidates(_screen_cfg(seeds=["SCREENPOOL"]))
    syms = [c["symbol"] for c in out["candidates"]]
    assert "CHIPCO" in syms and "WAFER" in syms and "GenericCo" not in syms
    assert out["stats"]["filtered_out"] == 1
    matched = {c["symbol"]: c["matched_keyword"] for c in out["candidates"]}
    assert matched["CHIPCO"] == "chip"


def test_industry_semiconductor_signal_is_seed_independent(env: Path) -> None:
    """The ``industry``-contains-'semiconductor' signal keeps non-keyword names."""
    pool: dict[str, dict[str, object]] = {
        "GEN1": {  # industry signal wins even though the name carries nothing
            "longName": "Generic Holdings Ltd",
            "industry": "Semiconductors & Semiconductor Equipment",
            "currency": "USD",
        },
        "GEN2": {"longName": "Plain Bakery Co", "industry": "Food Processing"},
    }
    scr.set_yfinance(_pool_module(pool))
    out = scr.screen_candidates(_screen_cfg(seeds=["SCREENPOOL"]))
    syms = [c["symbol"] for c in out["candidates"]]
    assert "GEN1" in syms and "GEN2" not in syms
    kept = next(c for c in out["candidates"] if c["symbol"] == "GEN1")
    assert kept["matched_keyword"] == "industry:semiconductor"
    assert out["stats"]["filtered_out"] == 1


def test_symbols_missing_metadata_dropped_but_counted(env: Path) -> None:
    """Empty .info rows are dropped silently and land in filtered_out only."""
    scr.set_yfinance(_meta_module({}))
    out = scr.screen_candidates(_screen_cfg(seeds=["^SOX"]))
    assert out["candidates"] == []
    assert out["stats"]["filtered_out"] == len(scr.SOXX_FALLBACK)
    assert out["stats"]["symbols_fetched"] == len(scr.SOXX_FALLBACK)


def test_market_cap_decimal_string_not_float(env: Path) -> None:
    """A float marketCap crosses the boundary once — ``str(Decimal(str(v)))``."""
    scr.set_yfinance(
        _pool_module(
            {
                "NVDA": {
                    "longName": "NVIDIA Corp",
                    "industry": "Semiconductors",
                    "currency": "USD",
                    "marketCap": 4.5e12,
                }
            }
        )
    )
    out = scr.screen_candidates(_screen_cfg(seeds=["SCREENPOOL"]))
    row = next(c for c in out["candidates"] if c["symbol"] == "NVDA")
    assert row["market_cap"] == str(Decimal("4500000000000"))  # "4500000000000"
    assert isinstance(row["market_cap"], str)


# --- guard exemption does not leak --------------------------------------------------


def test_screened_symbol_still_guarded_for_market_client(
    env: Path, tmp_path: Path, monkeypatch
) -> None:
    """The §11 exemption is screener-only: market_client still rejects NVDA."""
    scr.set_yfinance(
        _pool_module(
            {
                "NVDA": {
                    "longName": "NVIDIA Corp",
                    "industry": "Semiconductors",
                    "currency": "USD",
                }
            }
        )
    )
    out = scr.screen_candidates(_screen_cfg(seeds=["SCREENPOOL"]))
    screened = [c["symbol"] for c in out["candidates"]]
    assert "NVDA" in screened  # the screener legitimately returns NVDA
    # ...but the same symbol cannot pass any market/news tool's guard:
    mc_calls = {"ticker": 0}

    class GuardStub:
        def __init__(self, symbol: str) -> None:
            mc_calls["ticker"] += 1

    gmod = types.ModuleType("yfinance")
    gmod.Ticker = GuardStub  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yfinance", gmod)
    mc.set_log_path(tmp_path / "logs" / "mc_tool_calls.jsonl")
    with pytest.raises(ValueError, match="not in config allowlist"):
        mc.get_quote("NVDA")
    assert mc_calls["ticker"] == 0  # rejected pre-API — no fetch


def test_screened_symbol_result_deterministic_and_self_contained(env: Path) -> None:
    """The screen result carries everything; a re-screen is deterministic."""
    module = _pool_module(
        {
            "NVDA": {
                "longName": "NVIDIA Corp",
                "industry": "Semiconductors",
                "currency": "USD",
            }
        }
    )
    scr.set_yfinance(module)
    first = scr.screen_candidates(_screen_cfg(seeds=["SCREENPOOL"]))
    second = scr.screen_candidates(_screen_cfg(seeds=["SCREENPOOL"]))
    assert (
        [c["symbol"] for c in second["candidates"]]
        == [c["symbol"] for c in first["candidates"]]
        == ["NVDA"]
    )
    # one live seed try per run; the seam is the only state carrier between runs
    assert first["stats"]["pages_used"] == 1 and second["stats"]["pages_used"] == 1
    assert second["run_ts"] == first["run_ts"]  # injected clock: deterministic


# --- audit ---------------------------------------------------------------------------


def test_screen_candidates_audited_with_log_path(env: Path) -> None:
    """One audited JSONL line per call, latencied, with the seeds as args."""
    scr.set_yfinance(_meta_module({}))
    scr.screen_candidates(_screen_cfg(seeds=["^SOX"]))
    lines = audit_lines(env)
    assert len(lines) == 1
    row = lines[0]
    assert row["tool"] == "screen_candidates"
    assert row["args"] == {"seeds": ["^SOX"]}
    assert isinstance(row["latency_ms"], int)
    assert row["ok"] is True
    assert row["ts"] == "2026-01-05T14:00:00+00:00"  # fake_clock() is tz-aware +00:00
