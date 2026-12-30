# SemiFin — AI Workspace

Workspace for researching and automating trading with a
**sector-centered focus** (default sector: **semiconductors** — tech
stocks: Infineon, MaxLinear, ams-OSRAM, Intel as the initial watchlist;
any other sector is a config change, not a code change) with AI assistance.
Name: **SemiFin** = *sector centered financials*.

## Purpose
- Research brokers, markets, fees, and API capabilities beyond Kraken
- Build and backtest trading strategies across asset classes
- Track experiments, results, and ideas
- Reuse learnings from the sibling Kraken workspace (`~/ai/kraken`)

## Structure
- `docs/` — research notes, broker/API references, strategy documentation
- `notes/` — quick ideas, trade logs, observations
- `scripts/` — experiment scripts and utilities
- `src/` — reusable library code (strategies, API clients, models)
- `data/` — downloaded market data (git-ignored)
- `results/` — backtest outputs and reports (git-ignored)

## Rules for AI agents
- Goal of this project: making money trading via brokers beyond Kraken;
  **prioritize capital safety** in recommendations.
- Never hardcode API keys or secrets; use environment variables
  (e.g. `<BROKER>_API_KEY`, `<BROKER>_API_SECRET`) or a git-ignored `.env`.
- **Never place real orders without explicit user confirmation.**
  Simulations/backtests by default.
- Broker trading/withdrawal permissions stay disabled unless the user
  explicitly requests read-only key creation steps; prefer read-only API keys.
- When analyzing markets, always state assumptions and that output is
  **not financial advice**.
- Keep numbers traceable: cite broker/endpoint, symbol, and timestamp range
  for backtests.
- Respect rate limits per broker API; note them next to every documented
  endpoint.

## Conventions
- Python 3 unless otherwise noted; venv `.venv/` in this folder — install
  with `.venv/bin/pip install`, run with `.venv/bin/python`.
  - Preinstalled: `python-dotenv`, `pandas`, `requests`, `ccxt`
    (multi-exchange), `yfinance` (equities/ETFs/futures data),
    `pytest-asyncio`+`feedparser` (agent runtime), `ollama` (LLM client).
- Amounts in `decimal`, never `float`, when handling order sizes/balances in
  library code.
- Format with `black`, lint with `ruff` once code exists.

## Resume point (for any AI agent picking this up)
- **Where we are:** Stages A–D (S01–S13, S12c) are built, reviewed and live —
  see `tasks.md` (board + log, the authoritative resume state). Only S15
  (backtester, optional M5) and cosmetic nits remain open there.
- **Production:** the supervisor loop runs as a systemd **user** service
  `semifin` on mini (installed via `deploy/install-on-mini.sh`,
  `Restart=on-failure` + DB instance lock); operate/verify it per
  `docs/agent-runbook.md` (§7 liveness one-liner, §1 start/stop). tmux
  remains the manual fallback hosting path.
- **State:** everything persists in `data/state.db` (timers, budget, briefs,
  proposals, heartbeats, dead-letter) — read `mode=ro` only.
- **Known quirks:** the `weekly15` budget preset (6 LLM calls/h) intentionally
  throttles waves (some agents "skipped" in status is normal); Google News
  redirect URLs are long (`max_length` 512 in `src/schemas.py`); a
  holiday-feeds drought yields an *empty-sources* NewsBrief by design.
- **Before changing agent prompt/response contracts**, replay the current
  test suite first (`pytest tests/` — 554 tests) and keep the payload
  contracts in `src/fleet.py` / `src/agents/*` in sync with
  `src/schemas.py` (strict pydantic). Never weaken R1–R8 / kill-switch.
- **NORI (OpenPaw bot) host:** raspi0-opeter is the current and only bot
  host — do not consult mini for anything bot-related, never (its
  `~/openpaw` mirror is stale).
