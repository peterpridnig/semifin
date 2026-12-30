"""DepotState loader/merger (full-proposal.md §7.2, step [S08c]).

Two sources, one merged :class:`src.schemas.DepotState`:

1. ``config/depot.yaml`` — user-owned hand edit (primary source): cash and
   per-symbol ``qty``/``avg_price`` rows with an ``as_of`` freshness anchor.
2. ``data/state.db`` ``holdings`` ledger — the user-recorded trade journal
   (``db.holding_write``). When the ledger covers a symbol, qty and the
   FIFO average price are recomputed from ledger trades and OVERRIDE the
   yaml row for that symbol; cash is ALWAYS taken from the yaml (only the
   ledger knows fees, the config knows the account balance).

``as_of`` = the OLDER of (yaml as_of, newest ledger entry). Freshness gate:
``as_of`` older than ``freshness_days`` (default 7) ⇒ ``stale=True`` — the
proposal builder then falls back to ``capital_pct`` sizing and R1/R2 caps
are evaluated at half their limits; a stale depot shrinks proposals, it
never vetoes by itself (§7.2).

Discipline: the computed snapshot is mirrored READ-ONLY into the
``depot_snapshot`` table via ``db.depot_snapshot_replace`` (§5.3 pull
HOWTO); the loader never writes ``holdings`` or contacts the §11 API gate
domain. All money values are ``decimal.Decimal`` — floats are rejected the
same way ``src/db.to_money`` rejects them (§11)."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from skills.semifin.config import load_watchlist_config
from src.candles import candle_path
from src.db import depot_snapshot_replace, holdings_list
from src.schemas import DepotPosition, DepotState


def _normalize_symbol(value: str) -> str:
    """Local normalize: strip + inner-space collapse + upper (§11 allowlist
    form; the canonical implementation lives in skills/semifin/config.py)."""
    return " ".join(str(value).split()).upper()


DEPOT_PATH = Path(__file__).resolve().parents[1] / "config" / "depot.yaml"

KILL_SWITCH_FRESHNESS_PCT = Decimal("0")
#: default stale window (days) — overridable in depot.yaml as ``freshness_days``
DEFAULT_FRESHNESS_DAYS = 7


# --------------------------------------------------------------------------- #
# depot.yaml model — money arrives as str (or int); floats are rejected         #
# --------------------------------------------------------------------------- #
# YAML is parsed with a strict loader detached from implicit resolvers
# (mirrors skills/semifin/config.py::_StrictSafeLoader): `2026-12-20` stays a
# string (NOT a datetime.date — which would trip the before-validator the
# same way plain floats would) and `1500.00` stays a string — the decimal
# rejection of parsed floats (§11) is then exercised for real inputs. YAML
# duplicate keys are rejected (PyYAML's default silently last-wins).


class _StrictSafeLoader(yaml.SafeLoader):
    pass


_StrictSafeLoader.yaml_implicit_resolvers = {
    k: [] for k in yaml.SafeLoader.yaml_implicit_resolvers
}


def _build_strict_loader() -> type[_StrictSafeLoader]:
    def construct_mapping(loader: yaml.Loader, node: yaml.Node, deep: bool = False):
        seen: set[object] = set()
        for key_node, _ in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate YAML key: {key!r}", node.start_mark
                )
            seen.add(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)

    _StrictSafeLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_mapping
    )
    return _StrictSafeLoader


StrictSafeLoader = _build_strict_loader()


def load_yaml_strict(path: Path) -> dict[str, object]:
    with open(path, encoding="utf-8") as fh:
        raw = yaml.load(fh, Loader=StrictSafeLoader)
    if not isinstance(raw, dict):
        raise TypeError(f"{path}: expected a YAML mapping at top level")
    return raw


def _to_decimal(value: object, label: str) -> Decimal:
    """Strict decimal parse: Decimal | str | int only — mirrors to_money (§11)."""
    if isinstance(value, bool) or not isinstance(value, (Decimal, str, int)):
        raise ValueError(f"{label}: not a decimal money value (§11): {value!r}")
    try:
        d = Decimal(value)  # type: ignore[arg-type] — guarded above
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"{label}: not a decimal money value (§11): {value!r}") from e
    if not d.is_finite():
        raise ValueError(f"{label}: not a finite money value (§11): {value!r}")
    return d


class _CashEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currency: str
    amount: Decimal


class _DepotPositionCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str
    qty: Decimal
    avg_price: Decimal

    @field_validator("symbol")
    @classmethod
    def _norm_symbol(cls, v: str) -> str:
        return str(_normalize_symbol(v))

    @field_validator("qty", "avg_price", mode="before")
    @classmethod
    def _strict_decimal(cls, v: object, info) -> Decimal:
        return _to_decimal(v, f"positions.{info.field_name}")

    @model_validator(mode="after")
    def _positive_qty(self) -> _DepotPositionCfg:
        if self.qty <= 0:
            raise ValueError(f"negative or zero qty for {self.symbol}: {self.qty}")
        if self.avg_price < 0:
            raise ValueError(f"negative avg_price for {self.symbol}: {self.avg_price}")
        return self


class _DepotCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of: str
    currency: str
    cash: list[_CashEntry]
    positions: list[_DepotPositionCfg] = Field(default_factory=list)
    freshness_days: int = DEFAULT_FRESHNESS_DAYS

    @field_validator("as_of", mode="before")
    @classmethod
    def _iso_date(cls, v: object) -> str:
        if isinstance(v, str) and len(v) >= 10 and _parse_date(v[:10]) is not None:
            return v[:10]
        raise ValueError(f"as_of must be an ISO date (YYYY-MM-DD), got {v!r}")

    @field_validator("currency")
    @classmethod
    def _currency_form(cls, v: str) -> str:
        if not v.strip().isalpha() or not (3 <= len(v.strip()) <= 8):
            raise ValueError(f"currency must be an alpha code like EUR: {v!r}")
        return v.strip().upper()

    @field_validator("cash", mode="before")
    @classmethod
    def _cash_map(cls, v: object) -> list[_CashEntry]:
        if isinstance(v, dict):
            if not v:
                raise ValueError("cash must not be empty (builder needs a cash figure)")
            out: list[_CashEntry] = []
            for raw_ccy, raw_amount in v.items():
                ccy = str(raw_ccy).strip().upper()
                if not ccy.isalpha() or not (3 <= len(ccy) <= 8):
                    raise ValueError(
                        f"cash currency key must be an alpha code: {raw_ccy!r}"
                    )
                out.append(
                    _CashEntry(
                        currency=ccy, amount=_to_decimal(raw_amount, f"cash[{ccy}]")
                    )
                )
            return out
        raise ValueError("cash must be a currency → amount mapping")

    @field_validator("freshness_days")
    @classmethod
    def _freshness_positive(cls, v: int) -> int:
        if v < 1 or v > 365:
            raise ValueError(f"freshness_days must be 1..365, got {v}")
        return v

    @model_validator(mode="after")
    def _no_duplicate_symbols(self) -> _DepotCfg:
        seen: set[str] = set()
        for pos in self.positions:
            if pos.symbol in seen:
                raise ValueError(
                    f"duplicate position symbol in depot.yaml: {pos.symbol}"
                )
            seen.add(pos.symbol)
        return self


def _parse_date(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# Ledger recompute (FIFO)                                                      #
# --------------------------------------------------------------------------- #


def _ledger_decimal(value: object, label: str) -> Decimal:
    """Decode a stored ledger money column (decimal-string) to Decimal."""
    d = _to_decimal(value, label)
    return d


def _fifo_average(trades: list[dict]) -> tuple[Decimal, Decimal]:
    """(net_qty, fifo_avg_price) from chronological BUY/SELL rows.

    Returns ``(0, 0)`` for a fully-closed position. Raises ValueError when a
    SELL exposes a flat/negative book (the ledger history is broken — §7.2
    rejection policy covers negative quantities at DB-write time too; the
    loader still refuses to build a state on incoherent history).
    """
    lots: list[list[Decimal]] = []  # mutable [qty, price] lots
    net = Decimal("0")
    cost = Decimal("0")
    for tr in trades:
        side = str(tr["side"]).upper()
        qty = _ledger_decimal(tr["qty"], "holdings.qty")
        price = _ledger_decimal(tr["price"], "holdings.price")
        if qty <= 0:
            raise ValueError(f"holdings ledger: non-positive qty row id={tr.get('id')}")
        if price < 0:
            raise ValueError(f"holdings ledger: negative price row id={tr.get('id')}")
        if side == "BUY":
            lots.append([qty, price])
            net += qty
            cost += qty * price
        else:  # SELL
            remaining = qty
            while remaining > 0 and lots:
                lot_qty, lot_price = lots[0]
                take = min(remaining, lot_qty)
                remaining -= take
                net -= take
                cost -= take * lot_price
                if take == lot_qty:
                    lots.pop(0)
                else:
                    lots[0][0] = lot_qty - take
            if remaining > 0:
                raise ValueError(
                    f"holdings ledger: SELL exceeds held qty at row id={tr.get('id')}"
                )
    if net <= 0:
        return Decimal("0"), Decimal("0")
    return net, cost / net


# --------------------------------------------------------------------------- #
# Merge                                                                        #
# --------------------------------------------------------------------------- #


def _iso_date_text(d: date) -> str:
    return d.isoformat()


def _older_as_of(yaml_as_of: str, newest_ledger_ts: str | None) -> tuple[str, bool]:
    """§7.2 rule: as_of = older of (yaml as_of, newest ledger entry).

    Returns ``(as_of, ledger_newer)`` where ``ledger_newer`` marks the
    ledger containing entries strictly newer than the yaml anchor.
    """
    if newest_ledger_ts is None:
        return yaml_as_of, False
    ledger_date = (
        newest_ledger_ts[:10] if newest_ledger_ts[:10] else newest_ledger_ts
    ).strip()[:10]
    try:
        ledger_d = date.fromisoformat(ledger_date)
    except ValueError as e:
        raise ValueError(f"holdings ledger: unparseable ts {newest_ledger_ts!r}") from e
    yaml_d = date.fromisoformat(yaml_as_of)  # validated by _DepotCfg
    if ledger_d > yaml_d:
        return yaml_as_of, True
    return (ledger_d.isoformat(), False)


def load_depot_yaml(path: Path | str | None = None) -> _DepotCfg:
    """Load + validate config/depot.yaml (user-owned primary source).

    Every position symbol must be inside the §11 watchlist allowlist
    (skills/semifin/config.py loader) — a depot cannot inject a symbol the
    news/candles pipeline is not allowlisted for.
    """
    p = Path(path) if path is not None else DEPOT_PATH
    cfg = _DepotCfg.model_validate(load_yaml_strict(p))
    unknown = [
        pos.symbol
        for pos in cfg.positions
        if not load_watchlist_config().is_allowed(pos.symbol)
    ]
    if unknown:
        raise ValueError(
            "depot.yaml: symbols not in the §11 watchlist allowlist:"
            + " "
            + ", ".join(sorted(unknown))
        )
    return cfg


def _normalize_symbol(raw: str) -> str:
    return " ".join(str(raw).split()).upper()


def build_depot_state(
    cfg: _DepotCfg,
    ledger_rows: list[dict],
    *,
    now: datetime | None = None,
) -> DepotState:
    """Merge yaml + ledger rows into a DepotState (§7.2 merging rules).

    ``ledger_rows`` must be chronological (oldest first — db.holdings_list
    order). Symbols covered by the ledger OVERRIDE their yaml row; symbols
    journalled on the ledger but absent from the yaml positions list
    (S24 CLI-recorded fills) surface as ``source="ledger"`` positions as
    well. Pure function: no DB access, no clock reads (``now`` injectable
    for the freshness gate).
    """
    now = now or datetime.now(UTC)
    # Per-symbol ledger coverage (§7.2: ledger overrides when it covers it).
    by_symbol: dict[str, list[dict]] = {}
    newest_ts: str | None = None
    newer_count = 0
    for row in ledger_rows:
        sym = _normalize_symbol(str(row["symbol"]))
        by_symbol.setdefault(sym, []).append(row)
        ts = str(row["ts"])
        if newest_ts is None or ts > newest_ts:
            newest_ts = ts
        newer_count += 1 if ts[:10] > cfg.as_of else 0

    positions: list[DepotPosition] = []
    for pos in sorted(cfg.positions, key=lambda p: p.symbol):
        if pos.symbol in by_symbol:
            qty, avg = _fifo_average(by_symbol[pos.symbol])
            if qty > 0:
                positions.append(
                    DepotPosition(
                        symbol=pos.symbol, qty=qty, avg_price=avg, source="ledger"
                    )
                )
        else:
            positions.append(
                DepotPosition(
                    symbol=pos.symbol,
                    qty=pos.qty,
                    avg_price=pos.avg_price,
                    source="yaml",
                )
            )
    # Ledger-only symbols (S24 CLI-recorded fills for symbols absent from
    # the yaml positions list) surface as ledger positions too - a first
    # CLI buy against ``positions: []`` must still show up.
    yaml_syms = {pos.symbol for pos in cfg.positions}
    for sym in sorted(set(by_symbol) - yaml_syms):
        qty, avg = _fifo_average(by_symbol[sym])
        if qty > 0:
            positions.append(
                DepotPosition(symbol=sym, qty=qty, avg_price=avg, source="ledger")
            )

    cash = {entry.currency: entry.amount for entry in cfg.cash}
    base = cfg.currency.strip().upper()
    foreign = sorted(c for c in cash if c.strip().upper() != base)
    if foreign:
        # §7.2d EUR-only convention: cash lives in the base currency only —
        # a foreign key means a stale multi-currency depot.yaml to migrate.
        raise ValueError(
            f"depot cash has non-base keys {', '.join(foreign)} (base "
            f"{base}) - the EUR-only cash convention (§7.2d) keeps one "
            "balance in the account currency; fold foreign balances into "
            f"{base} and remove the extra cash: keys"
        )
    as_of, ledger_newer = _older_as_of(cfg.as_of, newest_ts)

    # Freshness gate (§7.2): as_of older than freshness_days ⇒ stale.
    threshold = now.date() - timedelta(days=cfg.freshness_days)
    stale = _parse_date(as_of) is None or _parse_date(as_of) < threshold  # type: ignore[operator]

    return DepotState(
        as_of=as_of,
        currency=cfg.currency,
        cash=cash,
        positions=positions,
        stale=stale,
        ledger_newer_rows=newer_count if ledger_newer else 0,
        newest_ledger_ts=newest_ts,
    )


def load_depot_state(
    conn: sqlite3.Connection | None = None,
    *,
    depot_path: Path | str | None = None,
    now: datetime | None = None,
    mirror: bool = True,
    marks_dir: Path | str | None = None,
    fx_pairs: Mapping[str, str] | None = None,
) -> DepotState:
    """Full loader: yaml + holdings ledger → merged DepotState.

    When ``conn`` is given the computed snapshot is mirrored into the
    read-only ``depot_snapshot`` table via ``db.depot_snapshot_replace``
    (§5.3); ``holdings`` is never written. Pass ``mirror=False`` for pure
    in-memory use.

    Opt-in price marks: with ``marks_dir`` pointing at ``data/candles``
    the mirrored snapshot additionally carries ``value_*``/``mark_ts_*``
    and (when fully priced offline) ``cash_in_base``/``total_equity`` —
    ``fx_pairs`` maps each non-base cash currency to its candle pair
    (e.g. ``{"USD": "EURUSD=X"}``; §7.2 marks).

    Threading: the mirror write goes through ``db.tx`` (BEGIN IMMEDIATE —
    single-writer design, runtime plan §6); call this loader from the
    supervisor thread only, never from agent worker threads.
    """
    cfg = load_depot_yaml(depot_path)
    rows = holdings_list(conn) if conn is not None else []
    state = build_depot_state(cfg, rows, now=now)
    if mirror and conn is not None:
        # Supervisor thread only: tx() takes the single-writer IMMEDIATE
        # transaction without the shared-connection _WRITE_LOCK (§6 single
        # writer; S08/S08d call sites are supervisor context).
        mirror_snapshot(conn, state, marks_dir, fx_pairs)
    return state


# --------------------------------------------------------------------------- #
# opt-in price marks (§7.2): offline candle closes → value_* / mark_ts_*       #
# --------------------------------------------------------------------------- #
# The supervisor's proposal cycle enriches the mirror with mark-to-market
# data so the §5.3 digest can show money + stock without touching a network
# API (§11: last CLOSE from data/candles per-symbol stores only). Keys are
# deliberately NOT qty_/avg_/src_/cash_ prefixed — src/risk.py aggregates
# exactly those into the kill-switch reference (§8.2).

_MARK_CCY_SUFFIX: tuple[tuple[str, str], ...] = ((".DE", "EUR"), (".SW", "CHF"))
#: marks are displayed money (digest) — rounded to the cent, deterministically
_MONEY_QUANT = Decimal("0.01")


def _mark_ccy(symbol: str) -> str:
    """Position's entry currency via the §7.2 suffix heuristic (same rule
    scripts/propose.py::_quote_currency documents: .DE → EUR, .SW → CHF,
    otherwise USD)."""
    text = _normalize_symbol(symbol)
    for suffix, ccy in _MARK_CCY_SUFFIX:
        if text.endswith(suffix):
            return ccy
    return "USD"


def _mirror_last_close(store_dir: Path, symbol: str) -> tuple[Decimal, str] | None:
    """(close, ts) of the newest offline bar for ``symbol``.

    Read-only URI open of ``store_dir/<symbol>.db`` — a missing/empty/
    corrupt store returns None (marks degrade per symbol, they never
    invent a price, §11). No shared connection: per-store one-shot reads.
    """
    path = candle_path(store_dir, symbol)
    if not path.is_file():
        return None
    try:
        store = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        found = _read_last_close(store)
    except sqlite3.Error:
        found = None
    finally:
        store.close()
    return found


def _read_last_close(store: sqlite3.Connection) -> tuple[Decimal, str] | None:
    row = store.execute(
        "SELECT ts, close FROM candles ORDER BY ts DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    try:
        close = Decimal(str(row[1]).strip())
    except InvalidOperation:
        return None
    if not close.is_finite() or close <= 0:
        return None
    return close, str(row[0])


def _mirror_fx_rates(
    store_dir: Path,
    fx_pairs: Mapping[str, str],
    base_ccy: str,
) -> dict[str, Decimal]:
    """``{held_ccy: Decimal}`` — units of the BASE currency per one unit of
    the held currency, read from offline candle stores only (§11: never a
    fetched rate).

    A pair's stored close is units of its second currency per unit of its
    first (``EURUSD=X``: USD per EUR). So held→base is the stored close
    when the held ccy is the pair's first leg, and its inverse when the
    held ccy is the second leg. Pairs without an offline close are skipped
    (missing marks, never invented rates)."""
    rates: dict[str, Decimal] = {}
    for held, pair in sorted(fx_pairs.items()):
        held_u = str(held).strip().upper()
        pair_u = str(pair).strip().upper()
        # yahoo FX pairs carry an "=X" suffix (EURUSD=X); the 6 letters are
        # the two legs, the store file keeps the full "=X" symbol
        if held_u == base_ccy or not re.fullmatch(
            r"[A-Z]{6}", pair_u.removesuffix("=X")
        ):
            continue
        found = _mirror_last_close(store_dir, pair_u)
        if found is None:
            continue
        close, _ = found
        first, second = pair_u[:3], pair_u[3:6]
        if first == held_u and second == base_ccy:
            rates[held_u] = close
        elif second == held_u and first == base_ccy:
            rates[held_u] = Decimal(1) / close
    return rates


def _mirror_marks(
    state: DepotState,
    store_dir: Path,
    fx_pairs: Mapping[str, str],
) -> dict[str, str | Decimal]:
    """Priced marks for one mirror write (see :func:`mirror_snapshot`).

    Per priced position: ``value_<SYM>`` (qty × close × offline FX rate,
    base currency) and ``mark_ts_<SYM>``. When EVERY leg priced — every
    qty>0 position and every non-zero foreign cash — also ``cash_in_base``
    and ``total_equity`` (cash + Σ value); otherwise those two keys are
    omitted rather than approximated (§11: never invent). A cash-only
    depot (no positions) also marks ``cash_in_base`` / ``total_equity``:
    with no stock legs the completeness check covers the cash legs alone."""
    base_ccy = state.currency.strip().upper()
    marks: dict[str, str | Decimal] = {}
    rates = _mirror_fx_rates(store_dir, fx_pairs, base_ccy)
    cash_total = Decimal("0")
    complete = True
    for ccy, amount in sorted(state.cash.items()):
        ccy_u = str(ccy).strip().upper()
        if ccy_u == base_ccy:
            cash_total += amount
        elif amount == 0:
            continue  # nothing to convert — not a completeness gap
        else:
            rate = rates.get(ccy_u)
            if rate is None:
                complete = False
            else:
                cash_total += amount * rate
    value_total = Decimal("0")
    for pos in sorted(state.positions, key=lambda p: p.symbol):
        sym = _normalize_symbol(pos.symbol)
        if pos.qty <= 0:
            continue  # flat leg: no mark needed, does not block total_equity
        found = _mirror_last_close(store_dir, sym)
        if found is None:
            complete = False
            continue
        close, ts_str = found
        ccy = _mark_ccy(sym)
        rate: Decimal | None = Decimal("1") if ccy == base_ccy else rates.get(ccy)
        if rate is None:
            complete = False
            continue
        value = (pos.qty * close * rate).quantize(_MONEY_QUANT)
        if value <= 0:
            complete = False
            continue
        marks[f"value_{sym}"] = value
        marks[f"mark_ts_{sym}"] = ts_str
        value_total += value
    if complete:
        marks["cash_in_base"] = cash_total.quantize(_MONEY_QUANT)
        marks["total_equity"] = (value_total + cash_total).quantize(_MONEY_QUANT)
    return marks


def mirror_snapshot(
    conn: sqlite3.Connection,
    state: DepotState,
    marks_dir: Path | str | None = None,
    fx_pairs: Mapping[str, str] | None = None,
) -> None:
    """Write the computed DepotState into depot_snapshot (read-only consumer).

    Real db.depot_snapshot_replace(conn, snapshot: dict[str, str | Decimal |
    None], computed_at: str) — a bare ``DELETE + INSERT`` keyed by ``key``.
    Keys (always): as_of, currency, stale, symbol_count, ledger_newer_rows,
    cash_<CCY>, qty_<SYMBOL>, avg_<SYMBOL>, src_<SYMBOL>.

    Opt-in price marks (``marks_dir`` pointing at ``data/candles``):
    ``value_<SYMBOL>`` (base-currency mark), ``mark_ts_<SYMBOL>`` (priced
    bar ts) and, when every leg prices offline, ``cash_in_base`` +
    ``total_equity`` (§7.2; supervisor cycles pass ``fx_pairs`` from the
    watchlist config). Marks stay absent — not approximated — on missing
    offline data; the CLI builder never writes the mirror (§5.3). A
    cash-only depot (no positions) also marks ``cash_in_base`` and
    ``total_equity`` (= cash), so the digest shows the account value."""
    snapshot: dict[str, str | Decimal | None] = {
        "as_of": state.as_of,
        "currency": state.currency,
        "stale": "1" if state.stale else "0",
        "symbol_count": str(len(state.positions)),
        "ledger_newer_rows": str(state.ledger_newer_rows),
    }
    for ccy, amount in sorted(state.cash.items()):
        snapshot[f"cash_{ccy}"] = amount
    for pos in sorted(state.positions, key=lambda p: p.symbol):
        sym = _normalize_symbol(pos.symbol)
        snapshot[f"qty_{sym}"] = pos.qty
        snapshot[f"avg_{sym}"] = pos.avg_price
        snapshot[f"src_{sym}"] = pos.source
    if marks_dir is not None and (state.positions or any(state.cash.values())):
        snapshot.update(_mirror_marks(state, Path(marks_dir), dict(fx_pairs or {})))
    computed_at = f"{state.as_of}T00:00:00"
    depot_snapshot_replace(conn, snapshot, computed_at)
