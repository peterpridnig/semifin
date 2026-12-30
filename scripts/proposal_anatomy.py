#!/usr/bin/env python3
"""Anatomy section for the proposal explainer page (§12, S22 2026-12-28).

Every BUY/SELL proposal page carries the candle anatomy: an inline-SVG
candlestick chart of the most recent daily bars from the per-symbol candle
store (``data/candles/<symbol>.db`` — the same store the market brief's
history tail comes from), with the proposal's own levels (entry, targets,
stop) drawn as horizontal lines and the bars whose closes *are* those
levels tagged, plus a compact bar table.

Deterministic and store-backed: read-only sqlite serve (the S05 read path
contract — never ingests, never touches yfinance, no LLM, no network).
Every failure mode (missing store, empty store, unreadable rows, guard
rejection, render defect) degrades to ``None`` — the explainer page simply
omits the section and never degrades below pre-anatomy behavior (the push,
envelope, pub filename and NORI flow are untouched).

Anatomy data is presentation support only: the proposal's own numbers
remain the authoritative record; the levels are *matched* to bars by exact
decimal close equality, never recomputed. A level with no matching bar in
the window still draws (dashed guide line) — the page labels it "not in
the visible window".
"""

from __future__ import annotations

import re
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.styles import escape_html
from src.candles import candle_path, open_store
from src.ccy import ccy_of, signed

__all__ = [
    "ANATOMY_BARS",
    "ANATOMY_MARKER",
    "anatomy_data",
    "anatomy_section_html",
]


#: Bars rendered — matches the market brief's own history tail
#: (supervisor ``_market_prompt_builder``: 30), so levels derived from the
#: brief sit inside the visible window by construction.
ANATOMY_BARS = 30

#: Publish-verification marker for the anatomy section (hidden element,
#: rendered **only** when the section is present — absence is NOT an error,
#: a HOLD page carries no anatomy).
ANATOMY_MARKER = '<div data-semifin-marker="proposal-anatomy"></div>'

_DEC_EPSILON = Decimal("0.00001")  # closes carry <=10 frac digits from yf

_DEC_UNSIGN_RE = re.compile(r"^(?P<sign>[-+])?\s*(?:€|\$|CHF|EUR|USD)\s?(?P<amt>.+)$")


def _unsign_money(value: object) -> Decimal | None:
    """Decimal out of a level cell, tolerating §7.2d display copy.

    Levels arrive as bare decimal (§11 storage) or currency-signed
    markdown copy ("$ 56.87", "€48.68", "CHF 16.69") — the renderer's
    ``_dec`` carries the same tolerance (§7.2d shipped currency-signed
    level cells; anatomy must not silently drop them)."""
    if value is None:
        return None
    text = str(value).strip()
    try:
        d = Decimal(text)
    except Exception:
        m = _DEC_UNSIGN_RE.match(text)
        if m is None:
            return None
        amount = m.group("amt").replace(",", "").replace("\u00a0", "").strip()
        try:
            d = Decimal(f"{m.group('sign') or ''}{amount}")
        except Exception:
            return None
    return d if d.is_finite() else None


# --- data assembly -----------------------------------------------------------


def anatomy_data(
    symbol: str,
    entry: object,
    stop: object,
    targets: list[object],
    candles_dir: Path,
    bars_limit: int = ANATOMY_BARS,
    action: str = "BUY",
) -> dict[str, Any] | None:
    """Read the candle store and match the proposal's levels to bars.

    Returns ``None`` on *any* failure (missing/empty store, unreadable
    rows, fewer than 2 bars — a chart needs a window). Output::

        {"symbol": str, "action": str, "bars": [{…}…], "newest_ts": str,
         "levels": [{"kind": "entry|target_1|stop", "value": Decimal,
                     "close_ts": str|None}…]}

    Bars are the most recent ``bars_limit`` closes **oldest→newest**; each
    level records the ts of the newest bar whose close equals the level
    (decimal compare, epsilon tolerance) — ``None`` when unmatched.
    Currency-signed level cells (§7.2d) parse; unparsable ones are skipped
    (nothing invented).
    """
    if bars_limit < 2:
        return None
    d_entry, d_stop = _unsign_money(entry), _unsign_money(stop)
    d_targets = [
        t for t in (_unsign_money(x) for x in (targets or [])) if t is not None
    ]
    path = candle_path(Path(candles_dir), symbol)
    if not path.exists():
        return None
    try:
        conn = open_store(path)  # schemas the file; read from it read-only
        try:
            conn.row_factory = None  # plain tuples
            rows = conn.execute(
                "SELECT ts, open, high, low, close FROM candles"
                " ORDER BY ts DESC LIMIT ?",
                (bars_limit,),
            ).fetchall()
        finally:
            conn.close()
    except Exception:  # any store defect ⇒ no section, never a broken page
        return None
    if len(rows) < 2:
        return None
    rows.reverse()  # oldest → newest

    def close_matches(level: Decimal) -> str | None:
        for ts, _o, _h, _low, c in rows:
            if _dec(c) is not None and abs(_dec(c) - level) <= _DEC_EPSILON:
                return str(ts)

    levels: list[dict[str, Any]] = []
    if d_entry is not None:
        levels.append(
            {"kind": "entry", "value": d_entry, "close_ts": close_matches(d_entry)}
        )
    for i, t in enumerate(d_targets, start=1):
        levels.append({"kind": f"target_{i}", "value": t, "close_ts": close_matches(t)})
    if d_stop is not None:
        levels.append(
            {"kind": "stop", "value": d_stop, "close_ts": close_matches(d_stop)}
        )
    return {
        "symbol": symbol,
        "action": str(action).strip().upper(),
        "bars": [
            {
                "ts": str(r[0]),
                "open": r[1],
                "high": r[2],
                "low": r[3],
                "close": r[4],
            }
            for r in rows
        ],
        "newest_ts": str(rows[-1][0]),
        "levels": levels,
    }


# --- SVG rendering -----------------------------------------------------------


def anatomy_section_html(
    data: dict[str, Any] | None, fx_rates: dict[str, Decimal] | None = None
) -> str | None:
    """Anatomy dict → HTML section (inline SVG + bar table), or ``None``.

    The chart is a plain inline SVG (no JS, no external assets — the
    published page stays self-contained). Level lines: solid when the
    close-matched bar lies inside the window (tagged with its date + the
    anatomy badge), dashed when the level is off-window. All venue-currency
    figures display in EUR (§7.2d) when the caller supplies the offline
    ``fx_rates`` map; without rates the venue currency is kept.
    """
    if not data or not (bars := data.get("bars")) or len(bars) < 2:
        return None
    try:
        return _render(
            bars,
            data.get("levels") or [],
            data["newest_ts"],
            str(data.get("symbol") or "?"),
            str(data.get("action") or "BUY"),
            fx_rates,
        )
    except Exception:  # render defect ⇒ omit the section, never break the page
        return None


def _render(
    bars: list[dict[str, Any]],
    levels: list[dict[str, Any]],
    newest_ts: str,
    symbol: str = "?",
    action: str = "BUY",
    fx_rates: dict[str, Decimal] | None = None,
) -> str:
    quote = ccy_of(symbol)
    action = str(action).strip().upper()
    # §7.2d display conversion: venue figures render in EUR (the account's
    # settlement currency) via the caller-supplied offline rate map; absent
    # rate ⇒ venue currency kept (never an invented mark, §11).
    rate = (fx_rates or {}).get(quote.strip().upper()) if quote != "EUR" else None

    def eur(value: Decimal) -> Decimal:
        return value if rate is None else value * rate

    lows = [eur(Decimal(str(b["low"]))) for b in bars]
    highs = [eur(Decimal(str(b["high"]))) for b in bars]
    plot_levels = [
        {
            "kind": lv["kind"],
            "value": eur(Decimal(str(lv["value"]))),
            "close_ts": lv["close_ts"],
        }
        for lv in levels
    ]
    level_values = [lv["value"] for lv in plot_levels]
    lo_raw = min([*lows, *level_values])
    hi_raw = max([*highs, *level_values])
    if hi_raw <= lo_raw:
        lo_raw, hi_raw = lo_raw - Decimal("0.5"), lo_raw + Decimal("0.5")
    pad = (hi_raw - lo_raw) * Decimal("0.04")
    lo, hi = lo_raw - pad, hi_raw + pad

    W, H = 720, 260
    L, R, T, B = 62, 150, 14, 34  # left margin (axis), right room for level tags
    plot_w, plot_h = W - L - R, H - T - B

    def y(v: Decimal) -> int:
        return int(T + (hi - v) / (hi - lo) * plot_h)

    disp_ccy = "EUR" if rate is not None else quote
    rate_note = (
        ""
        if rate is None
        else f" Display converted to &euro; at the offline &sect;7 rate"
        f" ({_fmt(rate)} &euro; per 1 {quote})."
    )

    span = max(1, plot_w // len(bars))
    body_w = int(span * 0.6)
    parts: list[str] = [
        f'<svg viewBox="0 0 {W} {H}" width="100%" role="img"'
        f' aria-label="Daily candles with proposal levels" '
        f'xmlns="http://www.w3.org/2000/svg">'
    ]
    # candles: each body centered in its slot; wick on the true x-center
    candles_svg: list[str] = []
    for i, b in enumerate(bars):
        cx = L + span * i + span // 2
        o, h, lv, c = (
            Decimal(str(b["open"])),
            Decimal(str(b["high"])),
            Decimal(str(b["low"])),
            Decimal(str(b["close"])),
        )
        up = c >= o
        color = "#1a7f37" if up else "#c23a3a"
        body_top, body_bot = max(y(o), y(c)), min(y(o), y(c))
        w = max(2, body_w)
        candles_svg.append(
            f'<line x1="{cx}" y1="{y(h)}" x2="{cx}" y2="{y(lv)}"'
            f' stroke="{color}" stroke-width="1"/>'
        )
        if body_bot - body_top < 2:
            body_top -= 1
            body_bot += 1
        candles_svg.append(
            f'<rect x="{cx - w // 2}" y="{body_top}" width="{w}"'
            f' height="{max(2, body_bot - body_top)}" fill="{color}"/>'
        )
    parts.append("".join(candles_svg))
    # level lines + right-side tags
    for lv in plot_levels:
        yy = y(lv["value"])
        color = _color_for(lv["kind"])
        label = _label_for(lv["kind"], action)
        dash = "" if lv["close_ts"] else ' stroke-dasharray="6 4"'
        parts.append(
            f'<line x1="{L}" y1="{yy}" x2="{W - R + 24}" y2="{yy}"'
            f' stroke="{color}" stroke-width="1.6"{dash} opacity="0.85"/>'
        )
        parts.append(
            f'<text x="{W - R + 30}" y="{yy + 4}" font-size="11" fill="{color}">'
            f"{escape_html(label)} {signed(_fmt(lv['value']), disp_ccy)}</text>"
        )
    parts.append("</svg>")
    table = _bars_table_html(bars, plot_levels, disp_ccy, action)
    note = (
        f'<p class="small">Data as of {escape_html(_ts_date(newest_ts))} — the'
        " candle store's newest daily bar. Levels are the proposal's own"
        " numbers; a level line is solid when the matching close falls inside"
        " this window. Nothing recomputed — presentation support only."
        f"{rate_note}</p>"
    )
    return (
        f'{ANATOMY_MARKER}<div class="card"><h2>🕯 Anatomy — the candles behind'
        f" the levels</h2>"
        f'<div class="anatomy-chart">{"".join(parts)}</div>'
        f"{_legend_html(action)}{table}{note}</div>"
    )


_LEVEL_COLORS: dict[str, str] = {
    "entry": "#2050b3",
    "stop": "#c23a3a",
}
_TARGET_SHADES = ["#1a7f37", "#0e7c66", "#5a6b1f"]


def _color_for(kind: str) -> str:
    if kind in _LEVEL_COLORS:
        return _LEVEL_COLORS[kind]
    if kind.startswith("target_"):
        idx = int(kind.split("_", 1)[1]) - 1
        return _TARGET_SHADES[idx % len(_TARGET_SHADES)]
    return "#555"


_LEVEL_LABELS: dict[str, str] = {
    "entry": "Entry",
    "stop": "Stop",
}

#: SELL relabeling mirrors §7.2d Option B on the price-map card:
#: the proposal's levels table then reads exit_zone/floor/upside_N.
_LEVEL_LABELS_SELL: dict[str, str] = {
    "entry": "Exit zone",
    "stop": "Floor",
    "target": "Upside",
}


def _label_for(kind: str, action: str = "BUY") -> str:
    labels = _LEVEL_LABELS_SELL if action.strip().upper() == "SELL" else _LEVEL_LABELS
    if kind in labels:
        return labels[kind]
    if kind.startswith("target_"):
        word = labels.get("target", "Target")
        return f"{word} {kind.split('_', 1)[1]}"
    return kind


def _bars_table_html(
    bars: list[dict[str, Any]],
    levels: list[dict[str, Any]],
    disp_ccy: str = "USD",
    action: str = "BUY",
) -> str:
    badges: dict[str, list[str]] = {}
    for lv in levels:
        ts = lv["close_ts"]
        if not ts:
            continue
        badges.setdefault(ts, []).append(_label_for(lv["kind"], action))
    glyphs = ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧"]
    markers = {ts: glyphs[i] for i, ts in enumerate(badges) if i < len(glyphs)}
    rows = []
    for b in bars:
        ts = b["ts"]
        badge = badges.get(ts)
        mark = markers.get(ts, "")
        badge_html = (
            " "
            + '<span class="pill ok">= close</span>'
            + " ".join(f'<span class="pill ok">{escape_html(x)}</span>' for x in badge)
            if badge
            else ""
        )
        rows.append(
            f"<tr><td class=\u0022mono\u0022>{escape_html(_ts_date(ts))}</td>"
            f"<td class=\u0022mono\u0022>{signed(_fmt(b['open']), disp_ccy)}</td>"
            f"<td class=\u0022mono\u0022>{signed(_fmt(b['high']), disp_ccy)}</td>"
            f"<td class=\u0022mono\u0022>{signed(_fmt(b['low']), disp_ccy)}</td>"
            f"<td class=\u0022mono\u0022><b>"
            f"{signed(_fmt(b['close']), disp_ccy)}</b>{badge_html}</td>"
            f'<td class="mark">{mark}</td></tr>'
        )
    return (
        "<table><thead><tr><th>date (UTC)</th><th>open</th><th>high</th>"
        "<th>low</th><th>close</th><th></th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


def _legend_html(action: str = "BUY") -> str:
    items = [
        (_color_for("entry"), _label_for("entry", action)),
        (_color_for("stop"), _label_for("stop", action)),
        (_color_for("target_1"), _label_for("target_1", action)),
    ]
    lis = "".join(
        f'<li><span class="swatch" style="background:{c}"></span>{escape_html(t)}</li>'
        for c, t in items
    )
    return f'<ul class="anatomy-legend">{lis}</ul>'


def _fmt(v: object, nd: int = 2) -> str:
    d = _dec(v)
    if d is None:
        return "n/a"
    return format(d.quantize(Decimal(1).scaleb(-nd)), "f")


def _ts_date(ts: str) -> str:
    return (ts or "")[:10]


def _dec(value: object) -> Decimal | None:
    if isinstance(value, Decimal):
        return value
    try:
        d = Decimal(str(value))
    except Exception:
        return None
    if not d.is_finite():
        return None
    return d
