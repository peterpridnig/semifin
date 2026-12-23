"""S01 loader tests — watchlist.yaml (§12 [S01] *Done:* criteria)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from skills.semifin import config as cfgmod
from skills.semifin.config import CalendarHours, load_watchlist_config, parse_money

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
feeds:
  BOGUS.TA:
    - url: "https://example.com/rss"
""",
    )
    with pytest.raises(Exception, match="BOGUS.TA"):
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
""",
    )
    with pytest.raises(Exception, match="duplicate watchlist symbols"):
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
models:
  tierA: {news: "  "}
  tierB: {}
""",
    )
    with pytest.raises(Exception, match="empty model id"):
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
    assert cal.exchanges["NASDAQ"].open == "09:30"
    assert cal.exchanges["NASDAQ"].close == "16:00"
    assert cal.exchanges["SIX"].close == "17:30"
    # §4.1 lists no fixed half-days for XE/NASDAQ/SIX → none shipped
    assert cal.exchanges["NASDAQ"].half_days == []


def test_calendar_hours_validation() -> None:
    h = CalendarHours(open="09:00", close="13:00", half_days=["2026-12-24"])
    assert h.half_days == ["2026-12-24"]
    with pytest.raises(ValueError, match="expected HH:MM time"):
        CalendarHours(open="9am", close="17:30")
    with pytest.raises(ValueError, match="expected ISO date"):
        CalendarHours(open="09:00", close="17:30", holidays=["24.12.2026"])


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
models:
  tierA: {news: glm-5.3:cloud}
  tierB: {sector: glm-5.3-flash:cloud}
""",
    )
    c = load_watchlist_config(p)
    assert c.sector.name == "medicine"
    assert sorted(str(s) for s in c.sector.index_proxies) == ["IHE", "^IXV"]
    assert c.is_allowed("^IXV") and not c.is_allowed("^SOX")
