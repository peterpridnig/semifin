# Agent Runbook — SemiFin CLI Quick Reference

A compact how-to for starting/stopping/observing the SemiFin agent pair, usable by humans or another agent.
All commands assume repo root `/home/peter/ai/semifin` and the venv (`.venv/bin/python`).
Everything below is **read-only / proposals-only**: no order placement exists anywhere; push to HAL stays off until opted in. Not financial advice.

## 1. Starting

**(a) Interactive research agent (chat, on-demand):**

```bash
.venv/bin/python scripts/agent.py --loop               # interactive session; Ctrl-D / "quit" to exit
.venv/bin/python scripts/agent.py "current quotes + why are INTC and AMS.SW moving?"   # one-shot
.venv/bin/python scripts/agent.py --json "any news on MXL?"   # machine-readable (one reply per line)
```

**(b) Supervisor (autonomous §5 loop — the "always-on" agent):** run inside `tmux` so it survives terminal exit:

```bash
tmux new -s semifin '.venv/bin/python scripts/supervisor.py run'     # start + attach
# detach: Ctrl-b d   (loop keeps running)

# One-off cycles without the loop (useful for testing / demos):
.venv/bin/python scripts/supervisor.py run-once market    # one market wave (all roster symbols)
.venv/bin/python scripts/supervisor.py run-once news      # news fleet pass (LLM)
.venv/bin/python scripts/supervisor.py run-once sector    # sector pass (LLM)
.venv/bin/python scripts/supervisor.py run-once proposal --force-stale   # deterministic, NO LLM; forces assembly
.venv/bin/python scripts/supervisor.py run-once scout     # daily deep-dive (24h cap respected)
```

Default watchlist: `config/watchlist.yaml` (IFX.DE, MXL, AMS.SW, INTC). Override: `--cfg path/to/watchlist.yaml`.
Model override: `--model` (default `glm-5.3-flash:cloud` via local ollama @ `http://localhost:11434`).

## 2. Stopping

```bash
.venv/bin/python scripts/supervisor.py pause     # graceful: loop continues but skips cycles, kv paused=1
.venv/bin/python scripts/supervisor.py resume    # resume normal cadence
```

**Hard stop** (supervisor): kill the tmux session:

```bash
tmux kill-session -t semifin
```

**Hard stop** (one-shot / interactive agent): `Ctrl-C` or `Ctrl-D` (or `quit` in --loop mode).

## 3. Understanding what's going on

**Primary observation (all read-only) — supervisor introspection:**

```bash
.venv/bin/python scripts/supervisor.py status    # pause/push/budget state, timers, heartbeats, roster hash
.venv/bin/python scripts/supervisor.py watchlist # roster + per-symbol timer state
```

`status` output includes:

- `paused: yes/no`
- `push_enabled: yes/no` (HAL delivery must be opted-in via `cfg.PUSH` or `kv push_enabled`)
- `budget: used=N/HH` — hourly LLM-call budget for this wall-clock hour (key `budget_llm_calls_YYYYMMDDHH`)
- `scout_last_run` — last scout deep-dive (`YYYY-MM-DD` or `-`)
- `timers:` per-agent cadence, last-run, misses, and due-state
- `heartbeats: latest 5` — most recent agent completions

**Where artifacts land:**

| Artifact | Location |
|----------|----------|
| Market/news briefs, depot snapshots | DB `briefs` table |
| Decision proposals (BUY/HOLD markdown) | `results/proposals/YYYY-MM-DD-<SYMBOL>.md` (+ DB `proposals` table) |
| Timer/heartbeat/budget state | DB `kv` + `heartbeats` tables |
| Watchdog/dlq events | DB `dead_letter` table |
| LLM call audit | `logs/llm_calls.jsonl` (agent, model, tier, chars, latency) |
| Tool-call audit | `logs/tool_calls.jsonl` (agent, tool, args) |
| Candle caches (yfinance pulls) | `data/candles/<SYMBOL>.db` |

`data/`, `results/`, `logs/` are git-ignored; everything else is versioned.

## 4. Reading status / grabbing internal activity

**The DB is the single source of truth.** State lives in one SQLite file,
`data/state.db`, created on first run if absent. **Read it mode=ro** to
never create or lock the live DB:

```bash
.venv/bin/python -c "
import sqlite3
c = sqlite3.connect('file:data/state.db?mode=ro', uri=True)
print(*c.execute('SELECT name FROM sqlite_master WHERE type=\'table\''), sep='\n')"
```

**Grab / copy / export (agent-friendly, copy the file):**

```bash
cp data/state.db /backup/semifin-snapshot.db     # WAL-safe: copy db + -wal + -shm together
```

Copy `data/state.db*` (all three: db, `-wal`, `-shm`) while the supervisor is running. For a clean snapshot, `pause` first (or stop the loop), then copy.

**Read out specific state (mode=ro, safe on a live DB):**

```bash
.venv/bin/python -c "
import sqlite3
c = sqlite3.connect('file:data/state.db?mode=ro', uri=True)
print(*c.execute('SELECT * FROM heartbeats ORDER BY ts DESC LIMIT 5'), sep='\n')"
```

Key tables: `briefs` (market/news/sector/depot payloads), `proposals` (scored BUY/HOLD docs + status acted/dismissed), `candidates` (screener output), `holdings` + `depot_snapshot` (portfolio), `kv` (timers/budget/hash/paused), `heartbeats` (last-5 shown in status), `dead_letter` (failed transports).

**Pull-HOWTO (full recipe collection):** `docs/pull-howto.md` — machine-verified
`sqlite` recipe fences (freshness gates 45/90/180 min; scout 24 h); every
recipe reads via `mode=ro`. Use it for deeper queries.

**Audit the LLM / tool activity:**

```bash
tail -5 logs/llm_calls.jsonl      # every model call: agent, model, tier, chars, latency
tail -5 logs/tool_calls.jsonl     # every tool invocation: agent, tool, args
```

**Watch the loop live (human):**

```bash
tmux attach -t semifin            # re-attach to the running session
```

**Deterministic re-derivation (no LLM)** — replay the proposal cycle any time:

```bash
.venv/bin/python scripts/supervisor.py run-once proposal --force-stale
```

## 5. Agent.py as an entry point (talking TO the agent)

Use `scripts/agent.py` if you want the LLM answer, not the DB state:

```bash
.venv/bin/python scripts/agent.py --loop                          # chat with tool access
.venv/bin/python scripts/agent.py --json "..." >> session.log     # capture answers to a file
.venv/bin/python scripts/agent.py --db data/state.db "..."        # explicit DB path
.venv/bin/python scripts/agent.py --cfg cfg.yaml "..."            # custom watchlist
```

The agent has 11 read-only tools (`list_watchlist`, `get_quote`, `get_history`,
`get_fx_rate`, `get_profile`, `fetch_news`, `fetch_sector_news`, `list_feeds`,
`depot_context`, `depot_summary`, `screen_candidates`) and refuses
order/configuration-edit requests by hardcoded guard before the model roundtrip
(§11); answers end with "not financial advice".

## 6. Gotchas / invariants

- **Never hardcode API keys.** Env vars (e.g. `OLLAMA_HOST`, `OLLAMA_MODEL`) or a git-ignored `.env` only.
- **No real orders exist anywhere**; proposals are gated by `src/risk.py` R1–R8 + killswitch, which no LLM can override.
- **Money math is Decimal**, never float, across the tool layer.
- **Read the DB `mode=ro`** from anything that isn't the supervisor itself, or use `run-once` / `status` / `watchlist` which already handle this.
- **First-run caveat**: supervisor budget resets to `used=0/40` each hour; market/news/sector agents hit the network (yfinance + news feeds) on their first cycles; `agent.py` hits local ollama.
- **Push to HAL is off by default**: briefs/proposals remain pull-only until you set `push_enabled: yes` (cfg `PUSH` or kv key). Fire discipline never depends on this flag.
- **roster changes** (edit `config/watchlist.yaml`) are picked up at the next wave boundary; additions trigger a warmup ingest (network), removals retire the symbol cleanly.
