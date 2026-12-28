# SemiFin — AI Workspace

Sector-centered financial research and **proposal-only** trading
support (the user trades himself). "The sector" is a config knob — the
shipped default is **semiconductors**; see `docs/full-proposal.md` (§7.1).
AI-facing rules live in [AGENTS.md](AGENTS.md) — read it first.

## Quick start

```bash
# Interactive chat agent (read-only tools, proposals-only):
.venv/bin/python scripts/chat.py --loop

# Autonomous supervisor loop (briefs + proposals on cadence):
# production = systemd user service `semifin` on mini (deploy/install-on-mini.sh);
# tmux is the manual fallback:
# tmux new -s semifin '.venv/bin/python scripts/supervisor.py run'

# Status / liveness:
.venv/bin/python scripts/supervisor.py status
```

Full operating manual: **[docs/agent-runbook.md](docs/agent-runbook.md)**
(starting, stopping, observing, liveness check, DB question recipes).
**Resume point after any interruption: `tasks.md` §Board + §Log.**

## Layout
| Folder      | Content                                  | Git      |
|-------------|------------------------------------------|----------|
| `docs/`     | broker/API research, strategy docs, agent runbook | tracked  |
| `notes/`    | ideas, trade logs                        | tracked  |
| `scripts/`  | experiments, utilities (`chat.py`, `supervisor.py`, `propose.py`) | tracked  |
| `src/`      | reusable library code (agents, fleet, schemas, db, supervisor) | tracked  |
| `skills/`   | market/news tool clients (guarded, rate-limited)   | tracked  |
| `tests/`    | pytest suite (554 green as of 2026-12-25) | tracked  |
| `config/`   | watchlist, depot, feeds (user-edited, agent-refused) | tracked  |
| `tasks.md`  | step board + milestone log — the resume point | tracked  |
| `data/`     | SQLite state (`state.db`), candle caches | ignored  |
| `results/`  | proposal markdown, backtest outputs      | ignored  |
| `.venv/`    | Python environment                       | ignored  |
