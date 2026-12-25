# SemiFin — Concurrent Agent Runtime Plan

*2026-12-22 · Implements `docs/full-proposal.md` @ `5892b06` (§3–§6; stages B–D).
Status: **BUILT & LIVE** (update 2026-12-25) — all sections below implemented
and running in production per `tasks.md` (Stage D closed 2026-12-24, M4 ✓).
Deviations from the plan as written: single tmux-supervisor process is
thread+coroutine hybrid (`src/supervisor.py` + `scripts/supervisor.py` CLI);
tier-A model is `glm-5.3:cloud` tier-B `glm-5.3-flash:cloud` (both via local
ollama); the hourly budget default became a **preset** (`weekly15` = 6 calls/h)
chosen by the user; S15 backtester still open. Operational how-to lives in
`docs/agent-runbook.md`. Original plan text below is kept for design reference.*

---

## 1. Process & concurrency model — one process, N coroutines

Single asyncio process (`src/supervisor.py`), run in tmux (`run` mode per §5).
All agents are coroutines, not processes. Rationale:

- one SQLite writer (WAL + one write lock) — no cross-process DB contention;
- one shared yfinance HTTP session + one global token bucket (~1 req/s, §11);
- cheap fan-out (`asyncio.gather`) with per-agent `wait_for` timeouts;
- heartbeats/freeze/budget state stays in-process, no IPC needed.

The **only** external processes: the §5.2 push hop (`scripts/openpaw_send.py`,
subprocess, bounded ≤ 10 min, fire-discipline flags) and yfinance/RSS calls on
threads (`asyncio.to_thread`).

## 2. LLM transport — `src/llm.py`

- Endpoint: local Ollama HTTP API (`/api/chat`, non-streaming first; streaming
  behind a flag only for the 600 s calls — SCOUT). Model ids from
  `watchlist.yaml` `models:` section (§6.2: `glm-5.3:cloud` tier A,
  `glm-5.3-flash:cloud` tier B); `OLLAMA_MODEL` env as default.
- Chat-with-tools JSON protocol: request carries `tools` (registry schemas);
  parse `message.tool_calls` (→ execute, append tool result, loop) vs
  `message.content` (→ candidate brief JSON).
- Per-call guard sequence (inside the module, invisible to agents):
  1. budget check (kv `llm_calls_used_hour` / `max_llm_calls_per_hour`),
  2. **tier semaphore** — A ≤ 2 concurrent, B ≤ 4 (cloud-plan friendliness),
  3. send with timeout, retry on 429/5xx/timeout with exponential backoff
     (≤ 3 attempts, cap ~20 s),
  4. log `logs/llm_calls.jsonl` (model, in/out chars, latency, tier).

## 3. Tool layer — `src/tools.py` + `skills/semifin/*_client.py`

- Registry: `name → (fn, json_schema, guard_class)`, exposed to the LLM via
  the `tools` field. Market/news/sector/scout get different subsets.
- Every tool body is a **blocking** function executed via `asyncio.to_thread`
  and wrapped by a decorator chain:
  guard (§11 allowlist = watchlist symbols ∪ `sector.index_proxies` ∪ `fx:`
  pairs; unknown symbol/name ⇒ `PermissionError` pre-request) → global
  **token bucket** (~1 req/s aggregate, async) → 5-min per-symbol memo cache
  (§6.3) → `logs/tool_calls.jsonl`.
- `screen_candidates()` (S10b) is the single separately-implemented guard
  exemption — its limits (≤ 3 pages, ≤ 100 symbols, ~1 req/s) live in the
  same bucket.

## 4. Agent core — `src/agents/base.py`

`BaseAgent.run()` coroutine (per agent type: market-analyst class pinned to a
symbol, news, sector, scout):

1. assemble messages: system prompt (role spec, output-schema contract,
   injection-resistance rules §6.1, read-only depot context line S08d) +
   seed tool list;
2. tool loop ≤ **8 hops**: `llm.chat(...)` → execute tool_calls through the
   registry → append results → repeat; loop- or time-limit exit ⇒ use
   deterministic floor path (agents always degrade, §6.3);
3. final turn must parse into the agent's pydantic schema (S03; injection
   screening on rationale/summary fields); valid ⇒ brief row + rendered
   text; 2 consecutive schema-rejects ⇒ dead_letter row + freeze miss;
4. **heartbeat after every LLM hop** — supervisor freezes an agent after
   2 consecutive runs with no heartbeat progress.

`run()` is always awaited inside `asyncio.wait_for(run(), T)` with the §5
timeouts (300 s agents, 600 s scout). No mid-flight cancels (§5.1 as amended
by the review): a removed symbol finishes its current run and is simply not
re-spawned; roster changes apply at wave boundaries.

## 5. Wave scheduling — `src/supervisor.py`

- Loop tick 30 s: (a) watchlist reload — mtime + content hash, roster diff
  (§5.1); (b) pause/budget/preset read from `kv`; (c) due-wave computation
  from the timer table.
- **Market wave**: one task per due symbol (new instances warm up: backfill
  candles before first brief), starts staggered by a few seconds to avoid
  same-second bursts (token bucket would serialize them anyway).
  `asyncio.gather(*due_tasks, return_exceptions=True)` — NEWS (hourly) and
  SECTOR (2 h) join the same gather when due; a raised exception only
  records its agent's freeze miss.
- **Merge barrier → proposal builder (event-driven, S09)**: the NEWS task
  sets an `asyncio.Event` when its run completes (exception or timeout also
  sets it); builder waits on the event with a ≤ 15 min fallback timer for
  news-disabled modes, then: brief freshness gates (1.5× cadence, §4.4 as
  amended) → deterministic scoring → depot merge + risk gate (R1–R8) →
  optional tier-A synthesis (`wait_for` 600 s) → renderer → §5.2 push hop
  for material changes only (D, ≤ 3 pushes/symbol/day).
- **SCOUT**: independent daily task, `kv scout_last_run` 24 h gate,
  standalone at an off-cycle minute (e.g. HH:37), never joins hourly waves.
- **Calendar gating** (§4.1 as amended): symbol due but venue closed ⇒ skip
  that task; all venues closed ⇒ skip the whole wave, builder emits a sleep
  note only.
- **Budget ladder** (§6.3): on budget hit, next waves drop SECTOR/SCOUT →
  NEWS → synthesis; MARK-only + deterministic floors still emit proposals.
- `pause`/`resume` are kv flags read each tick (LLM spend only).

## 6. State & DB discipline — `src/db.py`

Single process ⇒ single writer. WAL mode; one `asyncio.Lock` around writes;
agents write only through `db.py` helpers, never bare `sqlite3`. Tables per
S02 (+ `candidates` migration in S10c). The push subprocess writes nothing —
its outcome is recorded by the supervisor side task.

## 7. One-shot paths — `scripts/`

- `agent.py` — manual one-shot/`--loop` chat over the same registry +
  transport (no supervisor; same guard/budget rules).
- `propose.py` — single proposal pass reusing the builder core (deterministic
  floor when `pause` is set).
- `openpaw_send.py` — the §5.2 hop (`openpaw-chat.sh`-style tunnel + one-shot
  message, anti-injection envelope prompt, fire-discipline flags in `kv`).

## 8. Build order (maps to §12 staging; concurrency tests named)

| Stage | Steps | Concurrency-specific work / tests |
|---|---|---|
| A | S01–S04b (unchanged) | S04b adds token-bucket + tier-semaphore unit tests (fake clocks) |
| B | S05/S06 tools | bucket applies across parallel tools; `to_thread` wrapper tests |
| B | S07 base + fleet | **FakeLLM transport** (scripted tool_call sequences, prompt recorder); fake-clock 4-agent wave test → exactly 4 briefs; no mid-flight-cancel test (removed symbol finishes) |
| B | S08/S08b/S08c/S08d | schema-reject → dead_letter; depot/risk as staged |
| C | S09 builder | event-driven test: builder fires **after NEWS completes**, not wall clock; budget-exhausted cycle still emits floor proposals |
| C | S10/S10b/S10c/S11 | guard-exemption isolation test; push-hop fire-discipline (fake client) |
| D | S12/S12b/S13/S12c | supervisor wave tests with fake clocks (ladder states, freeze after 2 misses, pause/resume); roster diff integration test (§5.1 Done criteria) |

Test deps: `pytest-asyncio` (add to `.venv`); fakes live in `tests/fakes/`
(`fake_llm.py`, `fake_clock.py`, mock `market_client`/`news_client`).

## 9. Concurrency hazards & mitigations

| Hazard | Mitigation |
|---|---|
| Blocking libs (yfinance, requests, sqlite3) on the loop | every tool/DB call via `to_thread` / async wrapper |
| Cloud 429 / rate caps | tier semaphores (A≤2, B≤4), backoff, budget ladder, deterministic floors |
| Runaway tool loops | ≤ 8 hops, per-call timeout, token bucket, `tool_calls.jsonl` audit |
| Wave-boundary thundering herd | staggered starts, 5-min memo cache, global bucket |
| Stale briefs starving the builder under the budget preset | cadence-derived freshness gates (1.5× interval) + event-driven wave |
| Injection riding the automatic hop | S03 field screening + §5.2 data-envelope prompt |
| Two supervisors by accident | optional advisory `flock` on `data/state.db` at startup (S12 hardening, cheap) |

## 10. Deliberately NOT concurrent

- The proposal builder never overlaps analysts (merge barrier is the only
  inter-agent wait).
- SCOUT never joins hourly waves; push hop never blocks the loop (side task).
- No multiprocessing / multi-process agent fleet — revisit only if ollama
  cloud's plan-level concurrency actually throttles the A-tier semaphore;
  even then a second process must not write the DB (keep single-writer).

## 11. Numbers recap (from the proposal, as amended 2026-12-22)

| Agent | Cadence | Timeout | Tier / model | Parallel group |
|---|---|---|---|---|
| MARK-1..N | 30 min (60 min under `weekly15`) | 300 s | B `glm-5.3-flash:cloud` | gather fan-out |
| NEWS | 60 min (2 h under preset) | 300 s | A `glm-5.3:cloud` | gather fan-out |
| SECTOR | 2 h (4 h under preset) | 300 s | B | gather fan-out |
| PROPOSAL | event-driven after NEWS | 600 s | A (synthesis only) | post-barrier |
| SCOUT | ≥ 24 h gap | 600 s | A | standalone |

Freshness gates = 1.5× each agent's configured interval (recomputed on preset
change). Budget budget default `max_llm_calls_per_hour ≈ 40` (full mode);
the `weekly15` preset runs ~5 calls/h.

---


*Next actionable step: S04b transport/spend plumbing (`src/llm.py` skeleton +
`logs/llm_calls.jsonl` writer), since every later stage plugs into it.*

**Update 2026-12-25:** S04b and everything after is done (see `tasks.md`);
production runs under the `weekly15` preset (6 calls/h) with the §11 cadences
as configured; the §8/§9 test fakes and hazards list proved out during the
live bring-up (wave hangs were root-caused to missing socket timeouts —
fixed in `skills/semifin/market_client.py` via a 30 s global default).
