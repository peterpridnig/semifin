"""S10c — src/agents/scout.py + candidates migration + CandidateBrief render.

No live network, no live LLM: the screener runs over the ``set_yfinance``
seam (tests/test_screener.py pattern — a closed ``_pool_module`` universe or
a fast-fail ``_NoYF``), feedparser is stubbed at news_client's single
network seam (tests/fakes/stub_feedparser.py), the LLM is the scripted
FakeLLM, the clock is the deterministic fake clock. Agent-side audit
appenders are redirected into ``tmp_path`` for every test (the ``env``
fixture points market_client/screener seams + chdirs so BaseAgent's
``logs/tool_calls.jsonl`` and ``llm_calls.jsonl`` land in tmp too). All
score/money assertions stay decimal-string, never float (§11).
"""

from __future__ import annotations

import json
import sqlite3
import sys
import types
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import skills.semifin.market_client as mc
import skills.semifin.news_client as nc
import skills.semifin.screener as scr
from skills.semifin.config import WatchlistConfig, load_watchlist_config
from src import db
from src.agents.scout import (
    LAST_RUN_KEY,
    MAX_CANDIDATES,
    SCOUT_MODEL,
    ScoutAgent,
    run_brief_async,
    scout_prompt,
    scout_tools,
    shortlist,
)
from src.proposal_render import render_candidates
from src.schemas import (
    SCOUT_MAX_CANDIDATES,
    SUGGESTED_DISCLAIMER,
    CandidateBrief,
    ScoutOutput,
)
from tests.fakes.fake_clock import BASE, fake_clock
from tests.fakes.fake_llm import FakeLLM
from tests.fakes.stub_feedparser import StubEntry, set_stub

CONFIG = Path(__file__).resolve().parents[1] / "config" / "watchlist.yaml"

CANDIDATES_DIR = "candidates_out"

SEED_FEED = "https://feeds.a.dj.com/rss/RSSMarketsMain.xml"


def _good_candidate(symbol: str = "NVDA", **overrides: Any) -> dict[str, Any]:
    """One schema-valid CandidateBrief payload (decimal-string scores)."""
    base: dict[str, Any] = {
        "schema_version": 2,
        "symbol": symbol,
        "company": f"{symbol} Corporation",
        "exchange": "NASDAQ",
        "currency": "USD",
        "momentum_score": "0.4",
        "news_score": "-0.2",
        "idea": f"{symbol} rides SOX momentum into earnings.",
        "bear_case": f"{symbol} is priced for a perfect 2027.",
        "suggested_ticker": symbol,
        "sources": ["https://example.com/chip-supply"],
    }
    base.update(overrides)
    return base


def _scout_output(*symbols: str, momentum_score: str = "0.4") -> dict[str, Any]:
    return {
        "candidates": [
            _good_candidate(sym, momentum_score=momentum_score) for sym in symbols
        ],
    }


# --- fixtures ----------------------------------------------------------------------


class _NoYF:
    """Fast-fail sentinel (test_screener pattern): any use is a test bug."""

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"test reached live yfinance: .{name}")


def _pool_module(
    pool: dict[str, dict[str, object]], seed: str = "SCREENPOOL"
) -> types.ModuleType:
    """yfinance stub whose seed page lists exactly ``pool`` (closed universe)."""
    counter = {"ticker": 0}

    class StubTicker:
        def __init__(self, symbol: str) -> None:
            counter["ticker"] += 1
            if symbol == seed:
                self.constituents = list(pool)
            else:
                payload = pool.get(symbol, {})
                self.info = payload
                self.fast_info = {"currency": payload.get("currency")}

    module = types.ModuleType("yfinance")
    module.Ticker = StubTicker  # type: ignore[attr-defined]
    module.calls = counter  # type: ignore[attr-defined]
    return module


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = db.open(":memory:", check_same_thread=False)
    db.kv_set(c, "max_llm_calls_per_hour", "40")
    yield c
    c.close()


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cfg: Any) -> Path:
    """Every append-side seam lands in tmp_path — never the real logs/.

    market_client + screener have ``set_*`` seams; BaseAgent's
    ``logs/tool_calls.jsonl`` / ``logs/llm_calls.jsonl`` and the news
    client's module-level audit path are covered by chdir-ing into tmp.
    """
    monkeypatch.chdir(tmp_path)
    mc.set_log_path(tmp_path / "logs" / "tool_calls.jsonl")
    scr.set_log_path(tmp_path / "logs" / "tool_calls.jsonl")
    mc.set_candles_dir(tmp_path / "data" / "candles")
    mc.set_clock(fake_clock())
    scr.set_clock(fake_clock())
    scr.set_sleeper(lambda _s: None)  # ~1 req/s cadence skipped in tests
    scr.set_yfinance(_NoYF())
    monkeypatch.setitem(sys.modules, "yfinance", _NoYF())
    yield tmp_path
    mc.set_clock(lambda: datetime.now(UTC))
    scr.set_clock(lambda: datetime.now(UTC))
    scr.set_sleeper(__import__("time").sleep)


@pytest.fixture()
def cfg() -> Any:
    return load_watchlist_config(CONFIG)


def _stub_sector_news(monkeypatch: pytest.MonkeyPatch) -> None:
    set_stub(
        monkeypatch,
        nc,
        {
            SEED_FEED: [
                StubEntry(
                    "https://example.com/chip-supply",
                    "Chipmakers signal tight supply",
                    "Mon, 30 Nov 2026 09:00:00 +0000",
                )
            ]
        },
    )


def _scout(
    cfg: Any,
    conn: sqlite3.Connection,
    llm: FakeLLM | None = None,
    candidates_dir: Path | None = None,
    **kwargs: Any,
) -> ScoutAgent:
    if candidates_dir is None:
        candidates_dir = Path(CANDIDATES_DIR)
    return ScoutAgent(
        cfg,
        conn,
        llm=llm or FakeLLM(),
        clock=fake_clock(),
        candidates_dir=candidates_dir,
        **kwargs,
    )


def _screen_cfg(seeds: list[str] | None = None) -> Any:
    """Config variant for the closed-universe screener tests (§7.1 subset)."""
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
                "keywords": ["semiconductor", "chip", "wafer"],
                "universe_seeds": seeds if seeds is not None else ["SCREENPOOL"],
                "feeds": [SEED_FEED],
            },
        }
    )


def _pool_screen(seeds: list[str] | None = None) -> tuple[Any, dict[str, dict]]:
    """Closed six-symbol screen universe: 5 keyword hits (cap included)."""
    return _screen_cfg(seeds), _pool_module(
        {
            "NVDA": {
                "longName": "NVIDIA Corporation",
                "industry": "Semiconductors & Semiconductor Equipment",
                "currency": "USD",
                "marketCap": 3_000_000_000_000,
            },
            "MU": {
                "longName": "Micron semiconductors Inc.",
                "industry": "Technology",
                "currency": "USD",
                "marketCap": 100_000_000_000,
            },
            "NXPI": {
                "longName": "NXP chips N.V.",
                "industry": "Auto parts",
                "currency": "USD",
                "marketCap": 50_000_000_000,
            },
            "WOLF": {
                "longName": "Wolfspeed chip fab",
                "industry": "Technology",
                "currency": "USD",
                "marketCap": None,
            },
            "WOLF2": {
                "longName": "Wolfpack wafer works",
                "industry": "Technology",
                "currency": "USD",
                "marketCap": None,
            },
            "ACME": {
                "longName": "Acme Anvils Ltd",
                "industry": "Industrial",
                "currency": "USD",
            },
        }
    )


# --- migration: fresh :memory: DB carries the candidates table ---------------------


def test_migration_fresh_db_has_candidates_table_and_index(
    conn: sqlite3.Connection,
) -> None:
    names = {
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    assert "candidates" in names
    idx = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index'"
        " AND name = 'idx_candidates_symbol_ts'"
    ).fetchall()
    assert idx
    # base stamp stays 1; the version-2 hook applies immediately
    assert db.SCHEMA_VERSION == 1
    assert db._schema_version(conn) == 2


def test_candidates_survive_db_reopen(tmp_path: Path, cfg: Any) -> None:
    path = tmp_path / "data" / "state.sqlite3"
    brief = CandidateBrief.model_validate(_good_candidate("IFX.DE"))
    with db.open(path) as c:
        row_id = db.candidate_write(c, BASE.isoformat(), brief)
    with db.open(path) as c2:
        rows = db.candidate_list(c2)
    assert [r["id"] for r in rows] == [row_id]
    assert rows[0]["symbol"] == "IFX.DE"
    assert rows[0]["status"] == "new"


# --- tools: read-only whitelist + the screener extension ---------------------------


def test_scout_tools_whitelist(cfg: Any, conn: sqlite3.Connection, env: Path) -> None:
    tools = scout_tools(cfg, conn)
    assert set(tools) == {
        "list_watchlist",
        "get_history",
        "fetch_sector_news",
        "screen_candidates",
    }
    assert all(callable(t) for t in tools.values())
    out = tools["get_history"]("IFX.DE")
    assert "error" in out  # tmp candles dir is empty: {"error": "no data…"}
    assert out["symbol"] == "IFX.DE"  # config-listed symbol passes the guard
    with pytest.raises(ValueError, match="not in config allowlist"):
        tools["get_history"]("NVDA")  # screened symbol ≠ config (§4.5)


def test_screen_candidates_tool_audits_and_screens_pool(
    conn: sqlite3.Connection, env: Path
) -> None:
    scout_cfg, yf_stub = _pool_screen()
    scr.set_yfinance(yf_stub)
    scout = ScoutAgent(scout_cfg, conn, llm=FakeLLM(), clock=fake_clock())
    out = scout.screen()
    symbols = [c["symbol"] for c in out["candidates"]]
    assert {"NVDA", "MU", "NXPI", "WOLF", "WOLF2"} <= set(symbols)
    assert "ACME" not in symbols
    caps = {c["symbol"]: c["market_cap"] for c in out["candidates"]}
    assert caps["NVDA"] == str(Decimal("3000000000000"))
    assert caps["WOLF"] is None
    assert not isinstance(caps["NVDA"], float)
    audits = [
        json.loads(line)
        for line in (env / "logs" / "tool_calls.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert audits[-1]["tool"] == "screen_candidates"
    assert {"tool", "ts"} <= set(audits[-1])


# --- shortlist: deterministic code-side pick (hits → cap desc → symbol) -----------


def test_shortlist_orders_hits_then_cap_then_symbol() -> None:
    screened = {
        "candidates": [
            {
                "symbol": "NVDA",
                "market_cap": "3000000000000",
                "matched_keyword": "semiconductor",
            },
            {
                "symbol": "NXPI",
                "market_cap": "50000000000",
                "matched_keyword": "industry:semiconductor wafer",
            },
            {"symbol": "WOLF", "market_cap": None, "matched_keyword": "wafer"},
            {"symbol": "WOLF2", "market_cap": "", "matched_keyword": "wafer"},
            {
                "symbol": "MU",
                "market_cap": "100000000000",
                "matched_keyword": "semiconductor chip",
            },
        ]
    }
    rows = shortlist(screened)
    assert [r["symbol"] for r in rows] == ["NXPI", "NVDA", "MU", "WOLF", "WOLF2"]


def test_shortlist_truncates_to_five() -> None:
    screened = {
        "candidates": [
            {
                "symbol": f"S{i}",
                "market_cap": str(10_000_000_000 * i),
                "matched_keyword": "chip",
            }
            for i in range(1, 9)
        ]
    }
    rows = shortlist(screened)
    assert len(rows) == 5
    # cap descending: the 8 biggest survive, S1 (smallest) is dropped
    assert [r["symbol"] for r in rows] == ["S8", "S7", "S6", "S5", "S4"]


def test_shortlist_caps_match_schema_constant() -> None:
    assert SCOUT_MAX_CANDIDATES == MAX_CANDIDATES == 5


# --- daily cap: 24 h min gap checked BEFORE any tool/LLM hop -----------------------


async def test_daily_cap_second_run_is_zero_budget_noop(
    cfg: Any, conn: sqlite3.Connection, env: Path, monkeypatch: Any
) -> None:
    _cfg_unused, yf_stub = _pool_screen()
    scr.set_yfinance(yf_stub)
    _stub_sector_news(monkeypatch)
    llm = FakeLLM([{"reply": _scout_output("NVDA")}])
    out_dir = env / "scout-a"
    scout = _scout(cfg, conn, llm, candidates_dir=out_dir)

    first = await scout.run()
    assert first["skipped"] is False
    assert first["candidates"] == 1
    assert llm.calls == 1

    second = await scout.run()
    assert second == {
        "skipped": True,
        "reason": "daily-cap",
        "last_run": BASE.isoformat(timespec="seconds"),
        "next_eligible": (BASE + timedelta(hours=24)).isoformat(timespec="seconds"),
    }
    assert llm.calls == 1  # no second hop — zero budget spent
    assert db.kv_get(conn, LAST_RUN_KEY) == BASE.isoformat(timespec="seconds")
    rows = db.candidate_list(conn)
    assert len(rows) == 1  # kv untouched, no extra rows
    beats = db.heartbeats_recent(conn, agent="SCOUT")
    assert beats[0]["status"] == "ok"


async def test_force_bypasses_cap_and_writes_new_stamp(
    cfg: Any, conn: sqlite3.Connection, env: Path, monkeypatch: Any
) -> None:
    _cfg_unused, yf_stub = _pool_screen()
    scr.set_yfinance(yf_stub)
    _stub_sector_news(monkeypatch)
    llm = FakeLLM(
        [
            {"reply": _scout_output("NVDA")},
            {"reply": _scout_output("NVDA", momentum_score="0.5")},
        ]
    )
    out_dir = env / "scout-b"
    scout = _scout(cfg, conn, llm, candidates_dir=out_dir)
    assert (await scout.run())["skipped"] is False

    forced = await scout.run(force=True)
    assert forced["skipped"] is False
    assert forced["candidates"] == 1
    assert llm.calls == 2  # --force spent the hop
    assert db.kv_get(conn, LAST_RUN_KEY) == BASE.isoformat(timespec="seconds")
    assert len(db.candidate_list(conn)) == 2


async def test_first_run_is_not_capped(
    cfg: Any, conn: sqlite3.Connection, env: Path
) -> None:
    assert ScoutAgent(cfg, conn, llm=FakeLLM(), clock=fake_clock()).cap_state() == {
        "last_run": "",
        "next_eligible": BASE.isoformat(timespec="seconds"),
        "capped": False,
    }


def test_default_model_is_tier_a_scout(cfg: Any, conn: sqlite3.Connection) -> None:
    scout = ScoutAgent(cfg, conn, llm=FakeLLM(), clock=fake_clock())
    assert scout.agent.tier == "A"
    assert scout.agent.model == SCOUT_MODEL == "glm-5.3:cloud"


# --- prompt shaping: screener rows + news + histories, string-only -----------------


async def test_prompt_carries_candidates_news_and_universe(
    conn: sqlite3.Connection, env: Path, monkeypatch: Any
) -> None:
    scout_cfg, yf_stub = _pool_screen()
    scr.set_yfinance(yf_stub)
    _stub_sector_news(monkeypatch)
    llm = FakeLLM([{"reply": _scout_output("NVDA")}])
    out_dir = env / "scout-c"
    scout = _scout(scout_cfg, conn, llm, candidates_dir=out_dir)
    await scout.run()

    prompt = llm.prompts[0]["prompt"]
    assert prompt["role"] == "scout"
    assert prompt["as_of"] == BASE.isoformat(timespec="seconds")
    assert "IFX.DE" in prompt["watchlist"]
    assert "^SOX" in prompt["index_histories"]
    got = [c["symbol"] for c in prompt["candidates"]]
    assert got == ["NVDA", "MU", "NXPI", "WOLF", "WOLF2"]  # all 5 kept, cap desc
    nvda = prompt["candidates"][0]
    assert nvda["market_cap"] == str(Decimal("3000000000000"))
    assert nvda["matched_keyword"] == "industry:semiconductor"
    assert prompt["sector_news"][0]["title"] == "Chipmakers signal tight supply"
    assert prompt["sector_news"][0]["url"] == "https://example.com/chip-supply"
    json.dumps(prompt)  # string-only payload: serializable, no Decimal


def test_prompt_shape_for_bare_inputs() -> None:
    prompt = scout_prompt(
        {"candidates": [{"symbol": "NVDA", "market_cap": "3", "name": "NVIDIA"}]},
        [{"symbol": "NVDA", "market_cap": "3", "matched_keyword": "chip"}],
        {"watchlist": ["IFX.DE"], "histories": {}},
        [{"title": "T", "url": "https://example.com/a"}],
        "2026-01-05T14:00:00+00:00",
    )
    assert prompt["candidates"][0]["market_cap"] == "3"
    assert prompt["index_histories"] == {}
    json.dumps(prompt)


# --- happy path: one hop → candidates rows + rendered file + kv stamp --------------


async def test_run_persists_rows_renders_file_and_stamps_kv(
    cfg: Any, conn: sqlite3.Connection, env: Path, monkeypatch: Any
) -> None:
    _cfg_unused, yf_stub = _pool_screen()
    scr.set_yfinance(yf_stub)
    _stub_sector_news(monkeypatch)
    llm = FakeLLM([{"reply": _scout_output("NVDA", "NXPI")}])
    out_dir = env / "scout-d"
    scout = _scout(cfg, conn, llm, candidates_dir=out_dir)

    out = await scout.run()
    assert out["skipped"] is False
    assert out["candidates"] == 2
    assert out["rendered"] == str(out_dir / f"{BASE.date().isoformat()}-scout.md")
    assert Path(out["rendered"]).exists()

    rows = db.candidate_list(conn)
    assert [r["symbol"] for r in rows] == ["NXPI", "NVDA"]  # newest id first
    assert all(r["status"] == "new" for r in rows)
    assert rows[0]["momentum"] == "0.4"  # decimal-string storage (§11)
    assert rows[0]["sources"] == ["https://example.com/chip-supply"]
    assert db.kv_get(conn, LAST_RUN_KEY) == BASE.isoformat(timespec="seconds")


async def test_run_renders_disclaimer_and_all_symbols(
    cfg: Any, conn: sqlite3.Connection, env: Path, monkeypatch: Any
) -> None:
    _cfg_unused, yf_stub = _pool_screen()
    scr.set_yfinance(yf_stub)
    _stub_sector_news(monkeypatch)
    llm = FakeLLM([{"reply": _scout_output("NVDA", "MU", "NXPI", "WOLF", "WOLF2")}])
    out_dir = env / "scout-e"
    scout = _scout(cfg, conn, llm, candidates_dir=out_dir)

    await scout.run()
    text = (out_dir / f"{BASE.date().isoformat()}-scout.md").read_text("utf-8")
    assert SUGGESTED_DISCLAIMER in text  # verbatim footer (§4.5)
    for sym in ("NVDA", "MU", "NXPI", "WOLF", "WOLF2"):
        assert sym in text
    assert text.count("## ") == 5  # one section per candidate
    assert db.candidate_list(conn, limit=10).__len__() == 5


def test_render_candidates_empty_briefs() -> None:
    text = render_candidates("2026-01-05T14:00:00+00:00", [], sector="semiconductors")
    assert "no candidates kept this run" in text
    assert SUGGESTED_DISCLAIMER in text


# --- schema-reject burn: 2 strikes → dead letters → RuntimeError -------------------


async def test_two_consecutive_schema_rejects_stop_and_dead_letter(
    cfg: Any, conn: sqlite3.Connection, env: Path, monkeypatch: Any
) -> None:
    _cfg_unused, yf_stub = _pool_screen()
    scr.set_yfinance(yf_stub)
    _stub_sector_news(monkeypatch)
    bad = {"candidates": [{"symbol": "NVDA", "momentum_score": "5"}]}  # out of §-ratio
    llm = FakeLLM([{"reply": bad}] * 8)
    out_dir = env / "scout-f"
    scout = _scout(cfg, conn, llm, candidates_dir=out_dir)

    with pytest.raises(RuntimeError, match="no validated brief"):
        await scout.run()

    assert llm.calls == 2  # §4 runtime plan: two strikes stop this prompt
    rejects = db.dead_letter_list(conn, agent="SCOUT")
    assert [r["reason"].startswith("schema-reject") for r in rejects] == [True] * 2
    rows = db.candidate_list(conn)
    assert rows == []  # nothing persisted on the dead run
    assert db.kv_get(conn, LAST_RUN_KEY) is None  # stamp only on success


async def test_budget_cap_zero_cuts_before_any_hop(
    cfg: Any, conn: sqlite3.Connection, env: Path, monkeypatch: Any
) -> None:
    _cfg_unused, yf_stub = _pool_screen()
    scr.set_yfinance(yf_stub)
    _stub_sector_news(monkeypatch)
    llm = FakeLLM([{"reply": _scout_output("NVDA")}])
    db.kv_set(conn, "max_llm_calls_per_hour", "0")
    out_dir = env / "scout-g"
    scout = _scout(cfg, conn, llm, candidates_dir=out_dir)

    with pytest.raises(Exception, match="budget|ladder|cap"):
        await scout.run()
    assert llm.calls == 0
    rows = db.candidate_list(conn)
    assert rows == []
    assert db.kv_get(conn, LAST_RUN_KEY) is None


# --- candidate lifecycle helpers (candidates table, §4.5) --------------------------


def test_candidate_set_status_roundtrip_and_invalid(
    conn: sqlite3.Connection,
) -> None:
    brief = CandidateBrief.model_validate(_good_candidate("IFX.DE"))
    row_id = db.candidate_write(conn, BASE.isoformat(), brief)
    assert db.candidate_list(conn, status="new")[0]["id"] == row_id
    db.candidate_set_status(conn, row_id, "watchlist-added")
    assert db.candidate_list(conn, status="new") == []
    assert db.candidate_list(conn, status="watchlist-added")[0]["id"] == row_id
    assert db.candidate_list(conn)[0]["status"] == "watchlist-added"
    with pytest.raises(ValueError, match="invalid candidate status"):
        db.candidate_set_status(conn, row_id, "bought")
    with pytest.raises(ValueError, match="invalid candidate status"):
        db.candidate_list(conn, status="sold")


def test_candidate_write_rejects_raw_dict(conn: sqlite3.Connection) -> None:
    with pytest.raises(TypeError, match="CandidateBrief"):
        db.candidate_write(conn, BASE.isoformat(), _good_candidate("IFX.DE"))


async def test_over_five_valid_candidates_is_schema_rejected(
    cfg: Any, conn: sqlite3.Connection, env: Path, monkeypatch: Any
) -> None:
    """ScoutOutput caps at 5 — a greedy LLM list dies at the schema, not later."""
    _cfg_unused, yf_stub = _pool_screen()
    scr.set_yfinance(yf_stub)
    _stub_sector_news(monkeypatch)
    greedy = {"candidates": [_good_candidate(f"S{i}") for i in range(6)]}
    llm = FakeLLM([{"reply": greedy}] * 2)
    out_dir = env / "scout-h"
    scout = _scout(cfg, conn, llm, candidates_dir=out_dir)
    with pytest.raises(RuntimeError, match="no validated brief"):
        await scout.run()
    assert db.candidate_list(conn) == []


# --- run_brief_async contract shape -------------------------------------------------


async def test_run_brief_async_returns_validated_wrapper(
    cfg: Any, conn: sqlite3.Connection, env: Path
) -> None:
    llm = FakeLLM([{"reply": _scout_output("NVDA")}])
    scout = _scout(cfg, conn, llm)
    out = await run_brief_async(scout.agent, {"role": "scout"})
    assert isinstance(out, ScoutOutput)
    assert [c.symbol for c in out.candidates] == ["NVDA"]
    assert out.candidates[0].momentum_score == Decimal("0.4")


def test_agent_name_defaults_and_custom(cfg: Any, conn: sqlite3.Connection) -> None:
    assert (
        ScoutAgent(cfg, conn, llm=FakeLLM(), clock=fake_clock()).agent.name == "SCOUT"
    )
    custom = ScoutAgent(
        cfg, conn, llm=FakeLLM(), clock=fake_clock(), agent_name="SCOUT-2"
    )
    assert custom.agent.name == "SCOUT-2"
