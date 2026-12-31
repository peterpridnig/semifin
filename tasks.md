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
| S05 | `market_client.py` tools | gate✓+review✓ (fixes merged 4a3e68e) | lane/client-mkt · ☑ | c3faf87 / 4a3e68e |
| S06 | `news_client.py` tools | gate✓+review✓ (fixes merged 7da375a) | lane/client-news · ☑ | d7fa50c / 7da375a |
| S07 | Market-analyst fleet + base agent | gate✓+review✓ (fixes 1e3c8d0: TOCTOU + 2-strike rejects) | master (integrator, wave B2 base) · ☑ | aaad06d / 1e3c8d0 |
| S08c | Depot + risk modules | gate✓+review✓ (fixes merged aae718f) | lane/depot-risk · ☑ | 01c306e / aae718f |
| S08 | News analyst agent | gate✓ 350 review✓ (3 cosmetic nits) | lane/agents-news · ☑ | 929e557 (merged) |
| S08d | `depot_client.py` read-only context | gate✓ 343 review✓ | lane/agents · ☑ | f334105 (merged) |
| S08b | Sector analyst agent | gate✓ 357 review✓ (fx-rate nit) | lane/agents-sector · ☑ | 344e2d5 (merged 580b76a) |
| S09 | Merge barrier + proposal builder | gate✓ review✓ (F1/F3 fixed) | lane/builder · ☑ | 0edd3a8 / merged 78337b5 |
| S10 | `scripts/chat.py` CLI | gate✓ 436 review✓ (low nits) | lane/clients2 · ☑ | d21e913 (merged) |
| S11 | OpenPaw push hop | gate✓ review✓ (F2 fixed) | lane/clients · ☑ | 861666e / merged 3cc20f6 |
| S10b | `screen_candidates()` tool | gate✓ review✓ | lane/scout · ☑ | 571537a / merged c8b1cf8 |
| S10c | Scout agent + CandidateBrief | gate✓ 444 review✓ | lane/scout2 · ☑ | 807410d (merged) |
| S13 | Proposal tracking CLI | gate✓ 552 review✓ (fix-d1) | lane/tracking · ☑ | 986daca / merged 0a54891 |
| S12c | Pull HOWTO for assistant | gate✓ 552 review✓ (recipe contract fixed) | lane/tracking (docs) · ☑ | 986daca / merged 0a54891 |
| S12 | Supervisor core | gate✓ 551 review✓ (fix-d1) | lane/supervisor · ☑ | b5bb0af / merged a4d1acb |
| S12b | Runtime-watchlist dynamics | gate✓ 551 review✓ (fix-d1) | lane/supervisor · ☑ | b5bb0af / merged a4d1acb |
| S15 | Stock backtester (optional, M5) | ☐ | master (serial) | — |
| S16 | Digest HTML generator + HAL skill §5 | ☑ | master (lane/s16-digest merged) · ☑ | 7209837 / merged 8c7935c |
| S17 | Proposal publish flow v2 envelope | ☑ | master (lane/s17-push merged) · ☑ | 80fcd81 / merged bcdffb6 |
| S17b | Pub-name timestamp + full-proposal mail + back-btn | ☑ | master · ☑ | ddbac30 + 5206606 |
| S18 | Service runtime (mini-only) + instance lock | ☑ | master (deploy kit + live cutover) · ☑ | 20f8758 + b380040 + e89238c + bd27850 + b457625 |
| S19 | CI gate + `scripts/gate.sh` (ruff+pytest one interpreter) | ☑ | master (CI gate.yml) · ☑ | 35c741b / 0a9e7a9 / 6f3855d |
| S20 | CET clock for user-facing reports (storage stays UTC) | ☑ | master · ☑ | 6f3855d |
| S21 | LEVEL naming contract: pin `support_1`/`resistance_1` in MARK prompt + derive fallback | ☑ | master (lane/s21-small merged) · ☑ | ad31756 / merged 5a02c74 |
| S22 | Candle anatomy section in proposal HTML | ☑ | master · ☑ | 49f4789 |
| S23 | Venue-windowing: required `venues:` map + per-venue MARK gate + PROPOSAL emission windows (review item #9) | ☑ (733) — **reverted by S26** | master (serial) | be35765/e0f5e49/2abe867 |
| S24 | `scripts/trade.py` journal CLI (+ ledger-only depot merge) | gate✓ (767) + ruff✓ · commit | master (serial) | 4d65199 |
| S25 | EUR-only cash convention (§7.2d): trade.py fills auto-venue-currency + EUR cash | gate✓ (775) + ruff✓ · commit | master (serial) · integrator | 8994e3a |
| S25b | EUR display on proposal + digest pages | gate✓ (779) + ruff✓ · commit | master (serial) · integrator | f3bf0be |
| S25c | docs: howto §1/§7.1/§8 venue-price + EUR-cash semantics; runbook §11 pointer | gate✓ (779) · commit | master (serial) · integrator | — |
| S26 | "Option C" revert: clock-blind supervisor (S23 gates removed) | gate✓ (761) + ruff✓ · commit | master (serial) · integrator | — |
| S28 | Currency signs on generated outputs (€/CHF/$ via src/ccy.py) + digest levels 2-dp | gate✓ (761) + ruff✓ · commit + deployed | master (serial) · integrator | a584a51 / 30a4bda |
| S29 | Display zone Europe/Vienna (rename) + R7 off-hours wall-clock window + ISO-week boundary at Vienna midnight | gate✓ (782) + ruff✓ · commit + deployed | master (serial) · integrator | c42b0a8 |

## Log

- 2026-12-30 (S26) — **"Option C" revert, clock-blind supervisor**:
  user decision after HAL's *SemiFin Proposal Timing Analysis*
  (raspi0 pub, 2026-12-29, option C). The S23a–b venue gates are
  removed again — MARK waves by wall clock 24/7 and PROPOSAL emits at
  any hour; night rows are governed by the §8 supersede chains +
  Lapsed-Window Playbook. Loader back to the pre-S23 shape
  (no `venues:` map / `timezone` / `proposal_window`; `calendar:`
  documentation-only). Kept from S23: corrected NASDAQ open/close rows
  (09:30–16:00, ET wall times — data hygiene). Review item #9
  consciously RE-OPENED (budget saving forgone by design). Tests:
  S23 gate tests + tests/test_venue_windows.py deleted; two Option C
  pins added (MARK wave fires while the venue is closed; proposal row
  born at night hours); 761 tests + ruff + black green. Deployed to
  mini, `systemctl --user restart semifin` active.

- 2026-12-29 (S24) — trade-entry CLI landed (`scripts/trade.py`,
  commit 4d65199): journal-only recorder for executed broker fills
  (holdings ledger + depot.yaml cash/as_of) with the HAL-friendly
  ok/error one-liner contract; buy/sell cash deltas exact-decimal
  (BUY −(qty·price+fee), SELL +(qty·price−fee)), cash-tag notes enable
  pre-fill `undo` restore (newest row only), sell-needs-journal +
  oversell + negative-cash + non-watchlist rejections, --no-cash
  backfill keeps as_of bump, --dry-run/--json everywhere;
  `build_depot_state` gained ledger-only symbol surfacing
  (source="ledger"); docs: trade-howto.md + runbook §11 + proposal §7.2
  addendum + §12 Stage G+. 767 tests + ruff clean. chat.py untouched
  (read-only per user).

- 2026-12-29 (S23a–c) — venue-windowing landed in one pass (review item
  #9): `skills/semifin/config.py` VenuesConfig (required top-level
  `venues:` map, normalized keys, coverage validator) +
  CalendarHours.proposal_window + CalendarConfig.timezone (ZoneInfo-
  validated) with venue_open/venue_window gates (Berlin-local wall
  times, weekend/holiday close, unknown-venue close, window fallback to
  open/close hours); supervisor MARK gate in tick_once (partition by
  venue_open, closed symbols via _record_skip ⇒ miss-exempt, open-only
  wave) + PROPOSAL window gate in run_proposal_cycle (per-symbol
  skip-beat `PROPOSAL-<sym>`, deterministic floor suppressed, force
  bypass); shipped config: venues map + Europe/Berlin (XETRA/SIX mark
  09:00–17:30, emit 09:30–17:30; NASDAQ mark 15:30–18:00, emit
  16:00–19:00 — MXL/INTC evening window, rows corrected from ET-style
  to Berlin). Tests: tests/test_venue_windows.py (16) + 3 gate tests +
  fixture migration (single unwrap fix: `timezone:` key was being
  swallowed into exchanges). Gate: 733 passed, ruff + black clean
  (changed files). Production replay (mini state.db, 19 rows):
  4/19 emit (all Mon 12-28 in-session), 15/19 suppressed — matches the
  published timing analysis one-for-one. Docs: full-proposal §12 Stage
  G, review item #9 RESOLVED, runbook §8 gotcha. NOT yet deployed to
  mini (user decides; ff-merge + `systemctl --user restart semifin`).

- 2026-12-28 (S18) — service runtime prep: DB-backed instance lock
  (`instance_lock_ts` via kv, renew 60 s, stale >180 s takeover;
  `run` refuses with exit 2 beside an alive holder; dead-letter
  `instance-lock-refused`), systemd user unit + mini-only install
  script (`deploy/`, install does NOT enable/start), runbook §1
  cutover + §7 service-first liveness. Deployed to mini (unit
  installed, tmux loop untouched). **Cutover still open** at this point.
- 2026-12-28 (S18 cutover) — tmux killed, `systemctl --user enable
  --now semifin` (bd27850 signal-clean stop landed pre-cutover). The
  service entered a restart-loop: each ~180 s takeover attempt claimed
  the lock via the CLI pre-check (`_run_locked`) writing a fresh ts,
  then `run_forever`'s own acquire refused against that self-written
  ts (exit 2 → Restart=30 s → loop; no supervisor live since ~12:35Z).
  Root cause = double acquisition; **fix b457625** — the CLI pre-check
  now probes `claim=False` (read-only, never writes) and
  `run_forever` makes the single claim; suite 679 → **681 passed**.
  Mini pulled, service took over at 12:25:28Z (after the pre-fix ts
  aged out): PROPOSAL/SECTOR waves fired, lock renew advance verified
  (60 s cadence). Kill-test: SIGKILL → without lock release the stale
  window elapses and a fresh PID (73839) auto-takes-over (~2 min,
  restarts every 30 s meanwhile) — matches the runbook §1 contract.
  Service is now the production host; tmux stays the manual fallback.
  (supervised: stop tmux → enable --now → kill-test). Suite
  670 → **678 passed**. 20f8758, b380040, e89238c.
- 2026-12-28 (S17b follow-up) — `_html_payload` pub-dir lookup now
  globs stamped names (`Semifin-proposal-<date>*-<SYM>.html`, newest
  stamp wins; legacy date-only still matched). Live e2e verified via
  HAL chat: stamped page published (13,039 B) + mail sent 09:26:14Z;
  that mail was link-only (old flow) — full-proposal-in-body path
  needs one fresh publish to prove. Suite 670 passed. 6519d1c.
- 2026-12-28 (S19) — CI gate: `scripts/gate.sh` + GH Actions
  `gate.yml` (push master + PRs). One entrypoint: ruff + pytest.
  Run 1 failed (bare `python3 -m pytest` unreachable); fixed with a
  single-interpreter resolution (`PYTHON` > `.venv/bin/python` >
  `python3`) → runs 2–3 green. Suite unchanged (670 with S20).
  35c741b, 0a9e7a9, 6f3855d.
- 2026-12-28 (S20) — display clock: `src/display_time.py`
  (`to_local`/`ts_local`, ZoneInfo Europe/Berlin; winter CET +1,
  summer CEST +2). Wired into proposal render head, propose list/show,
  digest (drought/health/killswitch/meta), proposal page head,
  supervisor status + watchlist, chat tool-echo (ts/time/as_of).
  Storage and LLM payloads stay UTC; naive input renders verbatim.
  Suite 662 → **670 passed**, ruff/black clean. 6f3855d.
- 2026-12-22 — board created; Stage A wave opened (S01/S02/S03 lanes).
- 2026-12-23 — M1 opened: token meter baseline 31.7% weekly (glm-5.3-flash
  4,828 req); S01/S02/S03 dispatched on fresh lanes (reasoning: high);
  warn-thresholds = weekly +5% steps.
- 2026-12-23 — S04b done (budget plumbing, 12 tests, gate 197 green);
  **M1 Stage A complete** (S01–S04b all ☑); pushed 862b6a2..c5c53eb to
  origin/master. Token meter last reading 32.2% weekly (18:31).
- 2026-12-23 — M2 opened: wave B1 lanes client-mkt (S05), client-news (S06), depot-risk (S08c) dispatched; deps pytest-asyncio+feedparser installed.
- 2026-12-23 — Wave B1 done: S05 (merged 4a3e68e), S06 (7da375a), S07
  (1e3c8d0), S08c (aae718f) — all gate✓+review✓ with fixes merged.
- 2026-12-23 — Wave B2 done: S08d (f334105), S08 (929e557), S08b
  (344e2d5→580b76a) — merged, gate 357 green on master (86eec62). Code
  reviews for B2 deferred to M3 opener (reviews pending in board).
- 2026-12-23 — **M2 exit demo PASS (all 12 checks)** on master 86eec62:
  fake-LLM fleet wave → 4 MarketBriefs + 1 NewsBrief + 1 SectorBrief
  persisted with right kinds; 6/6 heartbeats ok; 0 dead-letters;
  depot_context(IFX.DE) → held:true qty 50 share_of_book 0.3766, no
  cash/avg/veto keys leaked; depot_summary clean. **M2 Stage B complete
  (S05–S08d all merged).**
- 2026-12-23 — token meter last reading 43.8% weekly (19:20, glm-5.3-flash
  6,201 req); next warn level 48.3%.
- 2026-12-23 (21:55) — **M3 opened (Stage C)**: token baseline 50.2% weekly
  (6,892 flash reqs; warns at +5% steps, next 53.3%). Wave C1 dispatched on
  fresh lanes: lane/builder (S09 decision+renderer+propose CLI), lane/scout
  (S10b screener), lane/clients (S11 OpenPaw port). Wave C2 planned: S10 CLI
  + S10c scout agent after C1 merges.
- 2026-12-23 — S11 done on lane/clients: kraken `openpaw_chat.py` (port,
  interactive chat) + `openpaw_send.py` reworked as §5.2 push hop (fixed
  prompt + data envelope, `--dry-run`, pure `decide_push` fire discipline,
  tunnel_factory injectable) + `docs/openpaw-chat.md` + 14 tests; gate 371
  green.

- 2026-12-23 — S09 done on lane/builder: decision builder + renderer +
  propose CLI (33 new tests, gate 390 green, ruff/black clean); merged
  78337b5.

- 2026-12-23 22:30 — B2 code review: all three merge-safe (29/29 sub-tests pass; no float money, guard-first verified, mirror=False verified, no extra db writes). Nits deferred to post-M3 cleanup: dead `except BudgetCutError` clauses in run_brief_async, hardcoded model ids bypass models.tierA/tierB, empty-string fx rows in sector prompt, ToolCallLogger fd per call.

- 2026-12-23 — S10 done on lane/clients2: `scripts/chat.py` one-shot + --loop
  chat CLI over the 11 registered read-only tools (market/news/depot/
  screener), §11 guard refuses order-like text and unregistered tool names
  before any model/tool run (verbatim refusal, turn stays alive); ollama
  chat seam (set_chat_fn) + 15 tests, gate 436 green, ruff/black clean.

- 2026-12-23 — S10c done on lane/scout2: ScoutAgent (§4.5 daily-cap →
  screen → shortlist → one hop), candidates table migration v2 + lifecycle
  helpers, render_candidates renderer; 23 new tests, gate 444 green,
  ruff/black clean; merged pending (fill on merge).

- 2026-12-23 22:35 — Stage-C code review: S10b, S10, S10c merge-safe; S09 + S11 fix-needed. Findings: F1 propose --symbol used another symbol's market brief (brief_latest lacks symbol filter — CRITICAL), F2 openpaw_send decide_push never wired into main() (caps unenforced), F3 R3 auto-supersede never applied (open rows accumulate), F4 cash-cap basis mixes currencies in size_hint. Fix lane lane/fix-c1 (.wt/fix) dispatched.

- 2026-12-23 22:55 — Fix lane merged (083fb47 → merge): F1 symbol-filter for market briefs (brief_list_rows), F2 decide_push wired into openpaw_send main with kv fire discipline + fail-open, F3 supersede_open_proposals after write, F4 base-currency free-capital basis + buy:fx-missing-cash flag. 16 new tests. Master gate 475 passed, ruff clean. Pushed.

- 2026-12-23 23:10 — M3 EXIT DEMO (§12) 7/7 PASS, no repo pollution (all artifacts in tmp/results cleaned):
  1. fake-brief end-to-end via real CLI: exactly 1 proposal file IFX.DE BUY; score 0.720 (0.5·0.9+0.3·0.6+0.2·0.9·0.5); MXL/AMS/INTC HOLD 0.090 (sector portfolio-wide); weights 0.5/0.3/0.2; gates 45/90/180min verified.
  2. stale-only run ⇒ skip note, no file (§12 skip row).
  3. mixed stale/fresh: fresh market scores, stale-news flag in report.
  4. HOLD-only cycle ⇒ no files, one cycle-<ts>.txt one-liner.
  5. re-run ⇒ auto-supersede (1 open row, 1 superseded — F1/F3 fixes demonstrated live).
  6. fire discipline (no tunnel, deterministic clock): already-pushed/hour-cap/3-per-day-cap all enforced; dry-run writes no state; failed tunnel = logged skip, no stamp (§5.2 bot-down path).
  7. scout daily-cap: skipped:true reason:daily-cap, kv untouched, zero tool/LLM calls (boom-llm proof); propose runs with dead OLLAMA_HOST ⇒ deterministic floor still emits (§6.3 no-LLM path).

- 2026-12-23 23:15 — **M3 CLOSED ✅** — all 5 steps (S09/S10/S10b/S10c/S11) merged + review✓ (fixes F1–F4 via lane/fix-c1 083fb47 → merge dabef13); master 475 tests passing, ruff clean; exit demo 7/7 (§12). Remaining: deferred nits (F5–F7) → post-M3 cleanup lane / folded into Stage D review.
- 2026-12-24 12:35 — **M4 opened (Stage D)**: token baseline 64.1% weekly / 84.9% session; est. ~11–14pp.
  lanes: lane/supervisor (.wt/supervisor — S12 supervisor core + S12b watchlist dynamics), lane/tracking
  (.wt/tracking — S13 proposal tracking + S12c pull HOWTO). Wave D2 optional after D1 merges.
- 2026-12-24 12:35 — Stale M1/M2 worktrees pruned (agents/agents-news/agents-sector/client-mkt/client-news/depot-risk).
- 2026-12-24 — S13 + S12c done on lane/tracking (Stage D opener): propose.py
  `list|show|mark|week` subcommands (§8 auto-expire via `expire_stale_proposals`
  first, mark note into row payload `_note` + weekly file, weekly block to
  `notes/experiments.md` — created with the repo, tracked); S09 default mode
  preserved. `docs/pull-howto.md` (§5.3): ro-URI mode=ro, WAL notes, live schema
  map, freshness gates (45/90/180 min = 1.5× interval, scout 24 h), 11
  copy-paste recipes — every ```sqlite recipe fence executed read-only against
  a seeded fixture db by `tests/test_pull_howto.py` (mode=ro refusal covered).
  Bonus: §5.3 HOWTO pointer added to the S11 push prompt footer
  (PUSH_PROMPT_FOOTER). 40 new tests, gate 515 passed, ruff/black clean.
- 2026-12-24 12:55 — lane/tracking merged (0a54891): S13+ S12c, gate 515 master, ruff clean; stage-D review pending supervisor lane.
- 2026-12-24 — S12+S12b code-complete on lane/supervisor (§5/§5.1/§5.2): src/supervisor.py (TimerTable, hourly budget pre-gate budget_llm_calls_<YYYYMMDDHH>, pause via kv paused, deterministic proposal barrier reusing propose.py internals, opt-in one-shot push subprocess) + scripts/supervisor.py CLI (run/run-once/status/watchlist/pause/resume, subcommand-level --cfg/--db). S12b: mtime+sha256 watch check each tick; invalid ⇒ last-good roster + one supervisor dead-letter warning per bad content; add ⇒ warm-up ingest + fresh timer; remove ⇒ retired heartbeat, timers dropped, briefs kept; kv watchlist_hash mirrored. 26 new tests, gate 501 passed, ruff clean, black applied. Awaiting review before merge (not merged to master).
- 2026-12-24 13:20 — lane/supervisor merged (a4d1acb): S12+S12b, master gate 541 (66 new tests this wave), ruff clean; D1 wave complete (all 4 Stage-D steps now on master).
 - 2026-12-24 13:35 — M4 EXIT DEMO: run-once proposal via CLI emits BUY + file for levels-rich IFX.DE seeds (HOLD-skip path verified for plain seeds); TimerTable 2-miss freeze; hourly budget pre-gate (3rd call over ceiling blocked); pause/resume kv flag flips status output; howto recipes fixture-verified (S12c tests). review agent in flight.
 - 2026-12-24 14:15 — Stage-D review: BOTH commits fix-needed. HIGH×2: (1) fixture tests time-bombed (fixed 2026-W52/12:00Z anchors expire vs real clock — pull-howto recipe tests + tracking week labels); (2) push subprocess kill@90s after send-but-before-persist defeats fire-discipline caps (duplicate push on slow replies). MEDIUM×5: status/watchlist write kv (not read-only, lock-crash under live loop), warmup sync network fetch on loop unbounded, _push_args CWD-relative path, recipe-1 newest-row contract wrong (id-order) + test under-asserts, recipe/recipe-4 date windows. LOW: expire non-atomic, run-once error handling, skip-exit-0 mislabel. Invariants verified clean (Decimal/order/secrets/ro/deterministic). Fix lane next.
- 2026-12-24 14:50 — stage-D fix lane merged (7bf96b3): all 9 findings fixed (2 HIGH: relative-seed fixtures + push attempt-marker-before-send w/ 600s cap; 5 MED: ro-introspection, bounded async warmup, absolute push path, recipe-1 scoped-max, atomic expire; 3 LOW). Master 552 tests, ruff clean. M4 gate: review✓.
- 2026-12-24 15:00 — **M4 CLOSED ✅** — 4/4 Stage-D steps merged + review✓ (fixes via lane/fix-d1 845addb → merge 7bf96b3); master 552 tests, ruff clean. Post-fix run-once BUY re-verified. Token: 73.8% weekly / 49.1% session; next warn 78.8% (weekly resets in 3 days). Optional remaining: M5 (S15 backtester) + deferred cosmetic nits (pre-existing black debt in src/budget.py, src/risk.py + B2 cosmetic nits).

- 2026-12-24 15:30 → 2026-12-25 — **PRODUCTION BRING-UP (post-M4)**: supervisor
  loop live in tmux `semifin` with watchlist IFX.DE/MXL/AMS.SW/INTC. Bug wave
  root-caused & fixed (all gate-green, pushed to origin/master):
  - `dc13878` market prompt payload contract (MarketBrief strict: no extras,
    schema_version literal 2) → MARK dead-letters cleared;
  - `69c0220` yfinance hang root fix: 30 s socket default timeout in
    `skills/semifin/market_client.py::_yf_module` (loop hung on dead TLS
    CLOSE-WAIT sockets);
  - `749222e` news/sector prompt payload contracts (exact keys, quoted
    decimals, created_ts, ≤512-char URLs);
  - `99d9888` drought brief: empty-sources NewsBrief valid (holiday feeds)
    instead of prose refusal; `02ca546` URL cap 300→512 (Google News redirects);
  - `8c8f6d9` agent.py chat CLI: TOOL_CALL wire syntax taught + ollama
    Response-object reply parsing (11 read-only tools verified live).
- 2026-12-25 ~14:30 — first fully clean waves: 4/4 market + news/2 + sector/2
  briefs persisted, no dead-letters after URL fix; hang-free ≥3 waves.
- 2026-12-25 15:32+ — loop verified live & on-cadence (heartbeats advancing,
  15:31 briefs); `weekly15` (cap 6/h) restored as production budget preset —
  hourly skips under the cap are expected behavior, waves retry next hour.
- 2026-12-25 17:15 — **DOCS RESUME-SYNC**: §9 DB-questions added to runbook
  (`ac4c40d`); README quick-start + layout, AGENTS.md resume-point section,
  runtime-plan BUILT&LIVE status header + production runbook §0 snapshot all
  updated so any future session can resume from tasks.md + runbook alone.
  Open items: S15 backtester (optional M5), cosmetic black debt
  (src/budget.py, src/risk.py), optional `read_brief` chat-CLI tool, MXL
  candle backfill (0 rows in data/candles).
- 2026-12-25 22:00 — **DEPOT MIRROR MARKS (digest A+B, `4d65d28`)**: the
  supervisor's proposal cycle now writes `depot_snapshot` (`mirror=True`)
  enriched with offline candle marks — `value_<SYM>`, `mark_ts_<SYM>`,
  `cash_in_base` + `total_equity` (cent-rounded; withheld, never
  approximated, when any leg lacks an offline price/fx rate, §11). FX
  inversion convention documented: stored `EURUSD=X` close is USD per EUR
  ⇒ quote→base rate = 1/close. Mark keys avoid the qty_/avg_/src_/cash_
  prefixes risk.py aggregates into the KS reference. Deployed to mini
  (opeter, tmux `semifin` restarted); live mirror shows
  `total_equity 9286.77` (cash 1500 + IFX 2461 + INTC 5325 @ 57.07).
  `EURUSD=X`+`EURCHF=X` 1d candle stores backfilled on mini (260 bars
  each) so the USD/CHF legs price offline. Digest recipe 9 now reports
  money + stock without a network hit; ask HAL for a full digest rebuild
  once to re-render the Depot section.
- 2026-12-26 — Stage F (S16–S18) planned and approved; rollout scheduled
  for **Monday** (weekly ollama budget reset; flash-tier loop traffic
  ~1.7–2k req/wk ≈ 10–12 pct-pts/day pushed the pool to 97% this week —
  measured live: 11,809 flash requests). Plan entered in
  docs/full-proposal.md §12 Stage F + §13 M6. Sequencing S16 (digest
  generator + HAL skill §5) → S17 (proposal publish v2, link-only,
  mandatory verbatim fallback) → S18 (systemd user service + DB-backed
  single-instance lock, cutover supervised on mini with kill-test).
  Lanes intentionally NOT opened before Monday (development under budget
  pressure deferred; board rows parked ☐).
- 2026-12-26 — Depot reset to cash-only (EUR 10,000, no holdings;
  config/depot.yaml committed as the new shipped state) pulled three
  latent bugs out with it: (1) `depot.mirror_snapshot` gated ALL marks on
  positions — a cash-only depot never marked `cash_in_base`/`total_equity`
  (fixed f6c116c, gate now `positions or any(cash)`). (2)
  `risk._stored_reference` summed every `cash_*` snapshot key including
  the derived `cash_in_base` mark ⇒ double-counted cash faked a −50%
  drawdown that armed the killswitch on every cycle and vetoed all BUYs
  — fixed with a strict `cash_<ISO-4217>` regex; regression test proves
  the old code fails it. (3) The suite's value assertions were pinned to
  the user-owned `config/depot.yaml` (broke on mini's live edit): tests
  now use the fixed fixture `tests/fixtures/depot.yaml` (6970-EUR §7.2
  example); shipped-yaml test is structural-only; supervisor/propose
  sizing tests pin `DEPOT_PATH` to the fixture. Gate: 575 tests + ruff
  green.
- 2026-12-26 — scripts/agent.py → scripts/chat.py rename (user request:
  "agent" collided with the fleet agents NEWS/MARK/SECTOR; this script is
  the interactive Q&A chat window, not an autonomous worker). One real
  importer updated (supervisor.py make_ollama_transport import); tests
  moved/renamed to test_chat_cli.py; docs (README, runbook, runtime/
  workforce plan, full-proposal §883 + tool-dispatch diagram) updated;
  tasks.md line for commit 8c8f6d9 kept verbatim as history. Plus: chat
  got a Discord-style color layer (§12 S10 n/a — presentation only):
  blurple `you>` prompt = what you type, fuchsia answer block, RED for
  §11 refusals/errors, grey banners/dividers. Gate: TTY-gated — colors
  auto-off under pipes/pytest/CI, --json stays plain even forced
  (machine-parse contract kept); set_color() test seam. 4 new tests
  (colors-off, palette-on, refusal-red, json-plain); suite 579.
- 2026-12-26 — S19 added to board (user request): CI gate via GitHub
  Actions + `scripts/gate.sh` (ruff + pytest in one runner entrypoint).
  Motivation: drop the double testing ritual — gate runs once (locally
  or CI) on push; a green commit on mini then only needs `git pull` +
  smoke (import + chat subset), not a full 579-test re-run. Effort
  ~30–45 min, zero ollama impact (suite is fully mocked). Sequencing:
  behind Stage F (S16→S17→S18); can slot in as a spare/parallel small
  step on any lane-free window.
- 2026-12-27 — S20 added to board (user request, ~02:00 CET chat): all
  user-facing reports (emails, digests, proposal files, chat answers,
  `propose.py list/show` output) shall render timestamps in **CET/CEST**
  (Europe/Berlin), not UTC. **Storage and internal contracts stay UTC**
  (ISO-8601 `Z` strings in state.db, candle stores, brief/proposal
  payloads — §7.1 schema untouched): conversion happens only in the
  display layer (a `*_local()` helper over `ZoneInfo("Europe/Berlin")`
  per renderer; DST-handling via zoneinfo, NO fixed +1 offset — R7's
  fixed CET window is unaffected and keeps its documented meaning).
  Scope: proposal_render.py, propose.py list/show/e-mail body,
  digest/débrief HTML, chat.py answer formatting, heartbeat/status
  views. Tests pin a CET conversion case (winter +1, summer +2) per
  renderer touched. Zero data migration; production brief/proposal
  rows keep UTC stamps so wave dedupe/freshness math stays exact.
- 2026-12-27 — S21 added to board (user asked "why do only IFX proposals
  show up" → diagnosis): **only IFX.DE ever reaches the proposal table**
  because the other symbols' MARK briefs name their level keys
  inconsistently. Two stacked causes proven by replicating the builder
  (`score_symbol` + `derive_levels`) on mini's newest briefs:
  (a) MXL +0.128 and INTC −0.097 legitimately miss the 0.15 BUY band
  (normal chance), but (b) **AMS.SW scored +0.253 — highest-in-roster
  market bias +0.55 — and was demoted to HOLD by the "no-levels" floor**
  because its brief used bare `support`/`resistance` keys while
  `derive_levels` only reads the schema's numbered contract keys
  `support_1`/`resistance_1` (schemas.py docstring "e.g. support_1 /
  resistance_1"). Level-key naming flips between numbered, bare and
  descriptive (range_high, recent_high, …) across ALL symbols and
  cycles — the MARK prompt never pins the naming, so any symbol can be
  silently dropped at a barrier. Fix plan (small step, root cause
  first): pin the numbered key names in the fleet.py MARK prompt
  ("levels dict must use keys support_1, support_2, resistance_1,
  resistance_2, last_close" + no invented descriptive keys) and add a
  degrade-tolerant fallback in `derive_levels` that maps bare
  `support`/`resistance` to `support_1`/`resistance_1` (plus a
  visibility flag "action-lost: no-levels-while-BUY" so demotions
  surface in the digest instead of passing silently). Tests: prompt
  contract test, derive fallback test, an end-to-end "AMS.SW BUY with
  bare keys survives" regression. Evidence: mini state.db 2026-12-27
  13:15 briefs — AMS.SW levels ['last_close','range_low','resistance',
  'support'] vs IFX.DE numbered; replication output BUY→HOLD for
  AMS.SW, MXL/INTC below-band.
- 2026-12-28 — **Stage F lanes S16/S17/S21 merged to master** (integrator
  flow per docs/agent-workforce-plan.md §3). Pre-flight gate broken by a
  second fixture time-bomb: tests/fixtures/depot.yaml `as_of`
  2026-12-20 + freshness_days 7 went stale 2026-12-28 ⇒ R2 cap halved
  ⇒ IFX 29.6% ≥ cap ⇒ BUY vetoed in 2 tests — fixed freshness_days 365
  (c976a5b; staleness itself keeps dedicated tests with inline states).
  Three parallel implementer lanes ran in worktrees: S16 digest_html.py
  (27 tests, 7209837), S17 proposal_html.py + styles.py + openpaw
  envelope v2 (31 tests, 80fcd81), S21 level-key canonicalization
  (6 tests, ad31756). Merged in dependency order S16 (8c7935c) →
  S17 (bcdffb6) → S21 (5a02c74). One env-dependent test failure after
  the S17 merge — test asserted None from the default-DB path while the
  dev checkout has real data/state.db row 1 + a rendered md file; fixed
  hermetic by pinning proposal_html.default_path to tmp (9a89ea6).
  Stylesheet reconciled: digest_html.py now imports the shared
  scripts/styles.py BASE_CSS, only the 7-card grid stays local
  (a2c41be). Gate 579 → **643 passed**, ruff + black clean. Worktrees
  and lane branches cleaned up. Open on this segment: test/review
  agents on the merged steps, live mini deploy + one HAL digest and
  proposal publish (Done criteria), then S18 (service runtime + lock),
  S19 (CI gate), S20 (CET display).
- 2026-12-28 — Stage F test + review agents ran on the merged steps
  (§3 flow): tester added 13 adversarial cases (S17 v2→v1 degrade paths,
  separator/frame edges; S16 mode=ro negatives) → suite 643→656; fixed a
  latent blank-render edge in `_html_payload` (empty HTML degrades to v1
  instead of publishing a blank page). Reviewer verdict: S17 envelope,
  XSS-escape routing, derivation labelling, tests OK; 2 BLOCKING in S21
  decision.py — (1) bare-alias promotion kept the bare key so one
  resistance slot yielded duplicate targets ('45','45') through
  validation; (2) a resistance-only brief reached the schema's
  "BUY/SELL require ≥ 1 target" and crashed the propose script path
  (root pre-existing, reach widened by S21's alias path). Both fixed
  root-cause in decision.py (alias consumed on promote + value-dedup on
  target candidates; second no-levels floor rung demoting entry-only
  trades to HOLD with "action-lost: no-target-while-BUY") + 3 regression
  tests → 659 passed (90a223f). Non-blocking items also fixed: 4
  internal interpolations escaped in digest_html, OSError-safe file
  reads in both renderers (56adb5c). Gate green 659, ruff + black clean.
- 2026-12-28 — **S17b proposal publish rework** (user request: publish
  under prefix "Semifin proposal" + timestamp; email contains the FULL
  proposal, never link-only; page must not miss the back-to-hub button).
  `pub_name` now stamps `<date>T<hhmm>` from the proposal's own ts
  (date-only ts keeps the old stamp-less name); `PUBLISH_PROMPT_V2` mails
  the full markdown untruncated in the body with the link trailing and a
  publish-failure fallback of markdown-verbatim-alone; `page_shell`
  bakes the canonical `<a class="back-btn" href="index.html">← Back to
  Hub</a>` pill into proposal + digest pages (opt-out available).
  Two commit-round bugs caught by the gate before landing: 2 stale
  pub-name literals in the envelope tests; the db-row CLI test was
  shadowed by the repo's real results/proposals file at a different ts —
  fixed with the subprocess-safe `SEMIFIN_REPO_ROOT` env hook
  (ddbac30, 5206606). Deployed to mini (pull + gate 662 green, ruff/black
  clean); probe verified rendered back-btn + new pub name in dry-run
  envelope. Live e2e via HAL chat: publish request sent for
  `Semifin-proposal-2026-12-28T0915-IFX.DE.html` + full-proposal mail.
  Suite 659 → **662 passed**. Next: S18 (service runtime + lock),
  S19 (CI gate), S20 (CET display), optional S15.
- 2026-12-28 — **Cleanup batch: B2 nits + black debt + read_brief tool**
  (items 4–6 of the remaining list; S15 still open by choice). black
  debt cleared in src/budget.py + src/risk.py (format-only). B2 cosmetic
  nits 1–4 from commit b15e17f: dead `except BudgetCutError` dropped in
  news/sector/scout run_brief_async; news+sector analysts now read
  models.tierA/tierB via `_model_for(cfg)` (pinned NEWS_MODEL/
  SECTOR_MODEL stay as fallback); `_fetch_fx` emits structured
  `{currency,pair,error}` rows on fx failure (prompt: error row ⇒ no
  fx_impact entry); ToolCallLogger fd cached per module in market/depot/
  screener (`_LOGGER`/`_LOGGER_KEY`). New chat tool
  `skills/semifin/brief_client.py` — read-only `read_brief(kind,limit)`
  over the briefs table (kinds market/news/sector/scout, limit ≤ 50),
  wired into scripts/chat.py (whitelist + registry + system prompt),
  audit JSONL per call. 14 new tests (abc7592). Gate 681 → **695**.
- 2026-12-28 — **Docs resume-point sync (item 2)**: AGENTS.md resume
  point, README startup, runbook §1 hard-stop + live-watch now all state
  the systemd user service `semifin` as production host; tmux demoted to
  documented manual fallback (7ec2546).
- 2026-12-28 — **Fresh HAL publish proof (item 3)**: full S17b contract
  delivered live via HAL chat — page semifin-full-proposal.html with the
  back-to-hub button kept, mail "Semifin proposal 2026-12-28 14:33 CET —
  IFX.DE BUY (proposal id 13)" with the FULL proposal markdown in the
  body (not link-only), no orders placed. HAL's flag turned into code:
  the stored ladder (proposal 3, targets 50→49.22) was a real
  derive_levels ordering bug — `_above_entry` never price-sorted; now
  ascending, regression test pins the case (2b0bf7c). Gate 695 → **696**
  (mini: pull + gate 696 + ruff green, `systemctl --user restart
  semifin` → active, NEWS/SECTOR/PROPOSAL heartbeats ok after restart).
- 2026-12-28 — **Skill-sync gap found and fixed (HAL side)**: HAL's
  `skills/semifin/SKILL.md` still described the tmux supervisor session
  (it documents state as of 2026-12-25; S18 systemd cutover came later)
  and predates both S16 and S17b. Repo-side division of labor confirmed
  from the sources: **generation is repo-side** — digest =
  `scripts/digest_html.py` (S16, runs mode=ro; HAL fetches + publishes +
  mails, runlist = audit/fallback), proposal HTML =
  `scripts/proposal_html.py` inside the `openpaw_send.py` v2 envelope
  (HAL does exactly two actions: publish + mail full body). Gap: the
  S16 doc contract referenced a `run-once digest-html` CLI kind that was
  never implemented (RUN_KINDS lacks it); the generator itself runs
  fine directly (`scripts/digest_html.py`, verified on mini). HAL skill
  update for tmux→systemd + generator flow goes through HAL's chat
  pipeline (its gates) — requested there, not edited out-of-band.
- 2026-12-29 — **S16b digest render rebuild (approved template)**:
  `scripts/digest_html.py` render layer rebuilt to the user-approved
  plain-language card page (session reference
  `digest-2026-12-26.html`): 8 cards — ❤️ running, 💰 depot
  (big total + tiles), 🌡️ watchlist mood table (Now/24 h/Trend), agent
  freshness, 📰 news (dots + pills, drought preserved), 🏭 sector
  weather ("in plain words" bullets), 🎯 open proposals (decision
  table), 🛡️ safety brakes; approved palette; `page_shell` back-to-hub
  route (proposal page untouched — digest-specific CSS); non-causal
  co-presence note + killswitch deadline kept; S20 local-clock display.
  SQL runlist untouched (verbatim pins green). Old technical tests kept
  passing via interpretation helpers; contract count now 30 digest
  tests. Gate 696 green. HAL-side routine-digest path (skill §5 +
  heartbeat `Semifin-Digest`) rewritten via chat to repo-rendered flow
  only — next step: live publish proof.
- 2026-12-28 — **HAL proposal-pipeline audit + smoothing (S21b)**: full
  push→HAL→publish→mail walkthrough for proposal id 14 (IFX.DE).
  Findings: (a) the hub page was the OLD design because the v2 envelope
  renders the HTML on mini at push time and mini's
  `scripts/proposal_html.py` was un-deployed — new design scp'd to mini
  (backup kept), byte-identical render verified (md5 729277f8…);
  (b) same-day manual re-push was impossible (fire discipline,
  per-proposal-once) — added operator-only `--force` to
  `scripts/openpaw_send.py` (skips the §5.2 gate, still persists
  success state; supervisor path untouched; 2 focused tests);
  (c) root cause of HAL's publish skip: v2 messages carried the v1
  "exactly one action, send verbatim" envelope prompt — HAL's LLM read
  the later two-action publish block as injection and fell back to
  mail-only ("verbatim" subject). Fix: new `ENVELOPE_PROMPT_V2` wrapper
  (both payloads named as data + exactly two actions) used by
  `build_message_v2` only; v1 degrade path byte-unchanged; envelope
  contract additionally documented in HAL's `md/TOOLS.md`
  ("Semifin Proposal Envelopes (v2)", maintained by user there).
  Live proof after fix: forced re-push of id 14 → HAL published the
  NEW-design page over `Semifin-proposal-2026-12-28T1611-IFX.DE.html`
  (11,847 B, 4 markers, ladder present, zero old-design artifacts,
  HTTP 200) + mailed full proposal with correct "ready" subject.
  Gate: 699 tests + ruff green; mini targeted gate 71 green.
- 2026-12-28 — **IFX-only proposals root cause + fix (S21c)**: all 14
  proposals were IFX.DE BUYs. (a) Score threshold (±0.15) keeps MXL under
  the bar most cycles; (b) STRUCTURAL BUG: `run_proposal_cycle` omitted
  `fx_rates` from the `assemble()` call — `decision.cash_in_currency`
  counts only literal base (EUR) cash, so every USD-quoted (MXL, INTC)
  and CHF-quoted (AMS.SW) BUY was capped at zero cash → `buy:no-cash`
  demotion → never written/pushed. Replay: AMS.SW score 0.169 BUY was
  demoted exactly so at 2026-12-28 17:17. Fix: supervisor now mirrors the
  offline FX rates (same `data/candles/EUR*.db` stores + watchlist
  `fx.pairs` the §7.2 depot mirror already uses; `src/depot.py::
  _mirror_fx_rates`, imported directly — missing offline closes are
  skipped, never invented) and passes `fx_rates` into assemble. Verified
  with mini DB copy + FX stores: MXL/INTC/AMS now size (10% cap ≈ 1000 in
  quote ccy) where previously `buy:fx-missing-cash`+`buy:no-cash` demoted.
  INTC SELL correctly still demoted (`sell:no-position`, nothing held).
  Tests: new supervisor plumbing pin
  (`test_run_once_proposal_passes_fx_rates_into_assemble`, one-bar sqlite
  FX stores → assert rates 1/1.08, 1/0.93 threaded); decision-level
  coverage already in `test_fx_rate_unlocks_base_cash_in_foreign_quote`.
  Gate: 700 tests green + ruff; deployed to mini (md5 77f6ccfe…, mini
  targeted 87 green), `systemctl --user restart semifin` at 18:44:48 —
  service active.
- 2026-12-30 — **S25 opened (EUR-only cash convention)**: HAL's
  paper-fill sweeps failed twice today booking an AMS.SW BUY at CHF
  (`cash CHF not tracked in paper-depot.yaml`); yesterday's rebalance
  rows show the opposite drift (foreign-venue fills as EUR). Decision
  (user): account is EUR-settled ⇒ EUR is the ONLY cash/display currency.
  Rows keep venue-quote prices (broker truth); cash deltas always EUR
  (offline §7 rate, `--fx-rate` override echoed). Steps: S25 trade.py +
  schema guard, S25b EUR display on pages, S25c docs/HAL contract.
  Migration zero-loss (both depots: USD 0, no CHF key, all rows EUR).
- 2026-12-30 — **S25 landed (EUR-only cash convention, §7.2d)**: S25
  committed 8994e3a (trade.py venue-quote fills, EUR-only cash, `--fx-rate`,
  loader guard rejecting non-base cash keys, config/depot.yaml + fixture
  migrated; 775 tests + ruff + black green). S25b committed f3bf0be
  (proposal + digest pages: venue-quote tag when ≠ EUR, EUR cash statement,
  foreign-cash tiles suppressed; 779 tests green). S25c committed this
  step: trade-howto §1/§7.1/§5/§8/reference rewritten to venue-price +
  EUR-cash semantics, runbook §11 pointer added. Deployed to mini
  (cae4dcc, gate 779 + ruff green, `systemctl --user restart semifin`
  active 12:14 CET): config/depot.yaml migrated (user values kept, USD
  key dropped), paper-depot.yaml migrated, e2e smoke on the paper depot
  green (CHF fill → EUR cash at rate 1.0842…, undo round-trip, `cash CHF`
  refused). HAL updated: heartbeat `semifin-proposal-reaction` command
  line dropped `--currency` (venue quote is derived, §7.2d) + md/TOOLS.md
  contract section added. Known follow-up: the 2026-12-29 real-ledger
  rows journal MXL/INTC/AMS.SW prices as EUR (rebalance wrote 1:1); a
  future SELL on those rows must be journalled at the same EUR price
  (currency-mismatch guard fires otherwise) or the rows get a one-off
  correction.
- 2026-12-30 — **S28 landed (currency signs on generated outputs)**: user
  request — every user-facing money figure carries its currency sign
  (€45.395 / CHF 16.69 / $ 57.47; `€` hugs the number, glyph+space
  otherwise). New `src/ccy.py` (`signed`, `ccy_of`, §7.2 suffix
  heuristic); wired into trade CLI (prices, fees, cash lines, undo),
  proposal markdown (levels table, sizing cash line), decision
  BUY/SELL rationales, proposal HTML (levels, ladder, derivation
  cards), digest (depot card, proposal rows) and anatomy SVG tags.
  JSON payloads + gate prose stay bare (§11 display-edge-only). Follow-up
  commit 30a4bda: digest proposal levels quantize to 2-dp at render
  (proposals store venue-cast full precision, e.g. CHF
  17.8999996185 → "CHF 17.9"). Gate: 761 tests + ruff + black green
  (elvwatt and mini). Deployed: a584a51 + 30a4bda pulled on mini, gate
  green there, `systemctl --user restart semifin` active 13:32 CET,
  fresh heartbeats (PROPOSAL/NEWS/SECTOR/MARK ok), digest regenerated
  and eyeballed (€9,777.12 total, CHF 17.9 entry, €45.4 entry).
  Risk-gate prose (R1/R2 lines in src/risk.py) intentionally left bare —
  machine-consulted gate contract, untouched semantics.
- 2026-12-31 — **S29 opened (Europe/Vienna timezone alignment)**: user rule
  "all time specs in CET winter resp. CEST summer" + explicit pick of
  Europe/Vienna as the name. Audit: storage stays UTC (S20 contract);
  all user-facing renders already zone-based (DST correct); only real
  non-conformance was R7's fixed UTC+1 window. Steps: (1) `DISPLAY_TZ`
  → Europe/Vienna (identical zone, CET/CEST labels unchanged), wording
  sweep across code/comment/docs/tests; (2) R7 `_in_off_hours` fixed-1h
  offset → `DISPLAY_TZ` wall clock, messages/spec/risk.yaml reworded to
  CET/CEST, CEST fixtures added (22:00 CEST trims, 21:30 CEST passes);
  (3) ISO-week windows pinned at Vienna midnight instead of UTC (§13
  weekly labels roll over at 00:00 local Monday). raspi0 heartbeat
  schedules intentionally out of scope (user: don't touch NORI/raspi0).
  Deployed: c42b0a8 pushed + pulled on mini, gate green there (782 +
  ruff), `systemctl --user restart semifin` active 12:56 CET, lock
  renewed + 250 heartbeats/10 min verified after restart.
