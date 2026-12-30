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
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Final

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.styles import escape_html as _esc_html
from scripts.styles import page_shell
from src.ccy import ccy_of, signed
from src.display_time import to_local, ts_local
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


# --- render: approved plain-language card page (single-file HTML) -------------

#: Digest-specific stylesheet (approved plain-language design, session file
#: ``digest-2026-12-26.html``, user-confirmed 2026-12-29). Stays separate
#: from BASE_CSS so the proposal explainer page keeps its look; the page
#: SHELL (doctype, back-to-hub pill) still comes from scripts.styles.
_DIGEST_CSS: str = """
:root {
  --bg: #f4f6f8; --card: #ffffff; --ink: #1c2733; --muted: #61707d;
  --green: #1a7f4b; --green-bg: #e6f4ec; --red: #b3261e; --red-bg: #fbeae9;
  --amber: #9a6b00; --amber-bg: #fdf3d7; --blue: #1a5276; --blue-bg: #e8f0f7;
  --line: #dde4ea; --accent: #1a5276; --soft: #e8f0f7;
}
* { box-sizing: border-box; }
body { margin: 0; padding: 24px 16px 48px; background: var(--bg);
       font-family: -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
       color: var(--ink); line-height: 1.5; }
h1 { margin: 0 0 4px; font-size: 26px; }
.sub { color: var(--muted); font-size: 14px; margin-bottom: 20px; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 10px;
        padding: 18px 20px; margin-bottom: 16px; }
.card h2 { margin: 0 0 10px; font-size: 17px; display: flex;
          align-items: center; gap: 8px; }
.big { font-size: 34px; font-weight: 700; margin: 4px 0; }
.unit { font-size: 18px; color: var(--muted); font-weight: 400; }
.muted { color: var(--muted); font-size: 13.5px; }
table { width: 100%; border-collapse: collapse; font-size: 14px; }
th { text-align: left; color: var(--muted); font-weight: 600; font-size: 12.5px;
     text-transform: uppercase; letter-spacing: .03em; padding: 6px 8px;
     border-bottom: 1px solid var(--line); }
td { padding: 7px 8px; border-bottom: 1px solid #eef2f5; }
tr:last-child td { border-bottom: none; }
.pill { display: inline-block; padding: 2px 10px; border-radius: 999px;
        font-size: 12.5px; font-weight: 600; }
.ok    { background: var(--green-bg); color: var(--green); }
.warn  { background: var(--amber-bg); color: var(--amber); }
.bad   { background: var(--red-bg);  color: var(--red); }
.info  { background: var(--blue-bg); color: var(--blue); }
.up    { color: var(--green); font-weight: 600; }
.down  { color: var(--red); font-weight: 600; }
.numbers { display: flex; flex-wrap: wrap; gap: 12px; margin-top: 10px; }
.num { flex: 1 1 160px; background: #f8fafc; border: 1px solid var(--line);
       border-radius: 8px; padding: 12px 14px; }
.num .label { font-size: 12.5px; color: var(--muted); }
.num .val { font-size: 20px; font-weight: 700; margin-top: 2px; }
.news-item { padding: 10px 0; border-bottom: 1px solid #eef2f5; }
.news-item:last-child { border-bottom: none; }
.news-item .when { color: var(--muted); font-size: 12.5px; }
footer { color: var(--muted); font-size: 12.5px; text-align: center; margin-top: 24px; }
/** page_shell layout: center the approved design's wrap column */
.back-btn { display: inline-flex; align-items: center; gap: 0.4rem;
            margin: 0 0 8px; padding: 0.45rem 0.9rem; background: var(--card);
            border: 1px solid var(--line); border-radius: 8px;
            color: var(--accent); text-decoration: none; font-size: 0.85rem;
            font-weight: 600; }
.back-btn:hover { background: var(--soft); }
main { max-width: 860px; margin: 0 auto; padding: 0; }
"""


#: Stable per-card section markers (NORI's publish step verifies them).
#: The 2026-12-29 plain-language restyle adds the depot + sector cards the
#: approved design shows (money, sector weather); existing ids keep their
#: names so older publish-side checks never break on a rename.
CARD_IDS: Final[tuple[str, ...]] = (
    "card-loop",
    "card-mode",
    "card-depot",
    "card-market",
    "card-bias-drift",
    "card-news",
    "card-sector",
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


def body_table(headers: list[str], rows: list[list[str]]) -> str:
    """A rich-HTML table for the plain-language cards: headers escape
    once, cells pass through VERBATIM (callers embed pills/b spans and
    escape every payload-derived fragment themselves)."""
    head = "".join(f"<th>{_e(h)}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>" for cells in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _card(card_id: str, title: str, body: str, *, full: bool = False) -> str:
    """One section card; ``full`` is a legacy tw-column-grid hook (unused)."""
    cls = "card full" if full else "card"
    return f'<section id="{card_id}" class="{cls}"><h2>{_e(title)}</h2>{body}</section>'


def _pill(kind: str, text: str, **attrs: str) -> str:
    """A ``.pill``span (ok/warn/bad/info); attrs join as extra attributes."""
    extra = "".join(f' {k}="{_e(v)}"' for k, v in attrs.items())
    return f'<span class="pill {kind}"{extra}>{_e(text)}</span>'


def mood_word(value: Decimal | None) -> str:
    """Plain-language mood label next to a -1..1 score (approved design:
    "mildly/slightly/hard bullish·bearish", 0 = neutral). Same thresholds
    as :func:`bias_band` — one scale, the band's plain words."""
    if value is None:
        return "n/a"
    if value <= Decimal("-0.60"):
        return "strong bear"
    if value < Decimal("-0.20"):
        return "bearish"
    if value <= Decimal("0.20"):
        return "neutral"
    if value < Decimal("0.60"):
        return "bullish"
    return "bull"


def mood_arrow(value: Decimal | None) -> str:
    """Direction glyph: ↑ for positive scores, ↓ negative, — zero/unknown."""
    if value is None:
        return "—"
    if value > Decimal("0"):
        return "↑"
    if value < Decimal("0"):
        return "↓"
    return "—"


def trend_word(first_bias: str | None, last_bias: str | None) -> str:
    """Plain-language 24 h drift word from digest 13's two verbatim ends."""
    a, b = _to_decimal(first_bias or ""), _to_decimal(last_bias or "")
    if a is None or b is None:
        return "n/a"
    delta = b - a
    if delta > Decimal("0.10"):
        return "warming up"
    if delta < Decimal("-0.10"):
        return "cooling down"
    return "steady"


def news_dot(direction: str | None) -> str:
    """🟢/⚪/🔻 dot before a headline (approved design)."""
    d = (direction or "").strip().lower()
    if d == "bullish":
        return "🟢"
    if d == "bearish":
        return "🔻"
    return "⚪"


def _fmt_money(value: object) -> str:
    """Thousand-grouped display copy derived from a decimal-string (§11:
    storage/SQL stays verbatim; grouping happens only at render, via
    Decimal — never float)."""
    d = value if isinstance(value, Decimal) else _to_decimal(str(value or ""))
    if d is None:
        return "n/a"
    return f"{d:,.2f}"


def _pct(value: object, base: object) -> str:
    """Percentage of ``value`` vs ``base`` as display copy (Decimal-only;
    '—' when either side is unparsable or base is zero)."""
    v = _to_decimal(str(value or ""))
    b = _to_decimal(str(base or ""))
    if v is None or b is None or b == 0:
        return "—"
    return f"{((v - b) / b * Decimal(100)):+.1f}%"


def _short_ts(ts: str | None) -> str:
    """``dd Mon, HH:MM`` display copy: local clock (S20), storage UTC."""
    local = ts_local(ts) if ts else ""
    if not local or local == (ts or ""):
        return ts or "-"
    loc_dt = to_local(ts)
    if loc_dt is None:
        return local
    return loc_dt.strftime("%d %b, %H:%M")


# --- card renderers (approved plain-language design; SQL stays pinned) -------


def _card_loop(data: dict) -> str:
    need = sum(1 for r in data["heartbeats"] if "needs restart" in r["health"])
    stale_names = sorted(
        str(r["agent"]) for r in data["heartbeats"] if "needs restart" in r["health"]
    )
    newest = max((str(r["ts"]) for r in data["heartbeats"]), default="-")
    newest_disp = ts_local(newest) if newest != "-" else "-"
    if need == 0:
        verdict = _pill("ok", "YES — alive and working", id="loop-alive")
    elif need <= 1:
        verdict = _pill("warn", f"RUNNING, {need} agent needs a look", id="loop-alive")
    else:
        verdict = _pill("bad", f"RUNNING, {need} agents need a look", id="loop-alive")
    mode = data["mode"]
    usage = str(mode.get("llm_calls_used_this_hour") or "0")
    cap = str(mode.get("max_llm_calls_per_hour") or "?")
    fresh = [r for r in data["heartbeats"] if "needs restart" not in r["health"]]
    if fresh:
        newest_age = min(int(r["age_min"]) for r in fresh)
        cadence_txt = (
            "Its agents wrote their newest brief "
            + str(newest_age)
            + " minutes before this snapshot."
        )
    else:
        cadence_txt = "No fresh agent briefs in the DB window."
    detail = (
        "The supervising loop is up"
        f" (service <b>semifin</b>). {cadence_txt} "
        f"Budget used this hour: {usage} of {cap} AI calls. "
        f"Newest agent report: {newest_disp}."
    )
    if stale_names:
        detail += f" Needs a look: {', '.join(stale_names)}."
    return f"<p>{verdict}</p><p class='muted'>{detail}</p>"


def _card_mode(data: dict) -> str:
    beats = {str(r["agent"]): r for r in data["heartbeats"]}
    key_agents = ("NEWS", "SECTOR", "SCOUT", "SUPERVISOR")
    lines = []
    for agent in key_agents:
        row = beats.get(agent)
        if row is None:
            lines.append(f"{agent}: no heartbeat recorded (DB window)")
        else:
            line = f"{agent}: {_e(row['health'])} (ts {_e(ts_local(row['ts']))})"
            detail = str(row.get("detail") or "").strip()
            if detail:
                line += f" — {_e(detail)}"
            lines.append(line)
    ul = "".join(f"<li>{line}</li>" for line in lines)
    paused = "paused" if str(data["mode"].get("paused")) == "1" else "running"
    preset = _e(data["mode"].get("budget_preset") or "(unset)")
    parts = [
        f"<p>mode: {paused}; budget_preset: {preset}; scout_last_run: "
        f"{_e(data['mode'].get('scout_last_run') or '-')}</p><ul>{ul}</ul>"
    ]
    ks = data["killswitch_state"]
    if data["killswitch_deadline_passed"]:
        ks += " — deadline passed; supervisor should clear it on next cycle"
    parts.append(f"<p class='muted'>{_e(ks)}</p>")
    note = data.get("co_presence")
    if note:
        parts.append(f"<p class='warn'>{_e(note)}</p>")
    return "".join(parts)


def _card_market(data: dict) -> str:
    if not data["market"]:
        return "<p class='quiet'>no market briefs yet</p>"

    drift_by_symbol = {str(r["symbol"]): r for r in data["drift"]}
    out = [
        "<p class='muted'>Score runs from -1 (bearish) to +1 (bullish)."
        " 0 means neutral.</p>"
    ]
    rows = []
    for r in data["market"]:
        symbol = str(r["symbol"])
        bias_raw = str(r.get("bias")) if r.get("bias") is not None else None
        bias = _to_decimal(bias_raw) if bias_raw else None
        first = drift_by_symbol.get(symbol)
        first_bias = str(first["first_bias"]) if first else None
        last_bias = str(first["last_bias"]) if first else None
        trend = trend_word(first_bias, last_bias) if first else "n/a"
        updown = "up" if (bias or Decimal(0)) > 0 else "down"
        band = mood_word(bias)
        rows.append(
            [
                f"<b>{symbol}</b>",
                f"<span class='{updown if bias else ''}'>{bias_raw or 'n/a'}"
                f" {mood_arrow(bias)}</span> {band}",
                f"{first_bias or 'n/a'}"
                + (f" {mood_word(_to_decimal(first_bias))}" if first_bias else ""),
                (
                    "<span class='"
                    + (
                        "up"
                        if trend == "warming up"
                        else "down" if trend == "cooling down" else "muted"
                    )
                    + "'>"
                    + trend
                    + "</span>"
                    if first
                    else "n/a"
                ),
            ]
        )
    out.append(body_table(["Stock", "Now", "24 hours ago", "Trend"], rows))
    return "".join(out)


def _card_bias_drift(data: dict) -> str:
    beats = {str(r["agent"]): r for r in data["heartbeats"]}
    lines = []
    for agent in sorted(beats):
        row = beats[agent]
        line = f"{agent}: {_e(row['health'])} (ts {_e(ts_local(row['ts']))})"
        detail = str(row.get("detail") or "").strip()
        if detail:
            line += f" — {_e(detail)}"
        lines.append(line)
    if not lines:
        return "<p class='quiet'>no heartbeats in the DB window</p>"
    ul = "".join(f"<li>{line}</li>" for line in lines)
    return f"<ul>{ul}</ul>"


def _card_news(data: dict) -> str:
    if not data["news"]:
        return "<p class='quiet'>no news briefs in the window (a drought is "
        "a valid quiet state, not an outage)</p>"
    out: list[str] = []
    for r in data["news"]:
        ts = _short_ts(str(r["ts"]))
        headline = _e(r.get("headline") or "—")
        if str(r.get("class")) == "drought":
            out.append(
                f"<div class='news-item' id='news-drought'><div>⚪ <b>{ts}</b>"
                " — quiet news: no usable signal (valid, not an outage — "
                "sources came back empty)</div></div>"
            )
        else:
            affected = str(r.get("affected") or "").strip()
            affected_words = affected if affected and affected != "n/a" else ""
            direction = str(r.get("direction") or "info").strip().lower() or "info"
            dot = news_dot(direction)
            pill_kind = {"bullish": "ok", "bearish": "bad"}.get(direction, "info")
            pill_text = f"{direction} · {affected_words}".strip(" ·")
            out.append(
                f"<div class='news-item'><div>{dot} <b>{ts}</b> — {headline} "
                f"🞄 <span class='pill {pill_kind}'>{_e(pill_text)}</span></div></div>"
            )
    return "".join(out)


def _card_sector(data: dict) -> str:
    s = data.get("sector")
    if not s:
        return "<p class='quiet'>no sector brief in the DB window yet</p>"
    scope = str(s.get("scope") or "—")
    regime = str(s.get("regime") or "—")
    bias_raw = str(s.get("bias")) if s.get("bias") is not None else None
    stance = str(s.get("stance") or "—")
    regime_pill = {
        "crisis": _pill("bad", "crisis regime"),
        "normal": _pill("ok", "calm regime"),
        "recovery": _pill("ok", "recovery regime"),
    }.get(regime.lower(), _pill("info", f"{regime} regime"))
    bias_val = _to_decimal(bias_raw) if bias_raw else None
    bias_word = mood_word(bias_val)
    stance_pill = _pill(
        "info", "overall stance: " + stance + ", score " + (bias_raw or "n/a")
    )
    head = "<p>" + _e(scope) + " — " + regime_pill + " " + stance_pill
    plain: list[str] = []
    corr = str(s.get("correlation_flags") or "").strip()
    if corr and corr.lower() not in ("none", "[]"):
        plain.append(
            "<li>The stocks in this sector are <b>moving in sync</b> right "
            "now — spreading money across them adds less protection "
            f"than usual (flags: {_e(corr)}).</li>"
        )
    if bias_val is not None:
        plain.append(
            f"<li>Overall sector mood is <b>{_e(bias_word)}</b> "
            f"(score {_e(bias_raw or 'n/a')} on the -1..+1 scale).</li>"
        )
    fx = str(s.get("fx_impact") or "").strip()
    if fx and fx.lower() not in ("{}", "none", "[]"):
        plain.append("<li>Currency picture: " + _e(fx) + "</li>")
    if not plain:
        plain.append("<li>No notable stress flags in the latest brief.</li>")
    return (
        head
        + "<p style='margin:6px 0 4px'>In plain words:</p>"
        + "<ul style='margin:4px 0 8px; padding-left:20px'>"
        + "".join(plain)
        + "</ul>"
    )


def _card_proposals(data: dict) -> str:
    heading = _card_proposals_heading(data)
    return heading + _card_proposals_body(data)


def _card_proposals_heading(data: dict) -> str:
    counts = {str(r["status"]): int(r["n"]) for r in data["proposal_counts"]}
    superseded = counts.get("superseded", 0) + counts.get("expired", 0)
    open_rows = list(data["proposals_open"])
    tail = "s" if len(open_rows) != 1 else ""
    return (
        "🎯 Waiting for your decision"
        + (
            f" ({len(open_rows)} open proposal{tail})"
            if open_rows
            else " (nothing open)"
        )
        + (f" — {superseded} superseded/expired" if superseded else "")
    )


def _card_proposals_body(data: dict) -> str:
    counts = {str(r["status"]): int(r["n"]) for r in data["proposal_counts"]}
    superseded = counts.get("superseded", 0) + counts.get("expired", 0)
    open_rows = list(data["proposals_open"])
    if not open_rows:
        empty_note = (
            str(superseded)
            + " older proposal"
            + ("s were" if superseded != 1 else " was")
            + " superseded (replaced by newer conclusions or auto-expired)."
            if superseded
            else "No proposals in the window yet."
        )
        return (
            "<p class='quiet'>nothing open right now</p>"
            f"<p class='muted'>{empty_note}</p>"
        )
    tail = "s" if len(open_rows) != 1 else ""
    count_line = (
        "<p class='sub2'>"
        + str(len(open_rows))
        + " open proposal"
        + tail
        + (f" · {superseded} superseded/expired" if superseded else "")
        + "</p>"
    )
    rows = []
    for r in open_rows:
        row_ccy = ccy_of(str(r["symbol"]))
        entry = _to_decimal(str(r.get("entry_zone") or "")) or Decimal(0)
        stop = _to_decimal(str(r.get("stop") or ""))
        t1 = _to_decimal(str(r.get("target_1") or ""))
        t2 = _to_decimal(str(r.get("target_2") or ""))
        conf = _to_decimal(str(r.get("confidence") or ""))
        conf_pill = (
            _pill("info", f"confidence {int(conf * Decimal(100))}%")
            if conf is not None
            else ""
        )
        act = str(r["action"]) or "—"
        act_pill = {"BUY": "ok", "SELL": "bad"}.get(act.upper(), "info")

        def _lvl(raw: object, _ccy: str = row_ccy) -> str:
            """2-dp signed level (€45.40) — proposals store venue-cast
            full precision, the digest shows readable copy (§11: display
            quantization only; SQL/JSON stay verbatim)."""
            signed_raw = signed(raw or "-", _ccy)
            d = _to_decimal(str(raw or "")) if raw else None
            if d is None:
                return signed_raw
            step = Decimal("0.01")
            q = format(d.quantize(step, ROUND_HALF_UP), "f").rstrip("0").rstrip(".")
            if _ccy == "EUR":
                return f"€{q}"
            glyph = {"CHF": "CHF", "USD": "$"}.get(_ccy, _ccy)
            return f"{glyph} {q}"

        rows.append(
            [
                f"<b>{_e(r['symbol'])} — {act}</b> {act_pill}",
                f"Entry zone <b>≈ {_lvl(r.get('entry_zone'))}</b>",
                f"Stop loss (sell if it falls here) <span class='down'>"
                f"<b>{_lvl(r.get('stop'))}</b>"
                + (f" ({_pct(stop, entry)})" if stop else "")
                + "</span>",
                f"First target (take profit) <span class='up'>"
                f"<b>{_lvl(r.get('target_1'))}</b>"
                + (f" ({_pct(t1, entry)})" if t1 else "")
                + "</span>",
                f"Second target <span class='up'>"
                f"<b>{_lvl(r.get('target_2'))}</b>"
                + (f" ({_pct(t2, entry)})" if t2 else "")
                + "</span>",
                f"Suggested size ≈ {_e(r.get('size_hint') or '-')} · "
                f"horizon '{_e(r.get('horizon') or '-')}' {conf_pill}",
                f"created {_e(_short_ts(str(r['ts'])))}",
            ]
        )
    body = (
        count_line
        + body_table(["What", "Detail"], rows)
        + (
            "<p class='muted'>Nothing is executed automatically — the system "
            "never trades; you decide and trade at your broker, then update "
            "<code>config/depot.yaml</code>.</p>"
        )
    )
    return body


def _card_depot(data: dict) -> str:
    depot = {str(r["key"]): str(r["value"]) for r in data["depot"]}
    if not depot:
        return (
            "<p class='quiet'>no depot snapshot yet — it appears after the "
            "supervisor's next proposal cycle</p>"
        )
    ccy = depot.get("currency") or "EUR"
    total = depot.get("total_equity")
    cash_only = depot.get("cash_in_base") if not total else None
    headline_value = total or cash_only
    body_parts: list[str] = []
    if headline_value:
        body_parts.append(
            "<div class='big'>"
            + signed(_fmt_money(headline_value), ccy)
            + "&nbsp;<span class='unit'>total</span></div>"
        )
    else:
        body_parts.append(
            "<p class='quiet'>Account value is <b>withheld</b>, not "
            "approximated: some leg could not be priced from the offline "
            "candle stores (§11). Per-symbol facts below stay available."
            "</p>"
        )
    if depot.get("stale") == "1":
        body_parts.append(
            "<p class='muted'>⚠️ Depot data is older than its freshness "
            f"window (as_of <b>{_e(depot.get('as_of') or '—')}</b>) — "
            "update <code>config/depot.yaml</code> after your trades.</p>"
        )
    tiles: list[str] = []
    base_key = f"cash_{ccy}" if f"cash_{ccy}" in depot else None
    base_cash = depot.get("cash_in_base") or (depot.get(base_key) if base_key else None)
    if base_cash:
        tiles.append(
            "<div class='num'><div class='label'>Cash available</div>"
            "<div class='val'>" + signed(_fmt_money(base_cash), ccy) + "</div></div>"
        )
    # §7.2d EUR-only cash display: foreign-currency cash legs are settled
    # into EUR at the offline §7 rate — no bare CHF/USD sums on user pages.
    value_keys = [k for k in depot if k.startswith("value_")]
    for k in sorted(value_keys):
        sym = k[len("value_") :]
        mark_ts = str(depot.get(f"mark_ts_{sym}") or "")
        qty = str(depot.get(f"qty_{sym}") or "")
        avg = str(depot.get(f"avg_{sym}") or "")
        sub = ", ".join(
            chunk
            for chunk in (
                f"{qty} shares" if qty else "",
                f"avg {signed(avg, ccy_of(sym))}" if avg else "",
                f"priced {mark_ts[:10]}" if mark_ts else "",
            )
            if chunk
        )
        tiles.append(
            f"<div class='num'><div class='label'>{_e(sym)}</div>"
            f"<div class='val'>{signed(_fmt_money(depot[k]), ccy)}</div>"
            + (f"<div class='label'>{sub}</div>" if sub else "")
            + "</div>"
        )
    if not value_keys and depot.get("symbol_count") == "0":
        body_parts.append(
            "<p class='muted'>No holdings at the moment — the account is "
            "all cash right now.</p>"
        )
    if tiles:
        body_parts.append(f"<div class='numbers'>{''.join(tiles)}</div>")
    if depot.get("ledger_newer_rows") not in (None, "", "0"):
        body_parts.append(
            "<p class='muted'>The holdings ledger has entries newer than the "
            "yaml anchor — the ledger wins for those symbols (§7.2).</p>"
        )
    body_parts.append(
        f"<p class='muted' style='margin:10px 0 0'>Depot data as of "
        f"<b>{_e(depot.get('as_of') or '—')}</b>. Bought or sold something? "
        "Edit <code>config/depot.yaml</code> on mini (or record a ledger "
        "row) and the next cycle re-reads it.</p>"
    )
    return "".join(body_parts)


def _card_health(data: dict) -> str:
    if not data["heartbeats"]:
        return "<p class='quiet'>no heartbeats recorded</p>"
    acts = {str(r["produced"]): int(r["n"]) for r in data.get("activity") or []}
    briefs_sum = sum(n for k, n in acts.items() if k.startswith("briefs:"))
    dead = acts.get("dead_letter", 0)
    rows = []
    ks = data["killswitch_state"]
    if data["killswitch_deadline_passed"]:
        ks += " — deadline passed; supervisor should clear it on next cycle"
    ks_kind = "warn" if data["killswitch_on"] else "ok"
    ks_text = (
        "ACTIVE until " + str(ks.split("until ", 1)[-1].split(" —")[0])
        if data["killswitch_on"]
        else "off"
    )
    rows.append(
        [
            "<b>Kill-switch</b>",
            _pill(ks_kind, ks_text),
            "<span class='muted'>When active, BUY-class order-like actions are "
            "paused as a precaution; the system keeps watching and analyzing."
            "</span>",
        ]
    )
    frozen = [
        str(r["agent"]) for r in data["heartbeats"] if "needs restart" in r["health"]
    ]
    if frozen:
        frozen_cell = _pill("bad", "STALLED") + " " + _e(", ".join(frozen))
    else:
        frozen_cell = _pill("ok", "all agents fresh")
    rows.append(
        [
            "<b>Agent health</b>",
            frozen_cell,
            "<span class='muted'>Two empty/failed results in a row freeze an "
            "agent until the next successful run — that is the designed "
            "safety brake, not a crash.</span>",
        ]
    )
    prod_cell = (
        _pill(
            "ok",
            f"{acts.get('briefs:market', 0)} + "
            f"{acts.get('briefs:news', 0)} + {acts.get('briefs:sector', 0)}"
            " briefs",
        )
        if acts
        else _pill("info", "quiet")
    )
    rows.append(
        [
            "<b>Daily production</b>",
            prod_cell,
            "<span class='muted'>market / news / sector briefs written in the "
            "last 24h"
            + (
                f". {dead} rejected draft"
                + ("" if dead == 1 else "s")
                + " parked as dead letters (schema rejects, no data lost)."
                if dead
                else "."
            )
            + f" Total {briefs_sum} briefs.</span>",
        ]
    )
    return body_table(["Brake", "State", "What it means"], rows)


def render_html(data: dict) -> str:
    """Single-file HTML: the approved plain-language card page (8 cards)."""
    now = data["now"]
    market_first = next(iter(data["market"]), None)
    symbols_desc = (
        str(market_first["symbol"]) + f" and {len(data['market']) - 1} more"
        if len(data["market"]) > 1
        else (str(market_first["symbol"]) if market_first else "the watchlist")
    )
    cards = (
        _card("card-loop", "❤️ Is the system running?", _card_loop(data)),
        _card("card-mode", "Mode details (digest 18)", _card_mode(data)),
        _card("card-depot", "💰 Your depot", _card_depot(data)),
        _card(
            "card-market",
            "🌡️ Watchlist mood (last 24 hours)",
            _card_market(data),
        ),
        _card("card-bias-drift", "Agent freshness (digest 16)", _card_bias_drift(data)),
        _card("card-news", "📰 News highlights", _card_news(data)),
        _card("card-sector", "🏭 Sector weather", _card_sector(data)),
        _card(
            "card-proposals",
            "🎯 Waiting for your decision",
            _card_proposals_body(data),
        ),
        _card("card-health", "🛡️ Safety brakes & health check", _card_health(data)),
    )
    body = "\n".join(cards)
    snapshot_local = ts_local(now.isoformat(timespec="seconds"))
    shell = page_shell(
        "SemiFin digest",
        # approved header: emoji h1 + sub line; back-btn comes from page_shell
        "<h1>📈 SemiFin Digest</h1><div class='sub'>"
        + _e(weekday_date(now))
        + " · snapshot taken "
        + _e(snapshot_local)
        + " · live data from the SemiFin state database</div>"
        + body
        + "<footer id='digest-footer'>⚠️ Everything here is <b>information "
        "generated by an automated research assistant — not financial "
        "advice</b>. Proposals are proposals — never trades; you decide "
        "and trade at your own broker at your own risk.<br>Source: "
        f"read-only pull of the SemiFin state database (watchlist leading "
        f"with {symbols_desc}) · generated "
        f"{_e(snapshot_local)}. "
        f"{_e(FOOTER_DISCLAIMER)}</footer>",
        css=_DIGEST_CSS,
    )
    # approved file starts lowercase "<!doctype html>" (test-pinned); the
    # shared shell emits uppercase — swap the casing on the digest page only
    return shell.replace("<!DOCTYPE html>", "<!doctype html>", 1)


def weekday_date(now: datetime) -> str:
    """``Saturday, 26 December 2026`` display copy (approved header)."""
    return now.strftime("%A, %d %B %Y")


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
