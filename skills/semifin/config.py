"""SemiFin config loader — watchlist.yaml (S01).

Loads and validates the user-owned watchlist config (docs/full-proposal.md
§7, §7.1, §11). Pure stdlib + pydantic + PyYAML; no network access.

Validation contract (S01 *Done:* per §12):
- `watchlist` symbols: unique yfinance tickers;
- allowlist = `watchlist` ∪ `sector.index_proxies` ∪ `fx` quote pairs —
  the exact §11 guard domain; `allowlist()`/`is_allowed()` are the only
  symbol gate later stages reuse (unknown symbol ⇒ rejected *at load time*,
  before any API call);
- money-bearing values arriving as strings stay strings here but expose
  `Decimal` parsing via `parse_money()` so later money math is decimal-only
  (AGENTS.md convention); no floats are created for money fields.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_CONFIG_DIR = Path(__file__).resolve().parents[2] / "config"
WATCHLIST_PATH = _CONFIG_DIR / "watchlist.yaml"


class Symbol(str):
    """A yfinance ticker validated as part of the §11 allowlist."""

    @classmethod
    def __get_pydantic_core_schema__(cls, source_type, handler):
        import pydantic_core

        return pydantic_core.core_schema.no_info_after_validator_function(
            cls, pydantic_core.core_schema.str_schema()
        )


def normalize_symbol(value: str) -> Symbol:
    """Canonical symbol form — ' intc ' and 'INTC' are the same ticker."""
    return Symbol(" ".join(value.split()).upper())


def _dedupe_symbols(items: list[str], label: str) -> list[Symbol]:
    """Normalize + dedupe; raise on any collision (case/whitespace-insensitive)."""
    seen: dict[str, Symbol] = {}
    for item in items:
        key = normalize_symbol(item)
        if key in seen:
            raise ValueError(f"duplicate {label}: {key}")
        seen[key] = key
    return list(seen.values())


def parse_money(value: str | Decimal) -> Decimal:
    """Parse a money-bearing config string into Decimal — never float."""
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value).strip())
    except InvalidOperation as e:
        raise ValueError(f"not a valid decimal amount: {value!r}") from e


def _parse_hhmm(value: str, label: str) -> dt.time:
    try:
        return dt.time.fromisoformat(value.strip())
    except ValueError as e:
        raise ValueError(f"{label}: expected HH:MM time, got {value!r}") from e


def _in_window(now_t: dt.time, start: dt.time, end: dt.time) -> bool:
    """``start <= now_t < end`` — a next-day end never occurs: every
    configured window ends before midnight (loader rejects wraps)."""
    return start <= now_t < end


def _is_weekend(day: dt.date) -> bool:
    return day.weekday() >= _WEEKEND_MIN  # Saturday/Sunday


_WINDOW_PARTS = 2  # "HH:MM-HH:MM" splits into exactly two parts

_WEEKEND_MIN: Final[int] = 5  # weekday(): 5=Saturday, 6=Sunday


class SectorConfig(BaseModel):
    """`sector:` block — the single sector-generic knob (§7.1)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    index_proxies: list[Symbol]
    feeds: list[str] = Field(default_factory=list)
    keywords: list[str]
    universe_seeds: list[str] = Field(default_factory=list)


class FeedEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str


class ModelsConfig(BaseModel):
    """`models:` block — §6.2 tier assignment, per-agent model ids."""

    model_config = ConfigDict(extra="forbid")

    tierA: dict[str, str] = Field(default_factory=dict)
    tierB: dict[str, str] = Field(default_factory=dict)

    def agents(self) -> set[str]:
        return set(self.tierA) | set(self.tierB)

    def tier_for_agent(self, agent: str) -> str | None:
        if agent in self.tierA:
            return "A"
        if agent in self.tierB:
            return "B"
        return None

    def model_for_agent(self, agent: str) -> str | None:
        if agent in self.tierA:
            return self.tierA[agent]
        if agent in self.tierB:
            return self.tierB[agent]
        return None

    @field_validator("tierA", "tierB")
    @classmethod
    def _non_empty_model_ids(cls, v: dict[str, str], info) -> dict[str, str]:
        for agent, model_id in v.items():
            if not model_id.strip():
                raise ValueError(f"empty model id for agent {agent!r}")
        return v

    @model_validator(mode="after")
    def _at_least_one_agent(self) -> ModelsConfig:
        if not self.agents():
            raise ValueError("models: must define at least one agent")
        return self


class FxConfig(BaseModel):
    """`fx:` map — quote currency → yfinance FX pair (§11 allowlist input)."""

    model_config = ConfigDict(extra="forbid")

    pairs: dict[str, Symbol]

    def currencies(self) -> set[str]:
        return set(self.pairs)

    @model_validator(mode="before")
    @classmethod
    def _unwrap_and_normalize(cls, data: object) -> object:
        # raw shape: {CCY: pair} — wrap, normalize, dedupe caselessly
        if isinstance(data, dict) and "pairs" not in data:
            data = {"pairs": data}
        if isinstance(data, dict) and "pairs" in data:
            seen_ccy: set[str] = set()
            entries: list[tuple[str, Symbol]] = []
            for ccy, pair in data["pairs"].items():
                c = str(ccy).strip().upper()  # 'usd' and 'USD' are the same key
                if c in seen_ccy:
                    raise ValueError(f"duplicate fx currency key: {c}")
                seen_ccy.add(c)
                entries.append((c, normalize_symbol(str(pair))))
            pairs = _dedupe_symbols([str(p) for _, p in entries], "fx pairs")
            return {"pairs": {c: p for (c, _), p in zip(entries, pairs, strict=True)}}
        return data


class CalendarHours(BaseModel):
    """One exchange's regular local-time open/close (§4.1).

    Times are read in the calendar's single ``timezone`` (CalendarConfig);
    ``proposal_window`` (S23) is the per-exchange PROPOSAL emission window
    "HH:MM-HH:MM" — None ⇒ proposals follow the open/close hours instead.
    """

    model_config = ConfigDict(extra="forbid")

    open: str
    close: str
    proposal_window: str | None = None
    half_days: list[str] = Field(default_factory=list)  # ISO dates, early close
    holidays: list[str] = Field(default_factory=list)  # ISO dates, closed

    @field_validator("open", "close")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        try:
            dt.time.fromisoformat(v)
        except ValueError as e:
            raise ValueError(f"expected HH:MM time, got {v!r}") from e
        return v

    @field_validator("proposal_window")
    @classmethod
    def _window_format(cls, v: str | None) -> str | None:
        if v is None:
            return v
        parts = v.split("-")
        if len(parts) != _WINDOW_PARTS:
            raise ValueError(f"expected HH:MM-HH:MM proposal window, got {v!r}")
        try:
            start, end = (
                dt.time.fromisoformat(parts[0].strip()),
                dt.time.fromisoformat(parts[1].strip()),
            )
        except ValueError as e:
            raise ValueError(f"expected HH:MM-HH:MM proposal window, got {v!r}") from e
        if start >= end:
            raise ValueError(f"proposal window start must be before end, got {v!r}")
        return v

    def window_times(self) -> tuple[dt.time, dt.time] | None:
        """Parsed proposal window (start, end); None ⇒ follow open/close."""
        if self.proposal_window is None:
            return None
        a, b = self.proposal_window.split("-")
        return dt.time.fromisoformat(a.strip()), dt.time.fromisoformat(b.strip())

    @field_validator("half_days", "holidays")
    @classmethod
    def _iso_dates(cls, v: list[str]) -> list[str]:
        for d in v:
            try:
                dt.date.fromisoformat(d)
            except ValueError as e:
                raise ValueError(f"expected ISO date, got {d!r}") from e
        return v

    @model_validator(mode="after")
    def _open_before_close(self) -> CalendarHours:
        if dt.time.fromisoformat(self.open) >= dt.time.fromisoformat(self.close):
            raise ValueError(
                f"calendar open must be before close, got {self.open}–{self.close}"
            )
        return self


class VenuesConfig(BaseModel):
    """`venues:` map — watchlist symbol → exchange key (§4.1, S23a).

    Keys/symbols normalize like every other symbol field; every watchlist
    symbol must map somewhere (fail-fast at load, §11 philosophy) — this is
    what keeps sector swaps yaml-only.
    """

    model_config = ConfigDict(extra="forbid")

    mapping: dict[Symbol, str]

    @model_validator(mode="before")
    @classmethod
    def _unwrap_and_normalize(cls, data: object) -> object:
        if isinstance(data, dict) and "mapping" not in data:
            data = {"mapping": data}
        if isinstance(data, dict) and "mapping" in data:
            normalized: dict[str, str | None] = {}
            for sym, venue in data["mapping"].items():
                symbol_key = normalize_symbol(str(sym))
                if venue is None or not str(venue).strip():
                    normalized[symbol_key] = None
                else:
                    normalized[symbol_key] = str(venue).strip().upper()
            return {"mapping": normalized}
        return data


class CalendarConfig(BaseModel):
    """`calendar:` block — per-exchange hours + PROPOSAL windows (§4.1, S23).

    One ``timezone`` for the calendar (venue-local wall times, not the
    runtime's tz); ``proposal_window`` per exchange stays optional — the
    default emits proposals during open/close hours.
    """

    model_config = ConfigDict(extra="forbid")

    timezone: str
    exchanges: dict[str, CalendarHours]

    @field_validator("timezone")
    @classmethod
    def _tz_loadable(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (KeyError, ValueError, ZoneInfoNotFoundError) as e:
            raise ValueError(f"unknown timezone: {v!r}") from e
        return v

    @model_validator(mode="before")
    @classmethod
    def _unwrap(cls, data: object) -> object:
        if isinstance(data, dict) and "exchanges" not in data:
            exchanges = {k: v for k, v in data.items() if k != "timezone"}
            return {"exchanges": exchanges, "timezone": data.get("timezone")}
        return data

    def venue_open(
        self, exchange: str, at: dt.datetime, symbol: str = ""
    ) -> tuple[bool, str]:
        """Is ``exchange`` open at ``at`` (calendar-local wall time)?

        ``at`` may carry any tz (the supervisor clock is UTC); wall times
        compare in the calendar timezone. Weekends and configured
        ``holidays`` close the venue; ``half_days`` stay informational
        (closed-at-close hours only). Unknown exchange key ⇒ closed with
        a reason that names the symbol (S23 fail-fast surface: the loader
        maps every watchlist symbol, so this trips only on a venue key
        missing from `calendar:`, not on an unmapped symbol).
        """
        local = (
            at if at.tzinfo is None else at.astimezone(ZoneInfo(self.timezone))
        ).replace(tzinfo=None)
        day, now_t = local.date(), local.time()
        hours = self.exchanges.get(str(exchange).strip().upper())
        if hours is None:
            who = f" for {symbol}" if symbol else ""
            return False, f"no calendar block for exchange {exchange!r}{who}"
        if _is_weekend(day) or day.isoformat() in hours.holidays:
            return False, f"{exchange} closed (weekend/holiday) for {symbol}"
        return (
            _in_window(
                now_t,
                _parse_hhmm(hours.open, exchange),
                _parse_hhmm(hours.close, exchange),
            ),
            f"{exchange} hours for {symbol}",
        )

    def venue_window(
        self, exchange: str, at: dt.datetime, symbol: str = ""
    ) -> tuple[bool, str]:
        """Is the PROPOSAL emission window open at ``at``?

        Window ``[start, end)`` holds literally — cycle wall times are
        hourly/30-minute anchors that drift over multi-day gaps, so a
        30-minute window would emit at most once in practice; the shipped
        NASDAQ "16:00-19:00" spans the approved 16/17/18 emissions (ends
        before 16:00 ET ⇒ 22:00 CET), which keeps every scheduled cycle
        inside a defined window. No ``proposal_window`` ⇒ open/close
        hours. Unknown exchange ⇒ closed (same as venue_open).
        """
        local = (
            at if at.tzinfo is None else at.astimezone(ZoneInfo(self.timezone))
        ).replace(tzinfo=None)
        day, now_t = local.date(), local.time()
        hours = self.exchanges.get(str(exchange).strip().upper())
        if hours is None:
            who = f" for {symbol}" if symbol else ""
            return False, f"no calendar block for exchange {exchange!r}{who}"
        if _is_weekend(day) or day.isoformat() in hours.holidays:
            return False, f"no emission window: {exchange} closed for {symbol}"
        start_end = hours.window_times()
        if start_end is None:
            return self.venue_open(exchange, at, symbol)
        start, end = start_end
        return (
            _in_window(now_t, start, end),
            f"{exchange} proposal window for {symbol}",
        )


class WatchlistConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    watchlist: list[Symbol]
    sector: SectorConfig
    venues: VenuesConfig
    feeds: dict[str, list[FeedEntry]] = Field(default_factory=dict)
    models: ModelsConfig | None = None
    fx: FxConfig | None = None
    calendar: CalendarConfig | None = None
    # §6.3 manual overrides — read by later stages (S04b/supervisor); the
    # loader carries them so the file is the single knob set (nit 4).
    enabled: dict[str, bool] = Field(default_factory=dict)
    budget_preset: str | None = None

    @field_validator("watchlist")
    @classmethod
    def _non_empty_unique(cls, v: list[Symbol]) -> list[Symbol]:
        if not v:
            raise ValueError("watchlist must not be empty")
        return _dedupe_symbols([str(s) for s in v], "watchlist symbols")

    @field_validator("sector", mode="before")
    @classmethod
    def _normalize_sector_proxies(cls, data: object) -> object:
        if isinstance(data, dict) and "index_proxies" in data:
            data = {
                **data,
                "index_proxies": _dedupe_symbols(
                    [str(p) for p in data["index_proxies"]], "index proxies"
                ),
            }
        return data

    @field_validator("feeds", mode="before")
    @classmethod
    def _normalize_feed_keys(cls, data: object) -> object:
        if isinstance(data, dict):
            data = {normalize_symbol(str(k)): v for k, v in data.items()}
        return data

    @property
    def symbols(self) -> list[Symbol]:
        return list(self.watchlist)

    def allowlist(self) -> frozenset[str]:
        """§11 guard domain: watchlist ∪ sector.index_proxies ∪ fx pairs.

        All members are normalized (strip + upper + inner-space collapse) —
        gate lookups use the same form (see is_allowed).
        """
        allowed = {normalize_symbol(str(s)) for s in self.watchlist}
        allowed.update(normalize_symbol(str(p)) for p in self.sector.index_proxies)
        if self.fx is not None:
            allowed.update(
                normalize_symbol(str(pair)) for pair in self.fx.pairs.values()
            )
        return frozenset(allowed)

    def is_allowed(self, symbol: str) -> bool:
        """§11 gate — case/whitespace-insensitive via normalize_symbol."""
        return normalize_symbol(symbol) in self.allowlist()

    def feeds_for(self, symbol: str) -> list[str]:
        """Per-symbol RSS feed URLs (§4.2); symbol must be allowlisted."""
        normalized = normalize_symbol(symbol)
        if normalized not in self.allowlist():
            raise KeyError(f"symbol not in config allowlist: {symbol}")
        return [entry.url for entry in self.feeds.get(normalized, [])]

    def venue_for(self, symbol: str) -> str:
        """Exchange key for a watchlist symbol (S23a); fail-fast on gaps."""
        normalized = normalize_symbol(symbol)
        venue = self.venues.mapping.get(normalized)
        if venue is None:
            raise ValueError(f"no venue mapping for symbol: {normalized}")
        return venue

    @model_validator(mode="after")
    def _venues_cover_watchlist(self) -> WatchlistConfig:
        """§4.1/S23: every watchlist symbol needs a venue mapping (fail-fast).

        A missing mapping is a config error surfaced at load (and at the
        S12b reload, which re-validates) — never a silent 24/7 default at
        gate time. Venue *keys* are checked against the calendar only in
        the supervisor gate (sector swaps may add a calendar block first).
        """
        unknown = [
            str(s)
            for s in self.symbols
            if normalize_symbol(str(s)) not in self.venues.mapping
        ]
        if unknown:
            raise ValueError(
                "watchlist symbols missing in venues mapping: " + ", ".join(unknown)
            )
        return self

    @model_validator(mode="after")
    def _feeds_keys_in_allowlist(self) -> WatchlistConfig:
        """Every symbol-keyed feeds entry must reference an allowlisted symbol."""
        unknown = [k for k in self.feeds if k not in self.allowlist()]
        if unknown:
            raise ValueError(
                "unknown symbols not in allowlist (watchlist ∪"
                " sector.index_proxies ∪ fx pairs): " + ", ".join(sorted(unknown))
            )
        return self


def _cross_check_symbols(cfg: WatchlistConfig) -> None:
    """Reserve hook for load-time cross-checks beyond the pydantic validators."""
    return None


class _StrictSafeLoader(yaml.SafeLoader):
    """SafeLoader with duplicate-key rejection and YAML 1.1 implicit resolvers
    (bool: on/yes/…; timestamp; sexagesimal) disabled so config strings like
    'ON' or '2026-01-01' stay strings — the pydantic models decide semantics."""


def _build_strict_loader() -> type[_StrictSafeLoader]:
    # Duplicate keys at any mapping level: PyYAML's default silently
    # last-wins, which mangles hand-edited configs — reject instead.
    def construct_mapping(loader: yaml.Loader, node: yaml.Node, deep: bool = False):
        seen: set[object] = set()
        for key_node, _ in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None,
                    None,
                    f"duplicate YAML key: {key!r}",
                    node.start_mark,
                )
            seen.add(key)
        return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)

    _StrictSafeLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_mapping
    )
    # Detach all implicit resolvers (bool, null, timestamp, sexagesimal…):
    # every scalar arrives as str and models validate semantics. The plain
    # assignment would inherit SafeLoader's dict via MRO — copy explicitly.
    _StrictSafeLoader.yaml_implicit_resolvers = {
        k: [] for k in yaml.SafeLoader.yaml_implicit_resolvers
    }

    return _StrictSafeLoader


StrictSafeLoader = _build_strict_loader()


def load_yaml_strict(path: Path) -> dict[str, object]:
    """Parse YAML strictly: duplicate keys and implicit typing are errors."""
    with open(path, encoding="utf-8") as fh:
        raw = yaml.load(fh, Loader=StrictSafeLoader)
    if not isinstance(raw, dict):
        # TypeError per TRY004 (wrong parsed type), message keeps context
        raise TypeError(f"{path}: expected a YAML mapping at top level")
    return raw


def load_watchlist_config(path: Path | str | None = None) -> WatchlistConfig:
    """Load + validate watchlist.yaml; unknown symbols raise *at load time*."""
    p = Path(path) if path is not None else WATCHLIST_PATH
    raw = load_yaml_strict(p)
    cfg = WatchlistConfig.model_validate(raw)
    _cross_check_symbols(cfg)
    return cfg
