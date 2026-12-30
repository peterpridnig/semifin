"""S22 — proposal_anatomy: candle anatomy section for the explainer page.

No network, no LLM: candle stores are one-bar-shaped sqlite stores under
``tmp_path`` (S04 schema); the proposal fixtures mirror
``tests/test_proposal_html.py``. The anatomy reads only that store — the
page contract (§) is "any failure mode omits the section, never blocks the
push".
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from decimal import Decimal

import proposal_html
import pytest

from scripts import (
    proposal_anatomy,  # identity proposal_html binds to
    trade,
)
from src import candles
from tests.test_proposal_html import SELL_MD

BAR = tuple[str, str, str, str, str, int]  # (ts, o, h, low, c, vol)


def _store(tmp_path: Path, bars: list[BAR], symbol: str = "IFX.DE") -> Path:
    conn = candles.open_store(tmp_path / f"{symbol}.db")
    try:
        candles.upsert_bars(conn, symbol, bars)
    finally:
        conn.close()
    return tmp_path


# fixtures: 3 bars + a level-carrying proposal markdown -------------------

_LEVELS_MD = """\
# Proposal IFX.DE — 2026-12-25T14:29:28+00:00

**Action:** BUY · score 0.18200 · confidence 0.3667

## Levels

| level | value |
| --- | --- |
| entry_zone | 48.68 |
| stop | 46.24 |
| target_1 | 50.00 |
| target_2 | 49.22001 |
| size_hint | 150 |

## Briefs
- **market** (2026-12-25T13:58:39): regime normal, direction up, bias 0.40
"""


def _bars() -> list[BAR]:
    return [
        ("2026-12-01T23:00:00+00:00", "46.00", "47.00", "45.00", "46.50", 0),
        ("2026-12-02T23:00:00+00:00", "46.50", "48.00", "46.00", "48.68", 0),
        ("2026-12-03T23:00:00+00:00", "48.68", "50.00", "48.00", "50.00", 0),
    ]


# --- anatomy_data --------------------------------------------------------


def test_anatomy_data_matches_levels_to_bar_closes(tmp_path: Path):
    _store(tmp_path, _bars())
    data = proposal_anatomy.anatomy_data(
        "IFX.DE", "48.68", "46.24", ["50.00"], tmp_path
    )
    assert data is not None and len(data["bars"]) == 3
    by_kind = {lv["kind"]: lv for lv in data["levels"]}
    assert by_kind["entry"]["close_ts"] == "2026-12-02T23:00:00+00:00"
    assert by_kind["target_1"]["close_ts"] == "2026-12-03T23:00:00+00:00"
    assert by_kind["stop"]["close_ts"] is None  # formula level, not a close


def test_anatomy_data_missing_store_returns_none(tmp_path: Path):
    assert proposal_anatomy.anatomy_data("IFX.DE", "1", None, [], tmp_path) is None


def test_anatomy_data_1d1h_mixed_store_is_accepted(tmp_path: Path):
    bars = sorted(
        [
            *_bars()[:1],
            ("2026-12-02T14:00:00+00:00", "47.00", "47.50", "46.80", "47.20", 0),
        ]
    )
    _store(tmp_path, bars)
    data = proposal_anatomy.anatomy_data("IFX.DE", None, None, [], tmp_path)
    assert data is not None and len(data["bars"]) == 2


def test_anatomy_data_single_bar_returns_none(tmp_path: Path):
    _store(tmp_path, _bars()[:1])
    assert proposal_anatomy.anatomy_data("IFX.DE", None, None, [], tmp_path) is None


# --- anatomy_section_html ------------------------------------------------


def _section(tmp_path: Path, **kw):
    _store(tmp_path, kw.get("bars", _bars()))
    data = proposal_anatomy.anatomy_data(
        "IFX.DE", kw.get("entry", "48.68"), "46.24", ["50.00"], tmp_path
    )
    return proposal_anatomy.anatomy_section_html(data)


def test_section_contains_chart_levels_and_table(tmp_path: Path):
    html = _section(tmp_path)
    assert html and proposal_anatomy.ANATOMY_MARKER in html
    assert "<svg" in html and "</svg>" in html
    assert "Entry €48.68" in html and "Target 1 €50.00" in html
    assert "Stop €46.24" in html
    assert (
        'class="pill ok">= close</span><span class="pill ok">Target 1' in html
    )  # badge
    assert 'class="mark">①' in html  # entry bar gets glyph 1
    assert 'class="mark">②' in html  # target_1 bar gets glyph 2


def test_section_marks_unmatched_level_dashed(tmp_path: Path):
    html = _section(tmp_path, entry="999.00")
    assert html and "stroke-dasharray" in html  # stop dashed (off-window)


def test_section_handles_stale_store_newest_label(tmp_path: Path):
    html = _section(tmp_path)
    assert "Data as of 2026-12-03" in html


def test_anatomy_html_none_on_none_data(tmp_path: Path):
    assert proposal_anatomy.anatomy_section_html(None) is None


def test_anatomy_html_none_on_missing_store(tmp_path: Path):
    data = proposal_anatomy.anatomy_data("IFX.DE", None, None, [], tmp_path)
    assert proposal_anatomy.anatomy_section_html(data) is None


# --- currency-signed level cells (§7.2d display copy) --------------------


_INTL_BARS: list[BAR] = [
    ("2026-12-22T23:00:00+00:00", "56.20", "57.30", "55.90", "56.87", 0),
    ("2026-12-23T23:00:00+00:00", "55.50", "56.40", "54.90", "58.80", 0),
    ("2026-12-24T23:00:00+00:00", "55.00", "56.20", "53.90", "54.03", 0),
]


def test_anatomy_data_parses_currency_signed_levels(tmp_path: Path):
    # §7.2d since the fix, level cells carry currency signs in the markdown;
    # the anatomy must not silently drop them (live INTC page regression)
    _store(tmp_path, _INTL_BARS, "INTC")
    data = proposal_anatomy.anatomy_data(
        "INTC",
        "$ 56.8699989319",
        "$ 54.026498985305",
        ["$ 58.8", "$ 63.06"],
        tmp_path,
    )
    assert data is not None
    by_kind = {lv["kind"]: lv for lv in data["levels"]}
    assert by_kind["entry"]["value"] == __import__("decimal").Decimal("56.8699989319")
    assert by_kind["entry"]["close_ts"] == "2026-12-22T23:00:00+00:00"
    assert by_kind["target_1"]["close_ts"] == "2026-12-23T23:00:00+00:00"
    assert by_kind["stop"]["close_ts"] is None  # 54.0265 ≠ close 54.03


def test_unsign_money_tolerant_variants():
    f = proposal_anatomy._unsign_money
    assert f("$ 56.87") == Decimal("56.87")
    assert f("€48.68") == Decimal("48.68")
    assert f("CHF 16.69") == Decimal("16.69")
    assert f("-$ 12,345.50") == Decimal("-12345.50")
    assert f("48.68") == Decimal("48.68")
    assert f(None) is None
    assert f("junk") is None


def test_section_renders_lines_for_signed_levels(tmp_path: Path):
    _store(tmp_path, _INTL_BARS, "INTC")
    data = proposal_anatomy.anatomy_data(
        "INTC", "$ 56.87", "$ 54.03", ["$ 58.80"], tmp_path
    )
    html = proposal_anatomy.anatomy_section_html(data)
    assert html and "Entry $ 56.87" in html and "Target 1 $ 58.80" in html
    assert html.count("<line") == 3 + 3  # 3 candles + 3 level lines


# --- SELL labels (Option B mirrored) -------------------------------------


def test_section_sell_relabels_levels(tmp_path: Path):
    _store(tmp_path, _INTL_BARS, "INTC")
    data = proposal_anatomy.anatomy_data(
        "INTC",
        "$ 56.8699989319",
        "$ 54.026498985305",
        ["$ 58.8", "$ 63.06"],
        tmp_path,
        action="SELL",
    )
    html = proposal_anatomy.anatomy_section_html(data)
    assert html is not None
    assert "Entry €" in html or "Entry $" in html or "Entry" not in html
    for lab in ("Exit zone", "Floor", "Upside 1", "Upside 2"):
        assert lab in html
    assert "Target 2" not in html and "Entry" not in html.split("</svg>")[0]
    # badges in the bar table use the SELL wording too
    assert '<span class="pill ok">Exit zone</span>' in html


def test_section_buy_labels_unchanged(tmp_path: Path):
    _store(tmp_path, _INTL_BARS, "INTC")
    data = proposal_anatomy.anatomy_data(
        "INTC", "$ 56.87", "$ 54.03", ["$ 58.80"], tmp_path, action="BUY"
    )
    html = proposal_anatomy.anatomy_section_html(data)
    assert html and "Entry $ 56.87" in html and "Target 1 $ 58.80" in html
    assert "Exit zone" not in html
    # fixture carries no explicit action — BUY is the default
    legacy = proposal_anatomy.anatomy_data(
        "INTC", "$ 56.87", None, ["$ 58.80"], tmp_path
    )
    assert legacy["action"] == "BUY"


# --- §7.2d display conversion to EUR -------------------------------------


def test_section_converts_usd_to_eur_with_rates(tmp_path: Path):
    _store(tmp_path, _INTL_BARS, "INTC")
    data = proposal_anatomy.anatomy_data(
        "INTC", "$ 56.87", "$ 54.03", ["$ 58.80"], tmp_path
    )
    html = proposal_anatomy.anatomy_section_html(data, {"USD": Decimal("0.9")})
    assert html is not None
    assert "Entry €51.18" in html  # 56.87 × 0.9
    assert "Target 1 €52.92" in html  # 58.80 × 0.9
    assert "Stop €48.63" in html  # 54.03 × 0.9 = 48.627 → €48.63
    assert (
        "Display converted to &euro; at the offline &sect;7 rate (0.90 &euro; per 1 USD)"
        in html
    )
    # table cells carry € too (venue OHLC converted, venue numbers 1:1 here)
    assert 'class="mono">€56.20</td>' in html
    assert 'class="mono">€55.90</td>' in html


def test_section_without_rates_keeps_venue_currency(tmp_path: Path):
    _store(tmp_path, _INTL_BARS, "INTC")
    data = proposal_anatomy.anatomy_data("INTC", "$ 56.87", None, ["$ 58.80"], tmp_path)
    html = proposal_anatomy.anatomy_section_html(data, None)
    assert html and "Entry $ 56.87" in html  # never invents, never n/a
    assert "Display converted" not in html


def test_section_eur_symbol_not_double_converted(tmp_path: Path):
    _store(tmp_path, _bars(), "IFX.DE")  # EUR venue
    data = proposal_anatomy.anatomy_data(
        "IFX.DE", "48.68", "46.24", ["50.00"], tmp_path
    )
    html = proposal_anatomy.anatomy_section_html(data, {"USD": Decimal("0.9")})
    assert html and "Entry €48.68" in html  # EUR venue: rate map ignored


# --- page integration ----------------------------------------------------


@pytest.fixture()
def _candles_env(tmp_path: Path, monkeypatch):
    candles_dir = tmp_path / "store"
    candles_dir.mkdir()
    _store(candles_dir, _bars())
    monkeypatch.setattr(
        proposal_anatomy, "candle_path", lambda d, s: Path(d) / f"{s}.db"
    )
    yield


def test_render_buy_page_carries_anatomy(_candles_env):
    html = proposal_html.render_html(_LEVELS_MD)
    assert proposal_anatomy.ANATOMY_MARKER in html
    assert "Anatomy — the candles behind the levels" in html
    # anatomy rides at the end: after derivations, before the verbatim record
    assert html.index(proposal_html.SECTION_MARKERS["derivations"]) < html.index(
        "Anatomy — the candles behind"
    )
    assert html.index("Anatomy — the candles behind") < html.index(
        "Verbatim proposal (durable record)"
    )


def test_render_hold_page_omits_anatomy(_candles_env):
    html = proposal_html.render_html(
        _LEVELS_MD.replace("**Action:** BUY", "**Action:** HOLD")
        .replace("score 0.18200", "score 0.01000")
        .replace("| entry_zone | 48.68 |", "")
    )
    assert proposal_anatomy.ANATOMY_MARKER not in html
    assert "Anatomy — the candles behind" not in html


def test_render_page_still_carries_all_base_markers(_candles_env):
    # anatomy presence never displaces the publish-verification markers
    html = proposal_html.render_html(_LEVELS_MD)
    for key in ("proposal-facts", "derivations", "disclaimer", "verbatim-proposal"):
        assert proposal_html.SECTION_MARKERS[key] in html


def test_render_page_with_missing_store_omits_anatomy_gracefully(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(
        proposal_anatomy, "candle_path", lambda d, s: tmp_path / f"{s}.db"
    )
    html = proposal_html.render_html(_LEVELS_MD)  # store never created
    assert proposal_anatomy.ANATOMY_MARKER not in html
    assert "Proposal IFX.DE · BUY" in html  # page still renders fully


# --- page integration: SELL + §7.2d display conversion -------------------


@pytest.fixture()
def _rates_env():
    """Deterministic offline §7 rate map for the page-render tests."""
    trade.set_offline_rates({"USD": Decimal("0.9")})
    yield
    trade.set_offline_rates(None)


def test_render_sell_page_anatomy_uses_sell_labels(_candles_env, _rates_env):
    html = proposal_html.render_html(SELL_MD)
    assert proposal_anatomy.ANATOMY_MARKER in html
    assert "Exit zone" in html and "Upside 1" in html and "Floor" in html


def test_render_sell_page_anatomy_shows_eur(_candles_env, _rates_env):
    html = proposal_html.render_html(SELL_MD)
    assert "€" in html.split("Anatomy")[1]  # anatomy figures carry €
    assert "Display converted to &euro;" in html


def test_render_page_anatomy_buy_eur_venue_unaffected(_candles_env, _rates_env):
    html = proposal_html.render_html(_LEVELS_MD)
    assert "Entry €48.68" in html  # EUR venue — §7 rate map is USD-sourced


def test_render_page_anatomy_without_rate_store_keeps_usd(
    tmp_path, _candles_env, monkeypatch
):
    # point the real offline reader at an empty lab dir ⇒ USD absent ⇒ §11
    monkeypatch.setattr(trade, "_CANDLES_DIR", tmp_path / "no-store")
    monkeypatch.setattr(trade, "_OFFLINE_RATES", None)
    html = proposal_html.render_html(SELL_MD)
    assert "Exit zone $" in html and "Upside 1 $" in html  # never invented
