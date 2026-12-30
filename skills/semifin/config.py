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
    """One exchange's regular local-time open/close (§4.1)."""

    model_config = ConfigDict(extra="forbid")

    open: str
    close: str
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


class CalendarConfig(BaseModel):
    """`calendar:` block — per-exchange hours for MARK venue gating (§4.1).

    Supervisor is clock-blind (S26 "Option C" revert, 2026-12-30): the
    calendar stays optional config with no supervisor effect — kept for
    §4.1 documentation and any future re-timing (S23 history).
    """

    model_config = ConfigDict(extra="forbid")

    exchanges: dict[str, CalendarHours]

    @model_validator(mode="before")
    @classmethod
    def _unwrap(cls, data: object) -> object:
        if isinstance(data, dict) and "exchanges" not in data:
            return {"exchanges": data}
        return data


class WatchlistConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    watchlist: list[Symbol]
    sector: SectorConfig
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
