"""S08b sector-analyst tests — fixtures only, no live network or real LLM.

yfinance is absent (not stubbed — the fx lookup must serve structured-error
rows without the package), proxy/peer `get_history` serves from seeded S04
candle stores (tests/test_market_client.py pattern), feedparser is stubbed
at news_client's single network seam (tests/fakes/stub_feedparser.py), the
LLM is the scripted FakeLLM, the clock is the deterministic fake clock.
The agent fetches through its registered client tools exactly as it would
in production.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import types
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import skills.semifin.market_client as mc
import skills.semifin.news_client as nc
from skills.semifin.config import load_watchlist_config, normalize_symbol
from src import budget
from src.agent import BudgetCutError, JsonDict
from src.agents.sector_analyst import (
    SECTOR_KIND,
    SECTOR_MODEL,
    SectorAnalyst,
    run_brief_async,
    sector_prompt,
    sector_tools,
)
from src.candles import open_store, upsert_bars
from src.db import (
    brief_latest,
    brief_list,
    dead_letter_list,
    heartbeats_recent,
    kv_set,
)
from src.db import open as open_db
from tests.fakes.fake_clock import BASE, fake_clock
from tests.fakes.fake_llm import FakeLLM
from tests.fakes.stub_feedparser import StubEntry, set_stub, stub_call_count

CONFIG = Path(__file__).resolve().parents[1] / "config" / "watchlist.yaml"

PROXIES = ["^SOX", "SOXX"]
PEERS = ["IFX.DE", "MXL", "AMS.SW", "INTC"]
HIST_SYMBOLS = [*PROXIES, *PEERS]

SECTOR_ITEM = {
    "title": "Chipmakers signal tight supply",
    "summary": "Sector report on wafer supply",
    "url": "https://example.com/sector-supply",
    "published": "Mon, 30 Nov 2026 09:00:00 +0000",
    "feed": "https://feeds.a.dj.com/rss/RSSMarketsMain.xml",
}

GOOD_BRIEF = {
    "created_ts": BASE.date().isoformat(),
    "sector": "semiconductors",
    "regime": "normal",
    "direction": "bullish",
    "bias": "0.4",
    "confidence": "0.6",
    "correlation_flags": ["high peer correlation on SOX rally"],
    "fx_impact": {"USD": "-0.30"},
    "calendar_risks": ["US CPI Thursday"],
}


def _bars(count: int, first: str) -> list[tuple[str, str, str, str, str, int]]:
    """Simple rising series of `count` daily bars (decimal-string closes)."""
    step = Decimal(first) / Decimal(max(count, 1))
    return [
        (
            f"2026-11-{i:02d}T00:00:00+00:00",
            str(Decimal(first) + step * i),
            str(Decimal(first) + step * i),
            str(Decimal(first) + step * i - Decimal("0.01")),
            str(Decimal(first) + step * i),
            1_000_000,
        )
        for i in range(1, count + 1)
    ]


def _seed_histories(candles_dir: Path) -> None:
    """One candle store per §4.3 symbol (proxies + peers), S04 schema."""
    for symbol in HIST_SYMBOLS:
        conn = open_store(mc.candle_path(candles_dir, symbol))
        try:
            upsert_bars(conn, symbol, _bars(5, "100"))
        finally:
            conn.close()


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = open_db(":memory:", check_same_thread=False)
    kv_set(c, "max_llm_calls_per_hour", "40")
    yield c
    c.close()


def _stub_sector_news(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub feedparser at news_client's network seam for the sector feed."""
    set_stub(
        monkeypatch,
        nc,
        {
            "https://feeds.a.dj.com/rss/RSSMarketsMain.xml": [
                StubEntry(
                    SECTOR_ITEM["url"],
                    SECTOR_ITEM["title"],
                    SECTOR_ITEM["published"],
                )
            ],
        },
    )


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Point market_client at tmp dirs + seed stores; stub yfinance.

    get_history must serve from the candle stores (S04 schema seeded below);
    the fx lookup hits yfinance's network path, so yfinance is stubbed into
    sys.modules (test_market_client pattern) — no live network anywhere,
    and the stub records Ticker() calls for the allowlist assertions.
    """
    mc.set_log_path(tmp_path / "logs" / "tool_calls.jsonl")
    mc.set_candles_dir(tmp_path / "data" / "candles")
    mc.set_clock(fake_clock())
    _seed_histories(tmp_path / "data" / "candles")
    module = types.ModuleType("yfinance")
    calls = {"ticker": 0, "pairs": []}

    class StubFI:
        def __init__(self, data: dict[str, Any]) -> None:
            self._d = data

        def keys(self) -> tuple[str, ...]:
            return tuple(self._d)

        def __getitem__(self, key: str) -> Any:
            return self._d[key]

    class StubTicker:
        def __init__(self, symbol: str) -> None:
            calls["ticker"] += 1
            calls["pairs"].append(symbol)
            rate = 1.12 if symbol == "EURUSD=X" else 0.92
            self.info = {}  # type: ignore[attr-defined]
            self.fast_info = StubFI({"lastPrice": rate})  # type: ignore[attr-defined]

    module.Ticker = StubTicker  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yfinance", module)
    yield calls
    mc.set_clock(lambda: datetime.now(UTC))


@pytest.fixture()
def cfg() -> Any:
    return load_watchlist_config(CONFIG)


def _analyst(
    cfg: Any,
    conn: sqlite3.Connection,
    llm: FakeLLM | None = None,
) -> SectorAnalyst:
    return SectorAnalyst(
        cfg, conn, llm=llm or FakeLLM([{"reply": GOOD_BRIEF}]), clock=fake_clock()
    )


def _seed_rows(conn: sqlite3.Connection) -> None:
    """Seed kv dedupe for the sector feed stub + a fresh hourly cap."""
    nc._append_seen(conn, "https://feeds.a.dj.com/rss/RSSMarketsMain.xml", [])


# --- happy path: fetch tools → one hop → one sector brief row + heartbeat ---


@pytest.mark.asyncio
async def test_run_writes_one_sector_brief_and_heartbeat(
    conn: sqlite3.Connection,
    cfg: Any,
    env: None,
    monkeypatch: Any,
) -> None:
    _stub_sector_news(monkeypatch)
    llm = FakeLLM([{"reply": GOOD_BRIEF}])
    analyst = _analyst(cfg, conn, llm)

    brief = await analyst.run()

    assert brief.kind == "sector"
    assert brief.sector == "semiconductors"
    assert brief.direction == "bullish"
    assert brief.correlation_flags == ["high peer correlation on SOX rally"]
    assert brief.fx_impact == {"USD": Decimal("-0.30")}
    assert llm.calls == 1  # exactly one LLM hop

    row = brief_latest(conn, SECTOR_KIND)
    assert row is not None
    payload = row["payload"]
    assert payload["kind"] == "sector"
    assert payload["regime"] == "normal"
    assert payload["fx_impact"] == {"USD": "-0.30"}
    assert len(brief_list(conn, SECTOR_KIND)) == 1  # one row per run

    beats = heartbeats_recent(conn, agent="SECTOR")
    assert len(beats) == 1
    assert beats[0]["status"] == "ok"


# --- run() fetches proxies + peers history, fx, sector news -----------------


@pytest.mark.asyncio
async def test_run_fetches_all_proxies_peers_fx_and_news(
    conn: sqlite3.Connection,
    cfg: Any,
    env: dict[str, int],
    monkeypatch: Any,
) -> None:
    _stub_sector_news(monkeypatch)
    analyst = _analyst(cfg, conn)
    hist = [analyst.history(sym) for sym in HIST_SYMBOLS]
    assert all(h.get("count") == 5 for h in hist), hist
    assert all("error" not in h for h in hist)
    # store-served histories: not a single Ticker() call before the fx phase
    assert env["ticker"] == 0
    fx = analyst.fx("EURUSD=X")
    assert fx == {"pair": "EURUSD=X", "rate": "1.1200000000"}
    news = analyst.fetch_sector(max_items=10)
    assert news["count"] == 1
    assert news["items"][0]["title"] == SECTOR_ITEM["title"]
    assert stub_call_count() >= 1


# --- schema-reject burn: 2 calls, 2 dead letters, then RuntimeError ---------


@pytest.mark.asyncio
async def test_schema_reject_dead_letters_and_runs_out(
    conn: sqlite3.Connection,
    cfg: Any,
    env: None,
    monkeypatch: Any,
) -> None:
    _stub_sector_news(monkeypatch)
    bad = dict(GOOD_BRIEF, regime="sideways")  # invalid regime literal
    llm = FakeLLM([{"reply": bad}, {"reply": bad}])
    analyst = SectorAnalyst(cfg, conn, llm=llm, clock=fake_clock())

    sector = analyst.fetch_sector()
    peer_histories = {sym: analyst.history(sym) for sym in HIST_SYMBOLS}
    prompt = sector_prompt(
        peer_histories, analyst._fetch_fx(), list(sector["items"]), BASE.isoformat()
    )
    with pytest.raises(RuntimeError, match="no validated brief"):
        await run_brief_async(analyst.agent, prompt)

    assert llm.calls == 2  # §4: two rejects stop retrying that prompt
    rows = dead_letter_list(conn, agent="SECTOR")
    assert len(rows) == 2
    assert rows[0]["reason"].startswith("schema-reject")
    assert json.loads(rows[0]["json"])["regime"] == "sideways"


# --- budget cap 0: zero LLM calls, BudgetCutError, no brief row -------------


@pytest.mark.asyncio
async def test_budget_cap_zero_cuts_before_llm(
    conn: sqlite3.Connection,
    cfg: Any,
    env: None,
    monkeypatch: Any,
) -> None:
    _stub_sector_news(monkeypatch)
    llm = FakeLLM([{"reply": GOOD_BRIEF}])
    budget.kv_set(conn, "max_llm_calls_per_hour", "0")
    analyst = SectorAnalyst(cfg, conn, llm=llm, clock=fake_clock())

    with pytest.raises(BudgetCutError):
        await analyst.run()

    assert llm.calls == 0
    assert brief_latest(conn, SECTOR_KIND) is None
    # hops were gated on the ladder *and* the counter: no heartbeats written
    assert heartbeats_recent(conn, agent="SECTOR") == []


# --- allowlist: config-listed symbols only, no arbitrary-symbol entry ------


def test_sector_tools_allowlist_contract(
    cfg: Any, conn: sqlite3.Connection, env: None
) -> None:
    tools = sector_tools(cfg, conn)
    assert set(tools) == {
        "list_watchlist",
        "get_history",
        "get_fx_rate",
        "fetch_sector_news",
    }
    assert all(callable(t) for t in tools.values())
    # Only get_history/get_fx_rate take a symbol/pair arg — both re-guard via
    # market_client's §11 allowlist; nothing takes an arbitrary watchlist
    # symbol without the guard.
    for name in ("get_history", "get_fx_rate"):
        assert name in tools
        with pytest.raises(ValueError, match="not in config allowlist"):
            if name == "get_history":
                tools[name]("NOPE.US")
            else:
                tools[name]("GBPUSD=X")
    # config-listed symbols pass the guard (store-missing ⇒ data, not raise)
    out = tools["get_history"]("IFX.DE")
    assert out["symbol"] == "IFX.DE"
    assert out["count"] == 5
    wl = tools["list_watchlist"]()
    assert wl["fx_pairs"] == {"USD": "EURUSD=X", "CHF": "EURCHF=X"}


def test_run_symbol_loop_is_config_only(
    cfg: Any, conn: sqlite3.Connection, env: None
) -> None:
    """The run() history loop's symbol set is exactly proxies + watchlist."""
    expected = {
        str(normalize_symbol(s)) for s in [*cfg.sector.index_proxies, *cfg.symbols]
    }
    analyst = _analyst(cfg, conn)
    fetched = []
    orig = analyst.history

    def spy(symbol: str, limit: int = 90) -> Any:
        fetched.append(symbol)
        return orig(symbol, limit)

    analyst.history = spy  # type: ignore[method-assign]
    analyst._fetch_histories()
    assert set(fetched) == expected
    assert len(fetched) == len(expected)


# --- sector_prompt: Decimal-free zone (string-only JSON) --------------------


def test_sector_prompt_items_are_decimal_free() -> None:
    prompt = sector_prompt(
        {
            "IFX.DE": {
                "bars": [
                    {
                        "ts": "2026-11-01T00:00:00+00:00",
                        "close": Decimal("123.45"),
                    },
                    {"ts": "2026-11-02T00:00:00+00:00", "close": "124.1000000000"},
                ]
            }
        },
        [dict(currency="USD", pair="EURUSD=X", rate=Decimal("1.12"))],
        [dict(SECTOR_ITEM)],
        BASE.isoformat(),
    )
    payload = json.loads(json.dumps(prompt))
    row = payload["proxy_histories"]["IFX.DE"][0]
    assert isinstance(row["close"], str)
    assert row["close"] == "123.45"  # Decimal crossed as str, never float
    assert all(isinstance(rate["rate"], str) for rate in payload["fx_rates"])
    assert payload["fx_rates"][0]["rate"] == "1.12"
    for item in payload["sector_news"]:
        assert all(isinstance(v, str) for v in item.values())


# --- B2 nits: fx error rows + config-driven model ids ------------------------


def test_sector_prompt_fx_error_row_survives_clean() -> None:
    """An fx error row crosses as {currency, pair, error} — no empty rate."""
    prompt = sector_prompt(
        {},
        [dict(currency="USD", pair="EURUSD=X", error="no fx rate")],
        [],
        BASE.isoformat(),
    )
    row = prompt["fx_rates"][0]
    assert row["error"] == "no fx rate"
    assert "rate" not in row
    assert 'fx row carrying an "error"' in prompt["task"]


@pytest.mark.asyncio
async def test_fetch_fx_structured_error_row(conn: sqlite3.Connection) -> None:
    """_fetch_fx surfaces get_fx_rate's error payload, not an empty rate."""
    cfg = load_watchlist_config(CONFIG)
    analyst = SectorAnalyst(cfg, conn, llm=FakeLLM(), clock=fake_clock())

    def broken_fx(pair: str) -> JsonDict:
        return {"pair": pair, "error": "no fx rate"}

    analyst.fx = broken_fx  # type: ignore[method-assign]
    rows = analyst._fetch_fx()
    assert rows == [
        {"currency": "CHF", "pair": "EURCHF=X", "error": "no fx rate"},
        {"currency": "USD", "pair": "EURUSD=X", "error": "no fx rate"},
    ]


def test_model_from_config_tiers(cfg: Any, conn: sqlite3.Connection) -> None:
    """models.tierB['sector'] wins over the pinned SECTOR_MODEL fallback."""
    analyst = SectorAnalyst(cfg, conn, llm=FakeLLM([{"reply": GOOD_BRIEF}]))
    assert analyst.agent.model == "glm-5.3-flash:cloud"  # config tierB entry
    assert SECTOR_MODEL == "glm-5.3-flash:cloud"  # fallback stays in sync


def test_model_falls_back_without_models_block(conn: sqlite3.Connection) -> None:
    """A cfg without a models: block falls back to the pinned default."""

    class _NoModels:
        fx = None

    naked = _NoModels()
    naked.symbols = []
    naked.sector = type("S", (), {"index_proxies": [], "feeds": []})()
    analyst = SectorAnalyst(naked, conn, llm=FakeLLM())  # type: ignore[arg-type]
    assert analyst.agent.model == SECTOR_MODEL
