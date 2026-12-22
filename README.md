# SemiFin — AI Workspace

Sector-centered financial research and **proposal-only** trading
support (the user trades himself). "The sector" is a config knob — the
shipped default is **semiconductors**; see `docs/full-proposal.md` (§7.1).
AI-facing rules live in [AGENTS.md](AGENTS.md) — read it first.

## Quick start
```bash
.venv/bin/python
```

## Layout
| Folder      | Content                                  | Git      |
|-------------|------------------------------------------|----------|
| `docs/`     | broker/API research, strategy docs       | tracked  |
| `notes/`    | ideas, trade logs                        | tracked  |
| `scripts/`  | experiments, utilities                   | tracked  |
| `src/`      | reusable library code                    | tracked  |
| `data/`     | downloaded market data                   | ignored  |
| `results/`  | backtest outputs, reports                | ignored  |
| `.venv/`    | Python environment                       | ignored  |
