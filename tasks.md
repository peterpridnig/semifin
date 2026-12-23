# SemiFin — Step Tracker

Authoritative step list: `docs/full-proposal.md` §12. Flow per
`docs/agent-workforce-plan.md`. Status: ☐ open · ◐ in progress · ☑ done ·
⊘ skipped. One commit per step (`step-XX: <desc>`) onto master, gate
(`pytest` + `ruff check .`) green + reviews before ☑.

## Board

| Step | Description | Status | Lane / agent | Commit |
|---|---|---|---|---|
| S01 | Watchlist config + loader | gate✓+review✓ (fixes merged a376dda) | lane/config · W1 · ☑ | f6b0257 / 253a84f |
| S02 | `src/db.py` SQLite tables | gate✓+review✓ (fixes merged b21da2e) | lane/db · W1 · ☑ | 50725fc / 705faac |
| S03 | `src/schemas.py` pydantic | gate✓+security✓ (fixes merged 2720aa5) | lane/schema · W1 · ☑ | 5a168ba / 43f102e |
| S04 | `src/candles.py` ingest | gate✓+review✓ (fixes e6b6b01, live re-check clean) | master (serial) · ☑ | 20b3781 / e6b6b01 |
| S04b | Model tiers + spend budget plumbing | ☑ | master (serial) · integrator · ☑ | c5c53eb |
| S05 | `market_client.py` tools | gate✓ (review: cadence marker + 2 fixes in flight) | lane/client-mkt · ☑ | c3faf87 (merged 1deda4a) |
| S06 | `news_client.py` tools | gate✓ (review: deliver-first dedupe + 3 fixes in flight) | lane/client-news · ☑ | d7fa50c |
| S07 | Market-analyst fleet + base agent | gate✓ (review: budget TOCTOU + reject-burn fixes in flight) | master (integrator, wave B2 base) · ☑ | aaad06d |
| S08c | Depot + risk modules | gate✓ (review: R1 scope/basis + R8 config fixes in flight) | lane/depot-risk · ☑ | 01c306e (merged 944812c) |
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
- 2026-12-23 — M1 opened: token meter baseline 31.7% weekly (glm-5.3-flash
  4,828 req); S01/S02/S03 dispatched on fresh lanes (reasoning: high);
  warn-thresholds = weekly +5% steps.
- 2026-12-23 — S04b done (budget plumbing, 12 tests, gate 197 green);
  **M1 Stage A complete** (S01–S04b all ☑); pushed 862b6a2..c5c53eb to
  origin/master. Token meter last reading 32.2% weekly (18:31).
- 2026-12-23 — M2 opened: wave B1 lanes client-mkt (S05), client-news (S06), depot-risk (S08c) dispatched; deps pytest-asyncio+feedparser installed.
