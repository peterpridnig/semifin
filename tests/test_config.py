"""S01 loader tests — watchlist.yaml (§12 [S01] *Done:* criteria)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from skills.semifin import config as cfgmod
from skills.semifin.config import (
    CalendarHours,
    load_watchlist_config,
    load_yaml_strict,
    normalize_symbol,
    parse_money,
)

WatchlistConfig = cfgmod.WatchlistConfig

CONFIG = Path(__file__).resolve().parents[1] / "config" / "watchlist.yaml"


@pytest.fixture(scope="module")
def cfg() -> WatchlistConfig:
    return load_watchlist_config(CONFIG)


def _write(tmp_path: Path, text: str) -> Path:
    p = tmp_path / "watchlist.yaml"
    p.write_text(text, encoding="utf-8")
    return p


# --- S01 Done: 4 stocks load -------------------------------------------------


def test_four_stocks_load(cfg) -> None:
    assert [str(s) for s in cfg.symbols] == ["IFX.DE", "MXL", "AMS.SW", "INTC"]


# --- S01 Done: allowlist membership (§11) ------------------------------------


def test_allowlist_union_of_symbols_proxies_fx(cfg) -> None:
    assert cfg.is_allowed("IFX.DE")
    assert cfg.is_allowed("^SOX")  # sector.index_proxies
    assert cfg.is_allowed("SOXX")
    assert cfg.is_allowed("EURUSD=X")  # fx pairs
    assert cfg.is_allowed("EURCHF=X")
    # everything the guard must reject:
    assert not cfg.is_allowed("AAPL")
    assert not cfg.is_allowed("TSLA")
    assert frozenset(cfg.allowlist()) == frozenset(
        {"IFX.DE", "MXL", "AMS.SW", "INTC", "^SOX", "SOXX", "EURUSD=X", "EURCHF=X"}
    )


# --- S01 Done: unknown symbol rejected at load time --------------------------
# Symbols become allowlisted *by being in the config* (watchlist/proxies/fx);
# validation rejects stray/typo'd symbol keys elsewhere (feeds) and any
# non-allowlisted symbol at gate time (is_allowed). A deliberately edited
# watchlist loads — watchlist changes are deliberate edits (§11).


def test_unknown_symbol_rejected_in_feeds(tmp_path) -> None:
    p = _write(
        tmp_path,
        """
watchlist: [IFX.DE]
sector:
  name: semiconductors
  index_proxies: ["^SOX"]
  keywords: [chip]
venues: {IFX.DE: XETRA}
feeds:
  BOGUS.TA:
    - url: "https://example.com/rss"
""",
    )
    with pytest.raises(ValidationError, match="BOGUS.TA"):
        load_watchlist_config(p)


def test_gate_rejects_symbol_not_in_any_allowlist_part(cfg) -> None:
    # §11: the guard's allowlist is watchlist ∪ proxies ∪ fx pairs — a symbol
    # that appears in none of them is rejected pre-API (gate time).
    assert not cfg.is_allowed("BOGUS.TA")
    assert "BOGUS.TA" not in cfg.allowlist()


def test_duplicate_watchlist_symbol_rejected(tmp_path) -> None:
    p = _write(
        tmp_path,
        """
watchlist: [IFX.DE, IFX.DE]
sector:
  name: semiconductors
  index_proxies: []
  keywords: [chip]
venues: {IFX.DE: XETRA}
""",
    )
    with pytest.raises(ValidationError, match="duplicate watchlist symbols"):
        load_watchlist_config(p)


def test_empty_model_id_rejected(tmp_path) -> None:
    p = _write(
        tmp_path,
        """
watchlist: [IFX.DE]
sector:
  name: semiconductors
  index_proxies: []
  keywords: [chip]
venues: {IFX.DE: XETRA}
models:
  tierA: {news: "  "}
  tierB: {}
""",
    )
    with pytest.raises(ValidationError, match="empty model id"):
        load_watchlist_config(p)


def test_feeds_for_unknown_symbol_raises_keyerror(cfg) -> None:
    with pytest.raises(KeyError):
        cfg.feeds_for("NOT.IN.LIST")  # type: ignore[arg-type]


# --- S01 Done: sector block parsed (§7.1) ------------------------------------


def test_sector_block_parsed(cfg) -> None:
    assert cfg.sector.name == "semiconductors"
    assert [str(s) for s in cfg.sector.index_proxies] == ["^SOX", "SOXX"]
    assert "semiconductor" in cfg.sector.keywords
    assert "foundry" in cfg.sector.keywords
    assert cfg.sector.keywords == [
        "semiconductor",
        "SOX",
        "chip",
        "foundry",
        "fab",
        "EDA",
        "wafer",
    ]
    assert cfg.sector.universe_seeds == ["^SOX", "NASDAQ-100", "DAX/MDAX"]


# --- models tiers parsed (§6.2) ----------------------------------------------


def test_tiers_parsed(cfg) -> None:
    m = cfg.models
    assert m is not None
    assert m.tierA == {
        "news": "glm-5.3:cloud",
        "scout": "glm-5.3:cloud",
        "proposal": "glm-5.3:cloud",
    }
    assert m.tierB == {
        "market": "glm-5.3-flash:cloud",
        "sector": "glm-5.3-flash:cloud",
    }
    assert m.tier_for_agent("news") == "A"
    assert m.tier_for_agent("market") == "B"
    assert m.tier_for_agent("supervisor") is None
    assert m.model_for_agent("scout") == "glm-5.3:cloud"
    assert m.model_for_agent("sector") == "glm-5.3-flash:cloud"
    assert m.agents() == {"news", "scout", "proposal", "market", "sector"}


# --- fx map parsed (§11) ------------------------------------------------------


def test_fx_map_parsed(cfg) -> None:
    fx = cfg.fx
    assert fx is not None
    assert dict(fx.pairs) == {"USD": "EURUSD=X", "CHF": "EURCHF=X"}
    assert fx.currencies() == {"USD", "CHF"}


# --- money stays decimal, never float ----------------------------------------


def test_parse_money_decimal_and_reject() -> None:
    assert parse_money("41.20") == Decimal("41.20")
    assert isinstance(parse_money("41.20"), Decimal)
    assert parse_money(Decimal("1e2")) == Decimal("1e2")
    with pytest.raises(ValueError, match="not a valid decimal"):
        parse_money("12,50 EUR")  # not a plain decimal literal


# --- calendar (§4.1) ----------------------------------------------------------


def test_calendar_parsed_with_xetra_nasdaq_six(cfg) -> None:
    cal = cfg.calendar
    assert cal is not None
    assert set(cal.exchanges) == {"XETRA", "NASDAQ", "SIX"}
    assert cal.exchanges["XETRA"].open == "09:00"
    assert cal.exchanges["XETRA"].close == "17:30"
    assert cal.exchanges["NASDAQ"].open == "15:30"  # Berlin wall time
    assert cal.exchanges["NASDAQ"].close == "18:00"
    assert cal.exchanges["SIX"].close == "17:30"
    # §4.1 lists no fixed half-days for XE/NASDAQ/SIX → none shipped
    assert cal.exchanges["NASDAQ"].half_days == []


def test_calendar_hours_validation() -> None:
    h = CalendarHours(open="09:00", close="13:00", half_days=["2026-12-24"])
    assert h.half_days == ["2026-12-24"]
    with pytest.raises(ValidationError, match="expected HH:MM time"):
        CalendarHours(open="9am", close="17:30")
    with pytest.raises(ValidationError, match="expected ISO date"):
        CalendarHours(open="09:00", close="17:30", holidays=["24.12.2026"])


# --- review fixes: symbol normalization (blocker 1) ---------------------------


def test_normalized_duplicates_rejected(tmp_path) -> None:
    # ' intc ' and 'INTC' are the same ticker after strip+upper
    p = _write(
        tmp_path,
        """
watchlist: [" intc ", INTC]
sector: {name: semiconductors, index_proxies: [], keywords: [chip]}
""",
    )
    with pytest.raises(ValidationError, match="duplicate watchlist symbols: INTC"):
        load_watchlist_config(p)


def test_symbols_stored_normalized(tmp_path) -> None:
    p = _write(
        tmp_path,
        """
watchlist: [" ifx.de "]
sector: {name: s, index_proxies: [], keywords: [c]}
venues: {" ifx.de ": XETRA}
""",
    )
    c = load_watchlist_config(p)
    assert [str(s) for s in c.symbols] == ["IFX.DE"]
    assert c.is_allowed("IFX.DE") and c.is_allowed("ifx.de")


def test_normalized_key_variants_share_feeds(tmp_path) -> None:
    # feeds keyed by a case/space variant resolve onto the canonical symbol
    p = _write(
        tmp_path,
        """
watchlist: [IFX.DE]
sector: {name: s, index_proxies: [], keywords: [c]}
venues: {" ifx.de ": XETRA}
feeds:
  " ifx.de ":
    - url: "https://example.com/ifx"
""",
    )
    c = load_watchlist_config(p)
    assert c.feeds_for("IFX.DE") == ["https://example.com/ifx"]
    assert c.feeds_for(" ifx.de ") == c.feeds_for("IFX.DE")


def test_normalize_symbol_unit() -> None:
    assert normalize_symbol(" intc ") == "INTC"
    assert normalize_symbol("intc") == normalize_symbol(" InTc ")
    assert normalize_symbol("^SOX") == "^SOX"


# --- review fixes: strict YAML loader (blocker 2 + nit 3) ---------------------


def test_duplicate_yaml_key_rejected(tmp_path) -> None:
    # top-level duplicate: PyYAML default would silently keep the last one
    p = _write(
        tmp_path,
        """
watchlist: [IFX.DE]
sector: {name: s, index_proxies: [], keywords: [c]}
watchlist: [INTC]
""",
    )
    with pytest.raises(yaml.constructor.ConstructorError, match="duplicate YAML key"):
        load_watchlist_config(p)


def test_duplicate_nested_yaml_key_rejected(tmp_path) -> None:
    # per-symbol feeds duplicate at a nested mapping level
    p = _write(
        tmp_path,
        """
watchlist: [IFX.DE]
sector: {name: s, index_proxies: [], keywords: [c]}
feeds:
  IFX.DE:
    - url: "https://a"
  IFX.DE:
    - url: "https://b"
""",
    )
    with pytest.raises(yaml.constructor.ConstructorError, match="duplicate YAML key"):
        load_watchlist_config(p)


def test_yaml_11_scalars_stay_strings(tmp_path) -> None:
    # the strict loader returns raw strings for YAML 1.1 implicit scalars
    # (bool: on/yes, timestamp, %, float) — the models decide semantics
    p = tmp_path / "scalars.yaml"
    p.write_text(
        "flag: ON\nlegacy: yes\nsomeday: 2026-01-02\npercent: 50%\nnumber: 3.14",
        encoding="utf-8",
    )
    raw = load_yaml_strict(p)
    assert raw["flag"] == "ON" and isinstance(raw["flag"], str)
    assert raw["legacy"] == "yes"
    assert raw["someday"] == "2026-01-02"
    assert isinstance(raw["someday"], str)
    assert raw["percent"] == "50%"
    assert raw["number"] == "3.14"


def test_calendar_close_before_open_rejected(tmp_path) -> None:
    p = _write(
        tmp_path,
        """
watchlist: [IFX.DE]
sector: {name: s, index_proxies: [], keywords: [c]}
calendar:
  TESTEX:
    open: "17:30"
    close: "09:00"
""",
    )
    with pytest.raises(ValidationError, match="open must be before close"):
        load_watchlist_config(p)


def test_calendar_open_equals_close_rejected() -> None:
    with pytest.raises(ValidationError, match="open must be before close"):
        CalendarHours(open="09:00", close="09:00")


def test_fx_and_proxies_normalized(tmp_path) -> None:
    # nit 6: normalization reaches fx keys/pairs and index proxies too
    p = _write(
        tmp_path,
        """
watchlist: [IFX.DE]
sector: {name: s, index_proxies: [" soxx "], keywords: [c]}
venues: {IFX.DE: XETRA}
fx:
 USD: " EURUSD=X "
""",
    )
    c = load_watchlist_config(p)
    assert [str(s) for s in c.sector.index_proxies] == ["SOXX"]
    assert dict(c.fx.pairs) == {"USD": "EURUSD=X"}
    assert c.is_allowed("EURUSD=X") and c.is_allowed("SOXX")


def test_duplicate_fx_pair_and_currency_rejected(tmp_path) -> None:
    base = """
watchlist: [IFX.DE]
sector: {name: s, index_proxies: [], keywords: [c]}
fx:
  USD: EURUSD=X
  EUR: " EURUSD=X "
"""
    with pytest.raises(ValidationError, match="duplicate fx pairs"):
        load_watchlist_config(_write(tmp_path, base))

    p2 = _write(
        tmp_path,
        """
watchlist: [IFX.DE]
sector: {name: s, index_proxies: [], keywords: [c]}
fx:
  USD: EURUSD=X
  usd: EURCHF=X
""",
    )
    with pytest.raises(ValidationError, match="duplicate fx currency key"):
        load_watchlist_config(p2)


def test_duplicate_index_proxies_rejected(tmp_path) -> None:
    p = _write(
        tmp_path,
        "watchlist: [IFX.DE]\nsector: {name: s, keywords: [c], index_proxies: [SOXX, soxx]}\n",
    )
    with pytest.raises(ValidationError, match="duplicate index proxies: SOXX"):
        load_watchlist_config(p)


# --- nit 4: §6.3 knobs carried by the loader ---------------------------------


def test_enabled_and_budget_preset_roundtrip(cfg) -> None:
    assert cfg.enabled == {"NEWS": True, "SECTOR": True}
    assert cfg.budget_preset is None


# --- sector-generic: swapping the block is a config-only change (§7.1) --------


def test_sector_swap_medicine_loads(tmp_path) -> None:
    p = _write(
        tmp_path,
        """
watchlist: [ALV.DE]
sector:
  name: medicine
  index_proxies: ["^IXV", "IHE"]
  keywords: [pharma, biotech, medtech, clinical, FDA]
venues: {ALV.DE: XETRA}
models:
  tierA: {news: glm-5.3:cloud}
  tierB: {sector: glm-5.3-flash:cloud}
""",
    )
    c = load_watchlist_config(p)
    assert c.sector.name == "medicine"
    assert sorted(str(s) for s in c.sector.index_proxies) == ["IHE", "^IXV"]
    assert c.is_allowed("^IXV") and not c.is_allowed("^SOX")
