# SemiFin — Step Tracker

Authoritative step list: `docs/full-proposal.md` §12. Flow per
`docs/agent-workforce-plan.md`. Status: ☐ open · ◐ in progress · ☑ done ·
⊘ skipped. One commit per step (`step-XX: <desc>`) onto master, gate
(`pytest` + `ruff check .`) green + reviews before ☑.

## Board

| Step | Description | Status | Lane / agent | Commit |
|---|---|---|---|---|
| S01 | Watchlist config + loader | ☐ | lane/config | — |
| S02 | `src/db.py` SQLite tables | ☐ | lane/db | — |
| S03 | `src/schemas.py` pydantic | ☐ | lane/schema | — |
| S04 | `src/candles.py` ingest | ☐ | master (serial) | — |
| S04b | Model tiers + spend budget plumbing | ☐ | master (serial) | — |
| S05 | `market_client.py` tools | ☐ | lane/tools | — |
| S06 | `news_client.py` tools | ☐ | lane/tools | — |
| S07 | Market-analyst fleet + base agent | ☐ | lane/agents | — |
| S08c | Depot + risk modules | ☐ | lane/depot | — |
| S08 | News analyst agent | ☐ | lane/agents | — |
| S08d | `depot_client.py` read-only context | ☐ | lane/agents | — |
| S08b | Sector analyst agent | ☐ | lane/agents | — |
| S09 | Merge barrier + proposal builder | ☐ | lane/builder | — |
| S10 | `scripts/agent.py` CLI | ☐ | lane/clients | — |
| S11 | OpenPaw push hop | ☐ | lane/clients | — |
| S10b | `screen_candidates()` tool | ☐ | lane/scout | — |
| S10c | Scout agent + CandidateBrief | ☐ | lane/scout | — |
| S12 | Supervisor core | ☐ | lane/orch | — |
| S12b | Runtime-watchlist dynamics | ☐ | lane/orch | — |
| S13 | Proposal tracking CLI | ☐ | lane/tracker | — |
| S12c | Pull HOWTO for assistant | ☐ | master (docs) | — |
| S15 | Stock backtester (optional, M5) | ☐ | master (serial) | — |

## Log

- 2026-12-22 — board created; Stage A wave opened (S01/S02/S03 lanes).
- 2026-12-22 — Stage A wave 1 cancelled (agents produced no output; venv
  was broken at dispatch). State reset to board-start: worktrees removed,
  lane branches deleted (local + origin). Ready for relaunch with
  reasoning-effort-high implementer briefs.
