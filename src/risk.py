"""Deterministic depot-risk gate R1–R8 (full-proposal.md §8.2, step [S08c]).

Port of the kraken Risk Officer hard rules (~/ai/kraken/docs/
multi-agent-trading-proposal.md §2.3) to the proposals-only model: **the LLM
proposes, the rules dispose.** ``check(...)`` runs in pure Python on every
proposal before rendering; violations **veto or trim** (never silently
clip) and trimmed/vetoed results keep the rule IDs — the caller renders
them into the proposal's "Depot & risk" section (§8.2 notes). No proposal
field can flip a veto: every money/level/ratio input is coerced through
strict ``Decimal`` parsing and a parsing failure becomes a rule outcome,
never an exception escaping the gate (LLM-proofness contract; fuzz-tested
in tests/test_risk.py).

Rule → config key map (config/risk.yaml, user-owned):
  R1  r1_max_proposal_pct   ≤ 10% of free capital per proposal
  R2  r2_max_symbol_pct     ≤ 30% of equity per symbol (breach ⇒ BUY→HOLD)
  R3  r3_max_open_proposals ≤ 10 open non-HOLD proposals (proposals table)
  R3b r3b_max_new_per_day   ≤ 5 new non-HOLD/day; excess ⇒ HOLD, not dropped
  R4  r4_stop_min_pct/max   stop within −20%…+2% of entry, BUY only
  R5  r5_cooldown_hours     4 h per-symbol SELL de-risk cooldown (kv)
  R6  r6_earnings_buffer_hours / r6_macro_window_minutes
  R7  r7_off_hours_start/end/factor — 22:00–07:00 CET/CEST (Europe/Vienna)
      ⇒ size × 0.5
  R8  (warning only)        add-caps breached ⇒ warning, never a veto
  KS  killswitch_drawdown_pct / killswitch_pause_hours
      drawdown ≥ −5% vs the stored depot_snapshot reference ⇒ BUY vetoed
      for 12 h via kv ``depot_killswitch_until`` (SELL/HOLD stay allowed).

Money values are ``decimal.Decimal`` everywhere — never float (§11).
"""

from __future__ import annotations

import datetime
import re
import sqlite3
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, timedelta
from datetime import datetime as DateTime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final

from src.db import kv_set
from src.display_time import DISPLAY_TZ
from src.schemas import DepotState

__all__ = [
    "KILL_SWITCH_UNTIL_KEY",
    "RISK_CONFIG_PATH",
    "GateResult",
    "check",
    "cooldown_write",
    "is_loosened",
    "load_risk_config",
    "parse_level",
]

RISK_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "risk.yaml"
KILL_SWITCH_UNTIL_KEY = "depot_killswitch_until"

ACTION_PASS = "pass"
ACTION_VETO = "veto"
ACTION_TRIM = "trim"
ACTION_WARN = "warn"

#: Config keys whose loosening (vs. the shipped §8.2 defaults) is ack-gated.
_LOOSENABLE_KEYS: Final[tuple[str, ...]] = (
    "r1_max_proposal_pct",
    "r2_max_symbol_pct",
    "r3_max_open_proposals",
    "r3b_max_new_per_day",
    "r4_stop_min_pct",
    "r4_stop_max_pct",
    "r5_cooldown_hours",
    "r6_earnings_buffer_hours",
    "r6_macro_window_minutes",
    "r7_off_hours_factor",
    "killswitch_drawdown_pct",
    "killswitch_pause_hours",
    "capital_pct",
)

#: Loosening direction per key: greater value (True: bigger caps are looser)
#: or smaller value (False: e.g. a longer buffer/lockout is TIGHTER — but
#: wait: a *shorter* R5 cooldown or a narrower blackout would be looser).
#: Precisely: loosening = widening the user's freedom ⇒
#:   caps/factors (r1, r2, r7 factor, capital_pct): greater = looser;
#:   buffers/locks (r5, r6, killswitch hours): *smaller* = looser;
#:   stop band (r4_stop_min_pct): floor closer to the entry = looser band
#:   floor? A floor at −15% vs −20% ACCEPTS fewer stops ⇒ tighter. Looser
#:   = accepting a wider band = lower floor (−25%). ⇒ smaller = looser.
#:   killswitch_drawdown_pct deeper (−10% vs −5%) ⇒ later trigger = looser.
_LOOSEN_GREATER_IS_LOOSER: Final[dict[str, bool]] = {
    "r1_max_proposal_pct": True,
    "r2_max_symbol_pct": True,
    "r3_max_open_proposals": True,
    "r3b_max_new_per_day": True,
    "r4_stop_min_pct": False,
    "r4_stop_max_pct": True,
    "r5_cooldown_hours": False,
    "r6_earnings_buffer_hours": False,
    "r6_macro_window_minutes": False,
    "r7_off_hours_factor": True,
    "killswitch_drawdown_pct": False,
    "killswitch_pause_hours": False,
    "capital_pct": True,
}

#: Shipped §8.2 defaults (decimal-strings / ints; must match config/risk.yaml).
_DEFAULTS: Final[dict[str, str | int]] = {
    "r1_max_proposal_pct": "0.10",
    "r2_max_symbol_pct": "0.30",
    "r3_max_open_proposals": 10,
    "r3b_max_new_per_day": 5,
    "r4_stop_min_pct": "-0.20",
    "r4_stop_max_pct": "0.02",
    "r5_cooldown_hours": 4,
    "r6_earnings_buffer_hours": 12,
    "r6_macro_window_minutes": 60,
    "r7_off_hours_factor": "0.5",
    "killswitch_drawdown_pct": "-0.05",
    "killswitch_pause_hours": 12,
    "capital_pct": "0.02",
}

_PCT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "r1_max_proposal_pct",
        "r2_max_symbol_pct",
        "r4_stop_min_pct",
        "r4_stop_max_pct",
        "r7_off_hours_factor",
        "killswitch_drawdown_pct",
        "capital_pct",
    }
)

_INT_KEYS: Final[frozenset[str]] = frozenset(_LOOSENABLE_KEYS) - _PCT_KEYS


@dataclass(frozen=True)
class GateResult:
    """One rule outcome — rendered as (ok, rule_id, action, message)."""

    ok: bool
    rule_id: str
    action: str  # pass | veto | trim | warn
    message: str

    def as_tuple(self) -> tuple[bool, str, str, str]:
        return (self.ok, self.rule_id, self.action, self.message)


# --------------------------------------------------------------------------- #
# Strict parsing: Decimal | str | int only — no float bridge, never raises      #
# --------------------------------------------------------------------------- #


def parse_level(value: object) -> Decimal | None:
    """Decimal coercion for proposal levels (entry/stop/target/size).

    Mirrors ``src.db.to_money`` strictness (§11): ``float``/bool/NaN/Inf/
    empty/unparseable → ``None`` (a rule outcome, never an exception).
    """
    if value is None or isinstance(value, (bool, float)):
        return None
    if not isinstance(value, (Decimal, str, int)):
        return None
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, ArithmeticError):
        return None
    if not d.is_finite():
        return None
    return d


def _yaml_num(value: object) -> Decimal | None:
    """Config-scalar coercion: also accepts the floats PyYAML produces for
    `risk.yaml` decimals like ``0.10`` — via their exact str form
    (``str(0.1) == '0.1'``), which is the sanctioned text bridge for
    hand-written user config (not a proposal payload; floats from an LLM
    still never enter through parse_level alone)."""
    if isinstance(value, float):
        try:
            d = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None
        return d if d.is_finite() else None
    return parse_level(value)


def _require(cfg: dict[str, Any], key: str) -> Decimal:
    d = parse_level(cfg.get(key, _DEFAULTS.get(key)))
    if d is None:
        raise ValueError(f"risk config: {key} is not a finite decimal")
    return d


def _field(value: object, *names: str) -> Any:
    """First present attribute/key from ``names`` on a proposal-like object."""
    for name in names:
        if isinstance(value, dict):
            if name in value:
                return value[name]
        elif hasattr(value, name):
            return getattr(value, name)
    return None


def _normalize_symbol(raw: str) -> str:
    """``"  ifx.de "`` → ``"IFX.DE"`` — mirrors src/depot.py's helper
    (kept local: skills/semifin/config.py does not export one)."""
    return " ".join(str(raw).split()).upper()


def _symbol_str(value: object) -> str:
    raw = _field(value, "symbol")
    if raw is None or isinstance(raw, (dict, list)):
        return "?"
    return _normalize_symbol(str(raw)) or "?"


def _action_str(value: object) -> str:
    raw = _field(value, "action")
    if raw is None or isinstance(raw, (dict, list)):
        return "HOLD"  # unknown action ⇒ least-actionable, non-BUY treatment
    return str(raw).strip().upper()


def _proposal_time(value: object, fallback: DateTime) -> DateTime:
    for name in ("ts", "created_ts"):
        raw = _field(value, name)
        if raw is None or isinstance(raw, (dict, list)):
            continue
        text = str(raw).strip()
        if not text:
            continue
        parsed = _parse_ts_any(text)
        if parsed is not None:
            return parsed
    return fallback


def _parse_ts_any(text: str) -> DateTime | None:
    t = text.strip()
    if t.endswith("Z"):
        t = t[:-1] + "+00:00"
    try:
        parsed = DateTime.fromisoformat(t)
    except ValueError:
        m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", t)
        if not m:
            return None
        try:
            parsed = DateTime(int(m[1]), int(m[2]), int(m[3]), tzinfo=UTC)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


# --------------------------------------------------------------------------- #
# Risk config loading + the loosened-ack flag                                  #
# --------------------------------------------------------------------------- #


def _cfg_decimal(raw: dict[str, Any], key: str) -> Decimal:
    value = raw.get(key, _DEFAULTS[key])
    d = _yaml_num(value)
    if d is None:
        raise ValueError(f"risk.yaml: {key}={value!r} is not a finite decimal")
    return d


def _cfg_int(raw: dict[str, Any], key: str) -> int:
    d = _cfg_decimal(raw, key)
    if d != d.to_integral_value():
        raise ValueError(f"risk.yaml: {key} must be an integer, got {d}")
    return int(d)


def _cfg_str(raw: dict[str, Any], key: str, default: str) -> str:
    """String config scalar (e.g. the R7 "HH:MM" window bounds — quoted in
    risk.yaml: unquoted ``22:00`` parses as sexagesimal int 1320)."""
    value = raw.get(key, default)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"risk.yaml: {key}={value!r} must be a quoted string (e.g." f' "{default}")'
        )
    return value.strip()


def _cfg_bool(raw: dict[str, Any], key: str) -> bool:
    """Strict ack-flag parse: only a real YAML bool or the exact strings
    "true"/"false" (case-insensitive); anything else is a load-time error —
    a quoted "false" must never silently become True."""
    value = raw.get(key, False)
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise ValueError(
        f"risk.yaml: {key}={value!r} must be a bool(true/false) or the exact"
        ' strings "true"/"false"'
    )


def _defaults_cfg() -> dict[str, Any]:
    """The shipped §8.2 defaults as a plain config dict (tests, surfacing)."""
    return dict(_DEFAULTS)


def load_risk_config(path: Path | str | None = None) -> dict[str, Any]:
    """Load config/risk.yaml (user-owned §8.2 limits; missing file ⇒ defaults).

    Returns a plain dict of Decimal/int/str scalars — never floats (§11).
    """
    import yaml  # lazy: only gate callers need it

    p = Path(path) if path is not None else RISK_CONFIG_PATH
    if not p.is_file():
        raw: dict[str, Any] = {}
    else:
        loaded = yaml.safe_load(p.read_text(encoding="utf-8"))
        raw = loaded if isinstance(loaded, dict) else {}
    cfg: dict[str, Any] = {key: _DEFAULTS[key] for key in _DEFAULTS}
    for key in _DEFAULTS:
        if key not in raw:
            continue
        if key in _PCT_KEYS:
            cfg[key] = _cfg_decimal(raw, key)
        else:
            cfg[key] = _cfg_int(raw, key)
    cfg["r7_off_hours_start"] = _cfg_str(raw, "r7_off_hours_start", "22:00")
    cfg["r7_off_hours_end"] = _cfg_str(raw, "r7_off_hours_end", "07:00")
    cfg["risk_allow_loosen"] = _cfg_bool(raw, "risk_allow_loosen")
    return cfg


def is_loosened(cfg: dict[str, Any]) -> bool:
    """True when any ack-gated limit is LOOSER than its shipped §8.2 default.

    Tightening is allowed anytime; a loosened limit is only legitimate with
    the explicit ``risk_allow_loosen: true`` ack flag (§8.2 notes) and must
    be surfaced in every proposal's risk section by the caller:
    ``risk.is_loosened(cfg)`` ⇒ render ``depot:risk-config-loosened``.
    The ack flag alone already sets this True for that surfacing.
    """
    if bool(cfg.get("risk_allow_loosen", False)):
        return True
    for key in _LOOSENABLE_KEYS:
        value, default = cfg.get(key), _DEFAULTS[key]
        vv, dv = _yaml_num(value), _yaml_num(default)
        if vv is None or dv is None:
            continue
        loosened = vv > dv if _LOOSEN_GREATER_IS_LOOSER[key] else vv < dv
        if loosened:
            return True
    return False


# --------------------------------------------------------------------------- #
# Depot / market math helpers                                                  #
# --------------------------------------------------------------------------- #


def _equity(depot: DepotState) -> Decimal:
    cash_total = sum(depot.cash.values(), Decimal("0"))
    positions = sum((p.qty * p.avg_price for p in depot.positions), Decimal("0"))
    return cash_total + positions


def _free_capital(depot: DepotState) -> Decimal:
    return sum(depot.cash.values(), Decimal("0"))


def _position_value(depot: DepotState, symbol: str) -> Decimal:
    pos = depot.position(symbol)
    return Decimal("0") if pos is None else pos.qty * pos.avg_price


# --------------------------------------------------------------------------- #
# DB reads (kv killswitch row + stored depot_snapshot reference; read-only     #
# vs. every depot table — the kv upsert is the gate's single sanctioned write) #
# --------------------------------------------------------------------------- #


def _safe_query(
    conn: sqlite3.Connection | None, sql: str, params: tuple = ()
) -> list | None:
    """A SELECT that degrades to None on sqlite errors (missing table etc.)."""
    if conn is None:
        return None
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.Error:
        return None


def _upsert_kv(conn: sqlite3.Connection | None, key: str, value: str) -> None:
    """Single sanctioned gate write: the kv pause/cooldown rows (never depot
    tables; §7.2 keeps holdings user-only and depot_snapshot loader-only).

    Routed through ``db.kv_set`` so the write honors the shared-connection
    ``_WRITE_LOCK`` (supervisor context serializes gate calls, §6)."""
    if conn is None:
        return
    with suppress(sqlite3.Error):
        kv_set(conn, key, value)  # never break the gate on a kv write failure


def _stored_reference(conn: sqlite3.Connection | None) -> Decimal | None:
    """Stored depot_snapshot reference (§8.2 note): Σ qty·avg over the
    mirror's ``qty_``/``avg_`` rows plus ``cash_`` rows.

    Only ``cash_<ISO-4217-code>`` rows count — the derived mark key
    ``cash_in_base`` (cash already converted into the base currency) is
    NOT a cash ledger row. Summing it too would double-count cash and
    fake a −50% drawdown against a cash-only depot (2026-12-26 depot:
    cash_EUR 10000 + cash_in_base 10000 = reference 20000 vs equity
    10000), arming the killswitch on every cycle."""
    rows = _safe_query(conn, "SELECT key, value FROM depot_snapshot")
    if rows is None:
        return None
    snap = {str(r["key"]): str(r["value"]) for r in rows}
    cash_re = re.compile(r"^cash_([A-Za-z]{3})$")
    total = Decimal("0")
    seen_any = False
    for key, text in snap.items():
        if key.startswith("qty_"):
            sym = key[4:]
            qty, avg = parse_level(text), parse_level(snap.get(f"avg_{sym}"))
            if qty is not None and avg is not None:
                total += qty * avg
                seen_any = True
        elif cash_re.match(key):
            amount = parse_level(text)
            if amount is not None:
                total += amount
                seen_any = True
    return total if seen_any else None


def _get_killswitch_until(conn: sqlite3.Connection | None) -> str | None:
    if conn is None:
        return None
    rows = _safe_query(
        conn, "SELECT value FROM kv WHERE key = ?", (KILL_SWITCH_UNTIL_KEY,)
    )
    if not rows:
        return None
    value = str(rows[0]["value"])
    return value if _parse_ts_any(value) is not None else None


def _set_killswitch_until(conn: sqlite3.Connection | None, iso: str) -> None:
    _upsert_kv(conn, KILL_SWITCH_UNTIL_KEY, iso)


def _open_proposals(conn: sqlite3.Connection | None) -> list[dict]:
    rows = _safe_query(
        conn,
        "SELECT id, ts, symbol, action FROM proposals"
        " WHERE status = 'open' AND action != 'HOLD'"
        " ORDER BY id ASC",
    )
    if rows is None:
        return []
    return [dict(r) for r in rows]


def _new_today_count(conn: sqlite3.Connection | None, day: str) -> int | None:
    rows = _safe_query(
        conn,
        "SELECT COUNT(*) AS n FROM proposals"
        " WHERE action != 'HOLD' AND substr(ts, 1, 10) = ?",
        (day,),
    )
    if rows is None:
        return None
    return int(rows[0]["n"])


def _cooldown_symbol_key(symbol: str) -> str:
    return " ".join(str(symbol).split()).upper().replace(" ", "_")


def _cooldown_until(conn: sqlite3.Connection | None, symbol: str) -> str | None:
    if conn is None:
        return None
    key = f"last_deresk_{_cooldown_symbol_key(symbol)}"
    rows = _safe_query(conn, "SELECT value FROM kv WHERE key = ?", (key,))
    if not rows:
        return None
    value = str(rows[0]["value"])
    return value if _parse_ts_any(value) is not None else None


def cooldown_write(
    conn: sqlite3.Connection, symbol: str, now: DateTime, hours: int = 4
) -> str:
    """Set the R5 kv cooldown row (caller: the SELL de-risk path / tests)."""
    key = f"last_deresk_{_cooldown_symbol_key(symbol)}"
    iso = (now + timedelta(hours=hours)).isoformat()
    _upsert_kv(conn, key, iso)
    return iso


# --------------------------------------------------------------------------- #
# Event helpers for R6 (events list param — the events table comes later)      #
# --------------------------------------------------------------------------- #


def _merged_events(
    conn: sqlite3.Connection | None, explicit: list[dict] | None
) -> list[dict]:
    """Explicit in-memory list wins; else a (future) ``events`` DB table;
    else empty. Garbage rows are skipped, never fatal."""
    if explicit is not None:
        return [e for e in explicit if isinstance(e, dict)]
    if conn is None:
        return []
    rows = _safe_query(conn, "SELECT * FROM events")
    if rows is None:
        return []
    return [dict(r) for r in rows]


def _event_time(ev: dict) -> DateTime | None:
    for key in ("event_ts", "ts", "time", "datetime", "when", "date"):
        if key in ev:
            return _parse_ts_any(str(ev[key]))
    return None


def _event_kind(ev: dict) -> str:
    raw = ev.get("kind") or ev.get("type") or ""
    return str(raw).strip().lower()


def _event_symbols(ev: dict) -> set[str]:
    raw = ev.get("symbol") or ev.get("symbols") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {"_".join(str(s).strip().upper().split()) for s in raw}


def _event_is_macro(ev: dict) -> bool:
    kind = _event_kind(ev)
    return "macro" in kind or "fed" in kind or "cpi" in kind


def _event_is_earnings(ev: dict) -> bool:
    kind = _event_kind(ev)
    return kind == "" or "earning" in kind  # bare/known-symbol rows = earnings


def _earnings_hit(
    symbol: str, now: DateTime, events: list[dict], buffer: timedelta
) -> str | None:
    """Symbol-scoped earnings window: [event_ts − buffer, +∞) (§8.2 R6)."""
    for ev in events:
        if not _event_is_earnings(ev):
            continue
        if symbol not in _event_symbols(ev):
            continue
        ts = _event_time(ev)
        if ts is None:
            continue
        start = ts - buffer
        if start <= now:  # open-ended: until the first post-event brief
            return f"earnings at {ts.isoformat()} (from {start.isoformat()})"
    return None


def _macro_hit(now: DateTime, events: list[dict], window: timedelta) -> str | None:
    """Macro blackout: |now − event_ts| ≤ window (§8.2: ±60 min)."""
    for ev in events:
        if not _event_is_macro(ev):
            continue
        ts = _event_time(ev)
        if ts is None:
            continue
        delta = abs(now - ts)
        if delta <= window:
            minute = Decimal(str(delta.total_seconds())) / Decimal("60")
            return (
                f"macro event at {ts.isoformat()}"
                f" (±{minute.quantize(Decimal('0.1'))}min)"
            )
    return None


# --------------------------------------------------------------------------- #
# R7 off-hours window (Europe/Vienna wall time: CET winter / CEST summer)      #
# --------------------------------------------------------------------------- #

_MAX_HOUR = 23
_MAX_MINUTE = 59


def _in_off_hours(now: DateTime, start_hhmm: str, end_hhmm: str) -> bool:
    local = now.astimezone(DISPLAY_TZ).time()
    start = _parse_hhmm(start_hhmm)
    end = _parse_hhmm(end_hhmm)
    if start is None or end is None:
        return False
    if start <= end:
        return start <= local <= end
    return local >= start or local <= end  # wrapping window (22:00–07:00)


def _parse_hhmm(text: str) -> datetime.time | None:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(text).strip())
    if not m:
        return None
    hour, minute = int(m[1]), int(m[2])
    if hour > _MAX_HOUR or minute > _MAX_MINUTE:
        return None
    return datetime.time(hour, minute)


# --------------------------------------------------------------------------- #
# The gate                                                                      #
# --------------------------------------------------------------------------- #


def check(
    proposal_like: object,
    risk_cfg: dict[str, Any],
    depot_state: DepotState,
    db_conn: sqlite3.Connection | None,
    now: DateTime,
    events: list[dict] | None = None,
) -> list[GateResult]:
    """Run R1–R8 (+ KS) on a proposal-like object; returns per-rule results.

    Args:
        proposal_like: a ``src.schemas.Proposal``, a DB ``proposals`` row's
            fields, or any dict with a compatible subset — fields are read
            via attribute-or-key access; missing/garbage ones take the
            HOLD-safe defaults so nothing crashes or flips a veto.
        risk_cfg: as returned by :func:`load_risk_config` (plain dict).
        depot_state: merged :class:`src.schemas.DepotState` (§7.2).
        db_conn: state DB (read-only vs ``proposals``/``depot_snapshot``;
            the only gate write is the kv killswitch row); ``None`` = pure
            in-memory mode (R3/R3b/R5/KS read as no-history, except that a
            KS breach still arms the kv row when a conn exists).
        now: evaluation instant (injectable for deterministic tests).
        events: in-memory event list for R6 (the events-table migration is
            deferred); ignored when ``None`` if no ``events`` table exists.

    Returns one GateResult per rule, in R1…KS order.
    """
    results: list[GateResult] = []
    symbol = _symbol_str(proposal_like)
    action = _action_str(proposal_like)
    is_buy = action == "BUY"
    is_sell = action == "SELL"

    results.append(_rule_r1(proposal_like, risk_cfg, depot_state))
    results.append(_rule_r2(is_buy, symbol, risk_cfg, depot_state))
    results.append(_rule_r3(is_buy, symbol, db_conn, risk_cfg))
    results.append(_rule_r3b(is_buy, symbol, db_conn, risk_cfg, now))
    results.append(_rule_r4(is_buy, proposal_like, risk_cfg))
    results.append(_rule_r5(db_conn, symbol, risk_cfg, now))
    results.append(_rule_r6(is_buy, is_sell, symbol, db_conn, risk_cfg, now, events))
    results.append(_rule_r7(proposal_like, risk_cfg, now))
    results.append(_rule_r8(proposal_like, symbol, depot_state, risk_cfg))
    results.append(_rule_killswitch(is_buy, db_conn, risk_cfg, depot_state, now))
    return results


# --- R1: max exposure per proposal -----------------------------------------------


def _r1_basis(
    proposal_symbol: str, risk_cfg: dict[str, Any], depot: DepotState
) -> Decimal:
    """§8.1 free-capital basis for the R1 cap: cash + the market value of
    that symbol's current position (qty × avg price). A missing position
    falls back to cash-only (avg price is always present on a
    DepotPosition, so there is no unpriced-position case in practice)."""
    return _free_capital(depot) + _position_value(depot, proposal_symbol)


def _rule_r1(
    proposal_like: object, risk_cfg: dict[str, Any], depot: DepotState
) -> GateResult:
    rid = "R1"
    if _action_str(proposal_like) != "BUY":  # §8.1: R1 caps buys — SELL/HOLD
        return GateResult(  # sizing derives from exit size, not this cap
            True,
            rid,
            ACTION_PASS,
            f"not a BUY — §8.1 exposure cap not applied"
            f" ({_symbol_str(proposal_like)})",
        )
    symbol = _symbol_str(proposal_like)
    size = parse_level(_field(proposal_like, "size_hint"))
    cap = _require(risk_cfg, "r1_max_proposal_pct")
    if depot.stale:  # §7.2: stale depot ⇒ percentage caps at half their limits
        cap = cap * Decimal("0.5")
    free = _r1_basis(symbol, risk_cfg, depot)
    limit = free * cap
    if size is None:
        # Deterministic fallback (§7.2): capital_pct of last-known cash.
        floor = parse_level(risk_cfg.get("capital_pct")) or Decimal(
            str(_DEFAULTS["capital_pct"])
        )
        implied = _free_capital(depot) * floor
        if implied <= limit:
            return GateResult(
                True,
                rid,
                ACTION_PASS,
                f"no size_hint — capital_pct floor {implied} within cap" f" {limit}",
            )
        return GateResult(
            False,
            rid,
            ACTION_TRIM,
            f"capital_pct floor {implied} exceeds cap {limit} (basis {free})"
            f" — trim to {limit}",
        )
    if size <= limit:
        return GateResult(
            True,
            rid,
            ACTION_PASS,
            f"size_hint {size} within cap {limit}"
            f" ({cap * 100}% of §8.1 basis {free} = cash + position MV)",
        )
    return GateResult(
        False,
        rid,
        ACTION_TRIM,
        f"size_hint {size} exceeds cap {limit} ({cap * 100}% of §8.1 basis"
        f" {free} = cash + position MV) — trim to {limit}",
    )


# --- R2: max per-symbol exposure (BUY→HOLD on breach) -----------------------------


def _rule_r2(
    is_buy: bool, symbol: str, risk_cfg: dict[str, Any], depot: DepotState
) -> GateResult:
    rid = "R2"
    if not is_buy:
        return GateResult(True, rid, ACTION_PASS, f"not a BUY ({symbol})")
    cap = _require(risk_cfg, "r2_max_symbol_pct")
    if depot.stale:
        cap = cap * Decimal("0.5")
    equity = _equity(depot)
    symbol = _normalize_symbol(str(symbol))
    current = _position_value(depot, symbol)
    share = (current / equity) if equity > 0 else Decimal("1")
    if share >= cap:
        return GateResult(
            False,
            rid,
            ACTION_VETO,
            f"{symbol} exposure {current} = {share * 100}% of equity"
            f" {equity} ≥ cap {cap * 100}% — BUY→HOLD conversion (§8.1)",
        )
    return GateResult(
        True,
        rid,
        ACTION_PASS,
        f"{symbol} exposure {share * 100}% of equity below cap {cap * 100}%",
    )


# --- R3: max open proposals --------------------------------------------------------


def _rule_r3(
    is_buy: bool,
    symbol: str,
    conn: sqlite3.Connection | None,
    risk_cfg: dict[str, Any],
) -> GateResult:
    rid = "R3"
    cap = _cfg_int(risk_cfg, "r3_max_open_proposals")
    rows = _open_proposals(conn)
    mine = [r for r in rows if _normalize_symbol(str(r["symbol"])) == symbol]
    if mine:  # a newer non-HOLD for the same symbol auto-supersedes (§8.2)
        return GateResult(
            True,
            rid,
            ACTION_PASS,
            f"open non-HOLD proposal exists for {symbol} — auto-supersede"
            f" ({len(rows)}/{cap} open)",
        )
    if len(rows) >= cap:
        return GateResult(
            False,
            rid,
            ACTION_VETO,
            f"{len(rows)} open non-HOLD proposals ≥ cap {cap} — veto",
        )
    return GateResult(
        True,
        rid,
        ACTION_PASS,
        f"{len(rows)} open non-HOLD proposals below cap {cap}",
    )


# --- R3b: max new proposals per day (overflow ⇒ HOLD-with-flag) -------------------


def _rule_r3b(
    is_buy: bool,
    symbol: str,
    conn: sqlite3.Connection | None,
    risk_cfg: dict[str, Any],
    now: DateTime,
) -> GateResult:
    rid = "R3b"
    cap = _cfg_int(risk_cfg, "r3b_max_new_per_day")
    day = now.date().isoformat()
    n_today = _new_today_count(conn, day)
    if n_today is None:  # no table / in-memory mode ⇒ nothing to compare
        return GateResult(True, rid, ACTION_PASS, "no proposal history")
    if n_today >= cap:
        # §8.2: excess renders as HOLD-with-flag, never dropped — the caller
        # applies the conversion; the gate only signals the rule outcome.
        return GateResult(
            False,
            rid,
            ACTION_VETO,
            f"{n_today} new non-HOLD proposals today ≥ cap {cap}"
            f" — render as HOLD-with-flag (R3b overflow, not dropped)",
        )
    return GateResult(
        True,
        rid,
        ACTION_PASS,
        f"{n_today} new non-HOLD proposals today below cap {cap}",
    )


# --- R4: stop-loss sanity (BUY only; veto out-of-band stops) -----------------------


def _rule_r4(
    is_buy: bool, proposal_like: object, risk_cfg: dict[str, Any]
) -> GateResult:
    rid = "R4"
    if not is_buy:
        return GateResult(True, rid, ACTION_PASS, "not a BUY — stop not mandatory")
    entry = parse_level(_field(proposal_like, "entry_zone"))
    stop = parse_level(_field(proposal_like, "stop"))
    if entry is None or stop is None:
        missing = "entry_zone" if entry is None else "stop"
        return GateResult(
            False,
            rid,
            ACTION_VETO,
            f"BUY requires a mandatory {missing} (R4) — missing/unparseable:"
            f" veto (a level the LLM invents never reaches the user)",
        )
    floor_pct = _require(risk_cfg, "r4_stop_min_pct")
    ceil_pct = _require(risk_cfg, "r4_stop_max_pct")
    floor = entry + entry * floor_pct
    ceil = entry + entry * ceil_pct
    if stop < floor:
        return GateResult(
            False,
            rid,
            ACTION_VETO,
            f"stop {stop} below entry −{abs(floor_pct) * 100}% ({floor}) — veto",
        )
    if stop > ceil:
        return GateResult(
            False,
            rid,
            ACTION_VETO,
            f"stop {stop} above entry +{ceil_pct * 100}% ({ceil}) — veto",
        )
    return GateResult(
        True,
        rid,
        ACTION_PASS,
        f"stop {stop} within [{floor}, {ceil}] around entry {entry}",
    )


# --- R5: de-risk cooldown per symbol -------------------------------------------------


def _rule_r5(
    conn: sqlite3.Connection | None,
    symbol: str,
    risk_cfg: dict[str, Any],
    now: DateTime,
) -> GateResult:
    rid = "R5"
    sym = _normalize_symbol(str(symbol))
    raw = _cooldown_until(conn, sym)
    if raw is None:
        return GateResult(True, rid, ACTION_PASS, f"no active cooldown row for {sym}")
    until_ts = _parse_ts_any(raw)
    hours = _cfg_int(risk_cfg, "r5_cooldown_hours")
    if until_ts is not None and now < until_ts:
        remaining_h = Decimal(str((until_ts - now).total_seconds())) / Decimal("3600")
        return GateResult(
            False,
            rid,
            ACTION_VETO,
            f"de-risk cooldown for {sym} active until {raw}"
            f" ({remaining_h.quantize(Decimal('0.1'))}h left, {hours}h rule)"
            f" — HOLD forced for the next proposal",
        )
    return GateResult(
        True,
        rid,
        ACTION_PASS,
        f"cooldown elapsed for {sym} (window was {raw}, {hours}h rule)",
    )


# --- R6: earnings / macro event blackout ---------------------------------------------


def _rule_r6(
    is_buy: bool,
    is_sell: bool,
    symbol: str,
    conn: sqlite3.Connection | None,
    risk_cfg: dict[str, Any],
    now: DateTime,
    events: list[dict] | None,
) -> GateResult:
    rid = "R6"
    if not (is_buy or is_sell):
        return GateResult(True, rid, ACTION_PASS, "not a BUY/SELL — blackout moot")
    all_events = _merged_events(conn, events)
    earnings_buffer = timedelta(hours=_cfg_int(risk_cfg, "r6_earnings_buffer_hours"))
    macro_window = timedelta(minutes=_cfg_int(risk_cfg, "r6_macro_window_minutes"))
    hit = _earnings_hit(symbol, now, all_events, earnings_buffer)
    if hit is None:
        hit = _macro_hit(now, all_events, macro_window)
    if hit is None:
        return GateResult(True, rid, ACTION_PASS, "no event blackout active")
    return GateResult(
        False, rid, ACTION_VETO, f"event blackout [{hit}] — BUY/SELL→HOLD (R6)"
    )


# --- R7: off-hours size cut -----------------------------------------------------------


def _rule_r7(
    proposal_like: object, risk_cfg: dict[str, Any], now: DateTime
) -> GateResult:
    rid = "R7"
    start = str(risk_cfg.get("r7_off_hours_start", "22:00"))
    end = str(risk_cfg.get("r7_off_hours_end", "07:00"))
    factor = _require(risk_cfg, "r7_off_hours_factor")
    if not _in_off_hours(now, start, end):
        return GateResult(
            True,
            rid,
            ACTION_PASS,
            f"inside regular hours ({now.isoformat()}; off-hours"
            f" {start}–{end} CET/CEST)",
        )
    size = parse_level(_field(proposal_like, "size_hint"))
    if size is None:
        return GateResult(
            False,
            rid,
            ACTION_TRIM,
            f"off-hours window {start}–{end} CET/CEST — caller sizes at ×{factor}"
            f" (no size_hint to cut)",
        )
    cut = size * factor
    return GateResult(
        False,
        rid,
        ACTION_TRIM,
        f"off-hours window {start}–{end} CET/CEST — size_hint {size} × {factor} = {cut}",
    )


# --- R8: no double-buy (warning, never a veto — §8.1 trigger) --------------------------


def _rule_r8(
    proposal_like: object,
    symbol: str,
    depot: DepotState,
    risk_cfg: dict[str, Any],
) -> GateResult:
    rid = "R8"
    if _action_str(proposal_like) != "BUY":
        return GateResult(True, rid, ACTION_PASS, "not a BUY — no double-buy concern")
    pos = depot.position(symbol)
    if pos is None:
        return GateResult(True, rid, ACTION_PASS, f"no existing {symbol} position")
    size = parse_level(_field(proposal_like, "size_hint"))
    equity = _equity(depot)
    # Boundary: warning fires strictly above the configured cap (`>` not
    # `>=`) — exactly-at-cap counts as within add caps.
    add_cap_pct = _require(risk_cfg, "r2_max_symbol_pct")
    add_value = (size if size is not None else Decimal("0")) + pos.qty * pos.avg_price
    share = (add_value / equity) if equity > 0 else Decimal("1")
    if share > add_cap_pct:
        return GateResult(
            False,
            rid,
            ACTION_WARN,
            f"existing {pos.qty} @ {pos.avg_price} plus proposed add reaches"
            f" {share * 100}% of equity (>{add_cap_pct * 100}%)"
            " — double-buy warning, not a veto",
        )
    return GateResult(
        True,
        rid,
        ACTION_PASS,
        f"post-BUY {symbol} share {share * 100}% of equity within add caps"
        f" ({add_cap_pct * 100}%)",
    )


# --- KS: depot killswitch vs the stored snapshot reference -----------------------------


def _rule_killswitch(
    is_buy: bool,
    conn: sqlite3.Connection | None,
    risk_cfg: dict[str, Any],
    depot: DepotState,
    now: DateTime,
) -> GateResult:
    rid = "KS"
    # An existing kv pause window vetoes BUYs until its expiry (§8.2); SELL
    # /de-risk proposals stay allowed so exposure can still be reduced.
    raw = _get_killswitch_until(conn)
    if raw is not None and is_buy:
        until = _parse_ts_any(raw)
        if until is not None and now < until:
            return GateResult(
                False,
                rid,
                ACTION_VETO,
                f"killswitch pause active until {raw} — BUY vetoed (§8.2)",
            )
    if not is_buy:
        return GateResult(
            True, rid, ACTION_PASS, "not a BUY — killswitch moot (SELL allowed)"
        )
    threshold = _require(risk_cfg, "killswitch_drawdown_pct")
    pause_hours = _cfg_int(risk_cfg, "killswitch_pause_hours")
    reference = _stored_reference(conn)
    if reference is None or reference == 0:
        return GateResult(
            True,
            rid,
            ACTION_PASS,
            "no stored depot_snapshot reference — killswitch idle",
        )
    current = _equity(depot)
    drawdown = (current - reference) / reference
    if drawdown > threshold:  # above (e.g. > −5%): not in pause territory
        return GateResult(
            True,
            rid,
            ACTION_PASS,
            f"drawdown vs reference {reference} = {drawdown * 100}% above"
            f" threshold {threshold * 100}%",
        )
    until = (now + timedelta(hours=pause_hours)).isoformat()
    _set_killswitch_until(conn, until)
    return GateResult(
        False,
        rid,
        ACTION_VETO,
        f"drawdown vs reference {reference} = {drawdown * 100}% ≤ threshold"
        f" {threshold * 100}% — BUYs paused until {until} (SELL stays allowed)",
    )
