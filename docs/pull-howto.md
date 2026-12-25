# Pull HOWTO — read-only access to the SemiFin state DB (S12c, §5.3)

Audience: AI assistants (e.g. HAL on `raspi0-opeter`) that pull research-side
results from this workspace over SSH (`elvwatt`). Pull-only: nothing is
pushed automatically (§5.3). Everything below is **read-only** — the DB is
the running supervisor's state, the user alone executes trades.

## Recipe conventions (machine-verified)

- Fenced blocks labeled ```` ```sqlite recipe ```` are **copy-paste ready SQL**
  (one statement, no trailing config) and are executed read-only against a
  seeded fixture DB by `tests/test_pull_howto.py` on every test run. Do not
  weaken them: every ```` ```sqlite recipe ```` block must keep returning the
  documented row shapes against the live schema.
- Plain ```` ``` ```` / ```` ```bash ```` / ```` ```python ```` blocks are
  illustrative and **not** machine-checked.
- Column names are the live schema (`src/db.py`): briefs carry their
  timestamp in **`ts`** (§5.3's wording "created_ts/agent/symbol" maps to
  the JSON payload / `kind` — the table has no per-symbol columns, market
  briefs carry `symbol` inside the JSON, see recipe 2).

## DB location + read-only open

Database: `~/ai/semifin/data/state.db` (SQLite, **WAL** journal — set by
`src.db.open()`; `journal_mode=WAL` is a persistent property of the file).
Always open read-only via the URI syntax. Note: as of 2026-12-25 there is
**no `sqlite3` CLI binary on this machine** — use the venv Python form
(which the runnable tests below already do); install `apt install sqlite3`
only if you prefer the CLI:

```bash
.venv/bin/python -c "
import sqlite3
c = sqlite3.connect('file:' + __import__('os').path.expanduser('~/ai/semifin/data/state.db') + '?mode=ro', uri=True)
print(c.execute('SELECT 1').fetchone())"
```

- `?mode=ro`: SQLite refuses writes at the connection level — the
  `INSERT`/`UPDATE`/`DELETE` boundary below is enforced by the client
  itself. The ```` ```sqlite recipe ```` fences below are declarative:
  run the same SQL through the Python one-liner above (or paste into a
  `sqlite3` CLI if you install one — but the tested path is Python).
- WAL means **readers never block the supervisor** (single-writer runtime,
  §5.3): the writer keeps `state.db-wal`/`state.db-shm` next to the DB;
  read-only connections read committed frames through them. Never copy
  `state.db` alone while the system runs (copy `-wal` too, or better: just
  read live with `mode=ro`).
- Worktree checkoffs (`.wt/<name>/data/state.db`) have their own DBs; the
  canonical path above is the deployment checkout.

Python equivalent (same URI semantics):

```python
import sqlite3

conn = sqlite3.connect(
    "file:{}/ai/semifin/data/state.db?mode=ro".format("~"), uri=True
)  # actually: expanduser the path first
```

```python
import os
import sqlite3

path = os.path.expanduser("~/ai/semifin/data/state.db")
conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
```

## Schema map (live, S02 base + S10c migration — `kv schema_version = 2`)

| table | columns (live `src/db.py`) | notes |
| --- | --- | --- |
| `briefs` | `id, kind ('market'\|'news'\|'sector'), ts, json` | one JSON payload per row: MarketBrief / NewsBrief / SectorBrief (§7.1). Timestamp column is **`ts`** (ISO-8601 text; lexical order == chronological). market is per-symbol (`json_extract(json,'$.symbol')`), news/sector are portfolio-wide. |
| `proposals` | `id, ts, symbol, action (CHECK BUY\|SELL\|HOLD\|WATCH), entry_zone, stop, target_1, target_2, horizon, size_hint, confidence, risk_flags, json, status` | levels/money are **decimal-string TEXT** (§11); `json` holds the full payload (`proposal` + `gate_results`, plus a `_note` after an S13 mark). Status lifecycle (§8): **`open` → `acted` \| `dismissed`**, auto-writes **`superseded`** (newer proposal replaced it, §8.2 R3) and **`expired`** (§8 auto-expire of stale `open` rows, default age cap 7 d, env `PROPOSAL_EXPIRE_MAX_AGE_DAYS`). |
| `candidates` | `id, ts, symbol, company, exchange, currency, momentum, news_score, idea, bear_case, suggested_ticker, sources, status (CHECK new\|user-rejected\|watchlist-added\|re-examine)` | SCOUT shortlist (§4.5); scores `momentum`/`news_score` are decimal-strings −1..1; `sources` is a JSON list; the user alone edits `status`. |
| `heartbeats` | `id, agent, ts, status, detail` | one row per successful agent run; 2 missed heartbeats ⇒ agent freeze (§4.4); `status='ok'` after each brief hop. |
| `kv` | `key, value` | runtime flags/counters: `budget_preset`, `max_llm_calls_per_hour` (L7 rate cap), `depot_killswitch_until` (§8.2 KS pause), `scout_last_run` (24 h scout gap, §4.5), `schema_version`. |
| `dead_letter` | `id, ts, agent, reason, json` | schema-rejected LLM outputs — **do not treat as valid data** (§10). |
| `holdings` | `id, ts, symbol, side (CHECK BUY\|SELL), qty, price, fee, currency, note` | manual ledger entries the mirror is computed from (§7.2). |
| `depot_snapshot` | `key, value, computed_at` | computed DepotState mirror for context pulls (§7.2); money values as decimal-strings, refreshed by the depot loader. |

Filesystem (not the DB): candles under `data/candles/`, rendered briefs
under `results/briefs/`, rendered proposals under `results/proposals/`
(one markdown file per proposal, named `YYYY-MM-DD-<symbol>.md`).

## Freshness gates (§4.4)

Each gate = 1.5 × the agent's configured interval, rounded up to the next
5 min; gates are recomputed when an interval or the `budget_preset` changes
(so a slower cadence never starves the builder). Stale brief ⇒ the proposal
step skips that symbol with a flag row (§4.4) — a pulled stale brief is
context, not a fresh picture.

| brief kind | interval (default) | staleness gate |
| --- | --- | --- |
| market | 1800 s (30 min) | **45 min** |
| news | 3600 s (60 min) | **90 min** |
| sector | 7200 s (120 min) | **180 min** |
| scout | 86400 s (daily) | **24 h** min gap (kv `scout_last_run`, §4.5) |

Recipe 3 computes each brief's age in minutes next to its gate.

## Copy-paste recipes

Idiom note: `MAX(id)` with bare columns is SQLite's documented
single-row-per-group idiom — but it returns the *newest-inserted* row,
and ids need not follow `ts` order (backfills, imports). When "latest"
means newest `ts`, use a scoped max instead (recipe 3's pattern); recipe
1 below does.

### 1. Latest brief per kind

```sqlite recipe
SELECT kind, ts, json
FROM briefs AS b
WHERE b.id = (SELECT b2.id FROM briefs AS b2
              WHERE b2.kind = b.kind
              ORDER BY b2.ts DESC, b2.id DESC LIMIT 1)
ORDER BY kind;
```

Three rows (market / news / sector), the genuinely newest `ts` + JSON
payload of each kind (the scoped-max twin of recipe 3 — a plain
`GROUP BY kind` with `MAX(id)` would return the newest-*inserted* row,
which can be stale after a backfill). For market this is just the newest
market row overall — market briefs are per-symbol, see recipe 2.

### 2. Latest market brief for one symbol

```sqlite recipe
SELECT ts, json, MAX(id)
FROM briefs
WHERE kind = 'market' AND json_extract(json, '$.symbol') = 'IFX.DE';
```

One row or none. This is the pull-side twin of the builder rule that
`brief_latest` is symbol-blind (C-review F1): always filter by
`json_extract(json, '$.symbol')`.

### 3. Freshness check against the §4.4 gates

```sqlite recipe
SELECT kind,
       COALESCE(json_extract(json, '$.symbol'), '(portfolio)') AS scope,
       ts,
       CAST(1440 * (julianday('now') - julianday(ts)) AS INTEGER) AS age_min,
       CASE kind WHEN 'market' THEN 45 WHEN 'news' THEN 90
            WHEN 'sector' THEN 180 END AS gate_min
FROM briefs
WHERE id = (SELECT MAX(id) FROM briefs AS b2
            WHERE b2.kind = briefs.kind
              AND COALESCE(json_extract(b2.json, '$.symbol'), '')
                = COALESCE(json_extract(briefs.json, '$.symbol'), ''))
ORDER BY kind, scope;
```

One row per kind (+ per market symbol). `age_min ≤ gate_min` ⇒ fresh;
beyond the gate the brief is stale (treat pulled data accordingly). The
builder itself already enforces these gates (§4.4) — this recipe is for
the pulling assistant's own picture.

### 4. Today's proposals with status

```sqlite recipe
SELECT id, ts, symbol, action, status, size_hint, confidence
FROM proposals
WHERE ts >= strftime('%Y-%m-%dT00:00:00', 'now')
ORDER BY ts DESC;
```

### 5. Proposal counts across the §8 lifecycle

```sqlite recipe
SELECT status, COUNT(*) AS n
FROM proposals
GROUP BY status
ORDER BY status;
```

Statuses: `open` / `acted` / `dismissed` (user, §8) and `superseded` /
`expired` (auto-writes, §8.2 R3).

### 6. Open proposals in detail

```sqlite recipe
SELECT id, ts, symbol, action, entry_zone, stop, target_1, target_2,
       horizon, size_hint, confidence, status
FROM proposals
WHERE status = 'open'
ORDER BY ts DESC;
```

`acted`/`dismissed` history: same query with
`status IN ('acted', 'dismissed')`. The rendered markdown twin of a row
lives at `results/proposals/YYYY-MM-DD-<symbol>.md`.

### 7. Per-agent heartbeats (freeze / health check)

```sqlite recipe
SELECT agent, ts, status, detail, MAX(id)
FROM heartbeats
GROUP BY agent
ORDER BY agent;
```

One row per agent (`market-<symbol>`, `news`, `sector`, `scout`, …).
`status='ok'` is the healthy stamp; compare `ts` against the freeze
heuristic (2 missed heartbeats ⇒ frozen, §4.4).

### 8. kv mode/budget flags (pause, budget, killswitch)

```sqlite recipe
SELECT key, value
FROM kv
WHERE key IN ('budget_preset', 'max_llm_calls_per_hour',
              'depot_killswitch_until', 'scout_last_run', 'schema_version')
ORDER BY key;
```

- `depot_killswitch_until` set and in the future ⇒ order-side actions are
  paused (§8.2 KS) — reflect that in any summary.
- `max_llm_calls_per_hour` is the §6 L7 cap the supervisor enforces.
- `scout_last_run` gates the 24 h scout cadence (§4.5).

### 9. Depot snapshot (§7.2 computed mirror)

```sqlite recipe
SELECT key, value, computed_at
FROM depot_snapshot
ORDER BY key;
```

Money values are decimal-strings (§11) — never re-format them as floats in
reports. `computed_at` is the mirror refresh stamp.

### 10. Open scout candidates (§4.5)

```sqlite recipe
SELECT id, ts, symbol, company, momentum, news_score, suggested_ticker, status
FROM candidates
WHERE status = 'new'
ORDER BY ts DESC;
```

`momentum`/`news_score` are decimal-strings in −1..1; `sources` (not
selected here) is a JSON list of URLs; other candidate statuses:
`user-rejected` / `watchlist-added` / `re-examine`.

### 11. Recent dead letters (do not treat as valid data)

```sqlite recipe
SELECT id, ts, agent, reason, json
FROM dead_letter
ORDER BY ts DESC
LIMIT 10;
```

Schema-rejected LLM outputs (§10) — useful to see *why* an agent produced
nothing; never feed these back as briefs/proposals.

## Filesystem pulls (no SQL)

```bash
ls -t "$HOME/ai/semifin/data/candles" | head
ls -t "$HOME/ai/semifin/results/proposals" | head
ls -t "$HOME/ai/semifin/results/briefs" | head
```

## Boundaries (restated — §5.3, mirrored in the codebase)

- **Read-only, always.** `mode=ro`; never `INSERT` / `UPDATE` / `DELETE`,
  never change `PRAGMA journal_mode`, never `ATTACH` a writable DB. The DB
  is the running system's state; anything but `SELECT` is out of bounds.
- **No credentials anywhere.** The workspace holds no API keys in the DB;
  do not ask for, log, or store any — broker credentials live only in env
  or secrets (and trading/withdrawal permissions stay disabled).
- **Proposals are proposals.** `status='acted'` means the user *chose* to
  act — it is a tracking note, **not** an executed trade; there are no
  orders, fills, or P&L in this DB (S02 deliberately has no such tables).
  Never interpret a proposal as an instruction to trade; the user executes.
- **Decimal discipline.** Money/level columns are text decimal strings
  (§11): print them verbatim, never `float()`-round them in summaries.
- `dead_letter` rows are rejected outputs, not data; `candidates` are data
  (the user edits their status; assistants never write).
