"""Deterministic proposal builder (full-proposal.md §4.4, [S09]).

Turns agent briefs (MARK/NEWS/SECTOR) into one :class:`src.schemas.Proposal`
per watchlist symbol — score → action, levels from the briefs only (never
invented), a §8.1 size hint, then the §8.2 risk gate via
:func:`src.risk.check`, whose outcomes (veto/trim/warn, rule IDs) are folded
back into the proposal. **Proposals only — never an order.**

No LLM call and no network/agent tooling here: this is the deterministic
floor (§6.3) — it emits score + levels from whatever briefs exist, a
budget-exhausted cycle included. Money is ``Decimal`` only (§11); no
``ToolCallLogger`` is used, so nothing ever touches ``logs/tool_calls.jsonl``.

Freshness gates (§4.4): each gate = 1.5 x the agent's cadence, rounded UP to
the next 5 minutes (MARK 30 min -> 45; NEWS 60 -> 90; SECTOR 120 -> 180). A
brief older than its gate means that symbol is skipped with a
``stale-<agent>`` flag — returned as flags, never raised. Comparison uses
the briefs-table ``ts`` column (agents write ``ts=brief.created_ts``, a
second-precision ISO string) in preference to the payload's ``created_ts``
(§7.1 DATE string, min_length 10); the payload field is only a fallback for
payloads without a row.

Weights: score = w_market·bias_m + w_news·dir_n·conf_n + w_sector·bias_s·conf_s.
Weights come from kv keys ``w_market`` / ``w_news`` / ``w_sector``, read as
``Decimal`` from the kv **string** (``kv_get_float`` would bridge through
float — barred by §11); missing/malformed values fall back to the
documented defaults 0.5 / 0.3 / 0.2. Action map: score > +0.15 means BUY;
score < -0.15 means SELL; |score| <= 0.05 means WATCH (the WATCH band wins
inside its range); otherwise HOLD.

Levels (§4.4 "levels from briefs"): entry zone = the support_1 /
resistance_1 level nearest the last close. The close comes from the brief
payload echo fields ``quote.price`` / ``close`` (§4.1 MARK prompt); when
absent, the first available of support_1/resistance_1 stands in
(documented choice — nothing is invented). No level at all means the
deterministic floor demotes the action to HOLD with a ``no-levels`` flag
(a demoted BUY also carries ``action-lost: no-levels-while-BUY`` so the
demotion surfaces in digests). Bare ``support``/``resistance`` keys are
promoted to ``support_1``/``resistance_1`` when the numbered key is absent
(aliases only — never invented levels); numbered keys win.
Stop = entry x (1 + STOP_OFFSET_PCT), STOP_OFFSET_PCT = -5% (inside the
R4 sanity band -20%..+2%). Targets = resistance levels above the entry,
max 2, ascending.

Size hint (§8.1): BUY size = min(max_add_pct * free capital, cash in the
entry currency). ``max_add_pct`` is the §8.1 knob; the shipped
``r1_max_proposal_pct`` (the same "<= 10% of free capital per proposal"
cap) names it — documented choice. Free capital = depot cash (mirrors
``risk._free_capital``). Cross-currency cash is counted **offline only**:
position-currency cash counts literally, other-currency cash only when the
caller injects an FX rate (no network here); without a rate the BUY is
capped by the cash it can actually pay for. No fundable cash means HOLD
with a ``buy:no-cash`` flag. SELL size = the position's qty
(whole-position exit; no position means HOLD with ``sell:no-position``).
HOLD/WATCH carry no size_hint (schema-enforced).

Stale depot (§7.2): a stale :class:`src.schemas.DepotState` keeps the
proposal but appends ``depot:stale`` and documents the capital_pct fallback
plus the halved R1/R2 caps the gate applies (:mod:`src.risk` implements
that halving itself).
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, timedelta
from datetime import datetime as now_factory
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any, Final

from src.ccy import ccy_of, signed
from src.db import kv_get, money, to_money
from src.risk import GateResult, is_loosened, parse_level
from src.risk import check as risk_check
from src.risk import load_risk_config as _load_risk_config
from src.schemas import DepotState, Proposal

__all__ = [
    "ACTION_BUY_THRESHOLD",
    "DEFAULT_WEIGHTS",
    "GATE_INTERVALS",
    "KINDS",
    "STOP_OFFSET_PCT",
    "WATCH_BAND",
    "action_for",
    "assemble",
    "brief_ts",
    "cash_in_currency",
    "compute_weights",
    "derive_levels",
    "empty_depot_state",
    "freshness_flags",
    "gate_for",
    "score_symbol",
    "size_hint",
]

KINDS: Final[tuple[str, ...]] = ("market", "news", "sector")
#: Freshness gates (§4.4): 1.5 x agent cadence, rounded UP to next 5 min.
GATE_INTERVALS: Final[dict[str, int]] = {"market": 30, "news": 60, "sector": 120}

ACTION_BUY_THRESHOLD: Final[Decimal] = Decimal("0.15")
ACTION_SELL_THRESHOLD: Final[Decimal] = -ACTION_BUY_THRESHOLD
WATCH_BAND: Final[Decimal] = Decimal("0.05")

#: §4.4 defaults — overridden by kv ``w_market``/``w_news``/``w_sector``.
DEFAULT_WEIGHTS: Final[dict[str, Decimal]] = {
    "w_market": Decimal("0.5"),
    "w_news": Decimal("0.3"),
    "w_sector": Decimal("0.2"),
}

#: Deterministic stop offset (documented): inside R4's -20%..+2% band.
STOP_OFFSET_PCT: Final[Decimal] = Decimal("-0.05")
_MAX_TARGETS: Final[int] = 2
_MAX_WEIGHT: Final[Decimal] = Decimal("10")
_NEWS_DIRECTIONS: Final[dict[str, Decimal]] = {
    "bullish": Decimal("1"),
    "bearish": Decimal("-1"),
    "neutral": Decimal("0"),
}
_WEIGHT_KEYS: Final[tuple[str, ...]] = ("w_market", "w_news", "w_sector")


# --------------------------------------------------------------------------- #
# small helpers                                                                #
# --------------------------------------------------------------------------- #


def _dec(value: object) -> Decimal | None:
    """Strict Decimal coercion for str/int/Decimal; float ⇒ None (§11)."""
    if isinstance(value, (bool, float)):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (str, int)):
        try:
            return Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            return None
    return None


def _fmt(value: Decimal) -> str:
    """Plain (non-exponent) decimal string, quantized to 0.0001."""
    text = format(value.quantize(Decimal("0.0001")), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


# --------------------------------------------------------------------------- #
# freshness gates (§4.4)                                                       #
# --------------------------------------------------------------------------- #


def gate_for(interval_minutes: int, *, step: int = 5) -> int:
    """§4.4: 1.5 x interval, rounded UP to the next ``step`` minutes."""
    raw = Decimal(interval_minutes) * Decimal("1.5")
    units = (raw / step).to_integral_value(rounding=ROUND_CEILING)
    return int(units * step)


def brief_ts(brief: dict | None, payload: dict | None = None) -> now_factory | None:
    """Brief creation instant — row ``ts`` first, payload ``created_ts`` fallback.

    The row ``ts`` is the second-precision ISO string the agents write;
    the payload's ``created_ts`` is a coarser §7.1 DATE string
    (min_length 10). Fresher precision wins for the freshness gate —
    documented choice.
    """
    raw = ""
    if isinstance(brief, dict) and isinstance(brief.get("ts"), str):
        raw = brief["ts"].strip()
    if payload is None and isinstance(brief, dict):
        payload = brief.get("payload")
    if (
        not raw
        and isinstance(payload, dict)
        and isinstance(payload.get("created_ts"), str)
    ):
        raw = payload["created_ts"].strip()
    if not raw:
        return None
    try:
        parsed = now_factory.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def freshness_flags(
    briefs: dict[str, dict | None],
    now: now_factory,
) -> tuple[dict[str, str], set[str]]:
    """Per-kind staleness — ``(flags, stale_kinds)``; never raises.

    Args:
        briefs: ``{kind: {"ts", "payload"}`` row | bare payload | None}``
            (``db.brief_latest`` and ``db.brief_list`` shapes both parse).
        now: injectable clock instant.

    A kind is stale when its brief is missing/unparseable (the gate cannot
    confirm freshness) or when its creation instant is strictly older than
    ``now - gate`` — exactly-at-gate is still fresh. Returns flags with the
    gate size, e.g. ``stale-market (gate 45min)``.
    """
    flags: dict[str, str] = {}
    stale: set[str] = set()
    for kind, interval in GATE_INTERVALS.items():
        brief = briefs.get(kind)
        payload = brief.get("payload") if isinstance(brief, dict) else brief
        if not isinstance(payload, dict):
            flags[kind] = f"stale-{kind} (gate {gate_for(interval)}min)"
            stale.add(kind)
            continue
        created = brief_ts(brief, payload)
        gate_seconds = gate_for(interval) * 60
        if created is None or now - created > timedelta(seconds=gate_seconds):
            flags[kind] = f"stale-{kind} (gate {gate_for(interval)}min)"
            stale.add(kind)
    return flags, stale


# --------------------------------------------------------------------------- #
# weights / score / action (§4.4)                                              #
# --------------------------------------------------------------------------- #


def compute_weights(conn: sqlite3.Connection | None) -> dict[str, Decimal]:
    """Scoring weights: kv ``w_market``/``w_news``/``w_sector`` with defaults.

    Values parse as ``Decimal`` straight from the kv **string**; missing,
    non-numeric, ≤ 0, or > 10 values fall back to the documented §4.4
    defaults (a zeroed weight would silently break the score).
    """
    weights: dict[str, Decimal] = {}
    for key in _WEIGHT_KEYS:
        raw = kv_get(conn, key) if conn is not None else None
        value = _dec(raw) if raw is not None else None
        if value is None or value <= 0 or value > _MAX_WEIGHT:
            weights[key] = DEFAULT_WEIGHTS[key]
        else:
            weights[key] = value
    return weights


def score_symbol(
    payloads: dict[str, dict | None],
    weights: dict[str, Decimal],
) -> Decimal:
    """Weighted-bias score for one symbol (§4.4).

    ``payloads`` maps kind → payload dict (None = missing/gate-excluded,
    contributes 0): score = w_market·bias_m + w_news·dir_n·conf_n +
    w_sector·bias_s·conf_s. ``dir_n`` maps the NEWS direction label
    bullish/bearish/neutral to +1/-1/0 (unknown labels count 0).
    """
    market = payloads.get("market")
    news = payloads.get("news")
    sector = payloads.get("sector")

    score = Decimal("0")
    if isinstance(market, dict) and (bias := _dec(market.get("bias"))) is not None:
        score += weights["w_market"] * bias
    if isinstance(news, dict):
        factor = _NEWS_DIRECTIONS.get(
            str(news.get("direction", "neutral")).strip().lower(), Decimal("0")
        )
        confidence = _dec(news.get("confidence")) or Decimal("0")
        score += weights["w_news"] * factor * confidence
    if isinstance(sector, dict):
        bias = _dec(sector.get("bias")) or Decimal("0")
        confidence = _dec(sector.get("confidence")) or Decimal("0")
        score += weights["w_sector"] * bias * confidence
    return score


def action_for(score: Decimal) -> str:
    """Score → action per the documented §4.4 constants."""
    if abs(score) <= WATCH_BAND:
        return "WATCH"
    if score > ACTION_BUY_THRESHOLD:
        return "BUY"
    if score < ACTION_SELL_THRESHOLD:
        return "SELL"
    return "HOLD"


# --------------------------------------------------------------------------- #
# levels — from briefs ONLY, never invented (§4.4)                             #
# --------------------------------------------------------------------------- #


def derive_levels(payload: dict | None) -> dict[str, Any]:
    """Entry / stop / targets from a MarketBrief payload only.

    Entry = the support_1/resistance_1 level nearest the last close;
    the close comes from the payload echo fields ``quote.price`` then
    ``close`` (§4.1 MARK prompt), and when both are absent the first
    available of the two levels stands in — nothing is invented. With only
    one side present, that side becomes the entry. Stop = entry x
    (1 + STOP_OFFSET_PCT). Targets = named resistance levels above the
    entry (resistance_2 before resistance_1), then any **other** level
    above it, ascending, max 2 — support levels never become targets.
    No level at all ⇒ ``entry_zone`` is None (caller demotes to HOLD with
    a ``no-levels`` flag). Returns ``{"entry_zone", "stop", "targets",
    "source"}`` with decimal-string money.

    Degrade-tolerant alias fallback (S21): LLM briefs sometimes name the
    level keys inconsistently (bare ``support``/``resistance``, scalar or
    list-of-values). When the numbered key is absent, its bare alias is
    promoted under the numbered name — **renaming only what the brief
    actually supplied, never inventing levels** (§4.4). Numbered keys win
    when both forms are present.
    """
    payload = payload if isinstance(payload, dict) else {}
    levels = _canonical_levels(
        payload.get("levels") if isinstance(payload.get("levels"), dict) else {}
    )
    quote = payload.get("quote") if isinstance(payload.get("quote"), dict) else {}
    close = _dec(quote.get("price")) or _dec(payload.get("close"))
    support = _dec(levels.get("support_1"))
    resistance = _dec(levels.get("resistance_1"))

    if support is not None and resistance is not None:
        if close is None or abs(close - support) <= abs(resistance - close):
            entry, source = support, "support_1"
        else:
            entry, source = resistance, "resistance_1"
    elif support is not None:
        entry, source = support, "support_1"
    elif resistance is not None:
        entry, source = resistance, "resistance_1"
    else:
        return {"entry_zone": None, "stop": None, "targets": [], "source": None}

    stop = to_money(entry * (Decimal("1") + STOP_OFFSET_PCT))
    candidates = _above_entry(levels, entry, source)
    targets = [_fmt(value) for _, value in candidates[:_MAX_TARGETS]]
    return {
        "entry_zone": to_money(entry),
        "stop": stop,
        "targets": targets,
        "source": source,
    }


def _canonical_levels(levels: dict) -> dict:
    """Promote bare level aliases under their numbered contract names (S21).

    Numbered keys win when both forms are present; the bare alias is
    considered only when ``support_1``/``resistance_1`` is absent. A bare
    ``support``/``resistance`` value may be scalar or a list (first entry
    wins) — a level *is renamed*, never extrapolated or averaged (§4.4:
    levels come from briefs, never invented). Renaming consumes the alias:
    the bare key is gone from the returned dict either way (C-review fix —
    a retained bare key re-entered `_above_entry`'s fallback candidates
    under its own name and yielded duplicated targets for one slot).
    """
    out = dict(levels)
    for bare, numbered in (("support", "support_1"), ("resistance", "resistance_1")):
        raw = out.pop(bare, None)  # the slot has at most one representation
        if numbered in out:
            continue  # numbered wins; the bare alias stated the same slot
        value = raw[0] if isinstance(raw, (list, tuple)) and raw else raw
        if value is not None:
            out[numbered] = value
    return out


def _above_entry(
    levels: dict, entry: Decimal, source: str
) -> list[tuple[str, Decimal]]:
    """Above-entry target candidates: named resistances first, then the rest.

    Order is priority, not price order — candidates must still be sorted
    ascending by price before use, so a BUY ladder reads target_1 < target_2
    (S17b proof fix: a brief carrying ``high`` 50 then ``last`` 49.22 yielded
    a reversed ladder). Priority keeps resistances ahead of incidentals; the
    final sort is by value.
    """
    candidates = _prioritized_candidates(levels, entry, source)
    candidates.sort(key=lambda nv: nv[1])  # ascending price for the ladder
    return candidates


def _prioritized_candidates(
    levels: dict, entry: Decimal, source: str
) -> list[tuple[str, Decimal]]:
    """Named resistances above the entry first, then any other level."""
    candidates: list[tuple[str, Decimal]] = []
    seen: set[Decimal] = set()  # one target per price — two keys at the
    for name in ("resistance_2", "resistance_1"):  # same price are one level
        if name == source:
            continue
        value = _dec(levels.get(name))
        if value is not None and value > entry and value not in seen:
            seen.add(value)
            candidates.append((name, value))
    if len(candidates) < _MAX_TARGETS:
        for name in sorted(levels):
            if name == source or any(n == name for n, _ in candidates):
                continue
            value = _dec(levels.get(name))
            if value is not None and value > entry and value not in seen:
                seen.add(value)
                candidates.append((name, value))
            if len(candidates) >= _MAX_TARGETS:
                break
    return candidates


# --------------------------------------------------------------------------- #
# §8.1 size hint                                                               #
# --------------------------------------------------------------------------- #


def _rate_into(
    base: str,
    quote: str,
    fx_rates: dict[str, Decimal] | None = None,
) -> Decimal | None:
    """Injected rate converting ``base``-currency amounts into ``quote``.

    Same-ccy ⇒ 1. Otherwise only the caller's offline ``fx_rates`` supply a
    rate (stored as "units of quote per one unit of the held currency",
    matching :func:`cash_in_currency`) — never a fetched one.
    """
    base_u, quote_u = base.strip().upper(), quote.strip().upper()
    if base_u == quote_u:
        return Decimal("1")
    for ccy, value in (fx_rates or {}).items():
        if ccy.strip().upper() == base_u:
            return value if value > 0 else None
    return None


def cash_in_currency(
    depot: DepotState,
    quote: str,
    fx_rates: dict[str, Decimal] | None = None,
) -> Decimal:
    """Cash convertible into ``quote`` — offline FX only (no network here).

    Cash already in ``quote`` counts literally. The depot's base currency
    (``depot.currency``) also counts literally (1:1 into itself — the
    depot currency is quote when the symbol trades in the depot currency).
    Any other cash counts only via caller-injected ``fx_rates`` (``{held_ccy:
    rate into quote}``). Without a rate, foreign cash is ignored — the BUY
    is simply capped by the cash it can pay for (conservative; never
    invented, §11).
    """
    rates = {ccy.strip().upper(): value for ccy, value in (fx_rates or {}).items()}
    quote_u = quote.strip().upper()
    base_u = depot.currency.strip().upper()
    total = Decimal("0")
    for ccy, amount in depot.cash.items():
        ccy_u = ccy.strip().upper()
        if ccy_u == quote_u or ccy_u == base_u == quote_u:
            total += amount
            continue
        if ccy_u == base_u and quote_u != base_u:
            # Base cash converts into the quote at an injected rate only
            # (offline rule: no cross-currency assumption is invented).
            rate = rates.get(quote_u)
            if rate is not None and rate > 0:
                total += amount / rate
            continue
        rate = rates.get(ccy_u)
        if rate is not None and rate > 0:
            total += amount * rate
    return total


def size_hint(
    action: str,
    symbol: str,
    quote_currency: str,
    depot: DepotState,
    risk_cfg: dict[str, Any] | None = None,
    fx_rates: dict[str, Decimal] | None = None,
) -> tuple[str | None, str | None, list[str]]:
    """§8.1 sizing basis + size for one proposal (returns ``(basis, size, flags)``).

    BUY = min(max_add_pct * free capital, cash in the entry currency);
    ``max_add_pct`` is the §8.1 knob — the shipped ``r1_max_proposal_pct``
    names the same cap (documented choice, default 0.10). Free capital is
    summed in the depot's base currency over the injected ``fx_rates``
    (a cash currency without a rate is excluded and flagged
    ``buy:fx-missing-cash``); the basis text prints the converted total in
    the entry currency. No fundable cash means size None + a
    ``buy:no-cash`` flag. SELL = the current position's
    qty (exit of the whole position, max = qty held; no position means size
    None + ``sell:no-position``). HOLD/WATCH returns ``(None, None, [])`` —
    an impact statement only, never a size. The basis text carries the §8.1
    rationale for the renderer ("capped by max_add_pct … of EUR X free
    capital") and, on a stale depot, the documented §7.2 fallback sentence.
    """
    if action in ("HOLD", "WATCH"):
        return None, None, []

    stale_note = (
        " — stale depot: caps halved + capital_pct fallback (§7.2)"
        if depot.stale
        else ""
    )
    if action == "BUY":
        cfg = risk_cfg or {}
        max_pct = _dec(cfg.get("r1_max_proposal_pct")) or Decimal("0.10")
        # Free capital in the depot's base currency (§8.1; C-review F4):
        # each cash entry converts into the base via the same injected
        # fx_rates the cash cap uses — rate keyed under the held currency
        # as "base units per one held unit" (:func:`_rate_into`), matching
        # cash_in_currency's multiply-by-held-rate convention. A currency
        # without a rate is excluded (never invented, §11) and flagged; it
        # simply funds nothing.
        free = Decimal("0")
        flags_buy: list[str] = []
        for ccy, amount in depot.cash.items():
            rate = _rate_into(ccy, depot.currency, fx_rates)
            if rate is None:
                if ccy.strip().upper() != depot.currency.strip().upper():
                    flags_buy.append("buy:fx-missing-cash")
                continue
            free += amount * rate
        quote = (quote_currency or depot.currency).strip().upper()
        cash_cap = cash_in_currency(depot, quote, fx_rates)
        # Free-capital cap expressed in the position currency: with an
        # injected rate the cap converts; without one the §7 convention
        # holds (FX conversions upstream, 1:1 locally) — so the cap in USD
        # equals the cap in EUR numerically. Conservative and honest: the
        # gate validates the size against the same depot cash anyway.
        cap_value = (free * max_pct) / (
            _rate_into(depot.currency, quote, fx_rates) or Decimal("1")
        )
        size = min(cap_value, cash_cap).quantize(Decimal("0.0001"))
        basis = (
            f"capped by max_add_pct {_fmt(max_pct * 100)}% of"
            f" {signed(_fmt(cap_value), quote)} free capital"
            f" ({_fmt(max_pct * 100)}% of the"
            f" {signed(_fmt(free), depot.currency.strip().upper())} free"
            f" capital) and by {signed(_fmt(cash_cap), quote)} of cash held"
            f" in {quote} (§8.1)"
            f"{stale_note}"
        )
        if size <= 0:
            return basis, None, [*flags_buy, "buy:no-cash"]
        return basis, _fmt(size), flags_buy
    # SELL
    pos = depot.position(symbol)
    if pos is None:
        note = "no position held — SELL demoted to HOLD (§8.1 max = qty held)"
        return note, None, ["sell:no-position"]
    basis = (
        f"SELL = exit of the current position (max = qty held, §8.1):"
        f" {pos.qty} @ avg {signed(pos.avg_price, ccy_of(symbol))}"
    )
    return basis, str(pos.qty), []


# --------------------------------------------------------------------------- #
# DepotState fallback                                                          #
# --------------------------------------------------------------------------- #


def empty_depot_state(*, stale: bool = True) -> DepotState:
    """Schema-valid DepotState when config/depot.yaml is absent.

    ``cash`` needs ≥ 1 entry (schema min_length 1), so a single ``EUR 0``
    row stands in; ``stale`` defaults True — an empty depot is exactly
    "we do not know" (§7.2), so the gate halves its caps and takes the
    capital_pct fallback: conservative, never optimistic.
    """
    return DepotState.model_validate(
        {
            "as_of": "2026-01-01",
            "currency": "EUR",
            "cash": {"EUR": "0"},
            "positions": [],
            "stale": stale,
        }
    )


# --------------------------------------------------------------------------- #
# assembly: pre-gate dict + gate folding + schema validation                   #
# --------------------------------------------------------------------------- #


def _split_briefs(
    briefs: dict[str, object] | None,
) -> tuple[dict[str, dict | None], dict[str, dict | None]]:
    """Split ``{kind: row | payload | None}`` into (payloads, row-lookalikes).

    Handles ``db.brief_latest``'s ``{"ts", "payload"}`` rows, bare payload
    dicts (``db.brief_list`` items), and None — all three shapes occur in
    the codebase/tests.
    """
    payloads: dict[str, dict | None] = {}
    rows: dict[str, dict | None] = {}
    for kind in KINDS:
        brief = (briefs or {}).get(kind)
        if isinstance(brief, dict) and ("payload" in brief or "ts" in brief):
            payload = brief.get("payload")
            rows[kind] = {
                "ts": brief.get("ts") or (payload or {}).get("created_ts"),
                "payload": payload if isinstance(payload, dict) else {},
            }
            payloads[kind] = payload if isinstance(payload, dict) else None
        elif isinstance(brief, dict):
            payloads[kind] = brief
            rows[kind] = {"ts": brief.get("created_ts"), "payload": brief}
        else:
            payloads[kind] = None
            rows[kind] = None
    return payloads, rows


def _confidence_of(payloads: dict[str, dict | None]) -> str:
    """Mean confidence across present briefs (schema Ratio in [0, 1])."""
    values: list[Decimal] = []
    for kind in KINDS:
        payload = payloads.get(kind)
        if isinstance(payload, dict) and (conf := _dec(payload.get("confidence"))):
            values.append(conf)
    if not values:
        return "0"
    return _fmt(sum(values, Decimal("0")) / Decimal(len(values)))


def _citations(payloads: dict[str, dict | None]) -> list[str]:
    """Data-source + ts-range lines from brief payloads (§4.4 renderer)."""
    out: list[str] = []
    for kind in KINDS:
        payload = payloads.get(kind)
        if not isinstance(payload, dict):
            continue
        created = payload.get("created_ts") or "?"
        out.append(f"{kind} brief @ {created}")
        sources = payload.get("sources")
        for src in (sources if isinstance(sources, list) else [])[:3]:
            out.append(f"{kind} source: {src}")
    return out[:20]


def _trim_from_message(message: str, rule_id: str) -> Decimal | None:
    """R1/R7 trim messages carry the number in ``… trim to X`` text.

    An off-hours R7 trim without a prior size_hint has no number in the
    message (it says "caller sizes at xf"); the builder sizes pre-gate, so
    that case lands as a rule flag, not a resize (documented).
    """
    if rule_id not in ("R1", "R7") or "trim to" not in message:
        return None
    tail = message.split("trim to", 1)[1].split("%", 1)[0].strip()
    return money(tail)


def _apply_gates(
    pre: dict[str, Any],
    gate_results: list[GateResult],
    risks: list[str],
) -> None:
    """Fold GateResults into the pre-gate dict (R order; §8.2 notes).

    veto ⇒ action → HOLD (rule ID kept in risks); trim ⇒ the trimmed size
    is applied when the message carries the number and it cuts the current
    one, else the rule ID is appended; warn ⇒ rule ID appended. Every
    outcome is rendered by the caller's "Depot & risk" section.
    """
    for gate in gate_results:
        label = f"{gate.rule_id}[{gate.action}]"
        if gate.action == "veto":
            if pre["action"] in ("BUY", "SELL"):
                pre["action"] = "HOLD"
            risks.append(label)
        elif gate.action == "trim":
            trimmed = _trim_from_message(gate.message, gate.rule_id)
            size = parse_level(pre.get("size_hint"))
            if (
                trimmed is not None
                and trimmed > 0
                and size is not None
                and trimmed < size
            ):
                pre["size_hint"] = to_money(trimmed)
            risks.append(label)
        elif gate.action == "warn":
            risks.append(label)


def _pre_gate(  # noqa: PLR0913, PLR0917 — assembly inputs are one flat builder call
    symbol: str,
    action: str,
    payloads: dict[str, dict | None],
    weights: dict[str, Decimal],
    score: Decimal,
    now: now_factory,
    levels: dict[str, Any] | None,
    basis: str | None,
    size: str | None,
    flags: list[str],
    horizon: str,
) -> tuple[dict[str, Any], list[str]]:
    """Schema-shaped pre-gate dict + initial risks list (validated later)."""
    if payload := payloads.get("market"):
        created = payload.get("created_ts", "?")
        level_note = f"levels from the market brief (entry near {created})"
    else:
        level_note = "no market brief level — deterministic floor"
    rationale = (
        f"deterministic floor (§6.3): score {score:+.3f} → {action} "
        + "; ".join(
            f"{key} {weights.get(key, DEFAULT_WEIGHTS[key])}" for key in _WEIGHT_KEYS
        )
        + f"; {level_note}; "
        + (basis or "no sizing — HOLD/WATCH impact statement only")
    )
    is_trade = action in ("BUY", "SELL")
    risks = list(flags)
    pre: dict[str, Any] = {
        "schema_version": 2,
        "symbol": symbol,
        "action": action,
        "entry_zone": (levels or {}).get("entry_zone") if is_trade else None,
        "stop": (levels or {}).get("stop") if is_trade else None,
        "targets": list((levels or {}).get("targets") or []) if is_trade else [],
        "horizon": horizon,
        "size_hint": size if is_trade else None,
        "confidence": _confidence_of(payloads),
        "rationale": rationale,
        "risks": risks,
        "citations": _citations(payloads),
        "created_ts": now.isoformat(timespec="seconds"),
        "status": "open",
    }
    return pre, risks


def assemble(  # noqa: PLR0913, PLR0915, PLR0912 — §4.4 pipeline is one flat, typed call
    symbol: str,
    briefs: dict[str, object] | None,
    now: now_factory,
    *,
    depot: DepotState | None = None,
    risk_cfg: dict[str, Any] | None = None,
    conn: sqlite3.Connection | None = None,
    weights: dict[str, Decimal] | None = None,
    horizon: str = "2 weeks",
    quote_currency: str | None = None,
    fx_rates: dict[str, Decimal] | None = None,
    force: bool = False,
) -> tuple[dict, list[GateResult]] | None:
    """Full §4.4 pipeline for one symbol → ``(proposal dict, gate results)``.

    Args:
        symbol: watchlist symbol (e.g. ``IFX.DE``).
        briefs: ``{kind: {"ts", "payload"} row | bare payload | None}``.
        now: injectable clock instant (deterministic tests).
        depot: merged :class:`src.schemas.DepotState` — a stale one keeps
            the proposal with a ``depot:stale`` flag (§7.2). None ⇒ the
            :func:`empty_depot_state` fallback (tests; HOLD without depot).
        risk_cfg: a :func:`src.risk.load_risk_config` dict; None ⇒ the
            shipped ``config/risk.yaml`` (missing file ⇒ shipped defaults).
        weights: optional override; default from :func:`compute_weights`.
        quote_currency: symbol's quote currency for the §8.1 cash cap;
            default = the depot currency.
        fx_rates: offline FX map consumed by :func:`cash_in_currency`.
        force: bypass the freshness gates (the ``--force-stale`` switch;
            §4.4 manual override affordance).

    Returns None when **no** brief kind is present-and-fresh (or ``force``
    is set and no brief is present at all) — the caller emits the "no
    briefs: run the analysts first" message (§12). Present-but-stale kinds
    are excluded from scoring and carry ``stale-<agent>`` flags; a stale
    depot still yields a proposal (flagged, never silently trusted).
    """
    payloads_all, rows = _split_briefs(briefs)
    weights = weights or compute_weights(conn)
    risk_cfg = risk_cfg if risk_cfg is not None else _load_risk_config()
    depot_state = depot or empty_depot_state()

    flags: list[str] = []
    stale_kinds: list[str] = []
    if force:
        payloads = dict(payloads_all)
    else:
        flag_map, stale_set = freshness_flags(rows, now)
        flags.extend(flag_map[kind] for kind in KINDS if kind in flag_map)
        payloads = {
            kind: (None if kind in stale_set else payloads_all.get(kind))
            for kind in KINDS
        }
        stale_kinds = sorted(stale_set)

    if not any(isinstance(payloads[kind], dict) for kind in KINDS):
        return None  # caller emits "no briefs: run the analysts first" (§12)

    score = score_symbol(payloads, weights)
    action = action_for(score)
    levels = derive_levels(payloads.get("market"))
    if levels["entry_zone"] is None:
        # §4.4 deterministic floor: no levels from the brief ⇒ HOLD, never
        # invented — BUY/SELL lose their level keys for the schema.
        if action == "BUY":
            # S21 visibility: a BUY score dying at the no-levels floor must
            # surface in digests, not pass silently (the plain ``no-levels``
            # flag alone hid the AMS.SW demotion).
            flags.append("action-lost: no-levels-while-BUY")
        action = "HOLD"
        flags.append("no-levels")
    elif action in ("BUY", "SELL") and not levels["targets"]:
        # Same floor, second rung (C-review): the single level the brief
        # supplied became the entry — entry-only ⇒ no target, no trade
        # (the schema rightly rejects a targetless BUY/SELL; demote here
        # where the reason is derivable, not as a schema crash).
        flags.append("action-lost: no-target-while-BUY")
        action = "HOLD"
        flags.append("no-levels")
    if action in ("BUY", "SELL"):
        quote = (quote_currency or depot_state.currency).strip().upper()
        basis, size, size_flags = size_hint(
            action, symbol, quote, depot_state, risk_cfg, fx_rates
        )
        flags.extend(size_flags)
        if size is None:
            action = "HOLD"
            for key in ("entry_zone", "stop"):
                levels[key] = None
            levels["targets"] = []
    else:
        basis, size = None, None
    if depot_state.stale:
        flags.append("depot:stale")
    flags = list(dict.fromkeys(flags))

    pre, risks = _pre_gate(
        symbol,
        action,
        payloads,
        weights,
        score,
        now,
        levels,
        basis,
        size,
        flags,
        horizon,
    )
    gate_results = risk_check(pre, risk_cfg, depot_state, conn, now)
    _apply_gates(pre, gate_results, risks)

    if pre["action"] in ("HOLD", "WATCH"):
        # Schema: HOLD/WATCH must carry no size_hint; a demoted trade also
        # drops its levels (the demotion reason is already in risks).
        pre["size_hint"] = None
        pre["entry_zone"] = None
        pre["stop"] = None
        pre["targets"] = []
        if risk_cfg is not None and is_loosened(risk_cfg):
            risks.append("depot:risk-config-loosened")
    proposal = Proposal.model_validate({**pre, "risks": risks})
    out = proposal.model_dump(mode="json")
    for key in ("entry_zone", "stop", "size_hint"):
        out[key] = str(out[key]) if out[key] is not None else None
    out["targets"] = [str(t) for t in out["targets"]]
    out["_score"] = str(score)
    out["_flags"] = flags
    out["_stale_kinds"] = stale_kinds
    # §7.2d: the settled EUR balance rides along as a display extra —
    # renderers show cash in EUR only (sum over cash == the one EUR key).
    out["_cash_eur"] = str(depot_state.cash_total_eur())
    out["_gate_results"] = [
        {"ok": g.ok, "rule_id": g.rule_id, "action": g.action, "message": g.message}
        for g in gate_results
    ]
    return out, gate_results
