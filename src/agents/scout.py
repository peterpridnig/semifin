"""Scout agent (§4.5, S10c): one daily BaseAgent hop over screener tools.

The SCOUT is deliberately the *broadest* reasoning agent (tier A, §6.2) and
the only one whose inputs reach beyond the config allowlist: it screens the
external universe via ``screen_candidates()`` (skills/semifin/screener.py —
the single read-only guard exemption, §4.5), pulls universe context via
``get_history`` (index proxies + watchlist peers, still re-guarded by
market_client's allowlist) and sector news, and turns the shortlist into
ONE ``ScoutOutput`` hop (a wrapper holding ≤ 5 ``CandidateBrief``).

§4.5 safety rails: at most one run per 24 h (``kv scout_last_run``; the cap
is checked BEFORE any tool/LLM hop — a capped run burns zero budget and
makes no LLM call; ``force=True`` is the documented ``--force`` escape:
the cap check is skipped, the new ``scout_last_run`` is still written);
candidates are data, not config — the watchlist guard is untouched and the
renderer closes every file with :const:`src.schemas.SUGGESTED_DISCLAIMER`.

Decimal boundary (§11): screener histories/quotes arrive as decimal-strings;
the prompt is a string-only JsonDict — ``json.dumps`` never invents floats
(RFC 7159 has no Decimal). Injection screening stays in src/schemas.py
(S03); schema-rejects dead-letter via BaseAgent.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from pydantic import ValidationError

from skills.semifin import screener
from skills.semifin.config import WatchlistConfig, load_watchlist_config
from skills.semifin.market_client import get_history, list_watchlist
from skills.semifin.news_client import fetch_sector_news
from src.agent import BaseAgent, BudgetCutError
from src.db import (
    candidate_write,
    kv_get,
    kv_set,
)
from src.proposal_render import render_candidates
from src.schemas import SCOUT_MAX_CANDIDATES, ScoutOutput

JsonDict = dict[str, Any]
Clock = Callable[[], datetime]

#: §6.2: SCOUT is a tier-A agent — broadest reasoning, one hop per day.
SCOUT_MODEL = "glm-5.3:cloud"
SCOUT_TIER = "A"
SCOUT_KIND = "scout"

#: kv key + §4.5 minimum gap between SCOUT runs.
LAST_RUN_KEY = "scout_last_run"
MIN_GAP_HOURS = 24

#: Shortlisted history tail per candidate (universe context, read-only).
HISTORY_LIMIT = 30

#: §4.5 "max 5 entries" — code-side copy of the schema cap
#: (SCOUT_MAX_CANDIDATES); tests assert the two literals never diverge.
MAX_CANDIDATES = SCOUT_MAX_CANDIDATES

#: Cap-sort padding width: 40 digits covers any real market cap; the
#: 9's-complement digit run compares lexicographically like numerically.
_CAP_PAD = 40


def scout_tools(
    cfg: WatchlistConfig, conn: sqlite3.Connection
) -> dict[str, Callable[..., JsonDict]]:
    """Bind the §4.5 read-only tool whitelist + the one extension to cfg/conn.

    ``get_history`` is the documented §4.5 universe-context exemption: like
    sector_tools it stays a *config-listed* symbol knob (index proxies +
    watchlist peers only — nothing takes a free-form symbol from the LLM;
    a candidate's ticker would raise ValueError in market_client's guard,
    which is exactly the §4.5 "candidates are data, not config" behavior).
    ``screen_candidates`` closes over cfg (§7.1 universe_seeds/keywords) and
    runs its own ScreenerRun counters per call.
    """

    def bound_get_history(symbol: str, timeframe: str = "1d", limit: int = 720):
        return get_history(symbol, timeframe=timeframe, limit=limit)

    def bound_list_watchlist() -> JsonDict:
        return list_watchlist()

    def bound_fetch_sector_news(max_items: int = 20) -> JsonDict:
        return fetch_sector_news(cfg, conn, max_items=max_items)

    def bound_screen_candidates() -> JsonDict:
        return screener.screen_candidates(cfg, screener.ScreenerRun())

    return {
        "list_watchlist": bound_list_watchlist,
        "get_history": bound_get_history,
        "fetch_sector_news": bound_fetch_sector_news,
        "screen_candidates": bound_screen_candidates,
    }


def screen_stub(candidates: list[JsonDict], stats: JsonDict | None = None) -> JsonDict:
    """Shape a screen_candidates() result for prompt-building (test helper)."""
    return {
        "candidates": candidates,
        "stats": stats
        or {
            "seeds_queried": 0,
            "pages_used": 0,
            "symbols_fetched": len(candidates),
            "filtered_out": 0,
            "skipped_seeds": [],
        },
        "run_ts": "",
    }


SCREENER_INDUSTRY_HIT: Final[str] = "industry:semiconductor"


def _cap_sort_key_desc(raw: object) -> tuple[int, str]:
    """Ascending-sort key that orders market caps biggest-first (§11-safe).

    Parsed values: ``(0, 9's-complement of the zero-padded digit run)`` —
    bigger caps map to smaller strings, one ascending sort, no float;
    missing/unparseable values ``(1, "")`` come after every parsed cap.
    """
    if raw is None or raw == "":
        return (1, "")
    try:
        d = Decimal(str(raw))
    except (ValueError, ArithmeticError):
        return (1, "")
    if not d.is_finite():
        return (1, "")
    digits = str(abs(d)).replace(".", "").lstrip("0") or "0"
    comp = "".join(str(9 - int(ch)) for ch in digits.zfill(_CAP_PAD))
    return (0, comp)


def _shortlist_key(candidate: JsonDict) -> tuple[int, tuple[int, str], str]:
    """Multi-hit §4.5 rows first, then market cap descending, then symbol.

    ``screen_candidates`` rows carry ``matched_keyword`` — the single rule
    that kept the name: one §7.1 keyword, or the special
    ``industry:semiconductor`` signal; a row matching both is the strongest
    on-sector evidence and sorts first.
    """
    matched = str(candidate.get("matched_keyword", ""))
    words = matched.split()
    if len(words) > 1 and SCREENER_INDUSTRY_HIT in words:
        # "industry:semiconductor <keyword>" ⇒ two distinct on-sector signals
        n_hits = 2
    elif matched:
        n_hits = 1
    else:
        n_hits = 0
    return (
        -n_hits,
        _cap_sort_key_desc(candidate.get("market_cap") or candidate.get("marketCap")),
        str(candidate.get("symbol", "")),
    )


def shortlist(screened: JsonDict, max_n: int = MAX_CANDIDATES) -> list[JsonDict]:
    """Code-side ≤ -pick before the hop: keyword matches, then market cap.

    The LLM never picks the universe — the shortlist cut is deterministic
    in-code so a hop can only rank what the screener already returned (§4.5:
    screen → shortlist happens before any LLM reasoning).
    """
    rows = [c for c in (screened.get("candidates") or []) if isinstance(c, dict)]
    rows.sort(key=_shortlist_key)
    return rows[:max_n]


def scout_prompt(
    screened: JsonDict,
    shortlisted: list[JsonDict],
    universe_context: dict[str, JsonDict],
    news_items: list[JsonDict],
    now_iso: str,
) -> JsonDict:
    """§4.5 prompt: fixed skeleton over screen/context/news; ≤ 5 briefs out.

    The prompt JSON is a Decimal-free zone — every value is ``str(...)``-
    shaped, so ``json.dumps`` never invents floats (RFC 7159 has no Decimal);
    history closes arrive as market_client's canonical 10-decimal strings.
    """
    return {
        "role": "scout",
        "as_of": str(now_iso),
        "watchlist": [str(s) for s in universe_context.get("watchlist", [])],
        "index_histories": {
            str(sym): [
                {"ts": str(bar.get("ts", "")), "close": str(bar.get("close", ""))}
                for bar in (out.get("bars") or [])
            ]
            for sym, out in (universe_context.get("histories") or {}).items()
        },
        "screen_stats": screened.get("stats", {}),
        "candidates": [
            {
                "symbol": str(c.get("symbol", "")),
                "name": str(c.get("name", "")),
                "currency": str(c.get("currency", "")),
                "market_cap": str(c.get("market_cap", "") or ""),
                "matched_keyword": str(c.get("matched_keyword", "")),
                "source_seed": str(c.get("source_seed", "")),
            }
            for c in shortlisted
        ],
        "sector_news": [
            {
                "title": str(it.get("title", "")),
                "summary": str(it.get("summary") or it.get("title") or ""),
                "url": str(it.get("url", "")),
                "published": str(it.get("published", "")),
                "feed": str(it.get("feed", "")),
            }
            for it in news_items
        ],
        "task": (
            "Return ScoutOutput JSON only: candidates = a list of at most 5 "
            "CandidateBrief entries built from the screener candidates "
            "(skip any you cannot support with data present here). Each "
            "entry: symbol, company, exchange, currency, momentum_score "
            "(-1..1, momentum vs 50/200-day context in the histories and the "
            "screener market_cap), news_score (-1..1 from the sector news "
            "items), idea (1-line investment thesis), bear_case (the "
            "deliberate-contrast pass: why is it cheap / what breaks the "
            "thesis), suggested_ticker (the yfinance ticker to validate), "
            "sources (≥1 URL taken verbatim from the news items). Candidates "
            "are research suggestions, never orders; no other keys."
        ),
    }


class ScoutAgent:
    """Daily-capped SCOUT agent: screen → shortlist → one LLM hop → rows+file.

    Mirrors NewsAnalyst/SectorAnalyst construction (BaseAgent with tools
    closing over cfg + conn) but run() is guarded by the §4.5 daily cap
    before any hop and persists per-candidate rows (``candidates`` table,
    status 'new') plus ``results/candidates/YYYY-MM-DD-scout.md``.
    """

    def __init__(
        self,
        cfg: WatchlistConfig,
        conn: sqlite3.Connection,
        llm: Any | None = None,
        clock: Clock | None = None,
        max_items: int = 20,
        timeout_s: float = 600.0,
        agent_name: str = "SCOUT",
        candidates_dir: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.conn = conn
        self.max_items = max_items
        self.candidates_dir = candidates_dir or (
            Path(__file__).resolve().parents[2] / "results" / "candidates"
        )
        self.agent = BaseAgent(
            name=agent_name,
            kind=SCOUT_KIND,
            model=self._model_for(cfg),
            tier=SCOUT_TIER,
            schema=ScoutOutput,
            tools=scout_tools(cfg, conn),
            llm=llm,
            conn=conn,
            clock=clock or (lambda: datetime.now(UTC)),
            hop_timeout_s=timeout_s,
        )

    @staticmethod
    def _model_for(cfg: WatchlistConfig) -> str:
        models = getattr(cfg, "models", None)
        model = models.tierA.get("scout") if models is not None else None
        return model if model else SCOUT_MODEL

    # --- tool layer (registry-routed; call_tool audits) -----------------

    def screen(self) -> JsonDict:
        """External-universe screen via the registered screen_candidates tool."""
        return self.agent.call_tool("screen_candidates", {})

    def history(self, symbol: str, limit: int = HISTORY_LIMIT) -> JsonDict:
        """§4.5 universe context read — config-listed symbols only (§11)."""
        return self.agent.call_tool(
            "get_history", {"symbol": symbol, "timeframe": "1d", "limit": limit}
        )

    def watchlist(self) -> JsonDict:
        """Config snapshot via the registered list_watchlist tool."""
        return self.agent.call_tool("list_watchlist", {})

    def fetch_sector(self, max_items: int | None = None) -> JsonDict:
        """Sector news via the registered fetch_sector_news tool."""
        return self.agent.call_tool(
            "fetch_sector_news",
            {"max_items": max_items if max_items is not None else self.max_items},
        )

    # --- daily cap (§4.5) ------------------------------------------------

    def cap_state(self) -> JsonDict:
        """{last_run, next_eligible, capped} for the §4.5 24 h min gap."""
        last = kv_get(self.conn, LAST_RUN_KEY)
        now = self.agent.clock()
        next_eligible = (
            datetime.fromisoformat(last) + timedelta(hours=MIN_GAP_HOURS)
            if last
            else now
        )
        return {
            "last_run": last or "",
            "next_eligible": next_eligible.isoformat(timespec="seconds"),
            "capped": bool(last) and now < next_eligible,
        }

    def _check_cap(self, force: bool) -> JsonDict | None:
        """Skip-guard BEFORE any LLM hop; None ⇒ run may proceed.

        Capped (and not --force) ⇒ a no-op dict with zero budget spent: no
        tool call, no LLM call, and ``scout_last_run`` left untouched so the
        eligible window does not slide (§4.5 "second call the same day is a
        no-op unless --force").
        """
        if not force:
            state = self.cap_state()
            if state["capped"]:
                return {
                    "skipped": True,
                    "reason": "daily-cap",
                    "last_run": state["last_run"],
                    "next_eligible": state["next_eligible"],
                }
        return None

    @staticmethod
    def _next_run_file(now: datetime, out_dir: Path) -> Path:
        return out_dir / f"{now.date().isoformat()}-scout.md"

    # --- run -------------------------------------------------------------

    async def run(
        self,
        *,
        force: bool = False,
        max_items: int | None = None,
    ) -> JsonDict:
        """Cap-check → screen → shortlist → prompt → one hop → persist+render.

        Returns {"skipped": True, ...} for a capped, no-op run; otherwise
        {"rendered": path, "candidates": n, "skipped": False, ids} where
        ids are the inserted ``candidates`` row ids in shortlist order.
        Raises whatever the hop raises (BudgetCutError / schema-reject
        RuntimeError) — the supervisor owns retry policy.
        """
        skip = self._check_cap(force)
        if skip is not None:
            return skip

        now = self.agent.clock()
        screened = self.screen()
        shortlisted = shortlist(screened, MAX_CANDIDATES)
        universe_context = self._fetch_universe_context()
        news = self.fetch_sector(
            max_items=max_items if max_items is not None else self.max_items
        )
        prompt = scout_prompt(
            screened,
            shortlisted,
            universe_context,
            list(news["items"]),
            now.isoformat(timespec="seconds"),
        )

        out = await run_brief_async(self.agent, prompt)
        briefs: list[dict[str, Any]] = []
        ids: list[int] = []
        for entry in out.candidates:
            row_id = candidate_write(
                self.conn, now.isoformat(timespec="seconds"), entry
            )
            ids.append(row_id)
            briefs.append(entry.model_dump(mode="json"))

        out_dir = self.candidates_dir
        out_dir.mkdir(parents=True, exist_ok=True)
        path = self._next_run_file(now, out_dir)
        path.write_text(
            render_candidates(
                now.isoformat(timespec="seconds"),
                briefs,
                sector=str(self.cfg.sector.name),
            ),
            encoding="utf-8",
        )

        kv_set(self.conn, LAST_RUN_KEY, now.isoformat(timespec="seconds"))
        return {
            "skipped": False,
            "rendered": str(path),
            "candidates": len(briefs),
            "ids": ids,
        }

    def _fetch_universe_context(self) -> dict[str, JsonDict]:
        """list_watchlist snapshot + one history tail per config symbol.

        Symbols come from config lists only (§11 — the same sourcing rule
        sector_analyst applies); a missing store yields a data row and the
        run continues.
        """
        snapshot = self.watchlist()
        histories: dict[str, JsonDict] = {}
        for symbol in [str(s) for s in self.cfg.sector.index_proxies] + [
            str(s) for s in self.cfg.symbols
        ]:
            histories[symbol] = self.history(symbol)
        return {
            "watchlist": snapshot.get("watchlist", []),
            "histories": histories,
        }

    def _now_iso(self) -> str:
        return self.agent.clock().isoformat(timespec="seconds")


_MAX_SCHEMA_REJECTS = 2
"""Runtime-plan §4 mirror: two consecutive schema-rejects stop a prompt.

Kept in sync with src.agent._MAX_SCHEMA_REJECTS by contract (the literal is
deliberate here so the SCOUT path documents its own bound in one place).
"""


async def run_brief_async(agent: BaseAgent, prompt: JsonDict) -> ScoutOutput:
    """Off-loop §4 retry loop over agent.hop, identical shape to run_brief.

    BaseAgent.run_brief is thread-oriented (asyncio.to_thread hops); the
    event-loop path needs the same contract for run() here. Mirrors the
    retry arithmetic exactly — change all three together.
    """
    consecutive_rejects = 0
    for attempt in range(max(1, agent.max_hops)):
        try:
            return await agent._ahop(prompt)
        except BudgetCutError:
            raise
        except ValidationError:
            consecutive_rejects = attempt + 1
            if consecutive_rejects >= _MAX_SCHEMA_REJECTS:
                break
    raise RuntimeError(f"{agent.name}: no validated brief after {agent.max_hops} hops")


# Re-export so callers can build from a config path without importing config.
def from_config_path(
    config_path: str | None, conn: sqlite3.Connection, **kwargs: Any
) -> ScoutAgent:
    """ScoutAgent from a watchlist.yaml path (None = repo default)."""
    return ScoutAgent(load_watchlist_config(config_path), conn, **kwargs)
