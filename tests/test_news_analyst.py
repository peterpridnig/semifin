"""S08 news-analyst tests — fixtures only, no live network or real LLM.

feedparser is stubbed at news_client's single network seam
(tests/fakes/stub_feedparser.py), the LLM is the scripted FakeLLM, the
clock is the deterministic fake clock. The agent fetches through its
registered news_client tools exactly as it would in production.
"""

from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from skills.semifin import news_client as nc
from skills.semifin.config import load_watchlist_config
from src import budget
from src.agent import BudgetCutError
from src.agents.news_analyst import (
    NEWS_MODEL,
    NewsAnalyst,
    news_prompt,
    news_tools,
    run_brief_async,
)
from src.db import (
    brief_latest,
    brief_list,
    dead_letter_list,
    heartbeats_recent,
)
from src.db import open as open_db
from tests.fakes.fake_clock import BASE, fake_clock
from tests.fakes.fake_llm import FakeLLM
from tests.fakes.stub_feedparser import StubEntry, set_stub, stub_call_count

CONFIG = Path(__file__).resolve().parents[1] / "config" / "watchlist.yaml"

IFX_ITEM = {
    "symbol": "IFX.DE",
    "title": "Infineon raises guidance",
    "summary": "Infineon lifts Q3 outlook on AI demand",
    "url": "https://example.com/infineon-guidance",
    "published": "Mon, 30 Nov 2026 09:00:00 +0000",
}
SECTOR_ITEM = {
    "symbol": "sector",
    "title": "Chipmakers signal tight supply",
    "summary": "Sector report on wafer supply",
    "url": "https://example.com/sector-supply",
    "published": None,
}

GOOD_BRIEF = {
    "created_ts": BASE.date().isoformat(),
    "headline": "Guidance raise supports Infineon near term",
    "affected_symbols": ["IFX.DE"],
    "direction": "bullish",
    "confidence": "0.7",
    "event_date": None,
    "summary": "Two sources point to a raised Infineon outlook; sector note confirms.",
    "sources": [
        "https://example.com/infineon-guidance",
        "https://example.com/sector-supply",
    ],
}


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = open_db(":memory:", check_same_thread=False)
    yield c
    c.close()


@pytest.fixture()
def cfg() -> Any:
    return load_watchlist_config(CONFIG)


def _stub_news(monkeypatch: Any, cfg: Any) -> None:
    set_stub(
        monkeypatch,
        nc,
        {
            "https://www.infineon.com/rss/news": [
                StubEntry(
                    IFX_ITEM["url"],
                    IFX_ITEM["title"],
                    IFX_ITEM["published"],
                )
            ],
            nc.google_news_feed("IFX.DE"): [
                StubEntry(
                    "https://example.com/infineon-google",
                    "Infineon guidance raise details",
                )
            ],
            nc.yahoo_ticker_feed("IFX.DE"): [],
            nc.google_news_feed("MXL"): [],
            nc.yahoo_ticker_feed("MXL"): [],
            nc.google_news_feed("AMS.SW"): [],
            nc.yahoo_ticker_feed("AMS.SW"): [],
            nc.google_news_feed("INTC"): [],
            nc.yahoo_ticker_feed("INTC"): [],
            "https://feeds.a.dj.com/rss/RSSMarketsMain.xml": [
                StubEntry(SECTOR_ITEM["url"], SECTOR_ITEM["title"])
            ],
        },
    )


def _analyst(
    conn: sqlite3.Connection,
    cfg: Any,
    llm: FakeLLM | None = None,
) -> NewsAnalyst:
    return NewsAnalyst(
        cfg, conn, llm=llm or FakeLLM([{"reply": GOOD_BRIEF}]), clock=fake_clock()
    )


# --- happy path: fetch tools → one hop → one news brief row + heartbeat ----


@pytest.mark.asyncio
async def test_run_writes_one_news_brief_and_heartbeat(
    conn: sqlite3.Connection, cfg: Any, monkeypatch: Any
) -> None:
    _stub_news(monkeypatch, cfg)
    llm = FakeLLM([{"reply": GOOD_BRIEF}])
    analyst = _analyst(conn, cfg, llm)

    brief = await analyst.run()

    assert brief.kind == "news"
    assert brief.direction == "bullish"
    assert brief.affected_symbols == ["IFX.DE"]
    assert [str(u) for u in brief.sources] == GOOD_BRIEF["sources"]
    assert len(brief.sources) >= 2  # §4.2: ≥2 source URLs
    assert llm.calls == 1  # exactly one LLM hop

    rows = brief_latest(conn, "news")
    assert rows is not None
    payload = rows["payload"]
    assert payload["kind"] == "news"
    assert payload["headline"] == brief.headline
    assert payload["direction"] == "bullish"
    assert payload["sources"] == GOOD_BRIEF["sources"]
    # exactly one news brief row exists for this run
    assert len(brief_list(conn, "news")) == 1

    beats = heartbeats_recent(conn, agent="NEWS")
    assert len(beats) == 1
    assert beats[0]["status"] == "ok"


# --- unknown symbol: allowlist guard trips pre-network ----------------------


def test_unknown_symbol_rejected_pre_network(
    conn: sqlite3.Connection, cfg: Any, monkeypatch: Any
) -> None:
    _stub_news(monkeypatch, cfg)
    analyst = _analyst(conn, cfg)
    before = stub_call_count()
    with pytest.raises(ValueError, match="allowlist"):
        analyst.fetch("NOPE.US")
    # the guard trips before any feed URL is parsed — no network touched
    assert stub_call_count() == before


def test_fetch_news_via_agent_uses_registered_tools(
    conn: sqlite3.Connection, cfg: Any, monkeypatch: Any
) -> None:
    _stub_news(monkeypatch, cfg)
    analyst = _analyst(conn, cfg)
    out = analyst.fetch("IFX.DE")
    assert out["symbol"] == "IFX.DE"
    assert out["count"] >= 1
    assert {row["title"] for row in out["items"]} >= {IFX_ITEM["title"]}


# --- schema-reject burn: deterministic invalid LLM → 2 calls, 2 dead letters -


@pytest.mark.asyncio
async def test_schema_reject_dead_letters_and_runs_out(
    conn: sqlite3.Connection, cfg: Any, monkeypatch: Any
) -> None:
    _stub_news(monkeypatch, cfg)
    bad = dict(GOOD_BRIEF, direction="sideways")  # invalid direction literal
    llm = FakeLLM([{"reply": bad}, {"reply": bad}])
    analyst = NewsAnalyst(cfg, conn, llm=llm, clock=fake_clock())

    prompt = news_prompt({}, [], BASE.isoformat())
    with pytest.raises(RuntimeError, match="no validated brief"):
        await run_brief_async(analyst.agent, prompt)

    assert llm.calls == 2  # §4: two rejects stop retrying that prompt
    rows = dead_letter_list(conn, agent="NEWS")
    assert len(rows) == 2
    assert rows[0]["reason"].startswith("schema-reject")
    assert json.loads(rows[0]["json"])["direction"] == "sideways"


# --- budget cap 0: zero LLM calls, BudgetCutError, no brief row --------------


@pytest.mark.asyncio
async def test_budget_cap_zero_cuts_before_llm(
    conn: sqlite3.Connection, cfg: Any, monkeypatch: Any
) -> None:
    _stub_news(monkeypatch, cfg)
    llm = FakeLLM([{"reply": GOOD_BRIEF}])
    budget.kv_set(conn, "max_llm_calls_per_hour", "0")
    analyst = NewsAnalyst(cfg, conn, llm=llm, clock=fake_clock())

    with pytest.raises(BudgetCutError):
        await analyst.run()

    assert llm.calls == 0
    assert brief_latest(conn, "news") is None
    # hops were gated on the ladder *and* the counter: no heartbeats written
    assert heartbeats_recent(conn, agent="NEWS") == []


# --- news_prompt: Decimal-free zone (string-only items) ----------------------


def test_news_prompt_items_are_decimal_free() -> None:
    items = {
        "IFX.DE": [
            {
                "symbol": "IFX.DE",
                "title": "Guidance up",
                "url": "https://example.com/x",
                # a Decimal sneaking in from upstream shaping must not survive
                "summary": Decimal("0.5"),
                "published": None,
            }
        ]
    }
    prompt = news_prompt(items, [dict(SECTOR_ITEM)], BASE.isoformat())
    payload = json.loads(json.dumps(prompt))
    row = payload["items_by_symbol"]["IFX.DE"][0]
    assert isinstance(row["summary"], str)
    assert row["summary"] == "0.5"
    assert isinstance(prompt["items_by_symbol"]["IFX.DE"][0]["summary"], str)
    for item in payload["items_by_symbol"]["IFX.DE"]:
        assert all(isinstance(v, str) for v in item.values())
    for item in payload["sector_items"]:
        assert all(isinstance(v, str) for v in item.values())


def test_news_tools_binds_registry_keys(cfg: Any, conn: sqlite3.Connection) -> None:
    tools = news_tools(cfg, conn)
    assert set(tools) == {"fetch_news", "fetch_sector_news", "list_feeds"}
    assert all(callable(t) for t in tools.values())


# --- B2 nit: model id comes from the config tiers (fallback stays pinned) ----


def test_model_from_config_tiers(cfg: Any, conn: sqlite3.Connection) -> None:
    """models.tierA['news'] wins over the pinned NEWS_MODEL fallback."""
    analyst = NewsAnalyst(cfg, conn, llm=FakeLLM([{"reply": GOOD_BRIEF}]))
    assert analyst.agent.model == "glm-5.3:cloud"  # config tierA entry
    assert NEWS_MODEL == "glm-5.3:cloud"  # fallback stays in sync


def test_model_falls_back_without_models_block(conn: sqlite3.Connection) -> None:
    """A cfg without a models: block falls back to the pinned default."""

    class _NoModels:
        pass

    naked = _NoModels()
    for attr in ("symbols",):
        setattr(naked, attr, [])
    analyst = NewsAnalyst(naked, conn, llm=FakeLLM())  # type: ignore[arg-type]
    assert analyst.agent.model == NEWS_MODEL
