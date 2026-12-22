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
    (multi-exchange), `yfinance` (equities/ETFs/futures data).
- Amounts in `decimal`, never `float`, when handling order sizes/balances in
  library code.
- Format with `black`, lint with `ruff` once code exists.
