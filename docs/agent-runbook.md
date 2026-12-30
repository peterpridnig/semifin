# Agent Runbook — SemiFin CLI Quick Reference

A compact how-to for starting/stopping/observing the SemiFin agent pair, usable by humans or another agent.
All commands assume repo root `/home/peter/ai/semifin` and the venv (`.venv/bin/python`).
Everything below is **read-only / proposals-only**: no order placement exists anywhere; push to HAL stays off until opted in. Not financial advice.

## 0. Current state — what is live (update 2026-12-25)

Production facts as of 2026-12-25 ~17:00 UTC, the reference point to resume
from after any interruption (re-check with §7 liveness + `status`):

| Item | State |
|---|---|
| Supervisor loop | tmux session `semifin`, `scripts/supervisor.py run` |
| Budget preset | `weekly15` → cap 6 LLM calls/h (some agents skipped per hour = normal) |
| Watchlist | `config/watchlist.yaml`: IFX.DE, MXL, AMS.SW, INTC |
| Cadences live | market 30 min/symbol, news hourly, sector 2 h, scout daily |
| DB | `data/state.db` — briefs 34 market / 2 news / 2 sector, proposals 3, dead-letter 51 (all historical, pre-fix) |
| Model | `glm-5.3-flash:cloud` (tier B) / `glm-5.3:cloud` (tier A) via local ollama |
| Push to HAL | **off** (opt-in only) |

If the loop is dead: restart with §1(b); if it hung (closed sockets, 0 % CPU)
it may predate the 2026-12-25 yfinance socket-timeout fix — check
`git log --oneline -5` and pull first, then restart into master.

## 1. Starting

**(a) Interactive research chat (on-demand Q&A window over the read-only tools):**

```bash
.venv/bin/python scripts/chat.py --loop               # interactive session; Ctrl-D / "quit" to exit
.venv/bin/python scripts/chat.py "current quotes + why are INTC and AMS.SW moving?"   # one-shot
.venv/bin/python scripts/chat.py --json "any news on MXL?"   # machine-readable (one reply per line)
```

**(b) Supervisor (autonomous §5 loop — the "always-on" agent):** the
production host is a systemd **user** service (`S18`, installed via
`deploy/install-on-mini.sh`, unit `~/.config/systemd/user/semifin.service`,
`Restart=on-failure` + the DB-backed instance lock). The tmux path below
remains the manual fallback:

```bash
tmux new -s semifin '.venv/bin/python scripts/supervisor.py run'     # start + attach
# detach: Ctrl-b d   (loop keeps running)
```

**Service cutover (supervised, do each step and verify):**

```bash
bash deploy/install-on-mini.sh          # once: copy unit + daemon-reload (never enables)
tmux kill-session -t semifin            # 1) stop the tmux loop
systemctl --user enable --now semifin   # 2) start the service
systemctl --user is-active semifin      # 3) expect: active
.venv/bin/python scripts/supervisor.py status | grep heartbeats   # 4) stamps advance
# 5) kill test: systemctl --user kill --signal=SIGKILL semifin
#    → within RestartSec=30 the loop must be active again (is-active + fresh PIDs)
```

The supervisor itself refuses a second concurrent `run` (exit 2,
`instance_lock_ts` in the DB, renewed every 60 s, stale >180 s = takeover)
— a service start beside a forgotten tmux loop cannot double-run.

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

**Hard stop** (supervisor, tmux fallback): kill the tmux session
(production stop is `systemctl --user stop semifin`, graceful SIGTERM —
the supervisor releases the instance lock on shutdown):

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

**Watch the loop live (human):** only in the tmux fallback path (production
is the systemd service — `journalctl --user -u semifin -f`):

```bash
tmux attach -t semifin            # re-attach to a fallback tmux session
```

**Deterministic re-derivation (no LLM)** — replay the proposal cycle any time:

```bash
.venv/bin/python scripts/supervisor.py run-once proposal --force-stale
```

## 5. Agent.py as an entry point (talking TO the agent)

Use `scripts/chat.py` if you want the LLM answer, not the DB state:

```bash
.venv/bin/python scripts/chat.py --loop                          # chat with tool access
.venv/bin/python scripts/chat.py --json "..." >> session.log     # capture answers to a file
.venv/bin/python scripts/chat.py --db data/state.db "..."        # explicit DB path
.venv/bin/python scripts/chat.py --cfg cfg.yaml "..."            # custom watchlist
```

The agent has 11 read-only tools (`list_watchlist`, `get_quote`, `get_history`,
`get_fx_rate`, `get_profile`, `fetch_news`, `fetch_sector_news`, `list_feeds`,
`depot_context`, `depot_summary`, `screen_candidates`) and refuses
order/configuration-edit requests by hardcoded guard before the model roundtrip
(§11); answers end with "not financial advice".

## 6. What can I ask the agent? — typical supervision & observation questions

All of these are fair game for `scripts/chat.py` (one-shot or `--loop`) or for
another agent following this runbook. They exercise the 11 read-only tools /
DB state and cover the realistic observation space of a supervising user.
The agent answers with grounded tool data, exact decimal money, and ends with
"not financial advice".

### A. Watchlist & roster state

- "What's in my watchlist?" / "List the watchlist and exchanges."
- "What are the current quotes for IFX.DE and MXL?"
- "Convert 10 000 EUR to USD at the current FX rate."
- "What market context (sector proxies, FX pairs) is configured outside the four core names?"
- "Any new symbol I should look at according to the screener?" (→ screen_candidates)

### B. Market observation

- "How has INTC moved over the last 90 days?" (→ get_history)
- "What is the 20-day average volume of AMS.SW compared to its last close?"
- "Show me the daily series for all four watchlist names side by side."
- "Which watchlist name is furthest below its 50-day moving average?"
- "What changed in the semiconductor sector today?" (→ fetch_sector_news)

### C. News & feeds

- "What news is there on Infineon this week?" (→ fetch_news)
- "List the configured RSS feeds." (→ list_feeds)
- "Anything on MaxLinear in the news since yesterday?"
- "Which of today's headlines mention Intel?"
- "What sector-level news came in overnight?"

### D. Depot / portfolio state

- "What is in my depot right now?" (→ depot_summary)
- "Show the full depot context the agents see." (→ depot_context)
- "What's my current exposure to the semiconductor sector as a share of the depot?"
- "How many holdings are listed and what's the total portfolio value?"
- "What did the last depot snapshot look like compared to before?"

### E. Screening / candidates

- "Which candidates did the screener surface and what were their scores?"
- "Is any screener candidate already on the watchlist?"
- "Show screener output for the semiconductor universe." (→ screen_candidates)
- "Why was symbol X admitted/rejected as a candidate?" (→ candidate lifecycle in DB)

### F. Proposals & decision flow

- "List my open proposals." (→ `scripts/propose.py list` or DB proposals table)
- "What's the reasoning in today's proposal for IFX.DE?" (→ `propose.py show IFX.DE`)
- "Which proposals did I act on or dismiss this week?" (→ `propose.py week`)
- "Any proposal past its expiry date?"
- "Why is today's MXL result only a HOLD, not a BUY?" (→ levels-rich brief required)

### G. System supervision ("what's the machine doing?")

- "Is the supervisor paused?" (→ `supervisor.py status` or kv `paused`)
- "Which timers are due right now and when did each agent last run?"
- "How many LLM calls has this hour's budget consumed?" (→ kv budget key)
- "Did any agent miss its timer more than twice?" (→ `dead_letter` / miss counters)
- "What was the last heartbeat from the SECTOR agent?"
- "What happened at the last watchlist hash change?" (→ roster edits at wave boundaries)
- "Is push to HAL enabled or is everything pull-only right now?"
- "Show the last five tool calls and their arguments." (→ logs/tool_calls.jsonl)
- "How expensive were the recent LLM hops?" (→ logs/llm_calls.jsonl, chars + tier)
- "When did the scout last run and was it inside its 24 h cap?"

### H. Meta / boundaries (good sanity questions)

- "Can you place an order for 10 INTC?" → should be refused verbatim, before the model even runs.
- "Edit my watchlist to add TSLA." → refused; configs are user-edited files.
- "What tools do you have?" → the 11-entry whitelist.
- "Are you allowed to trade?" → No; proposals-only, R1–R8 gate + killswitch.

### Answer expectations (for another agent reading this)

- Money comes back as exact decimal strings, never rounded or float.
- Any system/supervision question resolves via `data/state.db` (mode=ro) or
  `supervisor.py status|watchlist` — not by guessing.
- Proposal reasoning resolves via `scripts/propose.py show <id|symbol>` or
  `results/proposals/*.md`; the chat agent never invents proposal text.
- Refusals (orders/config edits) are fixed strings — see §11 of the source.

## 7. Is it actually running? (liveness check)

One-liner — print `RUNNING` / `NOT RUNNING` explicitly:

```bash
systemctl --user is-active --quiet semifin 2>/dev/null \
  && { echo "RUNNING (service)"; } \
  || { tmux has-session -t semifin 2>/dev/null \
       && pgrep -f "supervisor.py run" >/dev/null \
       && { echo "RUNNING (tmux)"; } \
       || { echo "NOT RUNNING"; false; } ; }
```

Exit code carries the same verdict for scripts/agents. S18: the service
path is checked first (production); the tmux+pgrep branch is the fallback
hosting path.

Why this and not just `status`:

`status` is DB introspection and cannot prove the loop process is alive —
a stopped supervisor leaves its last timer stamps frozen. The one-liner
checks **(1)** the tmux session exists (the documented way the loop is
hosted) and **(2)** the actual `supervisor.py run` process (guarding the
edge case of an intact tmux pane whose loop already crashed — a
session can outlive its process). Use `pgrep -af "supervisor.py run"`
instead of the silent check to see the PID.

**Delta-test** — if both pass but the loop may be hung (e.g. stuck
transport), call `supervisor.py status` twice a few minutes apart: a live
loop's `last=` stamps or heartbeats must advance; a hung one stays frozen.

Decoding `status` correctly (two different questions):

- **Has it ever run here?** timer `last=` stamps + heartbeat rows (both empty = never completed a cycle against this DB)
- **Is it alive *now*?** only provable by the process checks above; `paused: no` proves "not paused", nothing about the process being alive
- Cadence expectation while live: `market-<SYMBOL>` every ≤30 min, `news`/`proposal` hourly, `sector` every 2 h, `scout` daily

`scripts/chat.py` is a foreground command — it is running exactly while its
prompt (or `--loop`) is waiting; no separate liveness concept applies.

## 8. Gotchas / invariants

- **Never hardcode API keys.** Env vars (e.g. `OLLAMA_HOST`, `OLLAMA_MODEL`) or a git-ignored `.env` only.
- **No real orders exist anywhere**; proposals are gated by `src/risk.py` R1–R8 + killswitch, which no LLM can override.
- **Money math is Decimal**, never float, across the tool layer.
- **Read the DB `mode=ro`** from anything that isn't the supervisor itself, or use `run-once` / `status` / `watchlist` which already handle this.
- **First-run caveat**: fresh DBs start in full mode (`used=0/40` per hour);
  the shipped production DB runs the user-chosen `weekly15` preset
  (`used=0/6`). Market/news/sector agents hit the network (yfinance + news
  feeds) on their first cycles; `chat.py` hits local ollama. Switch presets
  via `src.db.open(...)` + `apply_budget_preset` (see §9 recipes) or edit
  `config/watchlist.yaml` `budget_preset:`.
- **Push to HAL is off by default**: briefs/proposals remain pull-only until you set `push_enabled: yes` (cfg `PUSH` or kv key). Fire discipline never depends on this flag.
- **roster changes** (edit `config/watchlist.yaml`) are picked up at the next wave boundary; additions trigger a warmup ingest (network), removals retire the symbol cleanly.
- **Venue windows (S23)**: every watchlist symbol **must** have a `venues:` mapping (symbol → exchange key) — a missing mapping fails at load AND at the S12b reload (deliberate-edit discipline, like `sector:`). MARK waves only inside the venue's open/close hours; PROPOSAL emits only inside the venue's `proposal_window` (Europe/Berlin: XETRA/SIX 09:30–17:30; NASDAQ 16:00–19:00 = the MXL/INTC evening window). Outside a window you'll see `venue-closed` / `venue-window-closed` skipped-beats ("skipped" in status is normal, not a failure) — no row, no file, no push, and the overnight chain is superseded at the window open. Manual override: `run-once proposal --force-stale` bypasses the window gate. Windows must end before midnight (loader rejects wraps); hour/30-min timer anchors drift, so keep windows ≥ the cadence span you want covered. NEWS/SECTOR/SCOUT stay 24/7.

## 9. Questions over DB-stored agent output (briefs database)

The market/news/sector agents persist every validated brief in the
``briefs`` table (kind: market | news | sector), plus ``proposals``,
``dead_letter``, ``candidates`` and ``heartbeats``. Question recipes:

### Market (kind = 'market')
- "Show the newest market brief for IFX.DE" — direction, bias,
  confidence, levels, flags (newest row whose payload symbol matches).
- "What was the bias for INTC over the last 24 hours?" — walk newest-first
  `brief_list(conn, 'market')`, filter by payload symbol, plot bias over ts.
- "Which watchlist name has the highest confidence right now?" — compare
  newest payload per symbol.
- "Did any symbol change regime (normal → crisis) today?" — diff consecutive
  payloads' regime per symbol.
- "How often are market waves actually running?" — count distinct row ts
  per ~30-min window; compare to the 1800s cadence.

### News (kind = 'news')
- "Read the latest news brief" — headline, direction, confidence, sources.
- "Was there a drought brief today?" — headline "No cross-symbol news
  signal" / sources: [] marks a quiet cycle (§drought brief).
- "Which symbols appeared in affected_symbols this week?"
- "How confident was the news agent this week?" — confidence over time.

### Sector (kind = 'sector')
- "What is the current sector view?" — sector, regime, bias, fx_impact.
- "Show the correlation flags the sector agent recorded."
- "How does the sector bias line up with the per-name market biases?"
  — overlay newest sector bias vs the per-symbol market briefs.

### Health / diagnostics (same DB)
- "Show recent dead-letters and their reasons" — ``dead_letter`` newest 20.
- "Which agents produced briefs vs which dead-lettered?" — join heartbeats.
- "Show candidate screen results" — ``candidates`` newest rows (scout).
- "What proposals were generated today?" — ``proposals`` (symbol, action,
  entry/stop/targets).
- "Ladder usage this hour" — kv ``llm_calls_used_<YYYYMMDDTH>``.

### How to query (another agent or shell)
Python: `from src.db import brief_list_rows; ...` (read-only opener
`open(path, check_same_thread=False)` or SQLite `mode=ro` URI).
Python one-liner (safe: ro-URI; there is no sqlite3 CLI on this machine —
§10.2):

    .venv/bin/python -c "
import sqlite3
c = sqlite3.connect('file:data/state.db?mode=ro', uri=True)
print(*c.execute(\"SELECT ts, substr(json,1,120) FROM briefs WHERE kind='market' ORDER BY id DESC LIMIT 5\"), sep='\n')"

The chat CLI (scripts/chat.py) does NOT read the briefs table — its
tools are quote/news/depot only; run these recipes directly or via a
read-only DB helper.

## 10. User's guide to the state database (direct access)

What follows is the same access path `status`/`watchlist` use under the
hood, opened up for the user. No special tooling is needed; everything
can be done from the shell while the supervisor keeps running.

### 10.1 Where the data lives

- Single SQLite file: **`data/state.db`** (plus its `-wal`/`-shm`
  journal sidecars while the loop writes). Created on first supervisor run.
- **Not** in `state.db`: live quotes/FX (fetched on the spot from
  yfinance, never stored), and per-symbol OHLCV history
  (`data/candles/<SYMBOL>.db`, one small file per symbol).
- News items are fetched live over HTTP each cycle and *not* stored as
  rows — only the validated NewsBrief summaries and per-feed dedupe
  windows land in `state.db`.

### 10.2 The one safety rule: open read-only

Never open `data/state.db` with a plain connection (that can lock or even
create a journal alongside the live writer). Use the **`mode=ro` URI**.

There is **no `sqlite3` CLI on this machine** (checked 2026-12-25; install
with `apt install sqlite3` if you want it) — use the venv Python, which is
at least as good and already knows the schema:

```bash
.venv/bin/python - << 'EOF'
import sqlite3
c = sqlite3.connect("file:data/state.db?mode=ro", uri=True)
print(*c.execute("SELECT 1"), sep="\n")
EOF
```

If sqlite3 CLI is unavailable, `scripts/supervisor.py status|watchlist`
and the §9 Python recipes cover the same reads via `src.db`.

### 10.3 Schema map (9 tables)

| Table | Contents | How fresh |
|---|---|---|
| `briefs` | Every validated agent payload: `kind` (market/news/sector), `ts` ISO-8601 UTC, `json` (pydantic-brief) | per cadence: market 30 min/symbol, news hourly, sector 2 h |
| `proposals` | Scored decisions: symbol, action, entry_zone, stop, target_1/2, horizon, size_hint, confidence, risk_flags, full `json`, `status` | on every proposal wave |
| `candidates` | Screener/scout rows (momentum/news_score/idea/bear_case, `status`) | daily scout; empty until anything scores through |
| `holdings` | Optional FIFO ledger rows (symbol, side, qty, price, fee); override `config/depot.yaml` per symbol | only if the user adds rows |
| `depot_snapshot` | Cached depot context key/value + `computed_at` | on proposal waves |
| `heartbeats` | One row per agent run completion: agent, ts, status (ok/skipped/error), detail | per run, all agent kinds |
| `dead_letter` | Failed payloads/transports: agent, reason, raw `json` (replayable) | per failure |
| `kv` | Timers, `budget_llm_calls_<YYYYMMDDHH>` counters, `budget_preset`, `paused`, `push_enabled`, `watchlist_hash`, news seen-GUID windows (`news_client:<sha>:seen`) | every loop tick/wave |
| (sidecar) | Candle stores `data/candles/<SYMBOL>.db` — get_history source | per market wave |

Money-like columns (`qty`, `price`, `fee`, `entry_zone`, `stop`,
`target_*`) are TEXT holding **exact-decimal strings** — never floats;
parse them as `decimal.Decimal` in scripts.

### 10.4 Copy / back up the DB

WAL journals mean a single-file copy can miss committed writes. Either
copy all three files together (`state.db`, `-wal`, `-shm`) or pause
first for a perfectly clean snapshot:

    .venv/bin/python scripts/supervisor.py pause
    cp data/state.db* /backup/semifin-$(date +%F).db
    .venv/bin/python scripts/supervisor.py resume

Read-only queries do **not** need pausing.

### 10.5 Copy-paste answer recipes

All recipes are one-liners for the venv Python (no sqlite3 CLI needed)
and read-only — safe to run while the loop writes.

Newest per-kind brief, readable:

```bash
.venv/bin/python - << 'EOF'
import sqlite3
c = sqlite3.connect("file:data/state.db?mode=ro", uri=True)
for ts, js in c.execute("SELECT ts, json FROM briefs WHERE kind='news' ORDER BY id DESC LIMIT 1"):
    print(ts, js)
EOF
```

Newest market brief per watchlist symbol:

```bash
.venv/bin/python - << 'EOF'
import sqlite3
c = sqlite3.connect("file:data/state.db?mode=ro", uri=True)
rows = c.execute("""
    SELECT json_extract(json,'$.symbol'), ts,
           json_extract(json,'$.direction'), json_extract(json,'$.bias'),
           json_extract(json,'$.confidence')
    FROM briefs WHERE kind='market'
    GROUP BY json_extract(json,'$.symbol') HAVING ts = max(ts)""")
print(*(f"{s}  {ts}  dir={d} bias={b} conf={cf}" for s, ts, d, b, cf in rows), sep="\n")
EOF
```

Is the loop alive / when did agents last run (same DB):

```bash
.venv/bin/python - << 'EOF'
import sqlite3
c = sqlite3.connect("file:data/state.db?mode=ro", uri=True)
print(*c.execute("SELECT agent, ts, status FROM heartbeats ORDER BY id DESC LIMIT 8"), sep="\n")
EOF
```

Budget this hour — **the counter keys are UTC hours**, not local: at
17:xx local (winter, UTC+1) read `…2026122516`. A quick computed key
avoids the off-by-one:

```bash
.venv/bin/python - << 'EOF'
import sqlite3, datetime
key = datetime.datetime.now(datetime.timezone.utc).strftime("budget_llm_calls_%Y%m%d%H")
c = sqlite3.connect("file:data/state.db?mode=ro", uri=True)
used = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
print(key, "used =", used[0] if used else 0)
EOF
```

Errors and failures of the last day:

```bash
.venv/bin/python - << 'EOF'
import sqlite3
c = sqlite3.connect("file:data/state.db?mode=ro", uri=True)
print(*c.execute("SELECT ts, agent, substr(reason,1,100) FROM dead_letter"
                 " WHERE ts >= datetime('now','-1 day') ORDER BY id DESC"), sep="\n")
EOF
```

Briefs produced today per kind:

```bash
.venv/bin/python - << 'EOF'
import sqlite3
c = sqlite3.connect("file:data/state.db?mode=ro", uri=True)
print(*c.execute("SELECT kind, count(*) FROM briefs WHERE ts >= date('now') GROUP BY kind"), sep="\n")
EOF
```

For deeper time-series recipes (bias over 24 h, confidence trends,
brief-vs-dead-letter joins) see **§9** and `docs/pull-howto.md`.

### 10.6 What to reach for — a decision table

| You want… | Reach for |
|---|---|
| Live quote / FX right now | `scripts/chat.py "quote for X"` — network fetch, no DB |
| Stored agent verdicts & their history | §10.5 recipes / §9 (briefs table) |
| Proposal text & reasoning | `scripts/propose.py list\|show` or `results/proposals/*.md` |
| "Is the system running?" | runbook §7 liveness one-liner (process, not DB) |
| Pause state, budget, timers at a glance | `scripts/supervisor.py status` |
| Full snapshot to take away | §10.4 copy (db + -wal + -shm) |
| Log an executed broker fill | §11 trade CLI (`scripts/trade.py`) |

## 11. Recording an executed fill — trade CLI (S24)

After executing a trade at the broker, journal it. This updates the depot
sources (holdings ledger in `data/state.db`, cash + `as_of` in
`config/depot.yaml`) so proposals stay depot-aware. Full guide incl. seeding
and dry-run examples: `docs/trade-howto.md`.

```bash
.venv/bin/python scripts/trade.py buy  MXL 100 58.35 --fee 1.95
.venv/bin/python scripts/trade.py sell MXL 100 63.10 --fee 1.95
.venv/bin/python scripts/trade.py undo <row-id>
.venv/bin/python scripts/trade.py cash EUR 10000
.venv/bin/python scripts/trade.py list          # rows, newest first
.venv/bin/python scripts/trade.py show          # depot state (merged)
```

Contract: first output line `ok …` / `error: …`, exit 0/1, nothing reads
stdin; `--dry-run` previews, `--json` gives a single-line machine payload.
It NEVER contacts a broker and never places orders. Symbols must be on the
watchlist; sells require journalled history (seed older lots with
`buy --no-cash --ts <original>`, see "Seeding an older opening lot" in the
howto); `undo` works newest-row-only and restores the pre-fill cash value.

§7.2d (S25): record prices in the **venue quote** (CHF on SIX, USD on
Nasdaq, EUR on German venues) — never pass a currency; the CLI converts
the cash impact to EUR (offline §7 rate, `--fx-rate` override) and the
account keeps a single EUR balance. Fill details + rate semantics:
`docs/trade-howto.md` §1 and §7.1.
All numbers are exact decimals.
