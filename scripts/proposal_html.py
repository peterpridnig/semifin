#!/usr/bin/env python3
"""Proposal markdown → standalone HTML explainer page (Stage F [S17]).

One rendered proposal markdown file (``results/proposals/YYYY-MM-DD-
<SYMBOL>.md``, written by S09/S13) becomes a beautified, self-contained
explainer page: proposal facts at the top, clearly-labelled arithmetic
derivations built **only from the proposal's own numbers**, and the verbatim
proposal markdown preserved inside a collapsed ``<details>`` section as the
durable primary record. A baked-in disclaimer footer closes the page.

Publishing (S17 flow, v2 + S17b revision 2026-12-28): NORI publishes the
page under the stable pub filename :func:`pub_name`
(``Semifin-proposal-<date>T<hhmm>-<SYMBOL>.html``; date-only ts ⇒ no
stamp), per day + time + symbol — regenerate at the same minute ⇒ the
same name ⇒ overwrite stays idempotent and old links stay live. The
proposal record itself moves to the hub; e-mail carries the **full
proposal** (untruncated markdown in the body, the published link
trailing) instead of link-only (v2 envelope in ``scripts/openpaw_send.py``;
on publish failure NORI mails the full markdown alone — the user must
never depend on the link). The rendered page bakes a back-to-hub
navigation pill (``page_shell(back_to_hub=True)``) so the published page
never strands the reader.

Deterministic derivation boundary (§8/§12): every shown formula is assembled
from the markdown's own numbers (levels, size_hint, score) with
:mod:`decimal` arithmetic — never recomputed from market data — and each
table carries a "derived from the proposal's own numbers" label. No LLM
call, no network, no decision; a missing number renders "n/a" and its
descendants drop out (label + "n/a — the proposal states no …" note).
``confidence`` is a percentage conversion of the proposal's own value only.

Usage::

    .venv/bin/python scripts/proposal_html.py results/proposals/2026-12-25-IFX.DE.md
    .venv/bin/python scripts/proposal_html.py --row-id 3           # DB read, mode=ro
    .venv/bin/python scripts/proposal_html.py --file a.md --out /tmp/p.html

Output default ``<tempdir>/Semifin-proposal-<date>-<SYMBOL>.html`` (the
stable pub name), ``--out`` override. DB reads open the state DB
``sqlite3 'file:...?mode=ro'`` URI-style — read-only, never created (see
scripts/supervisor.py `_open_ro`). Timestamps render verbatim (CET
conversion is S20's job, not this file's).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import tempfile
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.styles import escape_html, page_shell
from src.ccy import signed
from src.db import default_path
from src.display_time import ts_local
from src.proposal_render import quote_ccy as _quote_ccy_of


def quote_ccy(symbol: str) -> str:
    """Venue quote of ``symbol`` (re-exported heuristic; §7.2d)."""
    return _quote_ccy_of(symbol)


try:  # S22 anatomy: store-backed; any defect ⇒ section omitted (page safe)
    from scripts import proposal_anatomy

    _anatomy_data = proposal_anatomy.anatomy_data
    _anatomy_html = proposal_anatomy.anatomy_section_html
except ImportError:  # pragma: no cover — keeps the explainer self-contained
    _anatomy_data = None
    _anatomy_html = None

try:  # §7.2d anatomy display conversion — sanctioned offline §7 rate source
    from scripts.trade import _offline_rates as _offline_rates_fn
except Exception:  # pragma: no cover — trade.py unavailable ⇒ venue currency
    _offline_rates_fn = None


def _offline_rates() -> dict[str, Decimal] | None:
    """Safely read the offline §11/§7 rate map (never fetch, never invent)."""
    if _offline_rates_fn is None:
        return None
    try:
        return _offline_rates_fn()
    except Exception:
        return None


def _read_text(path: Path) -> str | None:
    """File read or None (OSError-safe — the explainer must stay reachable)."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


__all__ = [
    "DATA_LABEL",
    "SECTION_MARKERS",
    "ParsedProposal",
    "derive_metrics",
    "parse_proposal_markdown",
    "proposal_pub_name",
    "pub_name",
    "render_html",
]

REPO_ROOT = Path(__file__).resolve().parents[1]
if _env_root := os.environ.get("SEMIFIN_REPO_ROOT"):  # test/CLI isolation hook
    REPO_ROOT = Path(_env_root)

# §8.2 — the exact gate-section header the S08/S09 renderer writes (`render`
# in src/proposal_render.py); verbatim text, used by publish verification.
GATE_SECTION_HEADER = "Depot & risk"

#: Stable section markers for publish verification: NORI's publish check (and
#: the §12 [S17] done-verification) greps a published page for these strings
#: and accepts the page only when every marker is present once. Each is a
#: hidden (empty, data-attribute) element rendered unconditionally — page
#: layout never changes, machine verification stays deterministic.
SECTION_MARKERS: dict[str, str] = {
    "proposal-facts": '<div data-semifin-marker="proposal-facts"></div>',
    "derivations": '<div data-semifin-marker="derivations"></div>',
    "disclaimer": '<div data-semifin-marker="disclaimer"></div>',
    "verbatim-proposal": '<div data-semifin-marker="verbatim-proposal"></div>',
}

#: Fixed §12 wording every derivation table is introduced with.
#: Fixed §12 wording every derivation table is introduced with (plain ASCII:
#: the constant is also grepped verbatim by publish verification).
DATA_LABEL = "derived from the proposal's own numbers - nothing recomputed"

# §12 [S17] subject format for the link mail (envelope contract, exact).
SUBJECT_TEMPLATE = "SemiFin proposal {symbol} ready · {date}"

# --- markdown shaping ----------------------------------------------------------

#: Proposal-specific stylesheet — the user-approved plain-language explainer
#: design (session reference ``proposal-2026-12-25-IFX.DE.html``, user
#: request 2026-12-28: "polish and beautify your output so it looks closer
#: to" that page). Same palette family as the approved digest design
#: (S16b) so hub pages read as one system; the page SHELL (doctype,
#: back-to-hub pill) still comes from scripts.styles.
_PROPOSAL_CSS: str = """
:root {
  --bg: #f4f6f8; --card: #ffffff; --ink: #1c2733; --muted: #61707d;
  --green: #1a7f4b; --green-bg: #e6f4ec; --red: #b3261e; --red-bg: #fbeae9;
  --amber: #9a6b00; --amber-bg: #fdf3d7; --blue: #1a5276; --blue-bg: #e8f0f7;
  --line: #dde4ea; --soft: #eef4fb; --accent: #1a5276;
}
* { box-sizing: border-box; }
body { margin: 0; padding: 24px 16px 48px; background: var(--bg);
       font-family: -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
       color: var(--ink); line-height: 1.5; }
h1 { margin: 0 0 4px; font-size: 26px; }
h2 { margin: 0.2rem 0 10px; font-size: 17px; }
.sub { color: var(--muted); font-size: 14px; margin-bottom: 20px; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 10px;
        padding: 18px 20px; margin-bottom: 16px; }
.card h2 { margin: 0 0 10px; font-size: 17px; }
.big { font-size: 30px; font-weight: 700; margin: 4px 0; }
.unit { font-size: 16px; color: var(--muted); font-weight: 400; }
.muted { color: var(--muted); font-size: 13.5px; }
table { width: 100%; border-collapse: collapse; font-size: 14px; }
th { text-align: left; color: var(--muted); font-weight: 600; font-size: 12.5px;
     text-transform: uppercase; letter-spacing: .03em; padding: 6px 8px;
     border-bottom: 1px solid var(--line); }
td { padding: 7px 8px; border-bottom: 1px solid #eef2f5; vertical-align: top; }
tr:last-child td { border-bottom: none; }
.pill { display: inline-block; padding: 2px 10px; border-radius: 999px;
        font-size: 12.5px; font-weight: 600; white-space: nowrap; }
.ok { background: var(--green-bg); color: var(--green); }
.warn { background: var(--amber-bg); color: var(--amber); }
.bad { background: var(--red-bg); color: var(--red); }
.info { background: var(--blue-bg); color: var(--blue); }
.up { color: var(--green); font-weight: 700; }
.down { color: var(--red); font-weight: 700; }
.numbers { display: flex; flex-wrap: wrap; gap: 12px; margin-top: 10px; }
.num { flex: 1 1 150px; background: #f8fafc; border: 1px solid var(--line);
       border-radius: 8px; padding: 12px 14px; }
.num .label { font-size: 12.5px; color: var(--muted); }
.num .val { font-size: 20px; font-weight: 700; margin-top: 2px; }
.num .val.small { font-size: 14px; font-weight: 600; }
.ladder { list-style: none; margin: 12px 0 0; padding: 0; }
.ladder li { display: flex; align-items: baseline; gap: 10px;
             padding: 9px 12px; margin: 6px 0; border-radius: 8px; font-size: 14.5px; }
.ladder .price { font-size: 18px; font-weight: 700; min-width: 78px; }
.ladder .tag { font-size: 12px; color: var(--muted); margin-left: auto;
               white-space: nowrap; }
.t1 { background: var(--green-bg); } .t1 .price { color: var(--green); }
.t2 { background: #eef8f2; } .t2 .price { color: var(--green); }
.en { background: var(--blue-bg); } .en .price { color: var(--blue); }
.st { background: var(--red-bg); } .st .price { color: var(--red); }
details {
  border: 1px solid var(--line); border-radius: 10px;
  background: var(--card); margin: 0.8rem 0;
}
summary {
  cursor: pointer; padding: 0.7rem 1.1rem; font-weight: 600;
  list-style-position: outside;
}
details[open] > .details-body { padding: 0.4rem 1.1rem 1rem; }
code { font-size: 0.92em; background: var(--soft); border-radius: 4px;
       padding: 0.1em 0.35em; overflow-wrap: anywhere; }
footer { color: var(--muted); font-size: 12.5px; text-align: center;
         margin-top: 24px; }
footer p { margin: 0.35rem 0; }
/** page_shell layout: center the approved design's wrap column */
.back-btn { display: inline-flex; align-items: center; gap: 0.4rem;
            margin: 0 0 8px; padding: 0.45rem 0.9rem; background: var(--card);
            border: 1px solid var(--line); border-radius: 8px;
            color: var(--accent); text-decoration: none; font-size: 0.85rem;
            font-weight: 600; }
.back-btn:hover { background: var(--soft); }
main { max-width: 860px; margin: 0 auto; padding: 0; }
.anatomy-chart svg { display: block; width: 100%; height: auto; }
.anatomy-legend { list-style: none; display: flex; flex-wrap: wrap; gap: 14px;
                  padding: 0; margin: 10px 0 4px; font-size: 12.5px;
                  color: var(--muted); }
.anatomy-legend .swatch { display: inline-block; width: 18px; height: 3px;
                          border-radius: 2px; vertical-align: middle;
                          margin-right: 6px; }
td.mark { text-align: center; font-size: 15px; }
"""

_ID_LINE_RE = re.compile(r"PROPOSAL-ID:\s*(\S+)", re.MULTILINE)
_SYMBOL_LINE_RE = re.compile(r"#\s*Proposal\s+(\S+)\s+—\s+(?P<ts>\S+)")
_TABLE_ROW_RE = re.compile(r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*$")
_GATE_ROW_RE = re.compile(
    r"^\s*-\s*(?P<rule>[A-Z]+[0-9KSb]*)\s+\[(?P<rule_action>[a-z A-Z]+)\]\s+"
    r"\((?P<ok>[a-zA-Z]+)\)\s+(?P<msg>.*)$"
)
_ACTION_LINE_RE = re.compile(
    r"\*\*Action:\*\*\s*(?P<action>\S+)\s*·\s*score\s*(?P<score>\S+)"
    r"\s*·\s*confidence\s*(?P<conf>\S+)"
)


# §11 money-strict coercion (mirrors src.risk.parse_level): float/bool/NaN
# never become a number inside the derivation chain.
def _dec(value: object) -> Decimal | None:
    if isinstance(value, (bool, float)):
        return None
    if isinstance(value, (str, int, Decimal)):
        text = str(value).strip()
        try:
            d = Decimal(text)
        except InvalidOperation:
            # §11 storage is bare decimal, but display copy in the
            # rendered markdown carries currency signs (€45.39, "$ 41.45",
            # "CHF 16.69") — strip sign/thousands forms before giving up.
            stripped = _dec_unsign(text)
            if stripped is None:
                return None
            try:
                d = Decimal(stripped)
            except InvalidOperation:
                return None
        if d.is_finite():
            return d
    return None


_DEC_UNSIGN_RE = re.compile(r"^(?P<sign>[-+])?\s*(?:€|\$|CHF|EUR|USD)\s?(?P<amt>.+)$")


def _dec_unsign(text: str) -> str | None:
    """Bare decimal string out of a currency-signed amount, else None."""
    m = _DEC_UNSIGN_RE.match(text)
    if m is None:
        return None
    amount = m.group("amt").replace(",", "").replace("\u00a0", "").strip()
    return f"{m.group('sign') or ''}{amount}" if amount else None


def _canonical_level_keys(levels: dict[str, str]) -> dict[str, str]:
    """Map SELL display keys (exit_zone/floor/upside_N) to canonical names.

    The markdown renderer (src.proposal_render) labels a SELL's levels
    exit_zone/floor/upside_i so the page reads as an exit, not a BUY
    ladder; this parser accepts both spellings and always yields the
    canonical BUY-shaped keys the derivation chain consumes. Numbered
    display keys win over canonical ones when both appear (same rule as
    src.decision._canonical_levels); nothing is invented — a key only
    renamed when actually supplied.
    """
    aliases = {"exit_zone": "entry_zone", "floor": "stop"}
    out: dict[str, str] = {}
    for key, value in levels.items():
        m = re.fullmatch(r"upside_(\d+)", key)
        canonical = f"target_{m.group(1)}" if m is not None else aliases.get(key, key)
        if canonical not in out:
            out[canonical] = value
    return out


def _md_table(md: str, header: str) -> list[tuple[str, str]]:
    """Rows of the markdown table whose header's first cell is ``header``."""
    rows: list[tuple[str, str]] = []
    lines = md.splitlines()
    for i, line in enumerate(lines):
        if not line.strip().lower().startswith(f"| {header.lower()}"):
            continue
        for row in lines[i + 2 :]:  # skip the | --- | separator line
            m = _TABLE_ROW_RE.match(row.strip())
            if m is None:
                break
            rows.append((m.group(1), m.group(2)))
        break
    return rows


def _between(md: str, start: str, *ends: str) -> str:
    """Text after the ``## <start>`` heading line and before an ``end`` heading."""
    lines = md.splitlines()
    out: list[str] = []
    in_section = False
    for line in lines:
        head = line.strip().lstrip("#").strip()
        if not in_section and head == start:
            in_section = True
            continue
        if in_section:
            if line.startswith("#") or any(e and line.strip() == e for e in ends):
                break
            out.append(line)
    return "\n".join(out)


# --- parsed proposal -------------------------------------------------------------


class ParsedProposal:
    """The parsed markdown view one explainer page is built from."""

    def __init__(self, md: str) -> None:
        self.md = md
        head = _SYMBOL_LINE_RE.search(md)
        self.symbol: str = head.group(1) if head else "?"
        self.created_ts: str = head.group("ts") if head else ""
        # §7.2d: venue quote of the level figures (suffix heuristic, same
        # rule the trade CLI and the markdown renderer apply)
        self.quote_ccy: str = quote_ccy(self.symbol)
        m = _ID_LINE_RE.search(md)
        self.proposal_id: str = m.group(1) if m else ""
        m = _ACTION_LINE_RE.search(md)
        self.action: str = m.group("action") if m else "?"
        self.score: str = m.group("score") if m else ""
        self.confidence: str = m.group("conf") if m else ""
        levels = dict(_md_table(md, "level"))
        # S21-style canonicalization: SELL pages spell the same keys
        # exit_zone/floor/upside_N (display relabel); BUY keeps
        # entry_zone/stop/target_N. Internally everything is canonical —
        # arithmetic below never branches on the display spelling.
        levels = _canonical_level_keys(levels)
        self.entry_zone: str = levels.get("entry_zone", "")
        self.stop: str = levels.get("stop", "")
        self.targets: list[str] = sorted(
            (v for k, v in levels.items() if re.fullmatch(r"target_\d+", k)),
            key=lambda v: 0,  # order fix below: keep the level-table order
        )
        # level-table order (targets may have arbitrary numeric suffixes)
        self.targets = [v for k, v in levels.items() if re.fullmatch(r"target_\d+", k)]
        if not self.targets:  # fallback: the DB-shaped target_1/target_2 cols
            self.targets = [v for k, v in levels.items() if k.startswith("target")]
        self.size_hint: str = levels.get("size_hint", "")
        self.briefs: list[tuple[str, str]] = _brief_rows(md)
        self.gates: list[dict[str, str]] = _gate_rows(_between(md, GATE_SECTION_HEADER))
        self.risks: list[str] = [
            line.strip("- ").strip()
            for line in _between(md, "Risks", "Citations").splitlines()
            if line.strip().startswith("- ")
        ]
        self.citations: list[str] = [
            line.strip("- ").strip()
            for line in _between(md, "Citations", "Risks").splitlines()
            if line.strip().startswith("- ")
        ]
        self.rationale: str = _between(md, "Rationale", GATE_SECTION_HEADER).strip()


def _brief_rows(md: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    in_briefs = False
    for line in _between(md, "Briefs", "Risks").splitlines():
        stripped = line.strip()
        if stripped.startswith("- **"):
            label = stripped[4:].split("**", 1)[0]
            # "- **label** (ts): rest" — walk the real markers instead of a
            # fixed-width slice (the width shifted when a wrapped line
            # merged: labels/parens are variable, never hard-code offsets)
            after_label = stripped[4 + len(label) + 2 :]  # past the closing "**"
            if after_label.startswith("("):
                after_label = after_label[1:]
            _ts, sep, rest = after_label.partition(")")
            value = rest.strip(" :") if sep else after_label
            out.append((label, value))
            in_briefs = True
        elif in_briefs and stripped.startswith("  ") and out:
            out[-1] = (out[-1][0], out[-1][1] + " " + stripped)
    return out


def _gate_rows(section: str) -> list[dict[str, str]]:
    gates: list[dict[str, str]] = []
    for line in section.splitlines():
        m = _GATE_ROW_RE.match(line)
        if m:
            gates.append(
                {
                    "rule": m.group("rule"),
                    "rule_action": m.group("rule_action"),
                    "ok": "ok" if m.group("ok") == "ok" else "flag",
                    "message": m.group("msg").strip(),
                }
            )
    return gates


# --- §12 derivations (proposal-internal arithmetic only) -------------------------


def derive_metrics(
    action: str,
    symbol: str,
    entry: object,
    stop: object,
    targets: list[object],
    size_hint: object,
    confidence: object,
) -> dict[str, object]:
    """§12 [S17] derivation table — every input comes from the proposal itself.

    Arithmetic in :mod:`decimal` only (§11): float never enters; each output
    is a decimal-str or ``None`` (the consumer renders "n/a" then). Order:
    per-share quantity → risk capital → reward capital → reward-to-risk
    (targets in level-table order). No market data, no external input.

    Size semantics differ per action (§8.1): a BUY's size_hint is a
    capital budget (per-share qty = floor(size / entry)); a SELL's
    size_hint already IS the share count (whole-position exit), so it is
    taken literally.
    """
    d_entry, d_stop = _dec(entry), _dec(stop)
    sizes = [_dec(t) for t in targets or []]
    d_size = _dec(size_hint)
    d_conf = _dec(confidence)
    per_share: Decimal | None = None
    if d_size is not None and action.strip().upper() != "SELL":
        if d_entry is not None and d_entry > 0:
            per_share = (d_size / d_entry).to_integral_value(rounding=ROUND_DOWN)
    elif d_size is not None and d_size > 0:  # SELL: shares, not capital
        per_share = d_size
    qty: Decimal | None = per_share if per_share is not None and per_share > 0 else None
    risk_unit: Decimal | None = (
        d_entry - d_stop if d_entry is not None and d_stop is not None else None
    )
    risk_capital: Decimal | None = (
        qty * risk_unit
        if qty is not None and risk_unit is not None and risk_unit > 0
        else None
    )
    reward_units = [t - d_entry for t in sizes if t is not None] if d_entry else []
    reward_capital = [
        u * qty if (u > 0 and qty is not None) else None for u in reward_units
    ]
    rr: list[Decimal] = []
    if risk_unit is not None and risk_unit > 0 and d_entry is not None:
        for t in sizes:
            if t is None or t <= d_entry:
                continue
            rr.append((t - d_entry) / risk_unit)
    rr_one: Decimal | None = rr[0] if rr else None
    conf_note: str | None = None
    conf_pct: str | None = None
    if d_conf is not None and Decimal("0") <= d_conf <= Decimal("1"):
        conf_pct = f"{(d_conf * 100).quantize(Decimal('0.01'), ROUND_HALF_UP)}%"
    elif d_conf is not None:
        conf_note = "stated value, not a 0-1 ratio per the proposal schema"
    return {
        "action": action,
        "symbol": symbol,
        "quote_ccy": quote_ccy(symbol),
        "per_share_qty": Decimal(per_share) if per_share is not None else None,
        "qty": qty,
        "risk_unit": risk_unit,
        "risk_capital": risk_capital,
        "reward_capital": reward_capital,
        "rr_one": rr_one,
        "entry": d_entry,
        "stop": d_stop,
        "targets_dec": [t for t in sizes if t is not None],
        "confidence_pct": conf_pct,
        "confidence_note": conf_note,
    }


def _fmt(value: object, ndigits: int = 2) -> str:
    d = _dec(value)
    if d is None:
        return "n/a"
    return format(d.quantize(Decimal(1).scaleb(-ndigits), ROUND_HALF_UP), "f")


def fmt2s(value: object, ccy: str) -> str:
    """2-dp level figure with its currency sign (€48.68 / CHF 16.69).

    n/a stays bare; unparsable levels never get a currency attached
    (§7.2d — signs attach to money, not to placeholders)."""
    d = _dec(value)
    if d is None:
        return _fmt(value)
    return (
        signed(_fmt(value), ccy).replace(" ", "\u00a0")  # €48.6750 quantized already
        if ccy.upper() != "EUR"
        else f"€{_fmt(value)}"
    )


def _qty(value: object) -> str:
    d = _dec(value)
    return "n/a" if d is None else format(d, "f")


def fmt2(value: object) -> str:
    """Shared decimal quantization (proposal render, ladder percentages)."""
    return _fmt(value)


# --- HTML rendering --------------------------------------------------------------


def _anatomy_card_html(p: ParsedProposal) -> str | None:
    """Anatomy section (S22): candles + proposal levels, or ``None``.

    Levels come from the proposal markdown only; bars come from the
    per-symbol candle store via :mod:`scripts.proposal_anatomy`. Any miss
    ⇒ ``None`` — the page renders exactly as before.
    """
    if _anatomy_data is None or _anatomy_html is None:
        return None
    if p.action not in ("BUY", "SELL"):  # HOLD carries no levels to place
        return None
    try:  # candles dir is a local read; keep it inside the same try
        dir_ = Path(default_candles_dir())
        data = _anatomy_data(
            p.symbol,
            p.entry_zone or None,
            p.stop or None,
            [t for t in p.targets if t],
            dir_,
            action=p.action,
        )
        rates = _offline_rates()
    except Exception:
        return None
    return _anatomy_html(data, rates)


def default_candles_dir() -> str:
    """Repo candle-store directory (``data/candles``)."""
    return str(REPO_ROOT / "data" / "candles")


def render_html(md: str, css: str = _PROPOSAL_CSS) -> str:
    """One rendered proposal markdown → the full standalone HTML document.

    Layout: the user-approved plain-language explainer design (reference
    ``proposal-2026-12-25-IFX.DE.html``) — explainer header, one-line
    summary card, price ladder, WHY card, derivations, safety checks,
    risks, the collapsible verbatim record and the baked-in footer. Every
    publish marker, gate badge and derivation string keeps its exact shape
    (S17/S17b contract); only presentation changes.
    """
    p = ParsedProposal(md)
    date = (ts_local(p.created_ts) or p.created_ts or "?").strip() or "?"
    parts: list[str] = []

    parts.append('<div class="kicker">SemiFin proposal explainer</div>')
    parts.append(
        f'<h1><span class="badge">{escape_html(p.action)}</span> '
        f'{escape_html(p.symbol)} <span class="mono">· {escape_html(date)}'
        "</span></h1>"
    )
    parts.append(SECTION_MARKERS["proposal-facts"])
    parts.append(
        "<p><strong>Action:</strong>"
        f' {escape_html(p.action)} · score <span class="mono">'
        f"{escape_html(p.score or 'n/a')}</span> · confidence"
        f" <span class=\"mono\">{escape_html(p.confidence or 'n/a')}</span></p>"
    )
    parts.append(f'<h2>Rationale</h2><p>{escape_html(p.rationale or "—")}</p>')
    parts.append(_levels_table_html(p))
    parts.append(_gate_card_html(p))
    parts.append(_briefs_html(p))
    parts.append(_risks_citations_html(p))
    parts.append(SECTION_MARKERS["derivations"])
    parts.append(_derivations_html(p))
    anatomy = _anatomy_card_html(p)  # S22: None ⇒ omitted silently
    if anatomy:
        parts.append(anatomy)
    parts.append('<h2 id="verbatim-proposal">Verbatim proposal (durable record)</h2>')
    parts.append(SECTION_MARKERS["verbatim-proposal"])
    parts.append(_verbatim_details_html(md))
    parts.append(SECTION_MARKERS["disclaimer"])
    parts.append(_footer_html())
    body = "\n".join(parts)
    title = f"Proposal {p.symbol} · {p.action} · {date}"
    return page_shell(title, body, css=css)


def _verbatim_details_html(md: str) -> str:
    """Collapsible <details> carrying the verbatim proposal (durable record)."""
    verbatim = escape_html(md.strip())
    return (
        "<details>\n"
        "<summary>Show the verbatim proposal markdown"
        " (the durable primary record)</summary>\n"
        '<div class="details-body"><pre style="white-space:pre-wrap">'
        f"{verbatim}</pre></div>\n"
        "</details>"
    )


def _footer_html() -> str:
    """Baked-in disclaimer footer (§12 [S17]; marker rides inside it)."""
    return (
        "<footer>"
        "<p><strong>Proposal only — not executed by the system."
        " Not financial advice.</strong></p>"
        "<p>Page generated as a read-only explainer of the proposal markdown;"
        " derivation tables show clearly-labelled arithmetic on the"
        " proposal's own numbers only — nothing recomputed, no market data,"
        " no advice. The collapsible verbatim section above is the durable"
        " record; this page is a convenience view.</p></footer>"
    )


def _pct_change(entry: Decimal | None, level: Decimal | None) -> str:
    """Signed % of ``level`` vs entry ("+14.3%" / "-5.0%"), or "n/a"."""
    if entry is None or level is None or entry <= 0:
        return "n/a"
    pct = (level - entry) / entry * 100
    sign = "+" if pct >= 0 else "-"
    body = format(abs(pct).quantize(Decimal("0.01"), ROUND_HALF_UP), "f")
    return f"{sign}{body}%"


def _levels_table_html(p: ParsedProposal) -> str:
    is_sell = p.action == "SELL"
    rows: list[tuple[str, str]] = []
    if p.entry_zone:
        rows.append(
            ("exit_zone" if is_sell else "entry_zone", fmt2s(p.entry_zone, p.quote_ccy))
        )
    if p.stop:
        rows.append(("floor" if is_sell else "stop", fmt2s(p.stop, p.quote_ccy)))
    if p.targets:
        rows.extend(
            (f"upside_{i}" if is_sell else f"target_{i}", fmt2s(t, p.quote_ccy))
            for i, t in enumerate(p.targets, start=1)
        )
    if p.size_hint:
        rows.append(("size_hint", p.size_hint))
    if not rows:
        return (
            '<div class="card"><h2>Levels</h2><p><em>No levels — deterministic'
            " floor (§6.3), nothing invented.</em></p></div>"
        )
    ladder = ladder_html(p)
    # §7.2d: the per-share figures are venue-quote money — say which; the
    # EUR cash side lives in the sizing/derivations notes, never a foreign
    # bare sum.
    if p.quote_ccy == "EUR":
        ccy_note = "<p>Figures are EUR (account currency, §7.2d).</p>"
    else:
        ccy_note = (
            f"<p>Per-share figures are the <b>{escape_html(p.quote_ccy)}</b> "
            "venue quote — the EUR cash paid is converted at the offline "
            "§7 rate (§7.2d); the account balance itself is EUR.</p>"
        )
    if is_sell:
        ccy_note += (
            "<p><em>SELL reading: “exit_zone” is the suggested exit fill "
            "zone (nearest brief level); “floor” is the worse-case sensible "
            "fill (-5% below it); “upside_1/2” are resistances above - only "
            "reached if the downside call proves wrong.</em></p>"
        )
    trs = "\n".join(
        f'<tr><th>{escape_html(k)}</th><td class="mono">{escape_html(v)}</td></tr>'
        for k, v in rows
    )
    return (
        '<div class="card"><h2>📍 The price map — where to get in, where to'
        " get out</h2>"
        + ladder
        + ccy_note
        + f"<table><thead><tr><th>level</th><th>value</th></tr></thead>"
        f"<tbody>{trs}</tbody></table></div>"
    )


def ladder_html(p: ParsedProposal) -> str:
    """The price ladder (approved design): targets, entry, stop — one row each.

    Order mirrors the reference (targets high→low, then entry, then stop);
    rows appear only when the proposal carries the level. Percentages are
    arithmetic on the proposal's own levels (labelled in the derivations
    card). With no levels at all the ladder is simply absent.
    """
    d = derive_metrics(
        p.action,
        p.symbol,
        p.entry_zone or None,
        p.stop or None,
        [t for t in p.targets if t],
        p.size_hint or None,
        p.confidence or None,
    )
    entry = d["entry"]
    is_sell = p.action == "SELL"
    li: list[str] = []
    targets = d["targets_dec"]
    for i, t in enumerate(targets, start=1):
        cls = "t1" if i == 1 else "t2"
        label = f"Upside {i}" if is_sell else f"Target {i}"
        tag = (
            "resistance above — reached only if the downside call is wrong"
            if is_sell
            else "take profit here"
        )
        li.append(
            f'<li class="{cls}"><span class="price">{fmt2s(t, d["quote_ccy"])}</span>'
            f" 🎯 {label}"
            + (
                f'<span class="tag">{_pct_change(entry, t)} vs exit_zone'
                f" · {tag}</span></li>"
                if is_sell
                else f'<span class="tag">{_pct_change(entry, t)} vs entry'
                f" · {tag}</span></li>"
            )
        )
    if entry is not None:
        tag = "" if d["quote_ccy"] == "EUR" else " venue quote"
        if is_sell:
            li.append(
                f'<li class="en"><span class="price">'
                f'{fmt2s(entry, d["quote_ccy"])}</span>'
                " 🔻 Exit zone"
                '<span class="tag">sell "around here" — not one exact price'
                f"{tag}</span></li>"
            )
        else:
            li.append(
                f'<li class="en"><span class="price">'
                f'{fmt2s(entry, d["quote_ccy"])}</span>'
                " 🟦 Entry zone"
                '<span class="tag">buy "around here" — not one exact price'
                f"{tag}</span></li>"
            )
    if d["stop"] is not None:
        if is_sell:
            li.append(
                f'<li class="st"><span class="price">'
                f"{fmt2s(d['stop'], d['quote_ccy'])}</span> ⬇ Floor"
                f'<span class="tag">{_pct_change(entry, d["stop"])}'
                " · worse-case sensible fill</span></li>"
            )
        else:
            li.append(
                f'<li class="st"><span class="price">'
                f"{fmt2s(d['stop'], d['quote_ccy'])}</span> 🛑 Stop loss"
                f'<span class="tag">{_pct_change(entry, d["stop"])}'
                " · exit and accept a small loss</span></li>"
            )
    return f'<ul class="ladder">{"".join(li)}</ul>' if li else ""


def _gate_card_html(p: ParsedProposal) -> str:
    rows = "".join(
        "<tr><td><b>"
        f"{escape_html(g['rule'])}</b> "
        f'<span class="pill {"ok" if g["ok"] == "ok" else "warn"}">'
        f'{escape_html(g["ok"] if g["ok"] == "ok" else "flag")}</span></td>'
        f"<td>{escape_html(g['rule_action'])} ({escape_html(g['ok'])})"
        f"</td><td>{escape_html(g['message'])}</td></tr>"
        for g in p.gates
    )
    return (
        '<div class="card"><h2>Depot &amp; risk</h2>'
        + (
            f"<table><thead><tr><th>rule</th><th>action</th><th>"
            f"message</th></tr></thead><tbody>{rows}</tbody></table>"
            if rows
            else "<p><em>No gate rows parsed in the proposal markdown.</em></p>"
        )
        + "</div>"
    )


def _briefs_html(p: ParsedProposal) -> str:
    if not p.briefs:
        return '<div class="card"><h2>Briefs</h2><p><em>none in payload</em></p></div>'
    items = "".join(
        f'<div class="num"><div class="label">{escape_html(k)}</div>'
        f'<div class="val small">{escape_html(v)}</div></div>'
        for k, v in p.briefs
    )
    return (
        '<div class="card"><h2>Briefs</h2>' f'<div class="numbers">{items}</div></div>'
    )


def _risks_citations_html(p: ParsedProposal) -> str:
    risks = p.risks or ["none"]
    out = [
        '<div class="card"><h2>Known weak spots in this proposal</h2><ul>'
        + "".join(f"<li>{escape_html(r)}</li>" for r in risks)
        + "</ul></div>"
    ]
    if p.citations:
        out.append(
            '<div class="card"><h2>Citations</h2><ul>'
            + "".join(f"<li>{escape_html(c)}</li>" for c in p.citations)
            + "</ul></div>"
        )
    return "\n".join(out)


def _avg_cost_of(p: ParsedProposal) -> Decimal | None:
    """Avg cost from the §8.1 SELL rationale sentence: "…: 36 @ avg $ 57.47".

    The rationale is the proposal's own sizing statement (§8.2) — parsed,
    never recomputed; None when absent or unparsable (card then renders
    n/a for the cost rows).
    """
    m = re.search(r"@ avg\s*(?:€|\$|CHF)?\s*([0-9][0-9,]*(?:\.[0-9]+)?)", p.rationale)
    return _dec(m.group(1)) if m else None


def _exit_derivations_html(p: ParsedProposal, d: dict[str, object], qccy: str) -> str:
    """Derivation card for SELL: exit arithmetic, not BUY risk arithmetic.

    Every input is the proposal's own (§12): qty = size_hint, exit zone =
    entry_zone, avg cost from the §8.1 rationale sentence. Proceeds and
    the cost-vs-exit delta are the only arithmetic added; BUY-style risk
    capital / reward-to-risk rows are dropped (they describe BUY risk,
    not exit risk).
    """
    qty = d.get("qty")
    exit_zone = d.get("entry")
    avg = _avg_cost_of(p)
    proceeds: Decimal | None = (
        qty * exit_zone
        if isinstance(qty, Decimal) and isinstance(exit_zone, Decimal)
        else None
    )
    per_share_delta: Decimal | None = (
        exit_zone - avg
        if isinstance(exit_zone, Decimal) and isinstance(avg, Decimal)
        else None
    )
    pct_delta: str | None = (
        _pct_change(avg, exit_zone)
        if isinstance(avg, Decimal) and isinstance(exit_zone, Decimal)
        else None
    )
    cards: list[tuple[str, str]] = [
        (
            "Position size (shares held, exited whole per §8.1)",
            _qty(qty),
        ),
        (
            "Avg cost of the held lot",
            "n/a" if avg is None else fmt2s(avg, qccy),
        ),
        (
            "Exit zone",
            "n/a" if exit_zone is None else fmt2s(exit_zone, qccy),
        ),
        (
            "Proceeds at the exit zone",
            "n/a" if proceeds is None else fmt2s(proceeds, qccy),
        ),
        (
            "Cost vs exit zone (per share)",
            "n/a" if per_share_delta is None else fmt2s(per_share_delta, qccy),
        ),
        (
            "Cost vs exit zone (%)",
            pct_delta or "n/a",
        ),
        (
            "Confidence as % of the proposal's own value",
            str(d.get("confidence_pct") or "n/a"),
        ),
    ]
    num_cards = [
        '<div class="num"><div class="label">'
        f'{escape_html(label)}</div><div class="val">'
        f"{escape_html(val)}</div></div>"
        for label, val in cards
    ]
    label_html = '<p><span class="pill info">' + escape_html(DATA_LABEL) + "</span></p>"
    ccy_clause = (
        "money in the venue quote"
        if qccy == "EUR"
        else f"money in the {escape_html(qccy)} venue quote"
    )
    return (
        '<div class="card"><h2>Derivations</h2>'
        f"{label_html}"
        f'<div class="numbers">{"".join(num_cards)}</div>'
        "<p>Exit arithmetic: qty = the held position (size_hint); proceeds ="
        f" qty x exit zone, {ccy_clause}; the cash credited to the account is"
        " EUR (§7.2d) — converted at the offline rate noted in the trade"
        " note. The `size_hint` sentence in the proposal text is always the"
        " authoritative statement. If a figure shows <em>n/a</em>, the"
        " proposal carries no such number.</p>"
        "</div>"
    )


def _derivations_html(p: ParsedProposal) -> str:
    d = derive_metrics(
        p.action,
        p.symbol,
        p.entry_zone or None,
        p.stop or None,
        [t for t in p.targets if t],
        p.size_hint or None,
        p.confidence or None,
    )
    qccy = str(d.get("quote_ccy") or "EUR")
    if p.action == "SELL":
        return _exit_derivations_html(p, d, qccy)
    num_cards: list[str] = [
        (
            '<div class="num"><div class="label">Position size (shares,'
            ' floor of size / entry)</div><div class="val">'
            f'{escape_html(_qty(d["qty"]))}</div></div>'
        ),
        (
            '<div class="num"><div class="label">Risk unit (entry - stop,'
            ' per share)</div><div class="val">'
            f'{escape_html(fmt2s(d["risk_unit"], qccy))}</div></div>'
        ),
        (
            '<div class="num"><div class="label">Risk capital (money at risk'
            ' to the stop)</div><div class="val">'
            f'{escape_html(fmt2s(d["risk_capital"], qccy))}</div></div>'
        ),
        (
            '<div class="num"><div class="label">Reward capital (target 1)'
            "</div>"
            f'<div class="val">'
            f"{escape_html(fmt2s((d['reward_capital'] or [None])[0], qccy))}"
            "</div></div>"
        ),
        (
            '<div class="num"><div class="label">Reward-to-risk (target 1,'
            " 1 : x)</div>"
            f'<div class="val">{escape_html(_fmt(d["rr_one"]))}</div></div>'
        ),
        (
            '<div class="num"><div class="label">Confidence as % of the'
            " proposal's own value</div>"
            f'<div class="val">{escape_html(d["confidence_pct"] or "n/a")}</div>'
            "</div>"
        ),
    ]
    label_html = '<p><span class="pill info">' + escape_html(DATA_LABEL) + "</span></p>"
    qccy = str(d.get("quote_ccy") or "EUR")
    ccy_clause = (
        "money in the entry currency"
        if qccy == "EUR"
        else f"money in the {escape_html(qccy)} venue quote"
    )
    return (
        '<div class="card"><h2>Derivations</h2>'
        f"{label_html}"
        f'<div class="numbers">{"".join(num_cards)}</div>'
        "<p>Position arithmetic: `size_hint` read as"
        f" {ccy_clause}; share count floored. Cash impact on the account is"
        " EUR (§7.2d) — converted at the offline rate noted in the trade"
        " note. The `size_hint` sentence in the proposal text is always the"
        " authoritative statement. If a figure shows <em>n/a</em>, the"
        " proposal carries no such number.</p>"
        "</div>"
    )


def pub_name(date: str, symbol: str) -> str:
    """§12 [S17] stable pub filename: ``semifin-proposal-<date>-<SYMBOL>.html``.

    S17b (user request 2026-12-28): prefix widened to ``Semifin-proposal``
    plus a ``<time>`` stamp so each proposal page is a distinct, sortable
    artifact (``Semifin-proposal-<date>T<hhmm>-<SYMBOL>.html``). Overwrite-
    on-regenerate is preserved per-day: the same date + symbol + time yields
    the same name, and re-pushing the same proposal id reuses it.
    """
    date_ = (date or "")[:10]
    ts = date or ""
    # len check: "YYYY-MM-DDTHH:MM" is 16 chars — enough for the hhmm slice
    hhmm = ts[11:16].replace(":", "") if len(ts) >= len("YYYY-MM-DDTHH:MM") else ""
    stamp = f"T{hhmm}" if hhmm else ""
    sym = (symbol or "?").strip().replace(" ", "")
    if not sym:
        sym = "?"
    return f"Semifin-proposal-{date_}{stamp}-{sym}.html"


def proposal_pub_name(p: ParsedProposal) -> str:
    """Stable pub filename from one :class:`ParsedProposal` (full ts → stamp)."""
    return pub_name(p.created_ts or "", p.symbol)


# --- DB row path (read-only) ------------------------------------------------------


def _open_ro(db_path: str | Path | None) -> sqlite3.Connection | None:
    """Read-only DB open — file must exist (never created), ``mode=ro`` URI."""
    path = Path(db_path) if db_path else default_path()
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _markdown_from_row(row_id: int, db_path: str | Path | None) -> str | None:
    """Row id → the rendered markdown file content, or None when absent.

    The file (``results/proposals/<ts10>-<symbol>.md``) is authoritative for
    rendering; the row supplies symbol + level columns for the exact path
    and falls back to the payload json when the file was never written.
    """
    conn = _open_ro(db_path)
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT * FROM proposals WHERE id = ?", (row_id,)).fetchone()
        if row is None:
            return None
        file_md = _read_text(
            REPO_ROOT
            / "results"
            / "proposals"
            / f"{str(row['ts'])[:10]}-{row['symbol']}.md"
        )
        if file_md is not None:
            return file_md
        return _markdown_from_row_payload(row)
    finally:
        conn.close()


def _markdown_from_row_payload(row: sqlite3.Row) -> str | None:
    """Fallback: rebuild a minimal markdown view from the row + payload json."""
    try:
        payload = json.loads(row["json"]) if row["json"] else {}
    except (json.JSONDecodeError, TypeError):
        return None
    proposal = payload.get("proposal") if isinstance(payload, dict) else None
    if not isinstance(proposal, dict):
        return None
    lines: list[str] = [
        f"# Proposal {row['symbol']} — {row['ts']}",
        "",
        f"**Action:** {row['action']} · score"
        f" {proposal.get('_score', '?')} · confidence {row['confidence'] or '-'}",
        "",
        "## Levels",
        "",
    ]
    if row["entry_zone"] is not None:
        lines.append("| level | value |")
        lines.append("| --- | --- |")
        lines.append(f"| entry_zone | {row['entry_zone']} |")
        lines.append(f"| stop | {row['stop']} |")
        if row["target_1"]:
            lines.append(f"| target_1 | {row['target_1']} |")
        if row["target_2"]:
            lines.append(f"| target_2 | {row['target_2']} |")
        if row["size_hint"]:
            lines.append(f"| size_hint | {row['size_hint']} |")
    lines.append("")
    if isinstance(payload.get("gate_results"), list):
        lines += ["## Depot & risk", ""]
        for gate in payload["gate_results"]:
            if not isinstance(gate, dict):
                continue
            lines.append(
                f"- {gate.get('rule_id', '?')} [{gate.get('action', '?')}]"
                f" ({'ok' if gate.get('ok') else 'FLAG'}) {gate.get('message', '')}"
            )
        lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(str(__import__("src.schemas", fromlist=["DISCLAIMER"]).DISCLAIMER))
    return "\n".join(lines)


# --- CLI --------------------------------------------------------------------------


def parse_proposal_markdown(md: str) -> ParsedProposal:
    """Public parse hook (tests + future callers)."""
    return ParsedProposal(md)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render one proposal markdown (results/proposals/) as the"
        " standalone §-S17 explainer HTML page"
    )
    parser.add_argument(
        "--file",
        default=None,
        help="proposal markdown file (results/proposals/YYYY-MM-DD-<SYMBOL>.md)",
    )
    parser.add_argument(
        "--row-id",
        type=int,
        default=None,
        help="proposals table row id — markdown comes from the rendered file"
        " (results/proposals/<ts10>-<symbol>.md) or, when missing, from the"
        " row's payload; the DB is opened read-only (mode=ro)",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="state DB for --row-id reads (default <repo>/data/state.db,"
        " opened mode=ro)",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="output path (default <tempdir>/Semifin-proposal-<date>-<SYM>.html)",
    )
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    if (args.file is None) == (args.row_id is None):
        parser.error("exactly one of --file or --row-id is required")

    md: str | None = None
    if args.file is not None:
        try:
            md = Path(args.file).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"error: cannot read {args.file}: {exc}", file=sys.stderr)
            return 1
    else:
        md = _markdown_from_row(args.row_id, args.db)
        if md is None:
            print(
                f"error: no readable proposal markdown for row {args.row_id}",
                file=sys.stderr,
            )
            return 1

    parsed = ParsedProposal(md)
    html = render_html(md)
    default_out = Path(tempfile.gettempdir()) / proposal_pub_name(parsed)
    out = Path(args.out) if args.out else default_out

    print(default_out.name)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
