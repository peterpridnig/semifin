"""News analyst agent (§4.2, S08): one BaseAgent hop over news_client tools.

Unlike the per-symbol MARK fleet (§4.1), the NEWS analyst is a single agent:
it fetches items itself through its registered tools — one ``fetch_news`` per
watchlist symbol plus ``fetch_sector_news`` once — and turns the strongest
cross-symbol signal into a single ``NewsBrief`` (headline, affected symbols,
direction + confidence, event date, sources ≥2 URLs from the fetched items).

Injection screening stays in src/schemas.py (S03): tool output is raw feed
text, the schema contract screens the LLM-authored brief at hop() time;
schema-rejects dead-letter via BaseAgent. All items embedded in the prompt
are strings — Decimal/float never enters the prompt JSON (no money here).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from skills.semifin.config import WatchlistConfig, load_watchlist_config
from skills.semifin.news_client import fetch_news, fetch_sector_news, list_feeds
from src.agent import BaseAgent
from src.db import brief_write
from src.schemas import NewsBrief

JsonDict = dict[str, Any]
Clock = Callable[[], datetime]

#: §6.2 fallback when the config's ``models:`` block has no news entry.
NEWS_MODEL = "glm-5.3:cloud"
NEWS_TIER = "A"
NEWS_KIND = "news"


def _model_for(cfg: WatchlistConfig) -> str:
    """Model from the config's ``models:`` tiers (§6.2), else the fallback."""
    models = getattr(cfg, "models", None)
    model = models.tierA.get("news") if models is not None else None
    return model if model else NEWS_MODEL


def news_tools(
    cfg: WatchlistConfig, conn: sqlite3.Connection
) -> dict[str, Callable[..., JsonDict]]:
    """Bind news_client tools to THIS agent's cfg + conn.

    The agent-facing signatures stay minimal (symbol / max_items) — cfg and
    the kv-dedupe connection are closed over here, mirroring
    market_client's binding pattern. The client's own ``audit`` seam is left
    unbound: BaseAgent.call_tool already audits every registered call to
    logs/tool_calls.jsonl; the double-audit divergence (client-side
    ToolCallAudit vs agent-side registry audit) is known and deferred.
    """

    def bound_fetch_news(symbol: str, max_items: int = 20) -> JsonDict:
        return fetch_news(cfg, conn, symbol, max_items=max_items)

    def bound_fetch_sector_news(max_items: int = 20) -> JsonDict:
        return fetch_sector_news(cfg, conn, max_items=max_items)

    def bound_list_feeds() -> JsonDict:
        return list_feeds(cfg)

    return {
        "fetch_news": bound_fetch_news,
        "fetch_sector_news": bound_fetch_sector_news,
        "list_feeds": bound_list_feeds,
    }


def _clean_item(item: JsonDict, symbol: str) -> JsonDict:
    """String-only view of one news_client shaped item."""
    published = item.get("published")
    return {
        "symbol": str(symbol),
        "title": str(item.get("title", "")),
        # summary falls back to the title: feeds ship headlines, not bodies
        "summary": str(item.get("summary") or item.get("title") or ""),
        "url": str(item.get("url", "")),
        "published": str(published) if published else "",
    }


def news_prompt(
    items_by_symbol: dict[str, list[JsonDict]],
    sector_items: list[JsonDict],
    now_iso: str,
) -> JsonDict:
    """§4.2 prompt: fixed skeleton over fetched items; one brief out.

    Items JSON is a Decimal-free zone — every value is ``str(...)``-shaped,
    so ``json.dumps`` never invents floats (RFC 7159 has no Decimal).
    """
    return {
        "role": "news_analyst",
        "as_of": str(now_iso),
        "items_by_symbol": {
            str(sym): [_clean_item(it, sym) for it in items]
            for sym, items in items_by_symbol.items()
        },
        "sector_items": [
            _clean_item(it, "sector")  # sector items carry no single symbol
            for it in sector_items
        ],
        "task": (
            "Return NewsBrief JSON only — exactly these keys, no others, no "
            "markdown fences: created_ts (ISO 'YYYY-MM-DDTHH:MM:SS', = "
            "as_of), schema_version (the NUMBER 2, not \"2\"), kind 'news', "
            "headline, affected_symbols (subset of the items' symbols), "
            "direction (bullish/bearish/neutral), confidence as a DECIMAL "
            "STRING in quotes (\"0.5\" never 0.5), event_date (ISO or null), "
            "summary, sources (array of URLs copied verbatim from the items' "
            "url fields — at least 2; ONLY if all items lists are empty "
            "return the drought brief: headline \"No cross-symbol news "
            "signal\", direction \"neutral\", confidence \"0.1\", "
            "affected_symbols [], sources [], summary naming the empty "
            "items). Never invent a URL."
        ),
    }


class NewsAnalyst:
    """Single-symbol-agnostic NEWS agent: fetch tools → one LLM hop → brief.

    Mirrors MarketFleet's construction of BaseAgent (§4) but with one
    un-pinned instance whose tools close over cfg + conn (news_tools).
    run() fetches per-symbol items + sector items via the registered tools,
    builds the prompt, runs one budgeted hop, persists the NewsBrief with
    kind "news" via brief_write (src/db.py) and returns it.
    """

    def __init__(
        self,
        cfg: WatchlistConfig,
        conn: sqlite3.Connection,
        llm: Any | None = None,
        clock: Clock | None = None,
        max_items: int = 20,
        timeout_s: float = 300.0,
        agent_name: str = "NEWS",
    ) -> None:
        self.cfg = cfg
        self.conn = conn
        self.max_items = max_items
        self.agent = BaseAgent(
            name=agent_name,
            kind=NEWS_KIND,
            model=_model_for(cfg),
            tier=NEWS_TIER,
            schema=NewsBrief,
            tools=news_tools(cfg, conn),
            llm=llm,
            conn=conn,
            clock=clock or (lambda: datetime.now(UTC)),
            hop_timeout_s=timeout_s,
        )

    # --- tool layer (registry-routed; call_tool audits) -----------------

    def fetch(self, symbol: str, max_items: int | None = None) -> JsonDict:
        """Per-symbol news via the agent's registered fetch_news tool."""
        return self.agent.call_tool(
            "fetch_news",
            {
                "symbol": symbol,
                "max_items": max_items if max_items is not None else self.max_items,
            },
        )

    def fetch_sector(self, max_items: int | None = None) -> JsonDict:
        """Sector news via the agent's registered fetch_sector_news tool."""
        return self.agent.call_tool(
            "fetch_sector_news",
            {"max_items": max_items if max_items is not None else self.max_items},
        )

    # --- run -------------------------------------------------------------

    async def run(self, max_items: int | None = None) -> NewsBrief:
        """Fetch → prompt → one LLM hop → persist with kind "news".

        fetch_news per watchlist symbol, fetch_sector_news exactly once
        (§4.2); one LLM hop produces one cross-symbol NewsBrief. Raises
        whatever hop() raises (BudgetCutError / schema-reject RuntimeError) —
        the supervisor owns the retry/fan-out policy.
        """
        per_symbol: dict[str, list[JsonDict]] = {}
        for symbol in [str(s) for s in self.cfg.symbols]:
            result = self.fetch(
                symbol, max_items=max_items if max_items is not None else self.max_items
            )
            per_symbol[symbol] = list(result["items"])
        sector = self.fetch_sector(
            max_items=max_items if max_items is not None else self.max_items
        )
        prompt = news_prompt(per_symbol, list(sector["items"]), self._now_iso())
        brief = await run_brief_async(self.agent, prompt)
        if not isinstance(brief, NewsBrief):
            brief = NewsBrief.model_validate(brief.model_dump())
        brief_write(
            self.conn,
            kind=NEWS_KIND,
            ts=brief.created_ts,
            payload=brief.model_dump(mode="json"),
        )
        return brief

    def _now_iso(self) -> str:
        return self.agent.clock().isoformat(timespec="seconds")


_MAX_SCHEMA_REJECTS = 2
"""Runtime-plan §4 mirror: two consecutive schema-rejects stop a prompt.

Kept in sync with src.agent._MAX_SCHEMA_REJECTS by contract (the literal is
deliberate here so the NEWS path documents its own bound in one place).
"""


async def run_brief_async(agent: BaseAgent, prompt: JsonDict) -> NewsBrief:
    """Off-loop §4 retry loop over agent.hop, identical shape to run_brief.

    BaseAgent.run_brief is thread-oriented (asyncio.to_thread hops); the
    event-loop path needs the same contract for run() here. Mirrors the
    retry arithmetic exactly — change both together.
    """
    consecutive_rejects = 0
    for attempt in range(max(1, agent.max_hops)):
        try:
            return await agent._ahop(prompt)
        except ValidationError:
            consecutive_rejects = attempt + 1
            if consecutive_rejects >= _MAX_SCHEMA_REJECTS:
                break
    raise RuntimeError(f"{agent.name}: no validated brief after {agent.max_hops} hops")


# Re-export so callers can build from a config path without importing config.
def from_config_path(
    config_path: str | None, conn: sqlite3.Connection, **kwargs: Any
) -> NewsAnalyst:
    """NewsAnalyst from a watchlist.yaml path (None = repo default)."""
    return NewsAnalyst(load_watchlist_config(config_path), conn, **kwargs)
