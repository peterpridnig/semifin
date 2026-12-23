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

    tierA: dict[str, str]
    tierB: dict[str, str]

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


class FxConfig(BaseModel):
    """`fx:` map — quote currency → yfinance FX pair (§11 allowlist input)."""

    model_config = ConfigDict(extra="forbid")

    pairs: dict[str, Symbol]

    def currencies(self) -> set[str]:
        return set(self.pairs)

    @model_validator(mode="before")
    @classmethod
    def _unwrap(cls, data: object) -> object:
        if isinstance(data, dict) and "pairs" not in data:
            return {"pairs": data}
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


class CalendarConfig(BaseModel):
    """`calendar:` block — per-exchange hours for MARK venue gating (§4.1)."""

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

    @field_validator("watchlist")
    @classmethod
    def _non_empty_unique(cls, v: list[Symbol]) -> list[Symbol]:
        if not v:
            raise ValueError("watchlist must not be empty")
        dups = sorted({s for s in v if v.count(s) > 1})
        if dups:
            raise ValueError(f"duplicate watchlist symbols: {', '.join(dups)}")
        return v

    @property
    def symbols(self) -> list[Symbol]:
        return list(self.watchlist)

    def allowlist(self) -> frozenset[str]:
        """§11 guard domain: watchlist ∪ sector.index_proxies ∪ fx pairs."""
        allowed = {str(s) for s in self.watchlist}
        allowed.update(str(p) for p in self.sector.index_proxies)
        if self.fx is not None:
            allowed.update(str(pair) for pair in self.fx.pairs.values())
        return frozenset(allowed)

    def is_allowed(self, symbol: str) -> bool:
        return symbol in self.allowlist()

    def feeds_for(self, symbol: str) -> list[str]:
        """Per-symbol RSS feed URLs (§4.2); symbol must be allowlisted."""
        if symbol not in self.allowlist():
            raise KeyError(f"symbol not in config allowlist: {symbol}")
        return [entry.url for entry in self.feeds.get(symbol, [])]


def _cross_check_symbols(cfg: WatchlistConfig) -> None:
    """Every symbol-keyed block must reference an allowlisted symbol."""
    unknown: list[str] = []
    for key in cfg.feeds or {}:
        if key not in cfg.allowlist():
            unknown.append(key)
    if cfg.models is not None:
        # models keys may be agent names (tierA/tierB) — only reject symbols
        # that look like allowlist-intended keys are caught above; agent keys
        # are validated by models themselves (non-empty model strings).
        for tier in (cfg.models.tierA, cfg.models.tierB):
            for agent, model_id in tier.items():
                if not model_id.strip():
                    raise ValueError(f"empty model id for agent {agent!r}")
        if not cfg.models.agents():
            raise ValueError("models: must define at least one agent")
    if unknown:
        raise ValueError(
            "unknown symbols not in allowlist (watchlist ∪ sector.index_proxies"
            f" ∪ fx pairs): {', '.join(sorted(unknown))}"
        )


def load_watchlist_config(path: Path | str | None = None) -> WatchlistConfig:
    """Load + validate watchlist.yaml; unknown symbols raise *at load time*."""
    p = Path(path) if path is not None else WATCHLIST_PATH
    with open(p, encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)
    if not isinstance(raw, dict):
        # TypeError per TRY004 (wrong parsed type), message keeps context
        raise TypeError(f"{p}: expected a YAML mapping at top level")
    cfg = WatchlistConfig.model_validate(raw)
    _cross_check_symbols(cfg)
    return cfg
