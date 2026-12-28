"""Market-analyst fleet (§4.1, S07*): one pinned BaseAgent per symbol."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from src.agent import BaseAgent
from src.db import brief_write, dead_letter_write
from src.schemas import MarketBrief

JsonDict = dict[str, Any]
Clock = Callable[[], datetime]


class MarketFleet:
    """Spawns one symbol-pinned MARK agent per symbol; runs them concurrently.

    The whole fan-out is bounded by the slowest instance (`asyncio.gather`);
    each instance's hop is bounded by its per-agent timeout (BaseAgent).
    """

    def __init__(
        self,
        symbols: list[str],
        *,
        model: str,
        tier: str,
        tools_factory: Callable[[str], dict],
        llm_factory: Callable[[str], Any] | None = None,
        conn: sqlite3.Connection,
        clock: Clock | None = None,
        timeout_s: float = 300.0,
    ) -> None:
        if not symbols:
            raise ValueError("fleet needs at least one symbol")
        self.symbols = list(symbols)
        self.conn = conn
        self.clock = clock or (lambda: datetime.now(UTC))
        self.timeout_s = timeout_s

        def default_llm(symbol: str) -> Any:
            raise ValueError("no LLM transport configured (tests inject FakeLLM)")

        self.agents: dict[str, BaseAgent] = {}
        for sym in self.symbols:
            self.agents[sym] = BaseAgent(
                name=f"MARK-{sym}",
                kind="market",
                model=model,
                tier=tier,
                schema=MarketBrief,
                tools=tools_factory(sym),
                llm=llm_factory(sym) if llm_factory else default_llm(sym),
                conn=self.conn,
                clock=self.clock,
                hop_timeout_s=self.timeout_s,
            )

    async def run_wave(
        self, prompt_builder: Callable[[str], JsonDict]
    ) -> dict[str, MarketBrief]:
        """One concurrent wave → brief per symbol; failures skip that symbol.

        A removed symbol mid-flight still finishes (§5.1: no mid-flight
        cancel) — the roster is only re-read on the *next* wave.
        """
        results = await asyncio.gather(
            *(self._run_one(sym, prompt_builder(sym)) for sym in self.symbols),
            return_exceptions=True,
        )
        briefs: dict[str, MarketBrief] = {}
        for sym, res in zip(self.symbols, results, strict=True):
            if isinstance(res, BaseException):
                continue  # dead-lettered inside _run_one; wave stays bounded
            briefs[sym] = res
        return briefs

    async def _run_one(self, symbol: str, prompt: JsonDict) -> MarketBrief:
        agent = self.agents[symbol]
        try:
            model = await asyncio.wait_for(
                asyncio.to_thread(agent.run_brief, prompt), timeout=self.timeout_s
            )
        except Exception as exc:
            # gather(return_exceptions=True) swallows this otherwise — record
            # it via the existing dead_letter schema so failures are visible.
            dead_letter_write(
                self.conn,
                ts=self.clock().isoformat(timespec="seconds"),
                agent=agent.name,
                reason=f"fleet-exception: {type(exc).__name__}",
                payload={"symbol": symbol, "error": str(exc)[:200]},
            )
            raise
        if not isinstance(model, MarketBrief):
            model = MarketBrief.model_validate(model.model_dump())
        brief = model
        brief_write(
            self.conn,
            kind="market",
            ts=brief.created_ts,
            payload=brief.model_dump(mode="json"),
        )
        return brief


def market_prompt(
    symbol: str,
    quote: JsonDict,
    history_tail: list[JsonDict],
    fx: str | None,
    now: str,
) -> JsonDict:
    """§4.1 prompt: fixed skeleton; the LLM never picks input sources."""
    return {
        "role": "market_analyst",
        "symbol": symbol,
        "as_of": now,
        "quote": {
            "price": _dec2s(quote.get("price")),
            "currency": quote.get("currency"),
            "market_state": quote.get("market_state", "unknown"),
        },
        "history_tail": [
            {"ts": h["ts"], "close": _dec2s(h["close"])} for h in history_tail
        ],
        "fx_eurusd": fx,
        "task": (
            "Return MarketBrief JSON only, matching the schema exactly: "
            "top-level keys created_ts (ISO timestamp 'YYYY-MM-DDTHH:MM:SS'), "
            "schema_version as the NUMBER 2 (an integer, not the string "
            "\"2\"), kind 'market', symbol verbatim, regime "
            "(crisis/normal/calm), direction, bias and confidence as DECIMAL "
            'STRINGS in quotes (e.g. "bias": "0.35" — never JSON numbers/'
            "floats), levels dict of decimal strings using EXACTLY the "
            "keys support_1, support_2, resistance_1, resistance_2, "
            "last_close — no other level keys (never bare "
            "'support'/'resistance', never invented descriptive names "
            "like range_high/recent_high), flags list of short "
            "snake_case tags. Return ONLY these keys — no extra keys (never "
            "add metrics, notes, assumptions or disclaimer). Levels must "
            "come from the quoted history, never invented. No markdown "
            "fences around the JSON."
        ),
    }


def _dec2s(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, Decimal):
        return str(v)
    return str(v)
