"""S24 - scripts/trade.py: journal CLI tests (buy/sell/undo/cash/list/show).

Uses a tmp state.db + tmp depot.yaml (fixture copy); INTC/MXL are inside the
shipped watchlist allowlist. The live config/depot.yaml and data/state.db are
NEVER touched: every invocation passes ``--db`` and ``--depot-yaml``.
"""

import json
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import pytest
import trade

from src.db import holdings_list
from src.db import open as open_db

FIXTURE_YAML = Path(__file__).resolve().parent / "fixtures" / "depot.yaml"


@pytest.fixture()
def lab(tmp_path: Path) -> "Lab":
    db = str(tmp_path / "state.db")
    conn = open_db(db)
    conn.close()
    yaml_path = tmp_path / "depot.yaml"
    yaml_path.write_text(FIXTURE_YAML.read_text(encoding="utf-8"), encoding="utf-8")
    return Lab(db=str(db), yaml=str(yaml_path))


@pytest.fixture(autouse=True)
def _fx_rates():
    """Deterministic §7.2d offline rates for every CLI test (USD 0.9)."""
    trade.set_offline_rates({"USD": Decimal("0.9"), "CHF": Decimal("1.1")})
    yield
    trade.set_offline_rates(None)


class Lab:
    def __init__(self, db: str, yaml: str) -> None:
        self.db = db
        self.yaml = yaml

    def run(self, *args: str) -> "Result":
        """args already start with the subcommand; --db goes last."""
        code = trade.main(
            [
                *args,
                "--db",
                self.db,
                "--db",
                lab.db,
            ]
        )
        return Result(code, [])

    def yaml_text(self) -> str:
        return Path(self.yaml).read_text(encoding="utf-8")

    def rows(self, symbol: str | None = None) -> list[dict]:
        conn = open_db(self.db)
        try:
            return holdings_list(conn, symbol=symbol)
        finally:
            conn.close()


class Result:
    def __init__(self, code: int, out: list[str]) -> None:
        self.code = code
        self.out = out


# The Lab.run helper above captures nothing yet: trade.main prints to stdout.
# CLI output is asserted via capsys in the individual tests.


# ---------------------------------------------------------------- buy --------


def test_buy_happy_path_records_row_and_cash(
    lab: Lab, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code = trade.main(
        [
            "buy",
            "MXL",
            "10",
            "58.00",
            "--fee",
            "1.50",
            "--ts",
            "2026-01-15T17:30:00+00:00",
            "--note",
            "first fill",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    # §7.2d: venue-quote price (USD auto-derived), EUR-only cash delta;
    # user request 2026-12-30: display money carries its currency sign
    assert captured.out.startswith("ok 1 MXL BUY 10 @ $ 58.00 fee $ 1.50")
    assert "fill converted to EUR at 0.9 USD/EUR" in captured.out
    # 1500 - (10*58 + 1.50) * 0.9 = 976.65 (rate multiplies the whole delta)
    assert "cash €1500 -> €976.65" in captured.out
    rows = lab.rows("MXL")
    assert len(rows) == 1
    row = rows[0]
    assert row["note"] == "cash=976.65 | fx_rate=0.9 | first fill"
    assert row["currency"] == "USD"
    # cash math: 1500 - (10*58 + 1.50) * 0.9 = 929.5
    assert Decimal(row["qty"]) == Decimal("10")
    # as_of: bumped from fixture 2026-12-20 to today (checked in its own test)
    text = lab.yaml_text()
    assert "as_of: 2026-12-20" not in text


def test_buy_cash_math_and_comment_preservation(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    original = lab.yaml_text()
    code = trade.main(
        [
            "buy",
            "MXL",
            "10",
            "58",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    assert code == 0
    text = lab.yaml_text()
    # top comment preserved
    assert "# Test fixture depot" in text
    assert "validator max: keeps fixture never-stale" in text
    # cash replaced, comment-free line — 1500 - 10*58*0.9 = 978
    assert "  EUR: 978\n" in text
    # §7.2d: single cash key — no foreign keys in the fixture anymore
    assert "  USD" not in text
    assert original != text


def test_buy_as_of_bumped_to_today(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    from datetime import datetime

    from src.display_time import DISPLAY_TZ

    today = datetime.now(DISPLAY_TZ).date().isoformat()
    original = lab.yaml_text()
    assert "as_of: 2026-12-20" in original
    trade.main(
        [
            "buy",
            "MXL",
            "10",
            "58",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    text = lab.yaml_text()
    assert f"as_of: {today}" in text


def test_buy_no_cash_seeds_ledger_without_touching_yaml(
    lab: Lab, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    original = lab.yaml_text()
    code = trade.main(
        [
            "buy",
            "MXL",
            "50",
            "58",
            "--ts",
            "2025-11-20T10:30",
            "--no-cash",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "cash untouched (--no-cash)" in captured.out
    # cash untouched (values) but as_of still bumped (any fill refreshes it)
    assert "EUR: 1500.00" in lab.yaml_text()
    assert lab.yaml_text() != original
    rows = lab.rows("MXL")
    assert len(rows) == 1
    assert rows[0]["note"] is None or "cash=" not in str(rows[0]["note"])


def test_buy_negative_cash_rejected(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    code = trade.main(
        [
            "buy",
            "MXL",
            "100",
            "58",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    captured = capsys.readouterr()
    # no cash tag on row - cash untouched" branch below); here 100*58*0.9
    # = 5220 EUR > 1500 cash in the fixture -> rejected (§7.2: cash never
    # goes negative through the CLI)
    assert code == 1
    assert "below zero" in captured.out
    assert "trade.py cash EUR" in captured.out
    assert lab.rows() == []


def test_buy_unknown_symbol_rejected(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    code = trade.main(["buy", "NOSUCH", "10", "5", "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.out.startswith("error")
    assert "not in watchlist" in captured.out
    assert "INTC" in captured.out
    assert lab.rows("MXL") == []


def test_buy_dry_run_writes_nothing(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    original_yaml = lab.yaml_text()
    code = trade.main(
        [
            "buy",
            "MXL",
            "10",
            "58",
            "--dry-run",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out.startswith("would record: MXL BUY 10 @ $ 58")
    assert "(nothing written)" in captured.out
    assert lab.yaml_text() == original_yaml
    assert lab.rows() == []


def test_buy_json_ok_first_line(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    code = trade.main(
        [
            "buy",
            "MXL",
            "10",
            "58",
            "--json",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    first = captured.out.splitlines()[0]
    assert first.startswith("ok {")
    payload = json.loads(first[3:])
    assert payload["cmd"] == "buy"
    assert payload["symbol"] == "MXL"
    assert payload["currency"] == "USD"
    assert payload["fx_rate"] == "0.9"
    # 1500 - (10*58)*0.9 = 978
    assert payload["cash_before"] == "1500"
    assert payload["cash_after"] == "978"
    assert payload["id"] == 1


def test_buy_invalid_ts_rejected(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    code = trade.main(
        [
            "buy",
            "MXL",
            "10",
            "58",
            "--ts",
            "not-a-date",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "ISO 8601" in captured.out
    assert lab.rows() == []


def test_buy_naive_ts_interpreted_as_vienna(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    trade.main(
        [
            "buy",
            "MXL",
            "10",
            "58",
            "--ts",
            "2026-01-15T17:30",
            "--no-cash",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    rows = lab.rows("MXL")
    # 17:30 Vienna winter = CET = UTC+1 -> 16:30 UTC
    assert rows[0]["ts"].startswith("2026-01-15T16:30:00+00:00")


# ---------------------------------------------------------------- sell -------


def _seed(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    trade.main(
        [
            "buy",
            "MXL",
            "10",
            "58",
            "--fee",
            "1.50",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    capsys.readouterr()


def test_sell_happy_path_fifo(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    _seed(lab, capsys)
    code = trade.main(
        [
            "sell",
            "MXL",
            "4",
            "62.10",
            "--fee",
            "1.00",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out.startswith("ok 2 MXL SELL 4 @ $ 62.10 fee $ 1.00")
    # seed left 976.65 (1500 - (580+1.5)*0.9); sell: 976.65 + (248.4-1)*0.9
    # = 1199.31 — rate multiplies the whole EUR delta (§7.2d)
    assert "fill converted to EUR at 0.9 USD/EUR" in captured.out
    assert "cash €976.65 -> €1199.31" in captured.out
    assert "position MXL 6 @ $ 58 (FIFO)" in captured.out
    rows = lab.rows("MXL")
    assert len(rows) == 2
    assert rows[1]["side"] == "SELL"
    assert rows[1]["note"] == "cash=1199.31 | fx_rate=0.9"


def test_sell_oversell_rejected(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    _seed(lab, capsys)
    code = trade.main(
        [
            "sell",
            "MXL",
            "999",
            "60",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "error" in captured.out
    assert "exceeds" in captured.out or "no journalled" in captured.out
    assert len(lab.rows("MXL")) == 1  # nothing written


def test_sell_without_journal_rejected(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    code = trade.main(
        [
            "sell",
            "MXL",
            "5",
            "60",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "no journalled history" in captured.out
    assert "buy MXL <qty> <price>" in captured.out


def test_sell_requires_newest_undo(lab: Lab) -> None:
    """covered below in undo tests"""


# ---------------------------------------------------------------- undo -------


def test_undo_newest_restores_cash(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed(lab, capsys)
    original_cash = "  EUR: 976.65\n"
    assert original_cash in lab.yaml_text()
    code = trade.main(["undo", "1", "--depot-yaml", lab.yaml, "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out.startswith("ok removed 1 MXL BUY 10 @ $ 58")
    # BUY before = after + (qty*price + fee)*rate = 976.65 + 523.35 = 1500
    # — the fx_rate=0.9 note tag is multiplied into the restore (§7.2d)
    assert "cash EUR restored: €1500.000" in captured.out
    assert lab.rows("MXL") == []
    assert original_cash not in lab.yaml_text()  # restored to 1500
    assert "  EUR: 1500\n" in lab.yaml_text()


def test_undo_refuses_non_newest(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    _seed(lab, capsys)
    trade.main(
        [
            "sell",
            "MXL",
            "4",
            "62",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    capsys.readouterr()
    # row 1 is no longer the newest MXL row
    cash_before = lab.yaml_text()
    code = trade.main(["undo", "1", "--depot-yaml", lab.yaml, "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 1
    assert "not the newest MXL entry" in captured.out
    assert "newest entry: id 2" in captured.out
    # neither yaml nor db changed
    assert lab.yaml_text() == cash_before
    assert len(lab.rows("MXL")) == 2


def test_undo_untagged_row_leaves_cash(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    # seed by hand (no cash tag)
    conn = open_db(lab.db)
    try:
        from src.db import holding_write

        holding_write(
            conn, "2025-11-20T10:00:00+00:00", "MXL", "BUY", "50", "58", "EUR"
        )
        conn.commit()
    finally:
        conn.close()
    original = lab.yaml_text()
    code = trade.main(["undo", "1", "--depot-yaml", lab.yaml, "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 0
    assert "no cash tag on row - cash untouched" in captured.out
    assert lab.yaml_text() == original
    assert lab.rows("MXL") == []


def test_undo_dry_run(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    _seed(lab, capsys)
    original = lab.yaml_text()
    code = trade.main(
        ["undo", "1", "--dry-run", "--depot-yaml", lab.yaml, "--db", lab.db]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "would remove: MXL BUY 10 @ $ 58" in captured.out
    assert "(nothing written)" in captured.out
    assert lab.yaml_text() == original
    assert len(lab.rows("MXL")) == 1


def test_undo_unknown_id_rejected(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    code = trade.main(["undo", "77", "--depot-yaml", lab.yaml, "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 1
    assert "no ledger row with id 77" in captured.out


# ---------------------------------------------------------------- cash -------


def test_cash_set_updates_yaml_and_as_of(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    code = trade.main(
        ["cash", "EUR", "2500.50", "--depot-yaml", lab.yaml, "--db", lab.db]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out.startswith("ok cash EUR = €2500.50 (was €1500.00)")
    text = lab.yaml_text()
    assert "  EUR: 2500.5\n" in text
    assert "# Test fixture depot" in text  # comments intact
    from datetime import datetime

    from src.display_time import DISPLAY_TZ

    today = datetime.now(DISPLAY_TZ).date().isoformat()
    assert f"as_of: {today}" in text


def test_cash_dry_run(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    original = lab.yaml_text()
    code = trade.main(
        ["cash", "EUR", "99", "--dry-run", "--depot-yaml", lab.yaml, "--db", lab.db]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "would set cash EUR = €99 (was €1500.00)" in captured.out
    assert lab.yaml_text() == original


def test_cash_unknown_key_rejected(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    code = trade.main(["cash", "GBP", "10", "--depot-yaml", lab.yaml, "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 1
    # §7.2d gate fires before any "not tracked" lookup: non-EUR is rejected
    assert "not supported" in captured.out
    assert "EUR-settled" in captured.out


# ---------------------------------------------------------------- list/show --


def test_list_outputs_rows(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    _seed(lab, capsys)
    code = trade.main(["list", "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 0
    assert "1" in captured.out
    assert "MXL" in captured.out
    assert "cashed" in captured.out or "cash=" in captured.out


def test_list_empty(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    code = trade.main(["list", "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 0
    assert "no journalled rows" in captured.out


def test_list_json(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    _seed(lab, capsys)
    code = trade.main(["list", "--json", "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 0
    payload = json.loads(captured.out[3:])
    assert payload["cmd"] == "list"
    assert len(payload["rows"]) == 1
    assert payload["rows"][0]["symbol"] == "MXL"


def test_show_includes_ledger_only_symbol(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    # fixture yaml has IFX.DE + INTC positions only
    _seed(lab, capsys)
    code = trade.main(["show", "--depot-yaml", lab.yaml, "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 0
    assert "MXL" in captured.out
    assert "(source=ledger)" in captured.out
    assert "(source=yaml)" in captured.out


def test_show_json(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    _seed(lab, capsys)
    code = trade.main(["show", "--json", "--depot-yaml", lab.yaml, "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 0
    payload = json.loads(captured.out[3:])
    assert payload["cmd"] == "show"
    symbols = {p["symbol"] for p in payload["positions"]}
    assert {"IFX.DE", "INTC", "MXL"} <= symbols


# ----------------------------------------------------- exit codes / misc -----


def test_error_first_line_contract(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    code = trade.main(["buy", "ZZZ", "1", "1", "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.out.splitlines()[0].startswith("error")


def test_help_prints_docstring(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    code = trade.main(["help"])
    captured = capsys.readouterr()
    assert code == 0
    assert "trade-entry CLI" in captured.out


# ------------------------------------------------------------ §7.2d S25 -----


def test_buy_currency_mismatch_rejected(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    """--currency verifies against the venue quote, never overrides it."""
    code = trade.main(["buy", "MXL", "10", "58", "--currency", "EUR", "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 1
    assert "--currency EUR does not match MXL's venue quote USD" in captured.out
    assert lab.rows() == []


def test_buy_chf_fill_converts_at_offline_rate(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    """AMS.SW quotes CHF: price journalled CHF, cash converted at 1.1 CHF/EUR."""
    code = trade.main(
        [
            "buy",
            "AMS.SW",
            "2",
            "16.69",
            "--fee",
            "1.00",
            "--note",
            "nori chf fill",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert captured.out.startswith("ok 1 AMS.SW BUY 2 @ CHF 16.69 fee CHF 1")
    assert "fill converted to EUR at 1.1 CHF/EUR" in captured.out
    # 1500 - (2*16.69 + 1)*1.1 = 1500 - 37.818 = 1462.182 (ROUND_DOWN)
    assert "cash €1500 -> €1462.182" in captured.out
    rows = lab.rows("AMS.SW")
    assert rows[0]["currency"] == "CHF"
    assert rows[0]["note"] == "cash=1462.182 | fx_rate=1.1 | nori chf fill"


def test_buy_fx_rate_override_echoed_in_note(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    """--fx-rate (EUR per unit of fill currency) beats the offline rate."""
    code = trade.main(
        [
            "buy",
            "MXL",
            "1",
            "58",
            "--fx-rate",
            "0.85",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "fill converted to EUR at 0.85 USD/EUR" in captured.out
    # 1500 - 58*0.85 = 1450.7
    assert "cash €1500 -> €1450.7" in captured.out
    assert lab.rows("MXL")[0]["note"] == "cash=1450.7 | fx_rate=0.85"


def test_buy_missing_rate_journals_without_cash(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    """No offline rate and no --fx-rate: warn + journal, cash untouched (§11)."""
    with_ok = trade.set_offline_rates({"CHF": Decimal("1.1")})  # USD absent
    try:
        code = trade.main(
            [
                "buy",
                "MXL",
                "10",
                "58",
                "--depot-yaml",
                lab.yaml,
                "--db",
                lab.db,
            ]
        )
    finally:
        trade.set_offline_rates({"USD": Decimal("0.9"), "CHF": Decimal("1.1")})
    assert with_ok is None
    captured = capsys.readouterr()
    assert code == 0
    assert "warning: no offline FX rate for USD" in captured.out
    assert "WITHOUT touching cash" in captured.out
    assert "cash untouched (--no-cash)" in captured.out
    assert "  EUR: 1500.00" in lab.yaml_text()  # balance untouched
    rows = lab.rows("MXL")
    assert rows[0]["currency"] == "USD"
    assert rows[0]["note"] is None  # no cash tag — undo leaves cash alone


def test_buy_fx_rate_zero_rejected(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    code = trade.main(["buy", "MXL", "1", "58", "--fx-rate", "0", "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 1
    assert "--fx-rate must be > 0" in captured.out


def test_buy_non_eur_account_rejected(
    lab: Lab, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    yaml_path = tmp_path / "chf-depot.yaml"
    yaml_path.write_text(
        FIXTURE_YAML.read_text(encoding="utf-8").replace(
            "currency: EUR", "currency: CHF"
        ),
        encoding="utf-8",
    )
    code = trade.main(
        ["buy", "MXL", "1", "58", "--depot-yaml", str(yaml_path), "--db", lab.db]
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "EUR-only cash convention" in captured.out


def test_undo_chf_fill_restores_with_rate_math(
    lab: Lab, capsys: pytest.CaptureFixture[str]
) -> None:
    """Undo of a rate-tagged SELL restores before = after − (gross)*rate."""
    trade.main(
        ["buy", "AMS.SW", "2", "16.69", "--depot-yaml", lab.yaml, "--db", lab.db]
    )
    capsys.readouterr()
    # SELL adds (1*17.50-0.5)*1.1 = 18.7 → 1463.282 + 18.7 (ROUND_UP)
    trade.main(
        [
            "sell",
            "AMS.SW",
            "1",
            "17.50",
            "--fee",
            "0.5",
            "--depot-yaml",
            lab.yaml,
            "--db",
            lab.db,
        ]
    )
    capsys.readouterr()
    code = trade.main(["undo", "2", "--depot-yaml", lab.yaml, "--db", lab.db])
    captured = capsys.readouterr()
    assert code == 0
    # undoing the SELL restores its pre-fill balance = the post-BUY balance:
    # 1500 - (2*16.69)*1.1 = 1463.282 — the rate math must land exactly
    assert "cash EUR restored: €1463.282" in captured.out
    assert "  EUR: 1463.282\n" in lab.yaml_text()
