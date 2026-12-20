# Multi-Agent Proposal System for Tech Stocks — Architecture Proposal

*2026-12-20 · Status: PLAN ONLY — no live data pipelines, no orders, no code built yet.*
*Author: Copilot workspace agent · Scope: Infineon (`IFX.DE`), MaxLinear (`MXL`),
ams-OSRAM (`AMS.SW`/`AMS.DE` — S01 verifies), Intel (`INTC`) · EUR/USD context via `EURUSD=X`*

---

## 1. Mission

A continuously-running, multi-agent system that:

1. **Researches** the technology-stock universe (prices, earnings calendars, semiconductor-sector news, FX context) on an ongoing cycle,
2. **Proposes** buy / sell / hold / watch decisions with entry zones, stops, targets and rationale,
3. **Hands each proposal to the user as a file** — the user executes everything himself at his own broker and marks the proposal `acted|dismissed|superseded`.

Design follows the kraken workspace's multi-agent pattern (`~/ai/kraken/docs/multi-agent-trading-proposal.md`)
with the fintech scope guards from `docs/implementation-plan.md`: **no broker API, no
order tools, no approval tokens, no dispatch automation** — agents *recommend*,
the *human trades*. The OpenPaw clients (`openpaw_chat.py`, `openpaw_send.py`)
exist for manual forwarding only and are invisible to the supervisor.

## 2. Agent Roster

Four specialized agents (all research-side; kraken's executor, risk officer,
paper trader and account agent are **dropped** — no execution, no keys, no
holdings data of ours at a broker).

```
                        ┌─────────────────────┐
                        │      SUPERVISOR      │
                        │      asyncio loop    │
                        │  timers·heartbeats·  │
                        │  freeze·spend budget │
                        └──────┬──────────────┘
                               │ schedules / fans out (PARALLEL)
          ╔════════════════════╪══════════════════════════════╗
          ║  PARALLEL ANALYST FAN-OUT (asyncio.gather, concurrent) ║
          ╠════════════════════════════════════════════════════════╣
          ║                                                        ║
          ║  ┌─────────────────┐  ┌─────────────────┐              ║
          ║  │ MARKET ANALYST  │  │ MARKET ANALYST  │              ║
          ║  │ instance MARK-1 │  │ instance MARK-2 │              ║
          ║  │ PINNED: IFX.DE  │  │ PINNED: MXL     │  RUNNING     ║
          ║  │ 30 min · 300 s  │  │ 30 min · 300 s  │  CONCURRENT  ║
          ║  └────────┬────────┘  └────────┬────────┘              ║
          ║           │ MarketBrief        │ MarketBrief           ║
          ║  ┌─────────────────┐  ┌─────────────────┐              ║
          ║  │ MARKET ANALYST  │  │ MARKET ANALYST  │              ║
          ║  │ instance MARK-3 │  │ instance MARK-4 │              ║
          ║  │ PINNED: ams-    │  │ PINNED: INTC    │              ║
          ║  │ OSRAM (SW/DE)   │  │                 │              ║
          ║  │ 30 min · 300 s  │  │ 30 min · 300 s  │              ║
          ║  └────────┬────────┘  └────────┬────────┘              ║
          ║           │ MarketBrief        │ MarketBrief           ║
          ║  ┌─────────────────┐  ┌─────────────────┐              ║
          ║  │ NEWS ANALYST    │  │ SECTOR ANALYST  │              ║
          ║  │ NEWS    (LLM)   │  │ SECTOR  (LLM)   │              ║
          ║  │ RSS·URLs, all   │  │ ^SOX·SMH·FX·    │              ║
          ║  │ 4 symbols       │  │ peer correlation│              ║
          ║  │ 60 min · 300 s  │  │ 2 h · 300 s     │              ║
          ║  └────────┬────────┘  └────────┬────────┘              ║
          ╚═══════════╪════════════════════╪═══════════════════════╝
                      │ NewsBrief          │ SectorBrief
                      └───────────┬────────┘
                                  │  ALL briefs (7 per full cycle) →
                                  │  SQLite briefs + results/briefs/
                                  ▼
                  ┌───────────────────────────────┐
                  │        MERGE BARRIER          │
                  │  gather() returns; briefs     │
                  │  freshness-gated:             │
                  │   market<45m news<90m sect<150m│
                  └───────────────┬───────────────┘
                                  ▼
                     ┌──────────────────┐
                     │ PROPOSAL BUILDER │
                     │ (deterministic py │
                     │ + 1 LLM synthesis │
                     │ call, optional)   │
                     │ w=0.5/0.3/0.2 →   │
                     │ Proposal JSON+MD  │
                     │ levels from briefs│
                     └────────┬─────────┘
                              │ results/proposals/*.md
                              ▼
                     ┌──────────────────┐
                     │  HUMAN (user)     │
                     │  reads proposal,  │
                     │  trades himself,  │
                     │  marks status     │
                     └──────────────────┘
```

**Agent block legend (all blocks in one cycle)**

| Block id | Type | Cadence | Timeout | Parallel group |
|---|---|---|---|---|
| `MARK-1..4` | LLM ×4, symbol-pinned | 30 min | 300 s | fan-out (concurrent) |
| `NEWS` | LLM | 60 min | 300 s | fan-out (concurrent) |
| `SECTOR` | LLM | 2 h | 300 s | fan-out (concurrent) |
| `PROPOSAL` | scripted + 1 LLM call | 60 min | 600 s | after merge barrier |
| `SUPERVISOR` | deterministic py | loop tick | — | orchestrator, no LLM |

The supervisor instantiates the market-analyst class once per watchlist
entry (`len(watchlist.yaml)`), so adding a 5th stock automatically adds a
`MARK-5` block next cycle — the roster follows the config.

Parallelism model (kraken S12 pattern): the supervisor fans out analyst
agents concurrently (`asyncio.gather` with per-agent `wait_for` timeouts);
they share one yfinance session but each runs its own LLM conversation.
The proposal builder runs *after* the gather completes — sequential over the
merged briefs, never concurrent with them. No agent ever awaits another
except at this merge barrier.

### 2.1 MARKET ANALYST (LLM, cloud `glm-5.3-flash:cloud`) — **parallel, N instances**

- **Job:** Maintain the live picture per symbol: trend, structure levels
  (support/resistance), momentum, volatility regime, volume anomalies, and
  EUR/USD context for USD-quoted names.
- **Runs:** every 30 min per symbol, scheduled **concurrently** — one
  instance per watchlist symbol (4-way parallel on the default list), timeout
  300 s each; the whole fan-out is bounded by the slowest instance, not their sum.
- **Inputs (read-only tools):** `get_quote`, `get_history`, `get_fx_rate`,
  `list_watchlist` — watchlist-guarded (its instance is pinned to 1 symbol).
- **Outputs:** `MarketBrief` JSON: regime tag (crisis/normal/calm), levels
  table, direction bias + confidence 0–1, flags (e.g. "gap at open", "earnings
  in 3 days — volatility risk").

### 2.2 NEWS ANALYST (LLM) — parallel with 2.1 and 2.3

- **Job:** Turn per-symbol and sector news into trade-relevant signals:
  earnings, guidance, M&A, supply-chain, regulation, analyst actions.
- **Runs:** every 60 min, 300 s timeout, **concurrently** with market analysts.
- **Inputs:** `news_client` RSS tools (Yahoo per-ticker news, IR feeds,
  Google News RSS query per symbol, 1–2 semis/tech sector feeds) + dedupe
  against the last 200 entries. Every claim carries a URL.
- **Outputs:** `NewsBrief` JSON: headline, affected symbols, direction
  (bullish/bearish/neutral + confidence), source URLs, event date.
  Schema-rejects go to a dead-letter DB row (injection strings included).

### 2.3 SECTOR / MACRO ANALYST (LLM) — new vs. kraken, parallel with 2.1 and 2.2

- **Job:** Cross-cutting picture the per-symbol views can't see: SOX
  semiconductor index level, peer-moves correlation between the 4 stocks
  (e.g. "IFX and AMS diverge on the same headline — one is lagging"),
  EUR/USD regime, US pre-market/post-market sessions, rate/calendar events.
- **Runs:** every 2 h, 300 s timeout, concurrent with the others.
- **Inputs:** `get_history` on index/peer proxies (e.g. `^SOX`, `SMH`),
  `get_fx_rate`, `list_watchlist`, `news_client` (sector feeds only).
- **Outputs:** `SectorBrief` JSON: sector regime, correlation flags,
  FX impact per USD-quoted symbol, upcoming calendar risks.

### 2.4 PROPOSAL BUILDER (deterministic py + final LLM synthesis call)

- **Job:** After the merge barrier: check brief freshness (market < 45 min,
  news < 90 min, sector < 150 min — stale ⇒ proposal for that symbol is
  skipped with a flag row); score per symbol = weighted bias combination
  (weights in `kv` config: `w_market`, `w_news`, `w_sector`, defaults
  0.5 / 0.3 / 0.2); a final LLM turn turns scores + briefs into the written
  proposal (entry/stop/target must come from the briefs' levels, not
  invented by the LLM — validated against the brief JSONs afterwards).
- **Runs:** every 60 min, aligned after the news cycle; 600 s timeout.
- **Outputs:** one `Proposal` row + `results/proposals/YYYY-MM-DD-<symbol>.md`
  per symbol with a non-HOLD action or material change; HOLD-only cycles
  emit a one-line note into `results/briefs/`, not a full file.
- **No** stop-out monitoring (no position), **no** fill simulation, **no**
  order ticket generation — everything past proposal is the user's.

## 3. Supervisor model (kraken S11 pattern, minus dispatch)

```
AGENT_TIMEOUTS: market-<symbol> 300 s ×4 (parallel), news 300 s,
sector 300 s, proposal 600 s
INTERVALS: market 1800 s, news 3600 s, sector 7200 s, proposal 3600 s
```

- `asyncio` loop, timer table pure-math (kraken `TimerTable` reused),
  heartbeat + 2-miss freeze per agent, `run` (tmux) / `run-once <agent>` /
  `status` CLI, `pause`/`resume` in `kv` (replaces kraken's EMERGENCY_STOP —
  nothing executes, so the stop switch is only about LLM spend).
- **LLM spend budget:** max LLM calls per hour tracked in `kv`; hitting the
  budget downgrades the next cycles to market-only. (New — kraken had none,
  because cloud-model cost wasn't metered there.)
- Market-data rate budget: one shared yfinance session, max ~1 request/s
  symbol-serialized inside each analyst, analysts themselves parallel.
- **No dispatch agent, no SSH/tunnel management, no OpenPaw sessions** —
  briefs/proposals persist to SQLite + files; the user (or a manual
  `openpaw_send.py --file` call) forwards whatever he wants.

## 4. Data & state

| Store | Content | Writer |
|---|---|---|
| `data/state.db` `briefs` | MarketBrief/NewsBrief/SectorBrief JSON rows | analysts |
| `data/state.db` `proposals` | Proposal rows + status (`open/acted/dismissed/superseded`) | proposal builder / user |
| `data/state.db` `heartbeats`, `kv` | per-agent health, mode/pause/budget | supervisor |
| `data/candles/` | per-symbol SQLite OHLCV (1h/1d), idempotent | market analyst run |
| `results/briefs/` | latest rendered brief texts per agent | supervisor |
| `results/proposals/` | human-readable proposal MDs | proposal builder |
| `logs/llm_calls.jsonl` | every LLM call (model, prompt chars, latency) | base agent |
| `logs/tool_calls.jsonl` | every tool call (args, duration, result summary) | tool layer |

## 5. Security & capital-safety boundaries (enforced in Python)

- Tool whitelist only — no order-like tool exists anywhere in this workspace.
- Watchlist guard in front of every market-data call; unknown symbol ⇒
  `PermissionError` pre-API.
- No credentials beyond `OLLAMA_MODEL` + optional OpenPaw endpoint overrides
  in `.env`; yfinance/RSS are public and keyless.
- Every LLM output lands through a pydantic schema; reject ⇒ dead-letter,
  never rendered.
- Money figures in `decimal` everywhere they are exposed to the proposal files.
- Every proposal file ends with the verbatim disclaimer:
  *Proposal only — not executed by the system. Not financial advice.*

## 6. Implementation staging (maps onto `docs/implementation-plan.md`)

This proposal refines **Stage B/C/D** of the implementation plan; steps S01–S04
(Stage A foundations) are unchanged as prerequisites.

| Stage A (prereq, done first) | This proposal adds/concretizes |
|---|---|
| S01 watchlist, S02 db, S03 schemas, S04 candles | S05 market tools → **S07 = per-symbol market-analyst fleet (parallel)** · S06 news tools → **S08 = news analyst (parallel)** · **[S08b] sector analyst** · **S09 = parallel supervisor + merge barrier + proposal builder** · S10 agent CLI · S11 openpaw clients (manual) · S13 tracking |

New/changed steps vs. plan v1 (each ≤ ½ day, kraken step rules apply:
tests + lint green, one commit per step):

- **[S07*]** Market analyst as *symbol-pinned* agent class; supervisor
  instantiates 4 (watchlist length) and runs them via `gather`. Tests:
  one brief per symbol in DB from a fake-LLM fixture run.
- **[S08b]** SectorBrief schema + sector analyst (`^SOX`/`SMH`/EURUSD
  proxies). Tests: fixture-based brief validation.
- **[S09*]** Supervisor + proposal builder with merge barrier, freshness
  gates, score weights, spend budget. Tests: fake-brief end-to-end → exactly
  one proposal file per non-HOLD symbol; stale-brief skip; budget downgrade.

## 7. Deferred / out of scope (unchanged)

Order execution, broker keys, paper executor, approval tokens, auto-dispatch,
live-trading gate, per-symbol intraday 5-min crisis cadence (only if the user
later asks for tighter loops).
