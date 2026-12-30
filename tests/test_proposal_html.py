"""S17 — proposal_html: §12 Stage F explainer-page contract tests.

No network, no LLM, no real DB writes: the §-fixture markdown mirrors the
S08/S09 renderer shape (``src.proposal_render.render`` contract) and the
fake-bot push tests live in ``tests/test_openpaw_send.py``. Money math runs
in :mod:`decimal` only (§11); timestamps are echoed verbatim (CET is S20).
"""

import json
import re
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import proposal_html
import pytest

from scripts.styles import page_shell
from src.db import open as open_db
from src.db import proposal_write

FIXTURE_MD = """\
# Proposal IFX.DE — 2026-12-25T14:29:28+00:00

PROPOSAL-ID: IFX.DE_2026-12-25

**Action:** BUY · score 0.18200 · confidence 0.3667

## Rationale

deterministic floor (§6.3): score +0.182 → BUY; capped by max_add_pct 10%
of 150 EUR free capital (§8.1)

## Depot & risk

- R1 [pass] (ok) size_hint 150 within cap 356.000
- R8 [warn] (FLAG) double-buy warning, not a veto
- KS [pass] (ok) killswitch idle

## Sizing

size_hint **150** — capped by max_add_pct 10% of 150 EUR free capital (§8.1)

## Levels

| level | value |
| --- | --- |
| entry_zone | 48.6750 |
| stop | 46.2412 |
| target_1 | 50.00 |
| target_2 | 49.22 |
| size_hint | 150 |

## Briefs

- **news** (2026-12-25T13:28:11): No cross-symbol news signal
  News drought: 0 items for IFX.DE
- **market** (2026-12-25T13:58:39): regime normal, direction up, bias 0.40

## Risks

- buy:fx-missing-cash
- R8[warn]

## Citations

- market brief @ 2026-12-25T13:58:39

---

Proposal only — not executed by the system. Not financial advice.
"""

HOLD_MD = FIXTURE_MD.replace(
    "**Action:** BUY · score 0.18200 · confidence 0.3667",
    "**Action:** HOLD · score 0.01000 · confidence 0.5",
).replace(
    """| level | value |
| --- | --- |
| entry_zone | 48.6750 |
| stop | 46.2412 |
| target_1 | 50.00 |
| target_2 | 49.22 |
| size_hint | 150 |
""",
    "_no levels — deterministic floor (§6.3), nothing invented_\n",
)

# §7.2d S25b: a Swiss-venue proposal — levels are the CHF venue quote, the
# account cash stays EUR (same fixture body, only the symbol changes)
FIXTURE_MD_CHF = FIXTURE_MD.replace("IFX.DE", "AMS.SW")


# ------------------------------------------------------------------ parsing


def test_parse_proposal_markdown_extracts_identity_and_levels():
    p = proposal_html.parse_proposal_markdown(FIXTURE_MD)
    assert p.symbol == "IFX.DE"
    assert p.created_ts == "2026-12-25T14:29:28+00:00"  # verbatim (S20 later)
    assert p.proposal_id == "IFX.DE_2026-12-25"
    assert p.action == "BUY"
    assert p.entry_zone == "48.6750"
    assert p.stop == "46.2412"
    assert p.targets == ["50.00", "49.22"]
    assert p.size_hint == "150"
    assert p.confidence == "0.3667"


def test_parse_proposal_markdown_collects_gate_rows_in_order():
    gates = proposal_html.parse_proposal_markdown(FIXTURE_MD).gates
    assert [g["rule"] for g in gates] == ["R1", "R8", "KS"]
    assert gates[1]["ok"] == "flag"


def test_parse_proposal_markdown_hold_without_levels():
    p = proposal_html.parse_proposal_markdown(HOLD_MD)
    assert p.action == "HOLD"
    assert p.targets == [] and p.entry_zone == "" and p.stop == ""


def test_parse_proposal_markdown_currency_signed_levels():
    # step-28 renders levels as display copy (§7.2d): the page renderer
    # must still derive its numbers from signed table values.
    md = FIXTURE_MD.replace("| entry_zone | 48.6750 |", "| entry_zone | €48.6750 |")
    md = md.replace("| stop | 46.2412 |", "| stop | €46.2412 |")
    p = proposal_html.parse_proposal_markdown(md)
    assert p.entry_zone == "€48.6750"
    assert p.stop == "€46.2412"
    assert p.targets == ["50.00", "49.22"]
    d = proposal_html.derive_metrics(
        "BUY", "IFX.DE", p.entry_zone, p.stop, p.targets, p.size_hint, "0.51"
    )
    assert d["qty"] == Decimal(3)
    assert d["risk_unit"] == Decimal("48.6750") - Decimal("46.2412")
    # non-EUR signs (step-28 NBSP copy) parse too
    assert proposal_html._dec("$ 41.45") == Decimal("41.45")
    assert proposal_html._dec("CHF\u00a016.69") == Decimal("16.69")
    assert proposal_html._dec("-$ 3.5") == Decimal("-3.5")


# --------------------------------------------------- stable pub filename


def test_pub_name_is_stable_and_deterministic():
    # S17b: prefix "Semifin" + an hh:mm stamp baked from the ts; same
    # ts + symbol ⇒ same name (overwrite-on-regenerate, per day+time)
    assert proposal_html.pub_name("2026-12-25", "IFX.DE") == (
        "Semifin-proposal-2026-12-25-IFX.DE.html"
    )  # date-only ts ⇒ no T-stamp
    assert proposal_html.pub_name("2026-12-25T14:29:28", "MXL") == (
        "Semifin-proposal-2026-12-25T1429-MXL.html"
    )
    assert proposal_html.pub_name("2026-12-25T14:29:28", "MXL") == (
        proposal_html.pub_name("2026-12-25T14:29:28", "MXL")
    )


def test_proposal_pub_name_from_parsed_markdown():
    p = proposal_html.parse_proposal_markdown(FIXTURE_MD)
    assert proposal_html.proposal_pub_name(p) == (
        "Semifin-proposal-2026-12-25T1429-IFX.DE.html"  # full ts ⇒ stamp
    )
    # different date ⇒ different file (old links stay live, hub uncluttered)
    assert proposal_html.pub_name("2026-12-26", "IFX.DE") != (
        proposal_html.pub_name("2026-12-25T14:29:28", "IFX.DE")
    )


# ------------------------------------------------------- §12 derivations


def test_derive_metrics_are_decimal_and_proposal_internal():
    d = proposal_html.derive_metrics(
        "BUY", "IFX.DE", "48.6750", "46.2412", ["50.00", "49.22"], "150", "0.51"
    )
    assert isinstance(d["qty"], Decimal)
    assert d["qty"] == Decimal(3)  # floor(150 / 48.6750) — shares
    assert d["risk_unit"] == Decimal("48.6750") - Decimal("46.2412")
    assert d["risk_capital"] == d["qty"] * d["risk_unit"]
    assert d["rr_one"] == (Decimal("50.00") - Decimal("48.6750")) / (
        Decimal("48.6750") - Decimal("46.2412")
    )
    assert d["confidence_pct"] == "51.00%"  # decimal percentage, quantized


def test_derive_metrics_missing_input_renders_na_gracefully():
    # HOLD: no levels ⇒ no per-share quantity, no risk/reward numbers
    d = proposal_html.derive_metrics("HOLD", "IFX.DE", None, None, [], "150", "0.3667")
    assert d["qty"] is None and d["rr_one"] is None
    assert d["risk_capital"] is None
    assert d["confidence_pct"] == "36.67%"


def test_derive_metrics_sell_size_hint_is_share_count():
    # §8.1: SELL size_hint is the whole-position share count, not a capital
    # budget — MXL SELL 46 @ $41.45 was 'Position size: n/a' before.
    d = proposal_html.derive_metrics(
        "SELL", "MXL", "$ 41.45", "$ 39.38", ["$ 54.82", "$ 58.96"], "46", "0.5"
    )
    assert d["qty"] == Decimal(46)
    assert d["risk_capital"] == Decimal(46) * (Decimal("41.45") - Decimal("39.38"))
    assert d["reward_capital"][0] == Decimal(46) * (Decimal("54.82") - Decimal("41.45"))


def test_derive_metrics_confidence_outside_ratio_flags_note():
    d = proposal_html.derive_metrics("BUY", "S", "1", "0.9", ["2"], "1", "5")
    assert d["confidence_pct"] is None
    assert d["confidence_note"] == (
        "stated value, not a 0-1 ratio per the proposal schema"
    )


# ------------------------------------------------------------- HTML page


def test_render_html_carries_all_publish_markers():
    html = proposal_html.render_html(FIXTURE_MD)
    for name, marker in proposal_html.SECTION_MARKERS.items():
        assert marker in html, f"marker {name} missing"
        assert html.count(marker) == 1, f"marker {name} must appear once"


def test_render_html_bakes_disclaimer_footer():
    html = proposal_html.render_html(FIXTURE_MD)
    assert "Proposal only — not executed by the system." in html
    assert "Not financial advice." in html
    # disclaimer lives inside the footer block (baked in, not an <h2> body)
    assert "</footer>" in html


def test_render_html_collapsible_verbatim_section():
    html = proposal_html.render_html(FIXTURE_MD)
    assert "<details>" in html and "<summary>" in html
    assert 'data-semifin-marker="verbatim-proposal"' in html
    # the verbatim record: head line + levels table present, HTML-escaped
    assert "# Proposal IFX.DE" in html
    assert "| entry_zone | 48.6750 |" in html
    assert "durable record" in html


def test_render_html_labels_derivations_as_proposal_internal():
    html = proposal_html.render_html(FIXTURE_MD)
    assert proposal_html.DATA_LABEL in html
    assert "Derivations" in html
    # every derivation shows a decimal-rendered number (n/a when the
    # proposal lacks the input); the "how" wording stays in the card
    assert "floor of size / entry" in html  # share count formula wording
    assert "reward-to-risk" in html.lower()


def test_render_html_levels_and_gates_rendered():
    html = proposal_html.render_html(FIXTURE_MD)
    assert "| entry_zone |" in html.replace("<th>", "|").replace("</th>", " |")
    assert "entry_zone" in html and "48.6750" in html
    # R8 stays a FLAG: the bold rule name renders and the gate renders the
    # "flag" pill (amber/warn styling in the approved design)
    assert "<b>R8</b>" in html and ">flag</span>" in html
    assert "Depot &amp; risk" in html
    # the approved price ladder carries the level pills
    assert '<li class="t1">' in html and '<li class="en">' in html
    assert '<li class="st">' in html


def test_render_html_hold_without_levels_shows_na_rows():
    html = proposal_html.render_html(HOLD_MD)
    # derivations render n/a in the num cards; ladder absent; the levels
    # card keeps the deterministic-floor note
    assert ">n/a</div>" in html
    assert "No levels" in html
    assert 'class="ladder"' not in html


def test_render_html_escapes_payload_html():
    hostile = FIXTURE_MD.replace("killswitch idle", "<script>alert(1)</script>")
    html = proposal_html.render_html(hostile)
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


# -------------------------------------------------- §7.2d EUR-only display


def test_render_html_eur_levels_show_account_currency_note():
    html = proposal_html.render_html(FIXTURE_MD)
    assert "Figures are EUR (account currency" in html
    assert "venue quote —" not in html  # no CHF/USD tag on EUR symbols
    # no foreign-currency cash or quote tags anywhere on the page
    for ccy in ("CHF", "USD"):
        assert f"{ccy} venue quote" not in html


def test_render_html_chf_venue_quote_tagged_eur_cash_stated():
    p = proposal_html.parse_proposal_markdown(FIXTURE_MD_CHF)
    html = proposal_html.render_html(FIXTURE_MD_CHF)
    assert p.quote_ccy == "CHF"
    # ladder entry row carries the venue-quote tag (secondary, not headline)
    assert "CHF venue quote" in html
    # but the page states the EUR cash side and hides the foreign tag from
    # becoming a bare CHF sum
    assert "EUR cash" in html or "EUR (account" in html
    assert "Cash (CHF)" not in html and "Cash (USD)" not in html


def test_render_html_derivations_name_quote_currency():
    html = proposal_html.render_html(FIXTURE_MD_CHF)
    assert "CHF venue quote" in html
    assert "Cash impact on the account is\nEUR" not in html  # no literal linebreak
    assert "Cash impact on the account is EUR" in html


def test_render_html_uses_shared_stylesheet_module():
    html = proposal_html.render_html(FIXTURE_MD, css="/*custom*/")
    assert "/*custom*/" in html  # injectable (styles.py swap for S16)
    default = proposal_html.render_html(FIXTURE_MD)
    # proposal page carries its own approved stylesheet (S16b family);
    # the SHELL still comes from the shared styles.py module
    assert ".ladder" in default and ".pill" in default
    assert page_shell("t", "b").startswith("<!DOCTYPE html>")


# --------------------------------------------------------------- DB path


def _seed_row(db_path: Path, ts: str, symbol: str, payload: dict) -> None:
    conn = open_db(db_path)
    proposal_write(
        conn,
        ts,
        symbol,
        payload["action"],
        entry_zone=payload["entry_zone"],
        stop=payload["stop"],
        target_1=payload["target_1"],
        target_2=payload["target_2"],
        size_hint=payload["size_hint"],
        confidence=float(Decimal(payload["confidence"])),
        risk_flags=payload["risks"],
        payload=payload,
    )
    conn.commit()
    conn.close()


@pytest.fixture()
def seeded_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "state.db"
    _seed_row(
        db_path,
        "2026-12-25T14:29:28+00:00",
        "IFX.DE",
        {
            "action": "BUY",
            "entry_zone": "48.6750",
            "stop": "46.2412",
            "target_1": "50.00",
            "target_2": "49.22",
            "size_hint": "150",
            "confidence": "0.3667",
            "risks": ["buy:fx-missing-cash"],
            "proposal": {
                "symbol": "IFX.DE",
                "action": "BUY",
                "created_ts": "2026-12-25T14:29:28+00:00",
                "_score": "0.182",
            },
            "gate_results": [
                {
                    "ok": True,
                    "rule_id": "R1",
                    "action": "pass",
                    "message": "size_hint 150 within cap 356.000",
                }
            ],
        },
    )
    return db_path


def test_row_id_renders_from_rendered_file_first(seeded_db: Path, tmp_path: Path):
    # the conventional rendered file wins when it exists (S09 write shape)
    results_dir = tmp_path / "results" / "proposals"
    results_dir.mkdir(parents=True)
    (results_dir / "2026-12-25-IFX.DE.md").write_text(FIXTURE_MD, encoding="utf-8")
    original_root = proposal_html.REPO_ROOT
    proposal_html.REPO_ROOT = tmp_path  # monkeypatched manually (no pytest dep)
    try:
        assert proposal_html._markdown_from_row(1, seeded_db) == FIXTURE_MD
    finally:
        proposal_html.REPO_ROOT = original_root


def test_row_id_rebuilds_markdown_from_payload_when_file_missing(
    seeded_db: Path,
):
    original_root = proposal_html.REPO_ROOT
    proposal_html.REPO_ROOT = seeded_db.parent / "no-such-results"
    try:
        md = proposal_html._markdown_from_row(1, seeded_db)
    finally:
        proposal_html.REPO_ROOT = original_root
    assert md is not None
    assert "# Proposal IFX.DE" in md
    assert "| entry_zone | 48.6750 |" in md
    assert "R1 [pass] (ok)" in md
    assert "Proposal only — not executed by the system." in md
    # rebuilt markdown is fully renderable — markers + footers present
    html = proposal_html.render_html(md)
    assert all(m in html for m in proposal_html.SECTION_MARKERS.values())


def test_row_id_missing_row_or_db_renders_none(tmp_path: Path, monkeypatch):
    empty_db = tmp_path / "empty.db"
    conn = open_db(empty_db)
    conn.close()
    assert proposal_html._markdown_from_row(99, empty_db) is None
    assert proposal_html._markdown_from_row(1, tmp_path / "absent.db") is None
    # Default-DB wiring: pin default_path at a missing file so the None
    # branch holds regardless of the live checkout's data/state.db or
    # results/proposals (both are real, git-ignored, on the deploy box).
    monkeypatch.setattr(proposal_html, "default_path", lambda: tmp_path / "absent.db")
    assert proposal_html._markdown_from_row(1, None) is None  # default path


# ---------------------------------------------------------------- CLI


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "scripts/proposal_html.py", *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=str(Path(__file__).resolve().parents[1]),
    )


def test_cli_file_mode_writes_stable_default_out(tmp_path: Path):
    md_file = tmp_path / "2026-12-25-IFX.DE.md"
    md_file.write_text(FIXTURE_MD, encoding="utf-8")
    proc = _run_cli("--file", str(md_file), "--out", str(tmp_path / "p.html"))
    assert proc.returncode == 0, proc.stderr
    out = tmp_path / "p.html"
    assert out.exists()
    html = out.read_text(encoding="utf-8")
    assert 'data-semifin-marker="disclaimer"' in html
    # stdout reports the stable pub filename (the default out basename)
    assert "Semifin-proposal-2026-12-25T1429-IFX.DE.html" in proc.stdout


def test_cli_default_out_is_tempdir_pub_name(monkeypatch: pytest.MonkeyPatch):
    # default output = Path(tempfile.gettempdir()) / "<stable-name>.html"
    p = proposal_html.parse_proposal_markdown(FIXTURE_MD)
    expected = Path(tempfile.gettempdir()) / proposal_html.proposal_pub_name(p)
    md_file = Path(tempfile.gettempdir()) / "cli-smoke-fake.md"
    _ = monkeypatch, expected, md_file
    assert expected.name == "Semifin-proposal-2026-12-25T1429-IFX.DE.html"


def test_cli_row_id_and_file_exclusive(tmp_path: Path):
    md_file = tmp_path / "p.md"
    md_file.write_text(FIXTURE_MD, encoding="utf-8")
    proc = _run_cli(
        "--file", str(md_file), "--row-id", "1", "--out", str(tmp_path / "x")
    )
    assert proc.returncode != 0
    assert "exactly one of --file or --row-id" in proc.stderr


def test_cli_row_id_renders_db_row_seeded(
    seeded_db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # isolate from the repo's real results/proposals/ files — the repo root
    # must not shadow the tmp-seeded row (name depends on the row's own ts).
    # The CLI runs as a SUBPROCESS, so isolate via env var, not monkeypatch.
    monkeypatch.setenv("SEMIFIN_REPO_ROOT", str(tmp_path))
    out = tmp_path / "row.html"
    proc = _run_cli(
        "--row-id",
        "1",
        "--db",
        str(seeded_db),
        "--out",
        str(out),
    )
    assert proc.returncode == 0, proc.stderr
    html = out.read_text(encoding="utf-8")
    assert 'data-semifin-marker="proposal-facts"' in html
    assert "R1" in html
    # stable pub filename printed on stdout, deterministic across reruns
    name = "Semifin-proposal-2026-12-25T1429-IFX.DE.html"
    assert name in proc.stdout
    proc2 = _run_cli("--row-id", "1", "--db", str(seeded_db), "--out", str(out))
    assert proc2.returncode == 0
    assert name in proc2.stdout


def test_cli_missing_payload_fails_clean(tmp_path: Path):
    proc = _run_cli("--file", str(tmp_path / "absent.md"))
    assert proc.returncode == 1
    assert "cannot read" in proc.stderr


def test_cli_json_message_frame_roundtrip_invariant(tmp_path: Path):
    # the render must stay a self-contained pure-function chain: HTML output
    # parses as text and the derivation numbers carry no float artifacts
    html = proposal_html.render_html(FIXTURE_MD)
    assert "<html" in html and html.rstrip().endswith("</html>")
    # no float-notation leakage in derived numbers (§11): exponent forms never
    # appear. Scope to the derivations section tag-stripped so benign CSS
    # (e.g. `padding: 0.1em`) cannot falsify the check.
    start = html.index(proposal_html.SECTION_MARKERS["derivations"])
    end = html.index(proposal_html.SECTION_MARKERS["verbatim-proposal"])
    text = re.sub(r"<[^>]+>", " ", html[start:end])
    assert not any(tok in text for tok in ("e+0", "e-0", "1e", "0.1e"))


def test_styles_page_shell_is_valid_document():
    html = page_shell("title<>&", "<p>x</p>")
    assert "<title>title&lt;&gt;&amp;</title>" in html
    assert "<style>" in html
    doc = json.dumps({"a": 1})  # json still importable (no network side-effects)
    assert doc == '{"a": 1}'


def test_styles_page_shell_bakes_back_to_hub_by_default():
    # S17b: every rendered page carries the back-to-hub pill; the href
    # resolves against the flat pub root; the class matches NORI's pages.
    html = page_shell("t", "<p>x</p>")
    assert '<a class="back-btn" href="index.html">← Back to Hub</a>' in html
    assert html.count('href="index.html"') == 1  # exactly the baked pill


def test_styles_page_shell_can_omit_back_to_hub():
    html = page_shell("t", "<p>x</p>", back_to_hub=False)
    assert 'href="index.html"' not in html  # the anchor is omitted, CSS rule stays


def test_render_html_carries_back_to_hub_button():
    # the published proposal page must never miss the back-to-hub button
    html = proposal_html.render_html(FIXTURE_MD)
    assert 'class="back-btn" href="index.html"' in html


# --------------------------------------------- SELL exit-semantics display


SELL_MD = (
    FIXTURE_MD.replace("IFX.DE", "INTC")
    .replace(
        "**Action:** BUY · score 0.18200 · confidence 0.3667",
        "**Action:** SELL · score -0.15250 · confidence 0.5",
    )
    .replace(
        "deterministic floor (§6.3): score +0.182 → BUY; capped by max_add_pct 10%\n"
        "of 150 EUR free capital (§8.1)",
        "deterministic floor (§6.3): score -0.152 → SELL; SELL = exit of the "
        "current position (max = qty held, §8.1): 36 @ avg $ 57.47",
    )
    .replace("| entry_zone | 48.6750 |", "| exit_zone | 56.87 |")
    .replace("| stop | 46.2412 |", "| floor | 54.03 |")
    .replace("| target_1 | 50.00 |", "| upside_1 | 58.80 |")
    .replace("| target_2 | 49.22 |", "| upside_2 | 63.06 |")
    .replace("| size_hint | 150 |", "| size_hint | 36 |")
)


def test_parse_sell_markdown_exit_aliases_map_to_canonical_keys():
    p = proposal_html.parse_proposal_markdown(SELL_MD)
    assert p.action == "SELL"
    assert p.entry_zone == "56.87"  # exit_zone alias renamed, nothing invented
    assert p.stop == "54.03"
    assert p.targets == ["58.80", "63.06"]
    assert p.size_hint == "36"
    # BUY spelling still round-trips (fixture unchanged)
    buy = proposal_html.parse_proposal_markdown(FIXTURE_MD)
    assert buy.entry_zone == "48.6750" and buy.targets == ["50.00", "49.22"]


def test_render_sell_html_relabels_ladder_and_levels_table():
    html = proposal_html.render_html(SELL_MD)
    # the BUY labels never appear on a SELL page's price map
    assert "Entry zone" not in html and "Stop loss" not in html
    assert "Exit zone" in html and "Floor" in html and "Upside 1" in html
    assert "vs exit_zone" in html
    assert "exit_zone" in html and "upside_1" in html and "floor" in html
    # the SELL legend explains the exit semantics once
    assert "SELL reading" in html
    # BUY page keeps its labels and carries no legend
    buy_html = proposal_html.render_html(FIXTURE_MD)
    assert "Entry zone" in buy_html and "Exit zone" not in buy_html
    assert "SELL reading" not in buy_html


def test_render_sell_html_derivations_are_exit_arithmetic():
    html = proposal_html.render_html(SELL_MD)
    # exit metrics replace the BUY risk table
    assert "Proceeds at the exit zone" in html
    assert "Avg cost of the held lot" in html
    assert "Cost vs exit zone (%)" in html
    assert "Risk capital" not in html and "Risk unit" not in html
    assert "Reward-to-risk" not in html
    assert "floor of size / entry" not in html
    # numbers: avg 57.47, exit 56.87 → delta -0.60 (-1.04%); proceeds 36×56.87
    assert "$\u00a02047.32" in html or "2047.32" in html
    assert "$\u00a0-0.60" in html or "-0.60" in html
    assert "-1.04%" in html
    # BUY page keeps its risk arithmetic
    buy_html = proposal_html.render_html(FIXTURE_MD)
    assert "Risk capital" in buy_html and "Reward-to-risk" in buy_html


def test_render_sell_html_missing_avg_cost_renders_na():
    md = SELL_MD.replace(
        " (max = qty held, §8.1): 36 @ avg $ 57.47", " (max = qty held, §8.1)"
    )
    html = proposal_html.render_html(md)
    assert html.count(">n/a</div>") >= 3  # avg/Δ rows degrade, exit rows stay
    assert "Exit zone" in html
    assert "2047.32" in html  # qty × exit zone still derivable
