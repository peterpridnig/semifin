#!/usr/bin/env python
"""S16 digest HTML generator (§12 Stage F, docs/pull-howto.md digest runlist).

Runs the digest runlist SQL **verbatim from docs/pull-howto.md** (digest
blocks 12-18 plus recipes 5/6 for proposals and the optional recipes 9/10
for depot/scout) against the state DB and renders a 7-card single-file HTML
digest to ``/tmp/semifin-digest.html`` (outside the workspace — §9 tree).

Display-only: the DB is opened read-only via ``sqlite3 ?mode=ro`` URI (the
doc's own opening instruction) so a write attempt fails at the connection
level; the generator never calls the LLM and never touches the network
(§5.3 boundaries). Interpretation is fixed Python rules:

- market bias -> plain-language band (-1 hard bear .. +1 hard bull);
- frozen / miss-streak heartbeats and heartbeats older than the agent's
  §4.4 cadence gate -> "needs restart";
- killswitch deadline printed verbatim (§8.2 KS);
- killswitch x crisis regime rendered as two co-present facts — the
  digest never claims causality between them.

SQL/doc sync: the script pins the recipe SQL verbatim and
``tests/test_digest_html.py`` extracts both the doc fences and the pinned
constants and fails on any mismatch, so the two can never silently drift
(the recipe fences are machine-verified by tests/test_pull_howto.py).

Usage::

    .venv/bin/python scripts/digest_html.py [--db PATH] [--out PATH]
"""

from __future__ import annotations

import argparse
import html
import re
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.styles import BASE_CSS
from scripts.styles import escape_html as _esc_html
from src.display_time import ts_local
from src.schemas import DISCLAIMER

sys.path.pop(0)  # keep the script import-clean once src.* is resolved


def _default_db() -> Path:
    """src.db default_path() equivalent (§9): <repo-root>/data/state.db."""
    return Path(__file__).resolve().parents[1] / "data" / "state.db"


# --- pinned recipe SQL (VERBATIM docs/pull-howto.md fences; sync-tested) ------
# Order matters: RECIPE_KEYS matches the document's recipe-fence order per
# the mapping in its comment. tests/test_digest_html.py enforces equality.

RECIPE_FENCE = re.compile(r"```sqlite recipe\n(.*?)```", re.DOTALL)

SQL_RECIPE_05 = """SELECT status, COUNT(*) AS n
FROM proposals
GROUP BY status
ORDER BY status;"""

SQL_RECIPE_06 = """SELECT id, ts, symbol, action, entry_zone, stop, target_1, target_2,
       horizon, size_hint, confidence, status
FROM proposals
WHERE status = 'open'
ORDER BY ts DESC;"""

SQL_RECIPE_09 = """SELECT key, value, computed_at
FROM depot_snapshot
ORDER BY key;"""

SQL_RECIPE_10 = (
    "SELECT id, ts, symbol, company, momentum, news_score,"
    " suggested_ticker, status\n"
    "FROM candidates\n"
    "WHERE status = 'new'\n"
    "ORDER BY ts DESC;"
)

SQL_DIGEST_12 = """SELECT json_extract(json, '$.symbol') AS symbol, ts,
       CAST(1440 * (julianday('now') - julianday(ts)) AS INTEGER) AS age_min,
       json_extract(json, '$.regime') AS regime,
       json_extract(json, '$.direction') AS direction,
       json_extract(json, '$.bias') AS bias,
       json_extract(json, '$.confidence') AS confidence
FROM briefs
WHERE id = (SELECT b2.id FROM briefs AS b2
             WHERE b2.kind = 'market'
               AND json_extract(b2.json, '$.symbol')
                 = json_extract(briefs.json, '$.symbol')
             ORDER BY b2.ts DESC, b2.id DESC LIMIT 1)
ORDER BY symbol;"""

SQL_DIGEST_13 = """WITH win AS (
    SELECT json_extract(json, '$.symbol') AS symbol, ts,
           json_extract(json, '$.bias') AS bias
      FROM briefs
     WHERE kind = 'market'
       AND julianday(ts) >= julianday('now', '-1 day')
),
first_24h AS (
    SELECT symbol, ts, bias FROM win AS w
     WHERE w.ts = (SELECT MIN(x.ts) FROM win AS x
                    WHERE x.symbol = w.symbol)
),
last_24h AS (
    SELECT symbol, ts, bias,
           (SELECT COUNT(*) FROM win AS x WHERE x.symbol = w.symbol)
               AS briefs_24h
      FROM win AS w
     WHERE w.ts = (SELECT MAX(x.ts) FROM win AS x
                    WHERE x.symbol = w.symbol)
)
SELECT f.symbol, l.briefs_24h, f.ts AS first_ts, f.bias AS first_bias,
       l.ts AS last_ts, l.bias AS last_bias,
       CASE WHEN CAST(f.bias AS REAL) = CAST(l.bias AS REAL) THEN 'flat'
            ELSE 'moved: ' || f.bias || ' -> ' || l.bias END AS drift
FROM first_24h AS f
JOIN last_24h AS l USING (symbol)
ORDER BY f.symbol;"""

SQL_DIGEST_14 = """SELECT ts, json_extract(json, '$.headline') AS headline,
       json_extract(json, '$.affected_symbols') AS affected,
       json_extract(json, '$.direction') AS direction,
       json_extract(json, '$.confidence') AS confidence,
       json_array_length(json_extract(json, '$.sources')) AS n_sources,
       CASE WHEN json_array_length(json_extract(json, '$.sources')) = 0
             AND json_array_length(json_extract(json, '$.affected_symbols')) = 0
            THEN 'drought' ELSE 'signal' END AS class
FROM briefs
WHERE kind = 'news'
ORDER BY ts DESC, id DESC
LIMIT 3;"""

SQL_DIGEST_15 = """SELECT ts,
       COALESCE(json_extract(json, '$.sector'),
                json_extract(json, '$.theme')) AS scope,
       COALESCE(json_extract(json, '$.direction'),
                json_extract(json, '$.stance')) AS stance,
       json_extract(json, '$.regime') AS regime,
       json_extract(json, '$.bias') AS bias,
       json_extract(json, '$.confidence') AS confidence,
       json_extract(json, '$.fx_impact') AS fx_impact,
       json_extract(json, '$.correlation_flags') AS correlation_flags
FROM briefs
WHERE id = (SELECT b2.id FROM briefs AS b2
             WHERE b2.kind = 'sector'
             ORDER BY b2.ts DESC, b2.id DESC LIMIT 1);"""

SQL_DIGEST_16 = """SELECT agent, ts, status, detail,
       CAST(1440 * (julianday('now') - julianday(ts)) AS INTEGER) AS age_min
FROM heartbeats
WHERE id = (SELECT h2.id FROM heartbeats AS h2
             WHERE h2.agent = heartbeats.agent
             ORDER BY h2.ts DESC, h2.id DESC LIMIT 1)
ORDER BY agent;"""

SQL_DIGEST_17 = """SELECT 'briefs:' || kind AS produced, COUNT(*) AS n
FROM briefs
WHERE julianday(ts) >= julianday('now', '-1 day')
GROUP BY kind
UNION ALL
SELECT 'dead_letter', COUNT(*)
FROM dead_letter
WHERE julianday(ts) >= julianday('now', '-1 day')
ORDER BY produced;"""

SQL_DIGEST_18 = (
    "SELECT (SELECT value FROM kv WHERE key = 'budget_preset')"
    " AS budget_preset,\n"
    "       (SELECT value FROM kv WHERE key = 'max_llm_calls_per_hour')\n"
    "           AS max_llm_calls_per_hour,\n"
    "       COALESCE((SELECT value FROM kv WHERE key = 'paused'), '0')"
    " AS paused,\n"
    "       COALESCE((SELECT value FROM kv WHERE key = 'depot_killswitch_until'),\n"
    "                '') AS depot_killswitch_until,\n"
    "       COALESCE((SELECT value FROM kv WHERE key = 'llm_calls_used_'\n"
    "                   || strftime('%Y%m%dT%H', 'now')),\n"
    "                (SELECT value FROM kv WHERE key = 'budget_llm_calls_'\n"
    "                   || strftime('%Y%m%d%H', 'now')), '0')\n"
    "           AS llm_calls_used_this_hour,\n"
    "       (SELECT value FROM kv WHERE key = 'scout_last_run')"
    " AS scout_last_run;"
)

#: Ordered recipe blocks this generator consumes (indices into the
#: document's zero-based recipe-fence list, verified to match today):
#: recipes 5/6/9/10 (indices 4/5/8/9) then digest 12-18 (indices 11-17).
RECIPE_KEYS: Final[tuple[str, ...]] = (
    SQL_RECIPE_05,
    SQL_RECIPE_06,
    SQL_RECIPE_09,
    SQL_RECIPE_10,
    SQL_DIGEST_12,
    SQL_DIGEST_13,
    SQL_DIGEST_14,
    SQL_DIGEST_15,
    SQL_DIGEST_16,
    SQL_DIGEST_17,
    SQL_DIGEST_18,
)

#: ```` ```sqlite recipe ```` fence regex — must match the one in
#: tests/test_pull_howto.py so both extract the same blocks.
_DOC_RECIPE = re.compile(r"```sqlite recipe\n(.*?)```", re.DOTALL)


def howto_path() -> Path:
    """Path of the sync-checked doc (docs/pull-howto.md)."""
    return Path(__file__).resolve().parents[1] / "docs" / "pull-howto.md"


def doc_recipe_blocks(document: str) -> list[str]:
    """Strip-extracted ```` ```sqlite recipe ```` blocks, in document order."""
    return [block.strip() for block in _DOC_RECIPE.findall(document)]


# --- fixed interpretation layer (no LLM, no network; S16 Done #2) -------------

#: §4.4 freshness gates (1.5x the agent cadence) in minutes.
CADENCE_GATE_MIN: Final[dict[str, int]] = {
    "market": 45,
    "news": 90,
    "sector": 180,
}

#: Frozen after 2 consecutive missed heartbeats (§4.4 miss-streak; the
#: supervisor's TimerTable constant — mirrored here for the digest's
#: "needs restart" phrasing on ``error`` rows).
ALLOWED_MISSES: Final[int] = 2


def _agent_kind(agent: str) -> str:
    """Map a heartbeat agent to its §5.1 cadence kind: MARK-<SYM> -> market."""
    head = agent.split("-", 1)[0].lower()
    # Heartbeat agents are MARK-<SYMBOL>/NEWS/SECTOR/SCOUT/PROPOSAL/PUSH/
    # SUPERVISOR (§5.1, _beat call sites) — map the market prefix too so
    # the CADENCE_GATE_MIN lookup by kind name hits (§4.4 gates).
    if head == "mark":
        return "market"
    return head


def bias_band(bias: str | None) -> str:
    """Plain-language band for a decimal-string bias inside (-1, 1) (§11).

    Fixed thresholds make four bands: at or below -0.60 is strong bear;
    below -0.20 bear; up to +0.20 neutral; below +0.60 bull; anything
    higher is strong bull. The verbatim string stays primary in the
    card; the band is the plain-language add-on.
    """
    if not bias:
        return "n/a"
    value = _to_decimal(bias)
    if value is None:
        return "n/a"
    if value <= Decimal("-0.60"):
        return "strong bear"
    if value < Decimal("-0.20"):
        return "bear"
    if value <= Decimal("0.20"):
        return "neutral"
    return "bull" if value < Decimal("0.60") else "strong bull"


def agent_health(row: sqlite3.Row | dict, now: datetime) -> str:
    """One agent health sentence from its newest heartbeat (digest 16).

    Rules (runbook wording): ``skipped`` = budget throttled (normal);
    ``error`` (with or without a freeze detail) or a heartbeat older than
    its cadence gate -> "needs restart"; else ok/normal. ``age_min`` is
    the display fact; the staleness check re-derives minutes from the
    verbatim ``ts`` and falls back to ``age_min`` when the stamp is
    unparsable, so the sentence never contradicts the row.
    """
    agent = str(row["agent"])
    status = str(row["status"])
    ts_text = str(row["ts"])
    age_min = int(row["age_min"])
    parsed = _parse_iso(ts_text)
    age_from_ts = (now - parsed).total_seconds() / 60.0 if parsed else float(age_min)
    gate = CADENCE_GATE_MIN.get(_agent_kind(agent))
    if status == "skipped":
        return "throttled (budget ladder) — normal, no action"
    if status == "error" or "frozen" in str(row["detail"] or "").lower():
        return "frozen/miss-streak — needs restart"
    if gate is not None and age_from_ts > gate:
        return f"stale ({age_min} min > {gate} min gate) — needs restart"
    return "ok — heartbeat fresh"


def killswitch_state(until: str | None) -> str:
    """Read-only §8.2 KS sentence from digest 18's deadline column."""
    if not until:
        return "killswitch: off — order-side actions allowed"
    # S20: user-facing deadline rendered local; storage stays UTC
    return (
        f"killswitch: active until {ts_local(until)} — BUY proposals "
        "paused; SELL/HOLD allowed (§8.2)"
    )


def co_presence_note(killswitch_on: bool, crisis_regime: bool) -> str | None:
    """The digest render's non-causal co-presence wording (Done #2)."""
    if killswitch_on and crisis_regime:
        return (
            "note: killswitch and crisis regime are co-present facts — the "
            "digest does not assert causality between them"
        )
    if killswitch_on:
        return "note: killswitch on; regime is not crisis — both facts stand alone"
    if crisis_regime:
        return "note: crisis regime; killswitch is off — both facts stand alone"
    return None


def money_or_na(text: str | None) -> str:
    """Decimal-string passthrough — never re-formatted via float (§11)."""
    return text if text else "n/a"


# --- collect: run the pinned recipe SQL read-only and shape card rows ---------


def _open_ro(db_path: Path) -> sqlite3.Connection:
    """Open the state DB read-only (URI ``?mode=ro``; §5.3; never writes).

    Returns a closed-signal ``None``-free connection; a missing DB raises
    SystemExit via main's message (CLI must not mkdir data/).
    """
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)


def _rows(conn: sqlite3.Connection, sql: str) -> list[dict]:
    return [dict(r) for r in conn.execute(sql).fetchall()]


def _one(conn: sqlite3.Connection, sql: str) -> dict | None:
    row = conn.execute(sql).fetchone()
    return dict(row) if row else None


def _parse_iso(text: str) -> datetime | None:
    """Tolerant ISO parse: returns None on unparsable/empty input."""
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _to_decimal(text: str) -> Decimal | None:
    """Tolerant decimal parse (§11): None on unparsable input."""
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _scout_age_min(scout_last_run: str | None, now: datetime) -> int | None:
    """Minutes since the scout's last deep-dive (kv stamp, runbook §10.5)."""
    if not scout_last_run:
        return None
    try:
        return int((now - datetime.fromisoformat(scout_last_run)).total_seconds() // 60)
    except ValueError:
        return None


def collect(conn: sqlite3.Connection) -> dict:
    """Run the pinned digest SQL (read-only) and shape the card data."""
    now = datetime.now(UTC)
    mode = _one(conn, SQL_DIGEST_18) or {}
    ks_until = (mode.get("depot_killswitch_until") or "").strip()
    killswitch_on = bool(ks_until)
    killswitch_deadline_passed = False
    if killswitch_on:
        parsed = _parse_iso(ks_until)
        killswitch_deadline_passed = parsed is not None and parsed <= now
    market_rows = _rows(conn, SQL_DIGEST_12)
    sector = _one(conn, SQL_DIGEST_15)
    crisis = (
        any(str(r.get("regime") or "").strip().lower() == "crisis" for r in market_rows)
        or str((sector or {}).get("regime") or "").strip().lower() == "crisis"
    )
    return {
        "now": now,
        "mode": mode,
        "killswitch_on": killswitch_on,
        "killswitch_deadline_passed": killswitch_deadline_passed,
        "killswitch_state": killswitch_state(ks_until or None),
        "co_presence": co_presence_note(killswitch_on, crisis),
        "market": market_rows,
        "drift": _rows(conn, SQL_DIGEST_13),
        "news": _rows(conn, SQL_DIGEST_14),
        "sector": sector,
        "proposals_open": _rows(conn, SQL_RECIPE_06),
        "proposal_counts": _rows(conn, SQL_RECIPE_05),
        "depot": _rows(conn, SQL_RECIPE_09),
        "candidates": _rows(conn, SQL_RECIPE_10),
        "heartbeats": [
            {**r, "health": agent_health(r, now)} for r in _rows(conn, SQL_DIGEST_16)
        ],
        "activity": _rows(conn, SQL_DIGEST_17),
        "scout_age_min": _scout_age_min(mode.get("scout_last_run"), now),
    }


# --- render: 7 fixed cards + disclaimer footer (single-file HTML) -------------

#: Grid + card layout on top of the shared BASE_CSS (scripts/styles.py).
#: Kept here because the 7-card two-column layout is the digest page's own
#: shape; everything shared (typography, base cards, tables, badges) comes
#: from the single stylesheet source.
_DIGEST_CSS: str = BASE_CSS + """

.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:1rem}
.full{grid-column:1/-1}
.meta{color:#5a6478;font-size:.85rem;margin-bottom:1rem}
footer{margin-top:1.2rem;font-size:.8rem;color:#5a6478}
"""


#: Stable per-card section markers (HAL's publish step verifies them).
CARD_IDS: Final[tuple[str, ...]] = (
    "card-loop",
    "card-mode",
    "card-market",
    "card-bias-drift",
    "card-news",
    "card-proposals",
    "card-health",
)

#: Baked-in §5.3 disclaimer (reused verbatim from src.schemas).
FOOTER_DISCLAIMER: Final[str] = DISCLAIMER


def _e(value: object) -> str:
    """html escape every payload-derived string (XSS-safe rendering)."""
    return _esc_html(str(value if value is not None else ""))


def _table(headers: list[str], rows: list[list[str]]) -> str:
    """Single escape point for table cells — callers must pass RAW values.

    Pre-escaping in callers double-escapes '&' already turned into '&amp;'
    by that earlier pass (e.g. 'moved: x -&gt; y' → '-&amp;gt;'), which is
    what leaked onto a published digest page. Callers that still pre-escape
    are healed here: a cell that itself contains '&amp;' is unescaped once,
    then escaped exactly once.
    """
    head = "".join(f"<th>{_e(h)}</th>" for h in headers)

    def _cell(c: str) -> str:
        text = str(c)
        if "&amp;" in text or "&lt;" in text or "&gt;" in text:
            text = html.unescape(text)
        return _esc_html(text)

    body = "".join(
        "<tr>" + "".join(f'<td class="wrap">{_cell(c)}</td>' for c in cells) + "</tr>"
        for cells in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _card(card_id: str, title: str, body: str, *, full: bool = False) -> str:
    cls = "card full" if full else "card"
    return f'<section id="{card_id}" class="{cls}"><h2>{_e(title)}</h2>{body}</section>'


def _card_loop(data: dict) -> str:
    beats = {str(r["agent"]): r for r in data["heartbeats"]}
    key_agents = ("NEWS", "SECTOR", "SCOUT", "SUPERVISOR")
    lines = []
    for agent in key_agents:
        row = beats.get(agent)
        if row is None:
            lines.append(f"{agent}: no heartbeat recorded (DB window)")
        else:
            lines.append(f"{agent}: {_e(row['health'])} (ts {_e(ts_local(row['ts']))})")
    need = sum(1 for r in data["heartbeats"] if "needs restart" in r["health"])
    newest = max((str(r["ts"]) for r in data["heartbeats"]), default="-")
    newest_disp = ts_local(newest) if newest != "-" else "-"
    verdict = (
        f'<p id="loop-alive">loop evidence: {need} agent(s) need restart; '
        f"newest heartbeat ts {_e(newest_disp)}</p>"
    )
    ul = "".join(f"<li>{line}</li>" for line in lines)
    return f"<ul>{ul}</ul>{verdict}"


def _card_mode(data: dict) -> str:
    mode = data["mode"]
    usage = str(mode.get("llm_calls_used_this_hour") or "0")
    cap = str(mode.get("max_llm_calls_per_hour") or "?")
    paused = "paused" if str(mode.get("paused")) == "1" else "running"
    scout = mode.get("scout_last_run") or "-"
    scout_age = data.get("scout_age_min")
    scout_note = "" if scout_age is None else f" ({scout_age} min ago)"
    ks = data["killswitch_state"]
    if data["killswitch_deadline_passed"]:
        ks += " — deadline passed; supervisor should clear it on next cycle"
    preset = _e(mode.get("budget_preset") or "(unset)")
    co = (
        f"<p class='warn'>{_e(data['co_presence'])}</p>"
        if data.get("co_presence")
        else ""
    )
    return (
        f"<p>mode: {paused}; budget_preset: {preset}</p>"
        f"<p>LLM budget this hour: {usage}/{cap} calls (UTC hour)</p>"
        f"<p>scout_last_run: {scout}{_e(scout_note)}</p>"
        f"<p class='{'bad' if data['killswitch_on'] else 'quiet'}'>{_e(ks)}</p>" + co
    )


def _card_market(data: dict) -> str:
    if not data["market"]:
        return "<p class='quiet'>no market briefs yet</p>"
    headers = ["symbol", "ts", "age_min", "regime", "direction", "bias", "band", "conf"]
    rows = []
    for r in data["market"]:
        bias = r.get("bias")
        rows.append(
            [
                _e(r["symbol"]),
                _e(r["ts"]),
                str(r["age_min"]),
                _e(r.get("regime")),
                _e(r.get("direction")),
                _e(bias),
                _e(bias_band(str(bias) if bias is not None else None)),
                _e(r.get("confidence") or "n/a"),
            ]
        )
    return _table(headers, rows)


def _card_bias_drift(data: dict) -> str:
    if not data["drift"]:
        return "<p class='quiet'>no market briefs inside the 24 h window</p>"
    headers = ["symbol", "briefs_24h", "first", "last", "drift"]
    # raw values — _table escapes each cell exactly once (double-escaping
    # any pre-escaped caller is how 'moved: x -&amp;gt; y' reached the page)
    rows = [
        [
            str(r["symbol"]),
            str(r["briefs_24h"]),
            str(r["first_bias"]),
            str(r["last_bias"]),
            str(r["drift"]),
        ]
        for r in data["drift"]
    ]
    return _table(headers, rows)


def _card_news(data: dict) -> str:
    if not data["news"]:
        return "<p class='quiet'>no news briefs yet</p>"
    out: list[str] = []
    for r in data["news"]:
        if str(r.get("class")) == "drought":
            out.append(
                f"<p class='quiet' id='news-drought'>"
                f"{_e(ts_local(r['ts']))} — quiet news: "
                "no usable signal (valid §4.2 drought state, not an outage)</p>"
            )
        else:
            affected = _e(r.get("affected") or "n/a")
            direction = _e(r.get("direction") or "n/a")
            confidence = _e(r.get("confidence") or "n/a")
            sources = r.get("n_sources") or 0
            out.append(
                f"<p>{_e(ts_local(r['ts']))} — {_e(r.get('headline'))} | affected: "
                f"{affected} | direction: {direction} | confidence: "
                f"{confidence} | sources: {sources}</p>"
            )
    return "".join(out)


def _card_proposals(data: dict) -> str:
    counts = (
        ", ".join(f"{_e(r['status'])}: {_e(r['n'])}" for r in data["proposal_counts"])
        or "none"
    )
    body = [f"<p>lifecycle counts — {counts} (§8)</p>"]
    if data["proposals_open"]:
        headers = [
            "id",
            "ts",
            "symbol",
            "action",
            "entry",
            "stop",
            "t1",
            "t2",
            "horizon",
            "size",
            "conf",
        ]
        rows = [
            [
                str(r["id"]),
                _e(r["ts"]),
                _e(r["symbol"]),
                _e(r["action"]),
                _e(r.get("entry_zone") or "-"),
                _e(r.get("stop") or "-"),
                _e(r.get("target_1") or "-"),
                _e(r.get("target_2") or "-"),
                _e(r.get("horizon") or "-"),
                _e(r.get("size_hint") or "-"),
                _e(r.get("confidence") or "-"),
            ]
            for r in data["proposals_open"]
        ]
        body.append(_table(headers, rows))
    else:
        body.append("<p class='quiet'>no open proposals</p>")
    depot = {r["key"]: r["value"] for r in data["depot"]}
    if data["depot"]:
        body.append(
            "<p class='quiet'>depot (§7.2, computed "
            f"{_e(depot.get('computed_at') or '—')}):"
            " currency "
            f"{_e(depot.get('currency'))}, as_of {_e(depot.get('as_of'))}"
            + (
                f", total_equity {money_or_na(depot.get('total_equity'))} "
                f"{_e(depot.get('currency'))}"
                if "total_equity" in depot
                else " (totals withheld — offline marks incomplete; §11)"
            )
            + f", stale={_e(depot.get('stale'))}, symbols="
            f"{_e(depot.get('symbol_count'))}</p>"
        )
    if data["candidates"]:
        headers = ["id", "ts", "symbol", "company", "momentum", "news_score", "status"]
        rows = [
            [
                str(r["id"]),
                _e(r["ts"]),
                _e(r["symbol"]),
                _e(r.get("company")),
                _e(r.get("momentum")),
                _e(r.get("news_score")),
                _e(r.get("status")),
            ]
            for r in data["candidates"]
        ]
        body.append("<p>candidates (§4.5, research-only):</p>")
        body.append(_table(headers, rows))
    return "".join(body)


def _card_health(data: dict) -> str:
    if not data["heartbeats"]:
        return "<p class='quiet'>no heartbeats recorded</p>"
    headers = ["agent", "ts", "age_min", "status", "detail", "health"]
    rows = [
        [
            _e(r["agent"]),
            _e(r["ts"]),
            str(r["age_min"]),
            _e(r["status"]),
            _e(r.get("detail") or "-"),
            _e(r["health"]),
        ]
        for r in data["heartbeats"]
    ]
    if data.get("activity"):
        acts = ", ".join(f"{r['produced']}: {r['n']}" for r in data["activity"])
        rows_intro = (
            f"<p>24 h production — {_e(acts)} (dead_letter ≥ 1 → look, §10)</p>"
        )
    else:
        rows_intro = "<p class='quiet'>no production in the trailing 24 h</p>"
    return rows_intro + _table(headers, rows)


def render_html(data: dict) -> str:
    """Single-file HTML: inline CSS, 7 fixed cards, disclaimer footer."""
    now = data["now"]
    cards = (
        _card("card-loop", "Loop alive — process evidence", _card_loop(data)),
        _card("card-mode", "Mode + LLM budget (digest 18)", _card_mode(data)),
        _card("card-market", "Market panel (digest 12)", _card_market(data)),
        _card(
            "card-bias-drift", "Bias drift, 24 h (digest 13)", _card_bias_drift(data)
        ),
        _card("card-news", "News incl. drought (digest 14)", _card_news(data)),
        _card(
            "card-proposals",
            "Proposals / depot / candidates " "(recipes 5, 6, 9, 10)",
            _card_proposals(data),
            full=True,
        ),
        _card(
            "card-health", "Health + 24 h counts (digest 16, 17)", _card_health(data)
        ),
    )
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<title>SemiFin digest</title><style>" + _DIGEST_CSS + "</style></head><body>"
        # S17b: the published page must never miss the back-to-hub pill
        # (same markup + BASE_CSS rule the proposal page bakes in)
        '<a class="back-btn" href="index.html">← Back to Hub</a>'
        "<h1>SemiFin digest</h1>"
        f"<p class='meta'>generated {ts_local(now)} — "
        "all timestamps local (Europe/Berlin), storage stays UTC (S20)"
        "</p>"
        f"<main class='grid'>{''.join(cards)}</main>"
        "<footer id='digest-footer'>Proposals are proposals — never trades; the "
        f"user alone executes (§5.3, §8.2). {_e(FOOTER_DISCLAIMER)}</footer>"
        "</body></html>"
    )


# --- CLI ----------------------------------------------------------------------


def default_out() -> Path:
    """Default output: OUTSIDE the workspace (§9) — the system temp dir."""
    return Path(tempfile.gettempdir()) / "semifin-digest.html"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="digest_html.py",
        description="Render the digest HTML from the state DB (read-only, "
        "docs/pull-howto.md digest runlist; §12 S16). Display-only: no LLM, "
        "no network, no DB writes (mode=ro).",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="state DB path (default: src.db default_path)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help=f"output HTML path (default: {default_out()})",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the digest SQL read-only and write the HTML; exit 0 on success."""
    args = build_parser().parse_args(argv)
    db_path = Path(args.db) if args.db else _default_db()
    out_path = args.out if args.out else default_out()
    if not db_path.exists():
        print(f"no state DB at {db_path} — run the supervisor first", file=sys.stderr)
        return 1
    conn = _open_ro(db_path)
    try:
        conn.row_factory = sqlite3.Row
        data = collect(conn)
    finally:
        conn.close()
    html_text = render_html(data)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(html_text, encoding="utf-8")
    print(f"digest written: {out_path} (read-only source: {db_path})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
