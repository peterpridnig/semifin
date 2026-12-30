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

import proposal_html
import pytest

from scripts import proposal_anatomy  # identity proposal_html binds to
from src import candles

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
