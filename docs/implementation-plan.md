# Implementation Plan — Fintech Tech-Stock Proposal Engine

*A kraken-style workspace, proposals-only. Draft for joint review — status key:
☐ open · ◐ in progress · ☑ done · ⊘ skipped/out of scope*
**Scope guard:** this workspace never connects to a broker and never places orders.
Every output is a **proposal**; the user executes trades at his own broker.

---

## Key differences from `~/ai/kraken` (by user decision)

| Kraken | Fintech |
|---|---|
| Dispatch agent forwards briefs hourly to OpenPaw | **No dispatch automation.** Briefs/proposals land in `results/`; the OpenPaw **clients stay** (`openpaw_chat.py`, `openpaw_send.py`) for manual sends only |
| read-only account tools + paper executor + approvals + live-trading stage | **No trading features of any kind.** System proposes (action, levels, rationale); user trades himself; proposal status updated manually |
| Watchlist: BTC/ETH/XRP crypto pairs | Watchlist: **user-provided tech stocks** (Infineon, MaxLinear, Osram, Intel — see symbol table) |
| Broker API key + `.env` secrets | **No market credentials at all.** Public data (yfinance, RSS); `.env` only holds `OLLAMA_MODEL` + OpenPaw endpoint overrides |

## Architecture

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

## Watchlist (user-provided; source of truth `config/watchlist.yaml`)

| Stock | yfinance | Exchange | Currency | Note |
|---|---|---|---|---|
| Infineon | `IFX.DE` | XETRA | EUR | liquid, fine |
| Intel | `INTC` | NASDAQ | USD | fine |
| MaxLinear | `MXL` | US (NASDAQ) | USD | verify exchange mapping during setup |
| Osram | ams-OSRAM AG — SIX `AMS` (`AMS.SW` on yfinance) | XETRA also lists it (`AMS.DE`) | EUR/CHF | User-confirmed 2026-12-20: **ams-OSRAM** meant; S01 verifies price-data quality of `AMS.SW` vs `AMS.DE` and picks the better feed |

Mixed EUR/USD: proposals always state currency; MarketClient exposes an
`EURUSD=X` reference-rate tool for context.

## Proposal model

`Proposal` fields: `symbol, action (BUY/SELL/HOLD/WATCH), entry_zone, stop,
target(s), horizon, size_hint (% of user capital — if enabled), confidence,
rationale, risks, citations (data source + timestamps), created_ts, status`.
Lifecycle: `open → (user acts at broker) → acted | dismissed | superseded`;
manual status updates feed the weekly review. Every proposal carries the
**not-executed / not financial advice** disclaimer verbatim.

## Project structure

```
~/ai/fintech/
├── AGENTS.md                  # updated: proposals-only mandate + watchlist
├── README.md                  # updated to match
├── tasks.md                   # step tracker (replaces copied kraken text)
├── config/
│   └── watchlist.yaml         # user-owned stock list + news feeds + capital
├── docs/
│   ├── implementation-plan.md # this file
│   ├── architecture.md        # capabilities overview (after Stage C)
│   ├── openpaw-chat.md        # client protocol doc (adapted from kraken)
│   └── research.md            # per-stock/sector research notes
├── src/
│   ├── db.py                  # SQLite: heartbeats, briefs, proposals, kv, holdings
│   ├── schemas.py             # MarketBrief, NewsBrief, Proposal (pydantic)
│   ├── candles.py             # yfinance price store (SQLite, idempotent upserts)
│   ├── decision.py            # optional deterministic signal pre-filter
│   ├── supervisor.py          # run-once default + optional loop; NO dispatch
│   ├── holdings.py            # (S14) manual ledger of the user's broker trades
│   └── agents/
│       ├── base.py
│       ├── market_analyst.py
│       └── news_analyst.py
├── scripts/
│   ├── agent.py               # one-shot / chat CLI over the registered tools
│   ├── propose.py             # on-demand proposal for one or all watchlist stocks
│   ├── openpaw_chat.py        # kept from kraken (manual interactive use)
│   └── openpaw_send.py        # kept from kraken (manual one-shot send)
├── skills/fintech/
│   ├── SKILL.md               # Copilot skill wrapper (read-only tool layer)
│   ├── market_client.py       # quotes/OHLCV/FX, watchlist-guarded
│   ├── news_client.py         # RSS fetch + dedupe + URL requirement
│   ├── config.py              # loads watchlist.yaml + settings
│   └── risk_perspective.py    # stop/target sanity checks for proposals only
├── tests/                     # pytest, one file per module (kraken style)
├── data/                      # gitignored: state.db, candles/
├── results/                   # gitignored: briefs/, proposals/*.md
└── logs/                      # gitignored: tool_calls.jsonl, llm_calls.jsonl
```

## Stages

### Stage A — Foundations (no behaviour to break)
- ☐ **[S01] Watchlist config + loader** (~2h) — `config/watchlist.yaml`
  (symbols, feeds, capital settings) + `skills/fintech/config.py` loader with
  symbol validation. Osram resolved: ams-OSRAM (user-confirmed). Verify AMS.SW vs AMS.DE data quality.
  *Done:* unknown symbols rejected; 4 stocks load.
- ☐ **[S02] `src/db.py`** (~2h) — SQLite/WAL: `heartbeats`, `briefs`,
  `proposals`, `kv` (mode, emergency flag not needed — no executor; keep for
  pause), `holdings`. Kraken's approvals/tickets/fills tables deliberately
  dropped. *Done:* `pytest tests/test_db.py` green.
- ☐ **[S03] `src/schemas.py`** (~2h) — pydantic `MarketBrief`, `NewsBrief`,
  `Proposal` incl. injection-string rejection. *Done:* corrupt examples fail.
- ☐ **[S04] `src/candles.py`** (~3h) — yfinance ingest for all watchlist
  symbols (1d/1h), idempotent upsert by timestamp, gap report.
  *Done:* re-run adds 0 duplicates.

### Stage B — Analysts (read-only data tools)
- ☐ **[S05] `skills/fintech/market_client.py`** (~3h) — tools: `list_watchlist`,
  `get_quote(symbol)`, `get_history(symbol, timeframe, limit ≤ 720)`,
  `get_fx_rate(EURUSD)`, `get_profile(symbol)`. Watchlist-restricted, audit
  log to `logs/tool_calls.jsonl`, decimals for any money math exposed.
  *Done:* prompts like "compare IFX.DE vs INTC month-over-month" work.
- ☐ **[S06] `skills/fintech/news_client.py`** (~3h) — RSS set per symbol
  (Yahoo per-ticker news, company IR feeds, Google News RSS query, one or two
  tech/semis sector feeds) + dedupe against last 200 items; every claim with
  URL. Feeds are configurable in `watchlist.yaml`, never hardcoded.
  *Done:* fixture-based unit test; ≥2 URLs per brief.
- ☐ **[S07] Market analyst agent** (~3h) — kraken `BaseAgent` pattern, 15–60
  min cadence configurable; regime tag + bias + levels per symbol.
- ☐ **[S08] News analyst agent** (~4h) — brief with headline, direction,
  source URLs; schema-rejects to dead-letter row.

### Stage C — Proposal engine + clients
- ☐ **[S09] Proposal builder + renderer** (~3h) — `src/decision.py` +
  `scripts/propose.py`: combine fresh briefs → validated `Proposal` →
  `results/proposals/YYYY-MM-DD-<symbol>.md`; status row in DB; mandatory
  disclaimer + citations. *Done:* one manual run produces a readable file.
- ☐ **[S10] `scripts/agent.py` CLI** (~3h) — one-shot + `--loop` chat over the
  registered read-only tools; refuses anything order-like with a clear message.
- ☐ **[S11] OpenPaw clients** (~2h) — port `openpaw_chat.py` /
  `openpaw_send.py` + `docs/openpaw-chat.md` from kraken nearly verbatim
  (protocol unchanged; only branding/paths). **Manual use only** — the
  supervisor has no knowledge of them.

### Stage D — Orchestration (lighter than kraken)
- ☐ **[S12] Supervisor** (~4h) — timer table (market/news/proposal cadences),
  heartbeats + freeze (2 misses), run-once default, optional `run` loop for
  tmux. **No dispatch agent, no SSH tunnel automation, no hourly OpenPaw
  forwarding.** *Done:* `run-once market` produces a brief row; freeze test.
- ☐ **[S13] Proposal tracking** (~2h) — CLI `propose.py list|show|mark
  <id> acted|dismissed` + weekly review append to `notes/experiments.md`.

### Stage E — Optional extensions (separately re-approved)
- ☐ **[S14] Holdings ledger** (~3h) — user manually records broker trades;
  proposals become position-aware (no double-buy warnings, exposure view).
- ☐ **[S15] Stock backtester** (~4h) — long-only, daily data, fee/slippage
  model for IFX.DE/INTC/MXL; feeds proposal quality review, not automation.

### ⊘ Deliberately out of scope
Order execution, broker API keys/connectivity, approvals/tokens, paper
executor fills, auto-dispatch to OpenPaw, live-trading gate (S16 of kraken).

## Suggested milestones
- **M1** = Stage A done (S01–S04) — data + config foundation
- **M2** = Stage B done (S05–S08) — briefs for all four stocks
- **M3** = Stage C done (S09–S11) — **first proposal files + manual OpenPaw send**
- **M4** = Stage D done (S12–S13) — scheduled runs + proposal tracking

## Resume-anywhere protocol
1. `pytest` + `ruff check .` green before starting a step.
2. First ☐ step → read its *Tests/Done* lines → work only in that step's files.
3. Commit as `step-XX: <desc>`. Mark ◐ while active.
