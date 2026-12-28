"""Sector analyst agent (§4.3, S08b): one BaseAgent hop over market+news tools.

Unlike the per-symbol MARK fleet (§4.1), the SECTOR analyst is a single agent:
it fetches cross-symbol context itself through its registered tools —
``get_history`` for each sector index proxy AND each peer watchlist symbol,
``get_fx_rate`` for the quote-currency pairs, ``list_watchlist`` — plus
``fetch_sector_news`` over the sector feeds — and turns the strongest
cross-cutting signal into one ``SectorBrief`` (sector regime, direction +
bias, confidence, correlation flags, fx impact map, calendar risks).

Decimal boundary (§11): proxy/peer histories arrive as decimal-strings via
market_client._dec_str; the prompt stays a string-only JsonDict —
``json.dumps`` never invents floats (RFC 7159 has no Decimal). Injection
screening stays in src/schemas.py (S03): tool output is raw feed/store text,
the schema contract screens the LLM-authored brief at hop() time;
schema-rejects dead-letter via BaseAgent.

Symbol sourcing: every history symbol comes from config lists only -
``cfg.sector.index_proxies`` plus ``cfg.symbols`` - and fx pairs from
``cfg.fx.pairs``; get_history/get_fx_rate re-guard each symbol through
market_client's §11 allowlist gate. There is no LLM-facing symbol entry
point: the tools dict deliberately exposes nothing that takes a
free-form symbol.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from skills.semifin.config import WatchlistConfig, load_watchlist_config
from skills.semifin.market_client import get_fx_rate, get_history, list_watchlist
from skills.semifin.news_client import fetch_sector_news
from src.agent import BaseAgent
from src.db import brief_write
from src.schemas import SectorBrief

JsonDict = dict[str, Any]
Clock = Callable[[], datetime]

#: §6.2 fallback when the config's ``models:`` block has no sector entry.
SECTOR_MODEL = "glm-5.3-flash:cloud"
SECTOR_TIER = "B"
SECTOR_KIND = "sector"


def _model_for(cfg: WatchlistConfig) -> str:
    """Model from the config's ``models:`` tiers (§6.2), else the fallback."""
    models = getattr(cfg, "models", None)
    model = models.tierB.get("sector") if models is not None else None
    return model if model else SECTOR_MODEL


def sector_tools(
    cfg: WatchlistConfig, conn: sqlite3.Connection
) -> dict[str, Callable[..., JsonDict]]:
    """Bind market_client/news_client tools to THIS agent's cfg + conn.

    The §11 guard domain stays inside market_client: get_history/get_fx_rate
    re-validate every symbol against the allowlist (watchlist +
    index_proxies + fx pairs) before any store read or fx lookup. The
    registry deliberately exposes no tool that takes a free-form symbol —
    the SECTOR run() loop passes only config-listed symbols, and nothing
    here hands the LLM a symbol knob.
    """

    def bound_get_history(symbol: str, timeframe: str = "1d", limit: int = 720):
        return get_history(symbol, timeframe=timeframe, limit=limit)

    def bound_get_fx_rate(pair: str) -> JsonDict:
        return get_fx_rate(pair)

    def bound_list_watchlist() -> JsonDict:
        return list_watchlist()

    def bound_fetch_sector_news(max_items: int = 20) -> JsonDict:
        return fetch_sector_news(cfg, conn, max_items=max_items)

    return {
        "list_watchlist": bound_list_watchlist,
        "get_history": bound_get_history,
        "get_fx_rate": bound_get_fx_rate,
        "fetch_sector_news": bound_fetch_sector_news,
    }


def _clean_bar(bar: JsonDict) -> JsonDict:
    """String-only view of one market_client history bar."""
    return {
        "ts": str(bar.get("ts", "")),
        "close": str(bar.get("close", "")),
    }


def _clean_item(item: JsonDict) -> JsonDict:
    """String-only view of one news_client shaped item (sector news).

    Sector items carry no single symbol — they arrive from cfg.sector.feeds
    (§4.3); upstream shaping keys items by feed URL, not symbol.
    """
    published = item.get("published")
    return {
        "title": str(item.get("title", "")),
        "summary": str(item.get("summary") or item.get("title") or ""),
        "url": str(item.get("url", "")),
        "published": str(published) if published else "",
        "feed": str(item.get("feed", "")),
    }


def _clean_fx(rows: list[JsonDict]) -> list[JsonDict]:
    """String-only view of fx rows shaped by run().

    Each run() row is ``{currency, pair, rate | error}`` strings (rate or a
    structured error, never a silent empty rate); this copy keeps the
    prompt builder total over any upstream reshaping.
    """
    out: list[JsonDict] = []
    for row in rows:
        entry = {
            "currency": str(row.get("currency", "")),
            "pair": str(row.get("pair", "")),
        }
        if "rate" in row:
            entry["rate"] = str(row["rate"])
        elif "error" in row:
            entry["error"] = str(row["error"])
        out.append(entry)
    return out


def sector_prompt(
    peer_histories: dict[str, JsonDict],
    fx_rates: list[JsonDict],
    news_items: list[JsonDict],
    now_iso: str,
) -> JsonDict:
    """§4.3 prompt: fixed skeleton over fetched proxies/peers/fx/news.

    The prompt JSON is a Decimal-free zone — every value is
    ``str(...)``-shaped, so ``json.dumps`` never invents floats (RFC 7159
    has no Decimal); history closes arrive as market_client's canonical
    10-decimal fixed-point strings and cross verbatim.
    """
    return {
        "role": "sector_analyst",
        "as_of": str(now_iso),
        "proxy_histories": {
            str(sym): [_clean_bar(bar) for bar in out.get("bars", [])]
            for sym, out in peer_histories.items()
        },
        "fx_rates": _clean_fx(fx_rates),
        "sector_news": [_clean_item(it) for it in news_items],
        "task": (
            "Return SectorBrief JSON only for the cross-cutting sector view in "
            "the proxy/peer histories — exactly these keys, no others, no "
            "markdown fences: created_ts (ISO 'YYYY-MM-DDTHH:MM:SS', = "
            "as_of), schema_version (the NUMBER 2, not \"2\"), kind 'sector', "
            "sector name, regime (crisis/normal/calm), direction "
            "(bullish/bearish/neutral/range-bound), bias as a DECIMAL STRING "
            "in quotes between -1 and 1 (\"-0.4\" never -0.4), confidence as "
            "a DECIMAL STRING in quotes between 0 and 1, correlation_flags "
            "(array), fx_impact as a map currency → DECIMAL STRING in [-1, "
            "+1] (e.g. {\"USD\": \"-0.30\"}), calendar_risks (array). Use "
            "only data present in the histories and news items. An fx row "
            "carrying an \"error\" instead of \"rate\" yields no fx_impact "
            "entry for that currency."
        ),
    }


class SectorAnalyst:
    """Single cross-symbol SECTOR agent: fetch tools → one LLM hop → brief.

    Mirrors NewsAnalyst's construction of BaseAgent (§4) but with one
    un-pinned instance whose tools close over cfg + conn (sector_tools).
    run() fetches proxy + peer histories, fx rates and sector news via the
    registered tools, builds the prompt, runs one budgeted hop, persists
    the SectorBrief with kind "sector" via brief_write (src/db.py) and
    returns it.
    """

    def __init__(
        self,
        cfg: WatchlistConfig,
        conn: sqlite3.Connection,
        llm: Any | None = None,
        clock: Clock | None = None,
        max_items: int = 20,
        timeout_s: float = 300.0,
        agent_name: str = "SECTOR",
    ) -> None:
        self.cfg = cfg
        self.conn = conn
        self.max_items = max_items
        self.agent = BaseAgent(
            name=agent_name,
            kind=SECTOR_KIND,
            model=_model_for(cfg),
            tier=SECTOR_TIER,
            schema=SectorBrief,
            tools=sector_tools(cfg, conn),
            llm=llm,
            conn=conn,
            clock=clock or (lambda: datetime.now(UTC)),
            hop_timeout_s=timeout_s,
        )
        self._fx_pairs: dict[str, str] = (
            {str(k): str(v) for k, v in cfg.fx.pairs.items()} if cfg.fx else {}
        )

    # --- tool layer (registry-routed; call_tool audits) -----------------

    def history(self, symbol: str, limit: int = 90) -> JsonDict:
        """Capped history via the agent's registered get_history tool.

        The symbol must be config-listed (watchlist + index_proxies);
        market_client re-guards it against the §11 allowlist regardless.
        """
        return self.agent.call_tool(
            "get_history",
            {"symbol": symbol, "timeframe": "1d", "limit": limit},
        )

    def fx(self, pair: str) -> JsonDict:
        """Latest fx rate via the agent's registered get_fx_rate tool."""
        return self.agent.call_tool("get_fx_rate", {"pair": pair})

    def watchlist(self) -> JsonDict:
        """Config snapshot via the agent's registered list_watchlist tool."""
        return self.agent.call_tool("list_watchlist", {})

    def fetch_sector(self, max_items: int | None = None) -> JsonDict:
        """Sector news via the agent's registered fetch_sector_news tool."""
        return self.agent.call_tool(
            "fetch_sector_news",
            {"max_items": max_items if max_items is not None else self.max_items},
        )

    # --- run -------------------------------------------------------------

    async def run(self) -> SectorBrief:
        """Fetch → prompt → one LLM hop → persist with kind "sector".

        get_history for every config-listed symbol (proxies first, then
        peer watchlist), get_fx_rate for the quote-currency pairs
        (§4.3: EURUSD=X), fetch_sector_news exactly once; one LLM hop
        produces one cross-cutting SectorBrief. Raises whatever hop()
        raises (BudgetCutError / schema-reject RuntimeError) — the
        supervisor owns the retry/fan-out policy.
        """
        peer_histories = self._fetch_histories()
        fx_rows = self._fetch_fx()
        sector = self.fetch_sector()
        prompt = sector_prompt(
            peer_histories,
            fx_rows,
            list(sector["items"]),
            self._now_iso(),
        )
        brief = await run_brief_async(self.agent, prompt)
        if not isinstance(brief, SectorBrief):
            brief = SectorBrief.model_validate(brief.model_dump())
        brief_write(
            self.conn,
            kind=SECTOR_KIND,
            ts=brief.created_ts,
            payload=brief.model_dump(mode="json"),
        )
        return brief

    def _fetch_histories(self) -> dict[str, JsonDict]:
        """History for proxies + peers; store errors surface as data rows."""
        out: dict[str, JsonDict] = {}
        for symbol in [str(s) for s in self.cfg.sector.index_proxies]:
            out[str(symbol)] = self.history(symbol)
        for symbol in [str(s) for s in self.cfg.symbols]:
            out[str(symbol)] = self.history(symbol)
        return out

    def _fetch_fx(self) -> list[JsonDict]:
        """One fx row per config pair; unavailable ⇒ structured error row.

        get_fx_rate covers the whole {ccy: pair} map from cfg.fx — the
        task text names EURUSD=X as the §4.3 example, but every quote
        currency the user configures gets its row (deterministic sorted
        order; fx_impact accepts up to 10 currencies).
        """
        rows: list[JsonDict] = []
        for ccy, pair in sorted(self._fx_pairs.items()):
            quote = self.fx(pair)
            row: JsonDict = {
                "currency": str(ccy),
                "pair": str(quote.get("pair", pair)),
            }
            if "rate" in quote:
                row["rate"] = str(quote["rate"])
            elif "error" in quote:
                # structured error row (§4.3): the LLM sees *why* the rate is
                # absent instead of a silently-empty rate string
                row["error"] = str(quote["error"])
            rows.append(row)
        return rows

    def _now_iso(self) -> str:
        return self.agent.clock().isoformat(timespec="seconds")


_MAX_SCHEMA_REJECTS = 2
"""Runtime-plan §4 mirror: two consecutive schema-rejects stop a prompt.

Kept in sync with src.agent._MAX_SCHEMA_REJECTS by contract (the literal is
deliberate here so the SECTOR path documents its own bound in one place).
"""


async def run_brief_async(agent: BaseAgent, prompt: JsonDict) -> SectorBrief:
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
) -> SectorAnalyst:
    """SectorAnalyst from a watchlist.yaml path (None = repo default)."""
    return SectorAnalyst(load_watchlist_config(config_path), conn, **kwargs)
