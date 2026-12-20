# SemiFin — Semiconductor-Centered Financial Proposal System — Full Proposal

*2026-12-20 · Status: PLAN ONLY — no live data pipelines, no orders, no code built yet.*
*Workspace: `~/ai/semifin` · Scope: Infineon (`IFX.DE`), MaxLinear (`MXL`),
ams-OSRAM (`AMS.SW`/`AMS.DE` — S01 verifies), Intel (`INTC`) · EUR/USD context via `EURUSD=X`*
*This document merges the former `implementation-plan.md` and
`multi-agent-proposal.md` into one complete proposal.*

**Scope guard:** this workspace never connects to a broker and never places
orders. Every output is a **proposal**; the user executes trades at his own
broker. A kraken-style workspace, proposals-only.

---

## Table of contents

1. [Mission](#1-mission)
2. [Differences from `~/ai/kraken` (user decisions)](#2-differences-from-aikraken-user-decisions)
3. [Architecture overview](#3-architecture-overview)
4. [Agent roster (parallel blocks)](#4-agent-roster-parallel-blocks)
   - [4.5 SCOUT — daily tech-sector candidates](#45-scout-llm--daily-tech-sector-candidates-max-1%C3%97day)
5. [Supervisor model](#5-supervisor-model)
   - [5.1 Runtime-watchlist dynamics (hot add/remove)](#51-runtime-watchlist-dynamics-hot-addremove)
6. [Model tiers & resource management](#6-model-tiers--resource-management)
7. [Watchlist](#7-watchlist)
8. [Proposal model](#8-proposal-model)
9. [Project structure](#9-project-structure)
10. [Data & state](#10-data--state)
11. [Security & capital-safety boundaries](#11-security--capital-safety-boundaries)
12. [Implementation staging (S01–S15)](#12-implementation-staging-s01s15)
13. [Milestones](#13-milestones)
14. [Out of scope / deferred](#14-out-of-scope--deferred)
15. [Resume-anywhere protocol](#15-resume-anywhere-protocol)

---

## 1. Mission

A continuously-running, multi-agent system that:

1. **Researches** the technology-stock universe (prices, earnings calendars,
   semiconductor-sector news, FX context) on an ongoing cycle,
2. **Proposes** buy / sell / hold / watch decisions with entry zones, stops,
   targets and rationale,
3. **Hands each proposal to the user as a file** — the user executes
   everything himself at his own broker and marks the proposal
   `acted|dismissed|superseded`.

Design follows the kraken workspace's multi-agent pattern
(`~/ai/kraken/docs/multi-agent-trading-proposal.md`) with semifin scope
guards: **no broker API, no order tools, no approval tokens, no dispatch
automation** — agents *recommend*, the *human trades*. The OpenPaw clients
(`openpaw_chat.py`, `openpaw_send.py`) exist for manual forwarding only and
are invisible to the supervisor.

## 2. Differences from `~/ai/kraken` (user decisions)

| Kraken | SemiFin |
|---|---|
| Dispatch agent forwards briefs hourly to OpenPaw | **No dispatch automation.** Briefs/proposals land in `results/`; the OpenPaw **clients stay** for manual sends only |
| Read-only account tools + paper executor + approvals + live-trading stage | **No trading features of any kind.** System proposes (action, levels, rationale); user trades himself; proposal status updated manually |
| Watchlist: BTC/ETH/XRP crypto pairs | Watchlist: **user-provided tech stocks** (Infineon, MaxLinear, ams-OSRAM, Intel) |
| Broker API key + `.env` secrets | **No market credentials at all.** Public data (yfinance, RSS); `.env` only holds `OLLAMA_MODEL` + OpenPaw endpoint overrides |
| kraken executor / risk officer / paper trader / account agent | **Dropped** — no execution, no keys, no holdings at a broker |
| EMERGENCY_STOP (execution kill switch) | `pause`/`resume` in `kv` — nothing executes, the switch is only about LLM spend |

## 3. Architecture overview

```
Ollama model (glm-5.3-flash:cloud, via ollama.com)
      │  decides which tool to call
      ▼
agent.py / supervisor (tool dispatcher — pattern reused from kraken)
      │  validates args, enforces tool budget
      ▼
Watchlist guard (config/watchlist.yaml — user-owned, easy to extend)
      │  unknown symbol → PermissionError before any request
      ▼
MarketClient (yfinance)                NewsClient (RSS, deduped)
 quotes / OHLCV / FX(EURUSD)            per-symbol + sector feeds, every claim with URL
      │
public market data — reads only, no credentials, no orders
```

Proposals are plain files + DB rows — the user reads them in the terminal,
in `results/proposals/`, or forwards one manually via `openpaw_send.py --file`.

## 4. Agent roster (parallel blocks)

Four research-side agent types plus one human control point. Data flows
top-down (research → merge → proposal) and bottom-up (proposal status →
weekly review). A **fifth agent, `SCOUT` (§4.5)**, runs outside the hourly
cycle: at most once per day it hunts the tech sector for *new* stock
candidates; it never edits the watchlist itself — it produces candidate
files the user acts on (then §5.1 hot-add takes over).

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

| Block id | Type | Cadence | Timeout | Model tier | Parallel group |
|---|---|---|---|---|---|
| `MARK-1..4` | LLM ×4, symbol-pinned | 30 min | 300 s | B — `glm-5.3-flash:cloud` | fan-out (concurrent) |
| `NEWS` | LLM | 60 min | 300 s | **A — `glm-5.3:cloud`** (strongest) | fan-out (concurrent) |
| `SECTOR` | LLM | 2 h | 300 s | B — `glm-5.3-flash:cloud` | fan-out (concurrent) |
| `SCOUT` | LLM, daily candidate hunt | 24 h min gap | 600 s | A — `glm-5.3:cloud` | standalone, off-cycle |
| `PROPOSAL` | scripted + 1 LLM call | 60 min | 600 s | A — `glm-5.3:cloud` (synthesis only); deterministic floor without LLM | after merge barrier |
| `SUPERVISOR` | deterministic py | loop tick | — | no LLM | orchestrator |

The supervisor instantiates the market-analyst class once per watchlist
entry (`len(watchlist.yaml)`) **at cycle time**, so adding or removing a
stock at runtime automatically adds a `MARK-5` block next cycle or drops
one — the roster follows the live config (see §5.1).

Parallelism model (kraken S12 pattern): the supervisor fans out analyst
agents concurrently (`asyncio.gather` with per-agent `wait_for` timeouts);
they share one yfinance session but each runs its own LLM conversation.
The proposal builder runs *after* the gather completes — sequential over the
merged briefs, never concurrent with them. No agent ever awaits another
except at this merge barrier.

### 4.1 MARKET ANALYST (LLM, tier B `glm-5.3-flash:cloud`) — parallel, N instances

- **Job:** Maintain the live picture per symbol: trend, structure levels
  (support/resistance), momentum, volatility regime, volume anomalies, and
  EUR/USD context for USD-quoted names.
- **Runs:** every 30 min per symbol, scheduled **concurrently** — one
  instance per watchlist symbol (4-way parallel on the default list), timeout
  300 s each; the whole fan-out is bounded by the slowest instance, not their
  sum. Instances are spawned/retired automatically as the user edits the
  watchlist (§5.1) — no restart, no code change.
- **Model:** tier B — volume agent; see §6.2.
- **Inputs (read-only tools):** `get_quote`, `get_history`, `get_fx_rate`,
  `list_watchlist` — watchlist-guarded (its instance is pinned to 1 symbol).
- **Outputs:** `MarketBrief` JSON: regime tag (crisis/normal/calm), levels
  table, direction bias + confidence 0–1, flags (e.g. "gap at open",
  "earnings in 3 days — volatility risk").

### 4.2 NEWS ANALYST (LLM) — parallel with 4.1 and 4.3

- **Model:** tier **A** (`glm-5.3:cloud`) — the strongest model; §6.1 rationale.
- **Job:** Turn per-symbol and sector news into trade-relevant signals:
  earnings, guidance, M&A, supply-chain, regulation, analyst actions.
- **Runs:** every 60 min, 300 s timeout, **concurrently** with market
  analysts.
- **Inputs:** `news_client` RSS tools (Yahoo per-ticker news, IR feeds,
  Google News RSS query per symbol, 1–2 semis/tech sector feeds) + dedupe
  against the last 200 entries. Every claim carries a URL.
- **Outputs:** `NewsBrief` JSON: headline, affected symbols, direction
  (bullish/bearish/neutral + confidence), source URLs, event date.
  Schema-rejects go to a dead-letter DB row (injection strings included).

### 4.3 SECTOR / MACRO ANALYST (LLM) — new vs. kraken, parallel with 4.1 and 4.2

- **Model:** tier B like MARK (§6.2).
- **Job:** Cross-cutting picture the per-symbol views can't see: SOX
  semiconductor index level, peer-moves correlation between the 4 stocks
  (e.g. "IFX and AMS diverge on the same headline — one is lagging"),
  EUR/USD regime, US pre-/post-market sessions, rate/calendar events.
- **Runs:** every 2 h, 300 s timeout, concurrent with the others.
- **Inputs:** `get_history` on index/peer proxies (e.g. `^SOX`, `SMH`),
  `get_fx_rate`, `list_watchlist`, `news_client` (sector feeds only).
- **Outputs:** `SectorBrief` JSON: sector regime, correlation flags, FX
  impact per USD-quoted symbol, upcoming calendar risks.

### 4.4 PROPOSAL BUILDER (deterministic py + final LLM synthesis call)

- **Model:** tier **A** for the synthesis call only; scoring/levels stay
  deterministic, and without any LLM budget a deterministic-floor proposal
  is still emitted (§6.3).
- **Job:** After the merge barrier: check brief freshness (market < 45 min,
  news < 90 min, sector < 150 min — stale ⇒ proposal for that symbol is
  skipped with a flag row); score per symbol = weighted bias combination
  (weights in `kv` config: `w_market`, `w_news`, `w_sector`, defaults
  0.5 / 0.3 / 0.2); a final LLM turn turns scores + briefs into the written
  proposal (entry/stop/target must come from the briefs' levels, not
  invented by the LLM — validated against the brief JSONs afterwards).
- **Runs:** every 60 min, aligned after the news cycle; 600 s timeout.
- **Outputs:** one `Proposal` row + `results/proposals/YYYY-MM-DD-<symbol>.md`
  per symbol with a non-HOLD action or material change; HOLD-only cycles emit
  a one-line note into `results/briefs/`, not a full file.
- **No** stop-out monitoring (no position), **no** fill simulation, **no**
  order ticket generation — everything past proposal is the user's.

### 4.5 SCOUT (LLM) — daily tech-sector candidates (max 1×/day)

- **Model:** tier **A** — broadest reasoning (screen → shortlist → bear
  case), trivial cost at daily cadence (§6.2).
- **Job:** Look **beyond the watchlist** for tech/semiconductor stocks worth
  portfolio consideration; deliver them as candidate briefs, never as
  watchlist edits. The user alone decides whether a candidate enters the
  universe (then §5.1 hot-add spawns its MARK agent automatically).
- **Runs:** at most once per day (min gap 24 h enforced in `kv`
  `scout_last_run`; `run-once scout` is also throttled — a second call the
  same day is a no-op unless `--force`). 600 s timeout. Deliberately **not**
  part of the hourly fan-out wave; runs standalone, off-cycle.
- **Inputs (same read-only tool whitelist, one extension):**
  sector news feeds + `news_client` for market-wide headlines; `get_history`
  and `list_watchlist` for **universe context** (what is already tracked —
  explicitly exempted from the symbol guard, read-only);
  **`screen_candidates()`** — the one new tool (S06b): pulls an *external*
  universe (e.g. `^SOX`/`SMH` constituents, NASDAQ-100, DAX/MDAX tech names)
  via yfinance with hard per-run limits (≤ 3 pages, ≤ 100 symbols/screen,
  ~1 req/s), filtered to tech/semi GICS-ish keywords; plus sector-analyst
  history for relative comparison.
- **Method:** shortlist ≤ 5 candidates per run — momentum (e.g. price vs
  50/200-day mean), relative strength vs `^SOX`, news catalysts (guidance,
  design wins, M&A chatter) with URLs, liquidity sanity (avg volume),
  then a deliberate-contrast pass ("what is the bear case / why is it
  cheap?") before a candidate is kept.
- **Outputs:** `CandidateBrief` JSON per shortlisted stock: symbol,
  company, exchange/currency, momentum/news score, **1-line
  investment-idea + bear-case**, source URLs, suggested yfinance ticker to
  validate. Schema-validated like all LLM output. Rendered to
  `results/candidates/YYYY-MM-DD-scout.md` (one file per run, max 5
  entries) + `candidates` DB rows with status
  (`new → user-rejected | watchlist-added (§5.1 hook) | re-examine`).
  The **watchlist guard itself is untouched** — candidates are data, not
  config; a candidate's ticker only enters the live tool-guard after the
  user edits `watchlist.yaml` and the S01 validation gate accepts it.
- **Safety note:** scout output is explicitly the *least* actionable class
  in this workspace: it recommends *research*, never purchase; its files
  carry the standard disclaimer plus a "candidate — not on watchlist,
  not analyzed at proposal depth" banner.

## 5. Supervisor model

Kraken S11 pattern, minus dispatch:

```
AGENT_TIMEOUTS: market-<symbol> 300 s ×4 (parallel), news 300 s,
                sector 300 s, proposal 600 s, scout 600 s (daily)
INTERVALS:      market 1800 s, news 3600 s, sector 7200 s, proposal 3600 s,
                scout 86400 s (24 h min gap, enforced via kv scout_last_run)
```

- `asyncio` loop, timer table pure-math (kraken `TimerTable` reused),
  heartbeat + 2-miss freeze per agent, `run` (tmux) / `run-once <agent>` /
  `status` CLI, `pause`/`resume` in `kv` (replaces kraken's EMERGENCY_STOP —
  nothing executes, so the stop switch is only about LLM spend; scout's
  daily cap is respected even under `run-once`, see §4.5).
- **LLM spend budget:** max LLM calls per hour tracked in `kv`; hitting the
  budget downgrades the next cycles to market-only. (New — kraken had none,
  because cloud-model cost wasn't metered there.)
- Market-data rate budget: one shared yfinance session, max ~1 request/s
  symbol-serialized inside each analyst, analysts themselves parallel.
- **No dispatch agent, no SSH/tunnel management, no OpenPaw sessions** —
  briefs/proposals persist to SQLite + files; the user (or a manual
  `openpaw_send.py --file` call) forwards whatever he wants.

### 5.1 Runtime-watchlist dynamics (hot add/remove)

The watchlist is **live config, not a fixed roster**. The user may edit
`config/watchlist.yaml` at any moment while the supervisor runs in tmux; the
system reacts **within one cycle, without restart**:

```
user edits watchlist.yaml (add/remove stock or feed)
      │
      ▼
supervisor detects change (mtime + content hash check each loop tick)
      │  invalid YAML / unknown symbol format → reject change,
      │  keep last-good roster, log warning row (status CLI shows it)
      ▼
roster diff vs running agents:
      ADDED symbol   → spawn MARK-n instance next fan-out wave
                       (warm-up: backfill candles before first brief)
      REMOVED symbol → cancel pending/in-flight run (best effort),
                       mark agent 'retired' in heartbeats, keep its
                       briefs/candles/proposals in DB (audit trail)
                       → proposal builder stops proposing for it;
                         last open proposal stays with the user
      FEED added/removed → news analyst rebuilds its feed set next cycle
      │
      ▼
per-agent heartbeats/freeze state reset for new instances only;
existing agents keep their history
```

Rules:

- **Only deterministic code reads the file** — the roster is derived
  purely from `watchlist.yaml` + `kv` mirror (`watchlist_hash`); two
  supervisors can never diverge on what "the list" is.
- **Validation gate:** each candidate symbol must resolve to a unique
  yfinance ticker and pass the same guard class used by market tools
  (`S01`); a bad entry never takes down the loop — it is rejected and
  reported via `supervisor status`.
- **No orphaned agents:** removal cancels the instance before the next
  wave; a mid-cycle removal waits until the current `gather()` returns
  (never half-kills an LLM call).
- **Proposal lifecycle is untouched by removals:** existing proposals for a
  removed stock stay `open` until the user marks them; nothing is
  auto-closed behind his back.
- `watchlist.yaml` remains the single knob — no CLI needed, but
  `supervisor watchlist` prints the live roster, hash and last-valid/last-error
  timestamps for verification.
- Currency handling for new entries: new USD-quote symbols reuse the
  existing `EURUSD=X` FX tool without config changes (same sector-analyst
  context); a stock quoted in something other than EUR/USD is accepted but
  flagged in its first brief until the user adds an FX pair mapping.


## 6. Model tiers & resource management

Token budget is limited (cloud-model billing), so models are assigned by
**task difficulty, not uniformly** — and every agent degrades gracefully.

### 6.1 Why NEWS is the most important agent

Ranked judgment (drives the tiering below):

1. **`NEWS` — highest leverage.** Only agent consuming *unstructured,
   injection-prone* text; must extract direction + confidence + affected
   symbols from noisy RSS, resist prompt-injection headlines (its rejects go
   to the dead-letter table — this was a designed attack surface in kraken
   too), and its bias enters **every symbol's score** (w=0.3). One bad
   extraction propagates to 4 proposals; one good catch (guidance cut,
   export-control headline) is the earliest signal the MARK agents can
   never see. It also cannot be "made deterministic later" — everything else
   has a scripted floor.
2. **`PROPOSAL` synthesis — second.** The text the user actually reads/trades
   on. But it is *bounded*: levels come from briefs and are post-validated,
   scoring is deterministic — so the strong model is a quality multiplier,
   not a correctness dependency (it can be skipped entirely → deterministic
   floor proposal).
3. **`SCOUT` — third.** Low cadence (1×/day) but the *broadest* reasoning
   task (screen → shortlist → bear-case); a weak model hallucinates
   candidates or misses the bear case. Daily cadence makes its cost trivial.
4. **`MARK-n` / `SECTOR` — tier B.** Predominantly tool-calling over
   structured numbers (quotes, candles, FX), computing levels/bias in a
   rigid schema. Cheap flash models do this reliably; volume (4×/30 min)
   is exactly where expensive models would burn the budget for little gain.

### 6.2 Model assignment (Ollama cloud)

| Tier | Model | Agents | Rationale |
|---|---|---|---|
| **A (strong)** | `glm-5.3:cloud` | `NEWS`, `SCOUT`, `PROPOSAL` (synthesis only) | nuance extraction, injection resistance, narrative + bear-case quality |
| **B (flash)** | `glm-5.3-flash:cloud` | `MARK-1..4` (×4), `SECTOR` | structured tool loops + numeric schema filling at high volume |
| — | no LLM | `SUPERVISOR`, proposal scoring/freshness/level-derivation | deterministic Python |

Per-agent models are set in `watchlist.yaml` (`models:` section) and can be
overridden per run (`--model`). The tier plan is a starting recommendation;
the user adjusts when ollama.com billing/pricing changes.

**Upgrade path if budget allows:** NEWS benefits more from a stronger model
than PROPOSAL does (extraction < generation for LLM sensitivity), so a
future even-stronger model goes to NEWS *first*.

### 6.3 Token/resource management

| Mechanism | Rule |
|---|---|
| **llm_calls.jsonl budget** | every call logged (model, in/out chars, latency); `kv` counters enforce `max_llm_calls_per_hour` (kv-config, default ~40 ≈ 4 agents × normal cadence + headroom) |
| **Spend downgrade ladder** | budget hit → next cycles drop to MARK-only (tier B) → still over → NEWS skipped → only proposal-from-briefs (deterministic). SECTOR/SCOUT already low-cadence are cut first |
| **Cheapest-hour scheduling** | proposal synthesis reuses the *same cycle's* briefs — no extra context refetch; NEWS context window trimmed to deduped headlines only (no full feeds) |
| **Deterministic floors** | proposal builder always emits score+levels without LLM; the synthesis call only upgrades narrative. A cycle with zero LLM budget still produces data-backed proposals |
| **Caching** | tool results memoized per symbol for 5 min (MARK-n re-reads within one cycle share quotes); identical NEWS dedupe means repeated headlines cost 0 tokens |
| **Manual overrides** | `supervisor pause` = no LLM spend at all; `run-once <agent>` single shots; per-agent `enabled:` flag in watchlist.yaml (e.g. disable SECTOR on tight weeks) |
| **Flash-first rule** | any *new* agent type starts on tier B and is promoted to A only after a month of clearly LLM-bound failures |

## 7. Watchlist

User-provided; source of truth `config/watchlist.yaml`.

| Stock | yfinance | Exchange | Currency | Note |
|---|---|---|---|---|
| Infineon | `IFX.DE` | XETRA | EUR | liquid, fine |
| Intel | `INTC` | NASDAQ | USD | fine |
| MaxLinear | `MXL` | US (NASDAQ) | USD | verify exchange mapping during setup |
| Osram | ams-OSRAM AG — SIX `AMS` (`AMS.SW` on yfinance) | XETRA also lists it (`AMS.DE`) | EUR/CHF | User-confirmed 2026-12-20: **ams-OSRAM** meant; S01 verifies price-data quality of `AMS.SW` vs `AMS.DE` and picks the better feed |

Mixed EUR/USD: proposals always state currency; MarketClient exposes an
`EURUSD=X` reference-rate tool for context. Feeds (per-symbol + sector) are
configured in `watchlist.yaml`, never hardcoded.

**This list is editable at runtime** (add/remove stocks or feeds while the
supervisor runs); the system adapts next cycle without restart — mechanics
and safety rules in §5.1.

## 8. Proposal model

`Proposal` fields: `symbol, action (BUY/SELL/HOLD/WATCH), entry_zone, stop,
target(s), horizon, size_hint (% of user capital — if enabled), confidence,
rationale, risks, citations (data source + timestamps), created_ts, status`.

Lifecycle: `open → (user acts at broker) → acted | dismissed | superseded`;
manual status updates feed the weekly review. Every proposal carries the
**not-executed / not financial advice** disclaimer verbatim (wording in
§10).

## 9. Project structure

```
~/ai/semifin/
├── AGENTS.md                  # updated: proposals-only mandate + watchlist
├── README.md                  # updated to match
├── tasks.md                   # step tracker
├── config/
│   └── watchlist.yaml         # user-owned stock list + news feeds + capital
├── docs/
│   ├── full-proposal.md       # this document (single source of truth)
│   ├── architecture.md        # capabilities overview (after Stage C)
│   ├── openpaw-chat.md        # client protocol doc (adapted from kraken)
│   └── research.md            # per-stock/sector research notes
├── src/
│   ├── db.py                  # SQLite: heartbeats, briefs, proposals, candidates, kv, holdings
│   ├── schemas.py             # MarketBrief, NewsBrief, SectorBrief, Proposal, CandidateBrief
│   ├── candles.py             # yfinance price store (SQLite, idempotent upserts)
│   ├── decision.py            # deterministic scoring + proposal assembly
│   ├── supervisor.py          # parallel fan-out loop; run-once default; NO dispatch
│   ├── holdings.py            # (S14) manual ledger of the user's broker trades
│   └── agents/
│       ├── base.py
│       ├── market_analyst.py  # symbol-pinned class; supervisor instantiates N
│       ├── news_analyst.py
│       ├── sector_analyst.py
│       └── scout.py           # daily candidate hunt (max 1×/day, kv-throttled)
├── scripts/
│   ├── agent.py               # one-shot / chat CLI over the registered tools
│   ├── propose.py             # on-demand proposal for one or all watchlist stocks
│   ├── openpaw_chat.py        # kept from kraken (manual interactive use)
│   └── openpaw_send.py        # kept from kraken (manual one-shot send)
├── skills/semifin/
│   ├── SKILL.md               # Copilot skill wrapper (read-only tool layer)
│   ├── market_client.py       # quotes/OHLCV/FX, watchlist-guarded
│   ├── news_client.py         # RSS fetch + dedupe + URL requirement
│   ├── screener.py            # (S10b) external-universe screen_candidates()
│   ├── config.py              # loads watchlist.yaml + settings
│   └── risk_perspective.py    # stop/target sanity checks for proposals only
├── tests/                     # pytest, one file per module (kraken style)
├── data/                      # gitignored: state.db, candles/
├── results/                   # gitignored: briefs/, proposals/*.md
└── logs/                      # gitignored: tool_calls.jsonl, llm_calls.jsonl
```

## 10. Data & state

| Store | Content | Writer |
|---|---|---|
| `data/state.db` `briefs` | MarketBrief/NewsBrief/SectorBrief JSON rows | analysts |
| `data/state.db` `proposals` | Proposal rows + status (`open/acted/dismissed/superseded`) | proposal builder / user |
| `data/state.db` `heartbeats`, `kv` | per-agent health, mode/pause/budget | supervisor |
| `data/state.db` `dead_letter` | schema-rejected LLM outputs (incl. injection strings) | base agent |
| `data/state.db` `holdings` | (S14) user-recorded broker trades | user |
| `data/state.db` `candidates` | Scout candidate rows + status (`new/user-rejected/watchlist-added/re-examine`) | scout / user |
| `data/candles/` | per-symbol SQLite OHLCV (1h/1d), idempotent upsert by timestamp | market analyst run |
| `results/briefs/` | latest rendered brief texts per agent; HOLD-only cycle notes | supervisor / builder |
| `results/proposals/` | human-readable proposal MDs (`YYYY-MM-DD-<symbol>.md`) | proposal builder |
| `results/candidates/` | daily scout candidate files (`YYYY-MM-DD-scout.md`) | scout |
| `logs/llm_calls.jsonl` | every LLM call (model, prompt chars, latency) | base agent |
| `logs/tool_calls.jsonl` | every tool call (args, duration, result summary; secrets excluded) | tool layer |

## 11. Security & capital-safety boundaries

Enforced in Python, invisible to the LLM:

- Ollama never touches credentials — there are none to expose; tool layer
  receives no secrets beyond the process environment.
- Tool whitelist only — no order-like tool exists anywhere in this workspace;
  anything unregistered → `PermissionError` before any request.
- Watchlist guard in front of every market-data call; unknown symbol ⇒
  rejected pre-API; watchlist changes are deliberate edits to
  `watchlist.yaml`.
- No credentials beyond `OLLAMA_MODEL` + optional OpenPaw endpoint overrides
  in `.env`; yfinance/RSS are public and keyless.
- Every LLM output lands through a pydantic schema; reject ⇒ dead-letter
  row, never rendered.
- Money figures in `decimal` everywhere they are exposed to proposal files.
- Rate limits: yfinance throttled (~1 req/s shared session); no endpoint
  documented without its rate-limit note.
- Every proposal file ends with the verbatim disclaimer:
  *Proposal only — not executed by the system. Not financial advice.*

## 12. Implementation staging (S01–S15)

Status key: ☐ open · ◐ in progress · ☑ done · ⊘ skipped. Each step ends
green (pytest + ruff), one commit per step (`step-XX: <desc>`), ≤ ½ day each.

### Stage A — Foundations (no behaviour to break; prerequisites for everything)

- ☐ **[S01] Watchlist config + loader** (~2h) — `config/watchlist.yaml`
  (symbols, feeds, capital settings) + `skills/semifin/config.py` loader with
  symbol validation. ams-OSRAM confirmed (user, 2026-12-20): verify `AMS.SW`
  vs `AMS.DE` price-data quality and pick the better feed.
  *Done:* unknown symbols rejected; 4 stocks load.
- ☐ **[S02] `src/db.py`** (~2h) — SQLite/WAL: `heartbeats`, `briefs`,
  `proposals`, `dead_letter`, `kv` (mode/pause/budget), `holdings`. Kraken's
  approvals/tickets/fills tables deliberately dropped.
  *Done:* `pytest tests/test_db.py` green.
- ☐ **[S03] `src/schemas.py`** (~2h) — pydantic `MarketBrief`, `NewsBrief`,
  `SectorBrief`, `Proposal` incl. injection-string rejection.
  *Done:* corrupt examples fail, valid examples pass.
- ☐ **[S04] `src/candles.py`** (~3h) — yfinance ingest for all watchlist
  symbols (1d/1h), idempotent upsert by timestamp, gap report.
  *Done:* re-run adds 0 duplicates.
- ☐ **[S04b] Model-tier config + spend budget plumbing** (~2h) —
  `models:` section in `watchlist.yaml` (tier A/B per agent, §6.2),
  `kv` counters `llm_calls_used_hour`, `max_llm_calls_per_hour`,
  `llm_calls.jsonl` writer in base agent; downgrade-ladder helper.
  *Done:* counter/budget unit tests; ladder states unit-tested (fake clocks).

### Stage B — Analysts & tools (parallel fan-out core)

- ☐ **[S05] `skills/semifin/market_client.py`** (~3h) — tools:
  `list_watchlist`, `get_quote(symbol)`, `get_history(symbol, timeframe,
  limit ≤ 720)`, `get_fx_rate(EURUSD)`, `get_profile(symbol)`.
  Watchlist-restricted, audit log to `logs/tool_calls.jsonl`, decimals for
  money math. *Done:* "compare IFX.DE vs INTC month-over-month" works.
- ☐ **[S06] `skills/semifin/news_client.py`** (~3h) — RSS set per symbol
  (Yahoo per-ticker news, company IR feeds, Google News RSS query, 1–2
  semis/tech sector feeds) + dedupe against last 200 items; every claim with
  URL; feeds configurable in `watchlist.yaml`.
  *Done:* fixture-based unit test; ≥2 URLs per brief.
- ☐ **[S07\*] Market-analyst fleet** (~3h) — symbol-pinned agent class
  (kraken `BaseAgent` pattern); supervisor instantiates one instance per
  watchlist symbol and runs them concurrently. Regime tag + bias + levels per
  symbol. *Done:* fake-LLM fixture run writes one brief per symbol.
- ☐ **[S08] News analyst agent** (~3h) — brief with headline, direction,
  source URLs; schema-rejects to dead-letter row; runs in the fan-out wave.
  *Done:* manual trigger writes ≥1 brief with ≥2 URLs.
- ☐ **[S08b] Sector analyst agent** (~3h) — `SectorBrief` from `^SOX`/`SMH`
  proxies, EURUSD, peer history; joins the same fan-out wave.
  *Done:* fixture-based brief validation passes.

### Stage C — Proposal engine + clients

- ☐ **[S09\*] Merge barrier + proposal builder + renderer** (~4h) —
  deterministic scorer (weights from `kv`), freshness gates, final LLM
  synthesis with levels-validated-against-briefs, `scripts/propose.py`
  on-demand runner → `results/proposals/YYYY-MM-DD-<symbol>.md` + DB rows +
  disclaimer. *Done:* fake-brief end-to-end → exactly one proposal file per
  non-HOLD symbol; stale-brief skip; HOLD-only cycle emits one-liner only;
  budget-exhausted cycle still emits deterministic-floor proposals.
- ☐ **[S10] `scripts/agent.py` CLI** (~3h) — one-shot + `--loop` chat over
  the registered read-only tools; refuses anything order-like with a clear
  message. *Done:* refusal + normal tool flows verified.
- ☐ **[S11] OpenPaw clients** (~2h) — port `openpaw_chat.py` /
  `openpaw_send.py` + `docs/openpaw-chat.md` from kraken nearly verbatim
  (protocol unchanged; branding/paths only). **Manual use only** — the
  supervisor has no knowledge of them. *Done:* one-shot send reaches the bot
  over the tunnel (when the user starts one).

### Stage C+ — Scout (daily candidate hunt)

- ☐ **[S10b] `screen_candidates()` tool** (~3h) — external-universe screener
  (constituent lists + yfinance filter, GICS-ish tech/semi keywords), hard
  per-run limits (≤ 3 pages, ≤ 100 symbols, ~1 req/s), explicit exemption
  from the symbol guard for read-only universe context only.
  *Done:* fixture run returns a filtered symbol list within limits; guard
  exemption cannot leak into market/news tools.
- ☐ **[S10c] Scout agent + CandidateBrief schema + renderer** (~4h) —
  §4.5: daily-capped agent (`kv scout_last_run`, 24 h min gap, `--force`
  escape), ≤ 5 shortlist with momentum/relative-strength/news/liquidity
  scoring + bear-case pass, `results/candidates/YYYY-MM-DD-scout.md`,
  `candidates` DB table with status lifecycle; proposal builder ignores
  candidates (no watchlist symbol ⇒ no proposal until §5.1 hot-add).
  *Done:* fixture candidate run → ≤ 5 validated rows + one file; second
  same-day run is a no-op; status transitions persist.

### Stage D — Orchestration (lighter than kraken)

- ☐ **[S12] Supervisor core** (~4h) — asyncio loop + parallel fan-out
  (`asyncio.gather`, per-agent `wait_for` timeouts), timer table, heartbeats +
  freeze (2 misses), spend budget + downgrade, `pause`/`resume`,
  `run`/`run-once`/`status` CLI. **No dispatch agent, no SSH tunnel automation,
  no hourly OpenPaw forwarding.** *Done:* `run-once market` writes 4 briefs;
  freeze test green; 2 h+ in tmux clean.
- ☐ **[S12b] Runtime-watchlist dynamics** (~3h) — §5.1: per-tick
  mtime+content-hash detection, validation gate via the S01 loader/guard,
  roster diffing (spawn/warm-up new market instances, gracefully retire
  removed ones), `kv` `watchlist_hash` mirror, `supervisor watchlist`
  introspection; roster changes apply at wave boundaries only, DB history
  kept. *Done:* integration test — live supervisor picks up an added symbol
  within one cycle (fake client) and retires a removed one without losing
  proposals or freezing untouched agents; invalid YAML keeps last-good
  roster.
- ☐ **[S13] Proposal tracking** (~2h) — CLI `propose.py list|show|mark <id>
  acted|dismissed|superseded` + weekly review append to
  `notes/experiments.md`. *Done:* status changes persist; weekly file grows.

### Stage E — Optional extensions (separately re-approved)

- ☐ **[S14] Holdings ledger** (~3h) — user manually records broker trades;
  proposals become position-aware (no double-buy warnings, exposure view).
- ☐ **[S15] Stock backtester** (~4h) — long-only, daily data, fee/slippage
  model for the watchlist; feeds proposal quality review, not automation.

## 13. Milestones

- **M1** = Stage A done (S01–S04) — data + config foundation
- **M2** = Stage B done (S05–S08b) — parallel briefs for all four stocks
- **M3** = Stage C done (S09–S11, S10b/S10c scout) — **first proposal files,
  daily candidate files + manual OpenPaw send**
- **M4** = Stage D done (S12–S13) — scheduled parallel runs, **hot
  add/remove of stocks without restart**, proposal tracking
- **M5** (optional) = S14–S15 — position-aware proposals + backtester

## 14. Out of scope / deferred

Order execution, broker API keys/connectivity, approval tokens, paper
executor fills, auto-dispatch to OpenPaw, live-trading gate (S16 of kraken),
per-symbol intraday 5-min crisis cadence (only if the user later asks for
tighter loops). Dynamic-roster *limits* (§5.1 is additive by design):
the number of parallel market instances is soft-capped by the LLM spend
budget and the yfinance rate budget — a very large watchlist degrades
cadence, it never breaks the loop.

## 15. Resume-anywhere protocol

1. `pytest` + `ruff check .` green before starting a step.
2. First ☐ step → read its *Done* lines → work only within that step's files.
3. Commit as `step-XX: <desc>`. Mark the step ◐ while active.
4. If interrupted: steps before it still green ⇒ code safe; the unfinished
   step simply remains ☐.
