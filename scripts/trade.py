#!/usr/bin/env python
"""S24 trade-entry CLI: record executed broker fills into the depot sources.

Journal (scripts/trade.py, docs/full-proposal.md SS7.2 + SS12 step S24):
``buy``/``sell`` append a row to the ``holdings`` ledger (data/state.db) and,
unless ``--no-cash`` is given, update the ``cash:`` block of
config/depot.yaml by the fill amount (buy: -(qty*price + fee), sell:
+(qty*price - fee)) and bump the ``as_of`` freshness anchor.

Design contract (NORI-friendly):
- single-shot: nothing reads stdin, no interactive prompts;
- the FIRST stdout line is machine-parseable: ``ok ...`` (exit 0) or
  ``error ...`` (exit 1); ``buy``/``sell`` with ``--json`` print ``ok {json}``
  with the full payload;
- ``--dry-run`` prints the preview and writes nothing.

Discipline: this CLI NEVER contacts a broker and never places orders (SS7.3
proposals-only); it only records what the user already executed at his
broker. depot.yaml edits are limited to ``cash:`` amounts and ``as_of``.
The supersede/undo model keeps the ledger FIFO-valid: rows are processed in
entry (id) order by src/depot.py, so ``undo`` is restricted to the newest
entry of a symbol and oversells are rejected at write time (they would
poison the FIFO average the loader recomputes on every read).

Usage::

    .venv/bin/python scripts/trade.py buy  <SYMBOL> <QTY> <PRICE>
    .venv/bin/python scripts/trade.py sell <SYMBOL> <QTY> <PRICE>
        [--fee F] [--fx-rate R] [--ts ISO] [--note "..."]
        [--no-cash] [--dry-run] [--json] [--db PATH]

    .venv/bin/python scripts/trade.py undo <ROW-ID> [--dry-run] [--db PATH]
    .venv/bin/python scripts/trade.py cash <CCY> <AMOUNT> [--dry-run] [--db PATH]
    .venv/bin/python scripts/trade.py list [--symbol SYM] [--limit N] [--json]
    .venv/bin/python scripts/trade.py show [--json] [--db PATH]
    .venv/bin/python scripts/trade.py help

Currency convention (§7.2d): the account is EUR-settled — EUR is the only
cash currency. Ledger rows keep the VENUE quote price (broker truth;
auto-derived from the symbol suffix: .DE → EUR, .SW → CHF, else USD —
``--currency`` verifies only). A foreign-quote fill converts qty*price+fee
into EUR via the offline §7 rate (data/candles EUR*.db stores, the same the
supervisor uses) or ``--fx-rate`` (EUR per one unit of the fill currency,
broker-exact); the rate is echoed and stored on the row note
(``fx_rate=<rate>``) so ``undo`` restores the exact EUR balance. Without
any rate the fill is journalled WITHOUT touching cash plus a warning —
never an invented rate (§11).

Seeding an older opening lot (symbol held before this journal existed)::

    trade.py buy IFX.DE 50 41.20 --ts 2026-01-15T10:30 --no-cash

``--ts`` without a timezone is interpreted in the display zone
(Europe/Berlin). A ``--no-cash`` row does not touch cash; a cash-tracked row
stores the resulting EUR cash amount in its note (``cash=<after>`` first,
then ``fx_rate=<rate>`` if converted, then the user note) so ``undo`` can
restore the exact value.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from skills.semifin.config import (
    load_watchlist_config,
    normalize_symbol,
)
from src.ccy import ccy_of, signed
from src.db import (
    holding_write,
    holdings_list,
    money,
    to_money,
    tx,
)
from src.depot import (
    DEPOT_PATH,
    _fifo_average,
    _mark_ccy,
    _mirror_fx_rates,
    load_depot_state,
    load_yaml_strict,
)
from src.display_time import DISPLAY_TZ, ts_local
from src.schemas import DepotState

DEFAULT_CURRENCY = "EUR"
CASH_TAG = "cash="
CASH_TAG_NOTE_RE = re.compile(r"^cash=([0-9.]+)(?: \| .*)?$")
#: foreign fills note ``cash=<after> | fx_rate=<rate> | <note>`` — undo reads
#: both tags from the pipe-separated parts; the cash regex keeps matching
#: because the cash tag stays first
_FX_TAG = "fx_rate="
#: undo refuses rows older than the newest entry of their symbol
_LIST_DEFAULT_LIMIT = 100
_LIST_MAX_LIMIT = 500


class TradeError(Exception):
    """User-facing rejection: printed as ``error <msg>`` (exit 1)."""


# --------------------------------------------------------------------------- #
# formatting helpers                                                           #
# --------------------------------------------------------------------------- #


_REPO_TOP = Path(__file__).resolve().parents[1]
#: offline FX candle stores (§7) — held-ccy → pair map from the watchlist
_CANDLES_DIR = _REPO_TOP / "data" / "candles"


def _fx_pairs() -> dict[str, str]:
    """Watchlist `fx:` map (quote ccy → yfinance pair); empty when absent."""
    cfg = load_watchlist_config()
    return dict(cfg.fx.pairs) if cfg.fx is not None else {}


_OFFLINE_RATES: dict[str, Decimal] | None = None


def set_offline_rates(rates: dict[str, Decimal] | None) -> None:
    """Swap the offline §7 rate source (tests: deterministic rates).

    ``None`` restores the real reader (data/candles EUR*.db stores)."""
    global _OFFLINE_RATES  # noqa: PLW0603 — module injectable, test-only
    _OFFLINE_RATES = rates


def _offline_rates() -> dict[str, Decimal]:
    """`{held_ccy: units of EUR per one unit}` from offline candle stores
    (§7.2d; the §7 EURUSD reference the supervisor already uses). Missing
    stores ⇒ the ccy is simply absent — cash conversion then warns, never
    invents (§11)."""
    if _OFFLINE_RATES is not None:
        return _OFFLINE_RATES
    return _mirror_fx_rates(_CANDLES_DIR, _fx_pairs(), "EUR")


def _rate_into_eur(ccy: str, rates: dict[str, Decimal]) -> Decimal | None:
    """Offline rate converting ``ccy`` amounts into EUR; 1 for EUR itself."""
    ccy_u = ccy.strip().upper()
    if ccy_u == "EUR":
        return Decimal("1")
    return rates.get(ccy_u)


#: display/storage quantum for the EUR cash delta (4 fractional digits)
_DELTA_QUANT = Decimal("0.0001")


def _rate_str(d: Decimal) -> str:
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _resolve_fill_currency(symbol: str, currency_arg: str | None) -> str:
    """Venue-quote fill currency (§7.2d): auto-derived from the §7.2
    suffix heuristic; ``--currency`` verifies (mismatch is an error naming
    the venue quote — NORI must never guess a foreign cash ccy)."""
    venue_ccy = _mark_ccy(symbol)
    if currency_arg is None:
        return venue_ccy
    arg_u = currency_arg.strip().upper()
    if arg_u != venue_ccy:
        raise TradeError(
            f"--currency {arg_u} does not match {symbol}'s venue quote "
            f"{venue_ccy} (§7.2d: prices are journalled in the venue "
            "currency — drop the flag or correct it)"
        )
    return venue_ccy


def _dec_arg(text: str, label: str) -> Decimal:
    try:
        d = Decimal(text.strip())
    except (InvalidOperation, ValueError):
        raise TradeError(f"{label} must be a decimal number, got {text!r}") from None
    if not d.is_finite():
        raise TradeError(f"{label} must be finite, got {text!r}")
    return d


def _fmt_amount(d: Decimal) -> str:
    """Plain trimmed decimal text (display only; storage keeps exact strings)."""
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _qty_str(text: str) -> str:
    d = _dec_arg(text, "qty")
    if d <= 0:
        raise TradeError(f"qty must be > 0, got {text!r}")
    return to_money(str(d))


def _price_str(text: str) -> str:
    d = _dec_arg(text, "price")
    if d < 0:
        raise TradeError(f"price must be >= 0, got {text!r}")
    return to_money(str(d))


def _fee_str(text: str | None) -> str:
    if text is None:
        return "0"
    d = _dec_arg(text, "--fee")
    if d < 0:
        raise TradeError(f"--fee must be >= 0, got {text!r}")
    return to_money(str(d))


def _iso_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _ts_arg(raw: str | None) -> str:
    """--ts to aware-UTC ISO seconds; naive input = Europe/Berlin wall time."""
    if raw is None:
        return _iso_now()
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError:
        raise TradeError(f"--ts must be an ISO 8601 timestamp, got {raw!r}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=DISPLAY_TZ)
    return dt.astimezone(UTC).replace(microsecond=0).isoformat()


def _today_str() -> str:
    return datetime.now(DISPLAY_TZ).date().isoformat()


# --------------------------------------------------------------------------- #
# symbol gate + journal lookups                                                #
# --------------------------------------------------------------------------- #


def _resolve_symbol(raw: str) -> str:
    """Normalize + ss11 gate (allowlist echo on rejection)."""
    sym = normalize_symbol(raw)
    wc = load_watchlist_config()
    if not wc.is_allowed(sym):
        allowed = ", ".join(sorted(wc.allowlist()))
        raise TradeError(f"unknown symbol '{sym}' - not in watchlist ({allowed})")
    return sym


def _rows(conn, symbol: str) -> list[dict]:
    return holdings_list(conn, symbol=symbol)


def _newest_id(rows: list[dict]) -> int | None:
    return max((int(r["id"]) for r in rows), default=None)


def _check_currency(rows: list[dict], ccy: str) -> None:
    """Rows of one symbol must keep one currency (FIFO prices otherwise mix)."""
    for row in rows:
        prev = str(row["currency"]).strip().upper()
        if prev != ccy:
            raise TradeError(
                f"currency mismatch: journalled {prev}, got {ccy} - "
                "one symbol keeps one currency"
            )


def _cash_after_note(note: str | None) -> Decimal | None:
    """Cash tracked-row note (``cash=<after> | ...``) -> the recorded after."""
    if note is None:
        return None
    m = CASH_TAG_NOTE_RE.match(note)
    if m is None:
        return None
    try:
        return Decimal(m.group(1))
    except InvalidOperation:
        return None


# --------------------------------------------------------------------------- #
# depot.yaml cash/as_of writer (line-targeted, comment-preserving)             #
# --------------------------------------------------------------------------- #


def load_cash_amounts(path: Path) -> tuple[str, dict[str, Decimal]]:
    """(account currency, {ccy: amount}) from depot.yaml - strict, no floats."""
    raw = load_yaml_strict(path)
    ccy = raw.get("currency")
    if not isinstance(ccy, str) or not ccy.strip().isalpha():
        raise TradeError(f"{path}: missing/invalid account 'currency' key")
    block = raw.get("cash")
    if not isinstance(block, dict) or not block:
        raise TradeError(f"{path}: the 'cash:' mapping must not be empty")
    amounts: dict[str, Decimal] = {}
    for key, value in block.items():
        if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
            raise TradeError(
                f"{path}: cash[{key}] is a float - use a quoted decimal string"
            )
        try:
            amounts[str(key).strip().upper()] = Decimal(value)  # type: ignore[arg-type]
        except (InvalidOperation, ValueError) as e:
            raise TradeError(
                f"{path}: cash[{key}] is not a decimal amount: {value!r}"
            ) from e
        if amounts[str(key).strip().upper()] < 0:
            raise TradeError(f"{path}: cash[{key}] must be >= 0")
    return ccy.strip().upper(), amounts


def update_depot_yaml(
    path: Path,
    cash_updates: dict[str, Decimal] | None = None,
    as_of_date: str | None = None,
) -> None:
    """Rewrite ``cash:`` amounts and/or the ``as_of`` line in depot.yaml.

    Line-targeted: everything else (comments, other keys, positions) is
    preserved byte-for-byte. All validation happens BEFORE the write; a
    failure leaves the file untouched.
    """
    cash_updates = cash_updates or {}
    if not cash_updates and as_of_date is None:
        raise TradeError("update_depot_yaml: nothing to update")
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)

    as_of_idx = _find_as_of_line(lines) if as_of_date is not None else None
    if as_of_date is not None and as_of_idx is None:
        raise TradeError(f"{path}: no 'as_of:' line found - cannot bump")

    if cash_updates:
        _assert_cash_keys(path, cash_updates)

    # second pass builds the new content with the validated targets
    out: list[str] = []
    for i, line in enumerate(lines):
        if as_of_idx is not None and i == as_of_idx:
            out.append(_replace_as_of(line, as_of_date or ""))
            continue
        out.append(_maybe_replace_cash(line, cash_updates))

    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text("".join(out), encoding="utf-8")
    tmp.replace(path)


def _find_as_of_line(lines: list[str]) -> int | None:
    for i, line in enumerate(lines):
        if re.match(r"^\s*as_of\s*:\s*\S", line):
            return i
    return None


def _assert_cash_keys(path: Path, updates: dict[str, Decimal]) -> None:
    """The target keys must exist NOW and the final amounts must be >= 0."""
    _, amounts = load_cash_amounts(path)
    for ccy, amount in updates.items():
        if ccy not in amounts:
            raise TradeError(
                f"{path}: cash key {ccy} missing - add it by hand (quoted "
                "decimal string), then retry"
            )
        if amount < 0:
            raise TradeError(f"{path}: cash[{ccy}] must be >= 0")


def _maybe_replace_cash(line: str, updates: dict[str, Decimal]) -> str:
    """``  EUR: "10000.00"  # comment`` -> same shape with the new amount."""
    if not updates or not line[0].isspace():
        return line
    body, nl, _tail = line.partition("\n")
    m = re.match(r"^(\s*[A-Za-z0-9]{3,8}\s*:\s*)([^\s#]+?)(\s*)(#.*)?(\s*)$", body)
    if m is None:
        return line
    prefix, old, gap, comment, tail = m.groups()
    ccy = prefix.strip().rstrip(":").strip().upper()
    if ccy not in updates:
        return line
    value = _fmt_amount(updates[ccy])
    if old.startswith('"'):
        value = f'"{value}"'
    return f"{prefix}{value}{gap}{comment or ''}{tail}{nl}"


def _replace_as_of(line: str, new_date: str) -> str:
    body, nl, _tail = line.partition("\n")
    m = re.match(r"^(\s*as_of\s*:\s*)(\S+)(\s.*)?$", body)
    assert m is not None
    return f"{m.group(1)}{new_date}{m.group(3) or ''}{nl}"


# --------------------------------------------------------------------------- #
# buy / sell                                                                   #
# --------------------------------------------------------------------------- #


def _record(args: argparse.Namespace, side: str) -> int:
    symbol = _resolve_symbol(args.symbol)
    qty_s = _qty_str(args.qty)
    price_s = _price_str(args.price)
    fee_s = _fee_str(args.fee)
    qty, price, fee = money(qty_s), money(price_s), money(fee_s)
    ts = _ts_arg(args.ts)

    yaml_path = Path(args.depot_yaml) if args.depot_yaml else DEPOT_PATH
    conn = _open_db(args.db)
    try:
        rows = _rows(conn, symbol)
        ccy = _resolve_fill_currency(symbol, args.currency)
        _check_currency(rows, ccy)
        held, _held_avg = _held(rows)
        if side == "SELL" and held <= 0:
            raise TradeError(
                f"{symbol} has no journalled history - record the opening lot "
                f"first: trade.py buy {symbol} <qty> <price> "
                "--ts <original-ts> --no-cash"
            )
        try:
            net, avg = _fifo_average(
                rows + [{"side": side, "qty": qty_s, "price": price_s}]
            )
        except ValueError as e:
            raise TradeError(str(e)) from None

        updates: dict[str, Decimal] = {}
        note = args.note
        cash_now: dict[str, Decimal] = {}
        base_ccy = "EUR"  # §7.2d: the account is EUR-settled — cash is EUR only
        rate_applied: Decimal | None = None
        if not args.no_cash:
            base_ccy, cash_now = load_cash_amounts(yaml_path)
            if base_ccy != "EUR":
                raise TradeError(
                    f"{yaml_path}: account currency is {base_ccy}, but the "
                    "EUR-only cash convention (§7.2d) requires EUR - fix the "
                    "'currency:' key before booking"
                )
            if "EUR" not in cash_now:
                raise TradeError(
                    f"{yaml_path}: cash key EUR missing - add it by hand "
                    "(quoted decimal string), then retry"
                )
            if ccy == "EUR":
                rate_applied = Decimal("1")
            else:
                # Venue quote ≠ EUR: convert the fill into EUR via the
                # offline §7 rate, or --fx-rate (broker-exact, echoed).
                if args.fx_rate is not None:
                    rate_applied = _dec_arg(args.fx_rate, "--fx-rate")
                    if rate_applied <= 0:
                        raise TradeError(f"--fx-rate must be > 0, got {args.fx_rate!r}")
                else:
                    rate_applied = _rate_into_eur(ccy, _offline_rates())
                if rate_applied is None:
                    print(
                        f"warning: no offline FX rate for {ccy} and no "
                        "--fx-rate - fill journalled WITHOUT touching cash; "
                        f"correct it later: trade.py cash EUR <actual>"
                    )
                    args = argparse.Namespace(**{**vars(args), "no_cash": True})
            if rate_applied is not None:
                delta_eur = (
                    -(qty * price + fee) if side == "BUY" else (qty * price - fee)
                )
                delta = (delta_eur * rate_applied).quantize(
                    _DELTA_QUANT, rounding=ROUND_DOWN if side == "BUY" else ROUND_UP
                )
                after = cash_now["EUR"] + delta
                if after < 0:
                    hint = "fix the balance first: trade.py cash EUR <actual>"
                    label = "buy" if side == "BUY" else "sell"
                    raise TradeError(
                        f"{label} would drive cash EUR below zero "
                        f"(€{_fmt_amount(cash_now['EUR'])} -> "
                        f"€{_fmt_amount(after)}) - {hint}, or use --no-cash"
                    )
                updates["EUR"] = after
        elif note is not None and note.strip().startswith(CASH_TAG):
            raise TradeError(
                f"--note may not start with '{CASH_TAG}' (reserved for "
                "cash-tracked rows)"
            )

        if args.dry_run:
            _print_dry_run(
                side,
                symbol,
                qty_s,
                price_s,
                fee_s,
                ccy,
                updates,
                net,
                avg,
                rate=rate_applied if ccy != "EUR" else None,
                eur_delta=(updates["EUR"] - cash_now["EUR"] if updates else None),
            )
            return 0

        if updates:
            # §7.2d note shape: cash=<after-EUR> first (existing regex),
            # conversion rate second, user note last
            fx_part = (
                f" | {_FX_TAG}{_rate_str(rate_applied)}"
                if rate_applied is not None and ccy != "EUR"
                else ""
            )
            note = f"{CASH_TAG}{_fmt_amount(updates['EUR'])}{fx_part}" + (
                f" | {note}" if note else ""
            )

        with tx(conn):
            row_id = holding_write(
                conn, ts, symbol, side, qty_s, price_s, ccy, fee_s, note
            )

        as_of = _today_str()
        try:
            update_depot_yaml(yaml_path, updates, as_of)
        except (TradeError, OSError) as e:
            print(
                f"warning: ledger row {row_id} recorded but cash NOT updated "
                f"({e}) - fix the file, then trade.py undo {row_id}"
            )
            cash_str = None
        else:
            cash_str = (
                f"{_fmt_amount(cash_now['EUR'])}->{_fmt_amount(updates['EUR'])}"
                if updates
                else None
            )

        payload = _json_record(
            side,
            symbol,
            row_id,
            qty_s,
            price_s,
            fee_s,
            ccy,
            cash_str,
            net,
            avg,
            cash_failed=cash_str is None and not args.no_cash,
            rate=rate_applied if ccy != "EUR" else None,
        )
        if args.json:
            print(f"ok {json.dumps(payload, sort_keys=True)}")
        else:
            _print_record(
                side,
                symbol,
                row_id,
                qty_s,
                price_s,
                fee_s,
                ccy,
                cash_str,
                net,
                avg,
                rate=rate_applied if ccy != "EUR" else None,
            )
        return 0
    finally:
        conn.close()


def _held(rows: list[dict]) -> tuple[Decimal, Decimal]:
    """Current journalled (net, fifo_avg) of a symbol; (0,0) with no rows."""
    if not rows:
        return Decimal("0"), Decimal("0")
    try:
        return _fifo_average(list(rows))
    except ValueError as e:
        raise TradeError(str(e)) from None


def _open_db(path: str | None):
    from src.db import open as db_open

    return db_open(path)


def _print_record(
    side: str,
    symbol: str,
    row_id: int,
    qty_s: str,
    price_s: str,
    fee_s: str,
    ccy: str,
    cash_str: str | None,
    net: Decimal,
    avg: Decimal,
    rate: Decimal | None = None,
) -> None:
    print(
        f"ok {row_id} {symbol} {side} {_fmt_amount(Decimal(qty_s))} @ "
        f"{signed(Decimal(price_s), ccy)} fee {signed(Decimal(fee_s), ccy)}"
    )
    if rate is not None:
        print(f"fill converted to EUR at {_rate_str(rate)} {ccy}/EUR")
    if cash_str is not None:
        before, _sep, after = cash_str.partition("->")
        print(f"cash €{before} -> €{after}")
    else:
        print("cash untouched (--no-cash)")
    if net > 0:
        print(f"position {symbol} {_fmt_amount(net)} @ " f"{signed(avg, ccy)} (FIFO)")
    else:
        print(f"position {symbol} closed")


def _print_dry_run(
    side: str,
    symbol: str,
    qty_s: str,
    price_s: str,
    fee_s: str,
    ccy: str,
    updates: dict[str, Decimal],
    net: Decimal,
    avg: Decimal,
    rate: Decimal | None = None,
    eur_delta: Decimal | None = None,
) -> None:
    print(
        f"would record: {symbol} {side} {_fmt_amount(Decimal(qty_s))} @ "
        f"{signed(Decimal(price_s), ccy)} fee {signed(Decimal(fee_s), ccy)}"
    )
    if rate is not None:
        print(f"fill converted to EUR at {_rate_str(rate)} {ccy}/EUR")
    if eur_delta is not None:
        sign = "+" if eur_delta >= 0 else ""
        print(f"cash €{sign}{_fmt_amount(eur_delta)} -> applied")
    else:
        print("cash untouched (--no-cash)")
    if net > 0:
        print(
            f"position after: {symbol} {_fmt_amount(net)} @ "
            f"{signed(avg, ccy)} (FIFO)"
        )
    else:
        print("position after: closed")
    print("(nothing written)")


def _json_record(
    side: str,
    symbol: str,
    row_id: int,
    qty_s: str,
    price_s: str,
    fee_s: str,
    ccy: str,
    cash_str: str | None,
    net: Decimal,
    avg: Decimal,
    cash_failed: bool,
    rate: Decimal | None = None,
) -> dict:
    payload = {
        "cmd": side.lower(),
        "id": row_id,
        "symbol": symbol,
        "side": side,
        "qty": qty_s,
        "price": price_s,
        "fee": fee_s,
        "currency": ccy,
        "position_qty": _fmt_amount(net),
        "position_avg": _fmt_amount(avg),
    }
    if rate is not None:
        payload["fx_rate"] = _rate_str(rate)
    if cash_str is not None:
        before, _sep, after = cash_str.partition("->")
        payload["cash_before"] = before
        payload["cash_after"] = after
    if cash_failed:
        payload["cash_updated"] = False
    return payload


# --------------------------------------------------------------------------- #
# undo / cash / list / show                                                    #
# --------------------------------------------------------------------------- #


def _undo_restore(row: dict) -> tuple[Decimal | None, str]:
    """Pre-fill cash implied by a cash-tracked row -> (before, ccy).

    The note records ``cash=<after>`` (foreign fills additionally
    ``fx_rate=<rate>`` first); undoing the row means restoring the balance
    the account had BEFORE it: BUY before = after + qty*price*rate + fee*rate,
    SELL before = after - (qty*price - fee)*rate. The rate multiplies the
    whole EUR delta — every stored cash tag is already EUR (§7.2d).
    """
    raw = _cash_after_note(row["note"])
    if raw is None:
        return None, ""
    after = raw
    qty = money(str(row["qty"]))
    price = money(str(row["price"]))
    fee = money(str(row["fee"]))
    assert qty is not None and price is not None and fee is not None
    rate = _row_fx_rate(row["note"])
    if str(row["side"]).upper() == "BUY":
        before = after + (qty * price + fee) * rate
    else:
        before = after - (qty * price - fee) * rate
    if before < 0:
        raise TradeError(
            f"row {row['id']}: inconsistent cash tag (€{_fmt_amount(after)}) - "
            "cannot restore"
        )
    return before, "EUR"


def _row_fx_rate(note: str | None) -> Decimal:
    """Rate from a foreign fill's ``fx_rate=<rate>`` note tag; 1 otherwise.

    The tag sits in the pipe-separated parts (``cash=… | fx_rate=… | note``);
    a malformed numeric tag is a broken row (hand edit) — refuse loudly
    rather than silently restoring the wrong balance."""
    if note is None:
        return Decimal("1")
    for chunk in note.strip().split("|"):
        part = chunk.strip()
        if part.startswith(_FX_TAG):
            try:
                rate = Decimal(part[len(_FX_TAG) :])
            except InvalidOperation as e:
                raise TradeError(f"row note: bad fx_rate tag in {note!r}") from e
            if rate <= 0:
                raise TradeError(f"row note: non-positive fx_rate in {note!r}")
            return rate
    return Decimal("1")


def _undo(args: argparse.Namespace) -> int:
    yaml_path = Path(args.depot_yaml) if args.depot_yaml else DEPOT_PATH
    conn = _open_db(args.db)
    try:
        row = conn.execute("SELECT * FROM holdings WHERE id = ?", (args.id,)).fetchone()
        if row is None:
            raise TradeError(f"no ledger row with id {args.id}")
        entry = dict(row)
        symbol = str(entry["symbol"])
        newest = _newest_id(_rows(conn, symbol))
        assert newest is not None
        if int(entry["id"]) != newest:
            raise TradeError(
                f"row {entry['id']} is not the newest {symbol} entry - "
                f"undo newest-first (newest entry: id {newest})"
            )
        qty = _fmt_amount(Decimal(str(entry["qty"])))
        ccy = str(entry["currency"]).upper()
        price = signed(Decimal(str(entry["price"])), ccy)
        detail = f"{symbol} {entry['side']} {qty} @ {price}"
        try:
            restore, ccy = _undo_restore(entry)
        except TradeError as e:
            print(f"error: {e}")
            return 1
        if args.dry_run:
            print(f"would remove: {detail}")
            print(
                f"cash would be restored to {signed(restore, ccy)}"
                if restore is not None
                else "no cash tag on row - cash untouched"
            )
            print("(nothing written)")
            return 0

        with tx(conn):
            conn.execute("DELETE FROM holdings WHERE id = ?", (args.id,))
        if restore is None:
            print(f"ok removed {entry['id']} {detail}")
            print("no cash tag on row - cash untouched")
            return 0
        try:
            update_depot_yaml(yaml_path, {ccy: restore}, _today_str())
        except (TradeError, OSError) as e:
            print(
                f"warning: row {entry['id']} deleted but cash restore failed "
                f"({e}) - set it by hand: trade.py cash {ccy} "
                f"{signed(restore, ccy)}"
            )
            return 0
        print(f"ok removed {entry['id']} {detail}")
        print(f"cash {ccy} restored: {signed(restore, ccy)}")
        return 0
    finally:
        conn.close()


def _set_cash(args: argparse.Namespace) -> int:
    ccy = args.currency.strip().upper()
    if not ccy.isalpha() or not (3 <= len(ccy) <= 8):
        raise TradeError(f"currency must be an alpha code like EUR: {ccy!r}")
    if ccy != "EUR":
        raise TradeError(
            f"cash {ccy} not supported - the account is EUR-settled and EUR "
            "is the only cash currency (§7.2d)"
        )
    amount = _dec_arg(args.amount, "amount")
    if amount < 0:
        raise TradeError(f"amount must be >= 0, got {args.amount!r}")
    yaml_path = Path(args.depot_yaml) if args.depot_yaml else DEPOT_PATH
    _, amounts = load_cash_amounts(yaml_path)
    if ccy not in amounts:
        raise TradeError(
            f"cash {ccy} not tracked in {yaml_path} - add the key by hand "
            "(quoted decimal string), then retry"
        )
    if args.dry_run:
        print(
            f"would set cash {ccy} = {signed(amount, ccy)} "
            f"(was {signed(amounts[ccy], ccy)})"
        )
        print("(nothing written)")
        return 0
    update_depot_yaml(yaml_path, {ccy: amount}, _today_str())
    print(f"ok cash {ccy} = {signed(amount, ccy)} (was {signed(amounts[ccy], ccy)})")
    return 0
    return 0


def _list(args: argparse.Namespace) -> int:
    conn = _open_db(args.db)
    try:
        sym = normalize_symbol(args.symbol) if args.symbol else None
        limit = max(1, min(args.limit, _LIST_MAX_LIMIT))
        rows = holdings_list(conn, symbol=sym, limit=limit)
        if args.json:
            print(
                "ok "
                + json.dumps(
                    {
                        "cmd": "list",
                        "rows": [
                            {
                                "id": int(r["id"]),
                                "ts": str(r["ts"]),
                                "symbol": str(r["symbol"]),
                                "side": str(r["side"]),
                                "qty": str(r["qty"]),
                                "price": str(r["price"]),
                                "fee": str(r["fee"]),
                                "currency": str(r["currency"]),
                                "note": r["note"],
                            }
                            for r in rows
                        ],
                    },
                    sort_keys=True,
                )
            )
            return 0
        if not rows:
            print("ok (no journalled rows)")
            return 0
        for r in rows:
            note = f"  {r['note']}" if r["note"] else ""
            row_ccy = str(r["currency"])
            print(
                f"{r['id']:>4}  {ts_local(str(r['ts']))}  {r['symbol']:<8}  "
                f"{r['side']:<4}  {_fmt_amount(Decimal(str(r['qty'])))} @ "
                f"{signed(Decimal(str(r['price'])), row_ccy)}  fee "
                f"{signed(Decimal(str(r['fee'])), row_ccy)}{note}"
            )
        return 0
    finally:
        conn.close()


def _state_payload(state: DepotState) -> dict:
    return {
        "as_of": state.as_of,
        "currency": state.currency,
        "cash": {c: _fmt_amount(v) for c, v in state.cash.items()},
        "positions": [
            {
                "symbol": p.symbol,
                "qty": _fmt_amount(p.qty),
                "avg_price": _fmt_amount(p.avg_price),
                "source": p.source,
            }
            for p in state.positions
        ],
        "stale": state.stale,
    }


def _show(args: argparse.Namespace) -> int:
    yaml_path = Path(args.depot_yaml) if args.depot_yaml else DEPOT_PATH
    conn = _open_db(args.db)
    try:
        state = load_depot_state(conn, depot_path=yaml_path, mirror=False)
    finally:
        conn.close()
    if args.json:
        print(
            "ok " + json.dumps({"cmd": "show", **_state_payload(state)}, sort_keys=True)
        )
        return 0
    stale = "stale" if state.stale else "fresh"
    print(f"as_of {state.as_of} ({stale})")
    cash_txt = " / ".join(f"€{v}" for _c, v in sorted(state.cash.items()))
    print(f"cash EUR {cash_txt}")
    if not state.positions:
        print("positions: (none)")
    else:
        print("positions:")
        for p in state.positions:
            p_ccy = ccy_of(p.symbol)
            print(
                f"  {p.symbol:<8} qty {_fmt_amount(p.qty)} @ "
                f"{signed(p.avg_price, p_ccy)} (source={p.source})"
            )
    return 0


def _help(_args: argparse.Namespace) -> int:
    print(__doc__.strip())
    return 0


# --------------------------------------------------------------------------- #
# argparse                                                                     #
# --------------------------------------------------------------------------- #


def _add_trade_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--fee", help="broker fee charged with this fill")
    p.add_argument(
        "--currency",
        help="fill currency - verification only; the venue quote is "
        "auto-derived (§7.2d)",
    )
    p.add_argument(
        "--fx-rate",
        help="EUR per one unit of the fill currency - overrides the offline "
        "§7 rate (echoed in output and on the row note)",
    )
    p.add_argument("--ts", help="fill timestamp, ISO 8601 (default: now)")
    p.add_argument("--note", help="free-text note stored on the ledger row")
    p.add_argument(
        "--no-cash",
        action="store_true",
        help="do not touch depot.yaml cash (e.g. seeding an older opening lot)",
    )
    p.add_argument("--dry-run", action="store_true", help="preview; writes nothing")
    p.add_argument("--json", action="store_true", help="ok {json} first line")
    p.add_argument("--depot-yaml", help=argparse.SUPPRESS)


def _add_db_flag(p: argparse.ArgumentParser) -> None:
    p.add_argument("--db", help="path to state.db (default data/state.db)")


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="trade.py",
        description="Record executed broker fills into the depot journal "
        "(proposals-only workspace - never places orders).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_buy = sub.add_parser("buy", help="record an executed BUY fill")
    p_buy.add_argument("symbol")
    p_buy.add_argument("qty")
    p_buy.add_argument("price")
    _add_trade_flags(p_buy)
    _add_db_flag(p_buy)

    p_sell = sub.add_parser("sell", help="record an executed SELL fill")
    p_sell.add_argument("symbol")
    p_sell.add_argument("qty")
    p_sell.add_argument("price")
    _add_trade_flags(p_sell)
    _add_db_flag(p_sell)

    p_undo = sub.add_parser("undo", help="remove the newest entry of a symbol")
    p_undo.add_argument("id", type=int, help="ledger row id (from 'list')")
    p_undo.add_argument("--json", action="store_true")
    p_undo.add_argument("--dry-run", action="store_true")
    p_undo.add_argument("--depot-yaml", help=argparse.SUPPRESS)
    _add_db_flag(p_undo)

    p_cash = sub.add_parser("cash", help="set the account cash balance")
    p_cash.add_argument("currency")
    p_cash.add_argument("amount")
    p_cash.add_argument("--json", action="store_true")
    p_cash.add_argument("--dry-run", action="store_true")
    p_cash.add_argument("--depot-yaml", help=argparse.SUPPRESS)
    _add_db_flag(p_cash)

    p_list = sub.add_parser("list", help="list journalled rows (newest last)")
    p_list.add_argument("--symbol", help="filter by symbol, e.g. IFX.DE")
    p_list.add_argument("--limit", type=int, default=_LIST_DEFAULT_LIMIT)
    p_list.add_argument("--json", action="store_true")
    _add_db_flag(p_list)

    p_show = sub.add_parser("show", help="merged depot state (yaml + ledger)")
    p_show.add_argument("--json", action="store_true")
    p_show.add_argument("--depot-yaml", help=argparse.SUPPRESS)
    _add_db_flag(p_show)

    sub.add_parser("help", help="show this help")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = _parse_args(argv)
        handlers = {
            "buy": _record_buy,
            "sell": _record_sell,
            "undo": _undo,
            "cash": _set_cash,
            "list": _list,
            "show": _show,
            "help": _help,
        }
        handler = handlers[args.cmd]
        return handler(args)
    except TradeError as e:
        print(f"error: {e}")
        return 1


def _record_buy(args: argparse.Namespace) -> int:
    return _record(args, "BUY")


def _record_sell(args: argparse.Namespace) -> int:
    return _record(args, "SELL")


if __name__ == "__main__":
    raise SystemExit(main())
