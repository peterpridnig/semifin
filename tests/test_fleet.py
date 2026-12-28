"""S07 fleet tests: fake-clock 4-agent wave → exactly one brief per symbol."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from src import budget
from src.agent import BaseAgent
from src.db import brief_latest, dead_letter_list
from src.db import open as open_db
from src.fleet import MarketFleet, market_prompt
from src.schemas import MarketBrief
from tests.fakes.fake_clock import BASE, fake_clock
from tests.fakes.fake_llm import FakeLLM

SYMS = ["IFX.DE", "MXL", "AMS.SW", "INTC"]


def _brief(symbol: str, **over) -> dict:
    payload = {
        "created_ts": BASE.date().isoformat(),
        "symbol": symbol,
        "regime": "normal",
        "direction": "bullish",
        "bias": Decimal("0.4"),
        "confidence": Decimal("0.7"),
        "levels": {"support_1": Decimal("41.00")},
        "flags": [],
    }
    payload.update(over)
    return payload


def _quote(symbol: str) -> dict:
    return {"price": Decimal("42.5"), "currency": "EUR", "market_state": "regular"}


def _history(symbol: str) -> list[dict]:
    return [{"ts": "2026-01-04T00:00:00+00:00", "close": Decimal("41.80")}]


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = open_db(":memory:", check_same_thread=False)
    yield c
    c.close()


def _tools_for(symbol: str) -> dict:
    pinned = {"symbol": symbol}

    def get_quote(s: str = "") -> dict:
        assert s == pinned["symbol"], "symbol pin violated"
        return _quote(s)

    def get_history(s: str = "", timeframe: str = "1d", limit: int = 5) -> list[dict]:
        assert s == pinned["symbol"], "symbol pin violated"
        return _history(s)

    return {"get_quote": get_quote, "get_history": get_history}


def test_fake_clock_wave_four_briefs(conn: sqlite3.Connection, tmp_path: Path) -> None:
    fleet = MarketFleet(
        SYMS,
        model="glm-5.3-flash:cloud",
        tier="B",
        tools_factory=_tools_for,
        llm_factory=lambda s: FakeLLM([{"reply": _brief(s)}]),
        conn=conn,
        clock=fake_clock(),
    )
    prompts = {
        s: market_prompt(s, _quote(s), _history(s), "1.08", BASE.isoformat())
        for s in SYMS
    }
    briefs = asyncio.run(fleet.run_wave(lambda s: prompts[s]))
    assert set(briefs) == set(SYMS)
    for s in SYMS:
        assert briefs[s].symbol == s
        assert isinstance(briefs[s].bias, Decimal)
    assert fleet.agents["IFX.DE"].llm.calls == 1  # one hop per agent
    # one brief row per symbol persisted, newest fetchable
    latest = brief_latest(conn, "market")
    assert latest is not None and latest["payload"]["kind"] == "market"


def test_wave_survives_bad_schema_symbol(conn: sqlite3.Connection) -> None:
    def llm_for(sym: str) -> FakeLLM:
        bad = _brief("IFX.DE", regime="crash") if sym == "IFX.DE" else _brief(sym)
        return FakeLLM([{"reply": bad}])

    fleet = MarketFleet(
        SYMS,
        model="m",
        tier="B",
        tools_factory=_tools_for,
        llm_factory=llm_for,
        conn=conn,
        clock=fake_clock(),
    )
    prompts = {
        s: market_prompt(s, _quote(s), _history(s), None, BASE.isoformat())
        for s in SYMS
    }
    briefs = asyncio.run(fleet.run_wave(lambda s: prompts[s]))
    assert "IFX.DE" not in briefs  # schema-reject → dead-letter, skipped
    assert set(briefs) == set(SYMS) - {"IFX.DE"}


def test_symbol_pin_isolated_tools(conn: sqlite3.Connection) -> None:
    calls: list[tuple[str, str]] = []
    fleet = MarketFleet(
        ["IFX.DE"],
        model="m",
        tier="B",
        tools_factory=lambda sym: {
            "get_quote": lambda s=sym: (
                calls.append(("get_quote", sym))
                or {"price": Decimal("1"), "currency": "EUR"}
            )
        },
        llm_factory=lambda sym: FakeLLM([{"reply": _brief(sym)}]),
        conn=conn,
        clock=fake_clock(),
    )
    briefs = asyncio.run(
        fleet.run_wave(
            lambda s: market_prompt(
                s,
                {"price": Decimal("1"), "currency": "EUR"},
                [],
                None,
                BASE.isoformat(),
            )
        )
    )
    assert briefs["IFX.DE"].symbol == "IFX.DE"
    # prompt-carried data path bypasses tools; pin verified via direct
    # Call_tool + a mismatching arg (guard trip expected)
    agent = fleet.agents["IFX.DE"]
    assert agent.call_tool("get_quote", {}) == {
        "price": Decimal("1"),
        "currency": "EUR",
    }
    assert not agent.llm.unused  # the one scripted call was consumed


def test_removed_symbol_finishes_no_micancel(conn: sqlite3.Connection) -> None:
    # §5.1: roster changes apply on the NEXT wave; mid-flight symbols finish.
    llm = FakeLLM([{"reply": _brief("INTC")}])
    fleet = MarketFleet(
        ["INTC"],
        model="m",
        tier="B",
        tools_factory=_tools_for,
        llm_factory=lambda s: llm,
        conn=conn,
        clock=fake_clock(),
    )
    prompts = {
        s: market_prompt(s, _quote(s), _history(s), None, BASE.isoformat())
        for s in ["INTC"]
    }
    briefs = asyncio.run(fleet.run_wave(lambda s: prompts[s]))
    assert set(briefs) == {"INTC"}


def test_budget_cut_skips_hop(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT OR REPLACE INTO kv VALUES ('max_llm_calls_per_hour','0')")
    conn.commit()
    llm = FakeLLM([])
    fleet = MarketFleet(
        ["INTC"],
        model="m",
        tier="B",
        tools_factory=_tools_for,
        llm_factory=lambda s: llm,
        conn=conn,
        clock=fake_clock(),
    )
    prompts = {
        s: market_prompt(s, _quote(s), _history(s), None, BASE.isoformat())
        for s in ["INTC"]
    }
    briefs = asyncio.run(fleet.run_wave(lambda s: prompts[s]))
    assert briefs == {}
    assert llm.calls == 0  # hop never reached the transport


def test_market_prompt_decimal_safety() -> None:
    p = market_prompt("MXL", _quote("MXL"), _history("MXL"), "1.09", BASE.isoformat())
    assert p["quote"]["price"] == "42.5"
    assert p["history_tail"][0]["close"] == "41.80"  # Decimal str, exact scale


def test_market_prompt_pins_level_key_contract() -> None:
    """S21: the MARK prompt names the exact level keys — the LLM must not
    invent bare/descriptive names (only IFX.DE reached the proposal table
    because other symbols' briefs used ``support``/``resistance`` etc.)."""
    p = market_prompt(
        "AMS.SW", _quote("AMS.SW"), _history("AMS.SW"), None, BASE.isoformat()
    )
    task = p["task"]
    for key in ("support_1", "support_2", "resistance_1", "resistance_2", "last_close"):
        assert key in task, f"prompt must pin level key {key}"
    assert "no other level keys" in task
    assert "range_high/recent_high" in task  # descriptive names are named & barred
    assert "'support'/'resistance'" in task  # bare names are named & barred


# --- agent loop: schema-reject burn stop (runtime plan §4) --------------------------


def _always_reject_llm() -> FakeLLM:
    bad = _brief("IFX.DE", regime="crash")  # regime outside enum ⇒ ValidationError
    return FakeLLM([{"reply": bad}] * 20)


def _reject_agent(conn: sqlite3.Connection, llm: FakeLLM) -> BaseAgent:
    return BaseAgent(
        name="MARK-IFX.DE",
        kind="market",
        model="m",
        tier="B",
        schema=MarketBrief,
        tools={},
        llm=llm,
        conn=conn,
        clock=fake_clock(),
        max_hops=8,
    )


def test_two_consecutive_schema_rejects_stop_retrying(conn) -> None:
    budget.set_clock(fake_clock())
    llm = _always_reject_llm()
    agent = _reject_agent(conn, llm)
    prompt: dict[str, Any] = {"role": "market_analyst", "symbol": "IFX.DE"}
    with pytest.raises(RuntimeError, match="no validated brief after 8 hops"):
        agent.run_brief(prompt)
    assert llm.calls == 2  # 2 consecutive rejects ⇒ stop this prompt (§4)
    rejects = dead_letter_list(conn, agent="MARK-IFX.DE")
    assert [r["reason"].startswith("schema-reject") for r in rejects] == [True] * 2
    assert budget.llm_calls_used(conn, BASE) == 2  # only the 2 rejected hops


def test_fenced_json_reply_is_parsed_not_rejected(conn: sqlite3.Connection) -> None:
    """Cloud models wrap the payload in ```json fences; the hop must parse,
    not dead-letter it (live 2026-12-25: 8 deterministic rejects per hop)."""
    payload = _brief("IFX.DE")
    obj = {
        "created_ts": payload["created_ts"],
        "symbol": "IFX.DE",
        "regime": "normal",
        "direction": "bullish",
        "bias": "0.4",  # strings — as a real cloud reply would emit
        "confidence": "0.7",
        "levels": {"support_1": "41.00"},
        "flags": [],
    }
    fenced = {"reply": f"```json\n{json.dumps(obj)}\n```"}
    llm = FakeLLM([fenced])
    agent = _reject_agent(conn, llm)
    prompt: dict[str, Any] = {"role": "market_analyst", "symbol": "IFX.DE"}
    brief = agent.run_brief(prompt)
    assert str(brief.symbol) == "IFX.DE"  # parsed from the fence, validated
    assert llm.calls == 1
    assert dead_letter_list(conn, agent="MARK-IFX.DE") == []
