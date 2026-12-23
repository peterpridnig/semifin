"""S08d — skills/semifin/depot_client.py: read-only analyst depot context.

Done criteria (§12 [S08d]): the context line a prompt fixture can embed —
quantity granularity only (held-or-not, qty, rough share of book, stale
flag). No cash figures, no average prices, no veto fields (§4.4); checked
recursively over every returned payload. The real ``load_depot_state``
loader is swapped out for :func:`src.depot.build_depot_state`-built fake
states — the shipped ``config/depot.yaml`` is never read here.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

import skills.semifin.depot_client as dc
from src import depot
from src.db import open as open_db
from src.depot import build_depot_state
from src.schemas import DepotState
from tests.fakes.fake_clock import BASE, fake_clock

NOW = datetime(2026, 12, 22, 14, 30, tzinfo=UTC)
AUDIT_TOOL = dc.TOOL_NAMES[0]  # "depot_context"
FAKE_TS = BASE.isoformat(timespec="seconds")

# Keys that must NEVER appear in an analyst-facing payload (§4.4).
FORBIDDEN_KEYS = frozenset(
    {
        "cash",
        "cash_total_eur",
        "avg_price",
        "avg",
        "average",
        "veto",
        "vetoes",
        "errors",  # veto-adjacent: the builder's reject list, never analysts'
    }
)


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = open_db(Path(":memory:"))
    c.commit()
    yield c
    c.close()


def _yaml_cfg(**overrides: object) -> depot._DepotCfg:
    """depot.yaml-equivalent config built from dicts (no shipped file)."""
    raw = {
        "as_of": "2026-12-20",
        "currency": "EUR",
        "cash": {"EUR": "1500.00"},  # never reaches analyst output (§4.4)
        "positions": [
            {"symbol": "IFX.DE", "qty": "131.7", "avg_price": "12.89"},
            {"symbol": "MXL", "qty": "88.3", "avg_price": "5.55"},
            {"symbol": "INTC", "qty": "25", "avg_price": "40.00"},
        ],
    }
    raw.update(overrides)
    return depot._DepotCfg.model_validate(raw)


StateLoader = Callable[[object], DepotState]


def _empty_state() -> DepotState:
    raw = {
        "as_of": "2026-12-20",
        "currency": "EUR",
        "cash": {"EUR": "0.00"},
        "positions": [],
    }
    return build_depot_state(depot._DepotCfg.model_validate(raw), [], now=NOW)


def _stale_state(stale: bool) -> DepotState:
    """Normal yaml book with the stale flag forced by the as_of anchor."""
    raw = {
        "as_of": "2026-11-10" if stale else "2026-12-20",
        "currency": "EUR",
        "cash": {"EUR": "1500.00"},
        "positions": [
            {"symbol": "IFX.DE", "qty": "131.7", "avg_price": "12.89"},
            {"symbol": "MXL", "qty": "88.3", "avg_price": "5.55"},
            {"symbol": "INTC", "qty": "25", "avg_price": "40.00"},
        ],
    }
    return build_depot_state(depot._DepotCfg.model_validate(raw), [], now=NOW)


# --- fixtures ----------------------------------------------------------------------


@pytest.fixture(autouse=True)
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Isolation for every test here (§ config/depot.yaml never read).

    The autouse fixture swaps in a built DepotState (no shipped yaml —
    the task contract forbids reading it), points the audit log at
    ``tmp_path`` and freezes the clock. Tests needing a different book
    call :func:`dc.set_state_loader` directly; teardown always restores
    the real mirror=False loader.
    """
    dc.set_log_path(tmp_path / "logs" / "tool_calls.jsonl")
    dc.set_clock(fake_clock())
    loader: StateLoader = lambda _conn: _stale_state(stale=False)  # noqa: E731
    dc.set_state_loader(loader)
    yield
    dc.set_state_loader(None)
    dc.set_clock(lambda: datetime.now(UTC))
    dc.set_log_path(dc._REPO_TOP / "logs" / "tool_calls.jsonl")


def audit_lines(tmp_path: Path) -> list[dict]:
    p = tmp_path / "logs" / "tool_calls.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()]


def assert_no_forbidden_keys(payload: object) -> None:
    """Recursively reject analyst-forbidden key names (§4.4)."""

    def walk(o: object) -> None:
        if isinstance(o, dict):
            for k, v in o.items():
                assert str(k).lower() not in FORBIDDEN_KEYS, f"key {k!r} leaked"
                walk(v)
        elif isinstance(o, (list, tuple)):
            for v in o:
                walk(v)

    walk(payload)


# --- per-symbol context line -------------------------------------------------------


def test_context_held_line(conn: sqlite3.Connection, tmp_path: Path) -> None:
    out = dc.depot_context(conn, "IFX.DE")
    assert out == {
        "symbol": "IFX.DE",
        "held": True,
        "qty": "131.7",
        "share_of_book": "0.5326",  # 1697.613 / 3187.678, Decimal-quantized
        "stale": False,
    }
    assert Decimal(out["qty"]) == Decimal("131.7")
    exact = Decimal("1697.613") / Decimal("3187.678")
    assert abs(Decimal(out["share_of_book"]) - exact) < Decimal("0.0001")


def test_context_symbols_normalization(conn: sqlite3.Connection) -> None:
    assert dc.depot_context(conn, "ifx.de")["qty"] == "131.7"
    assert dc.depot_context(conn, "  INTC  ")["qty"] == "25"


def test_context_not_held(conn: sqlite3.Connection) -> None:
    out = dc.depot_context(conn, "AMS.SW")
    assert out == {
        "symbol": "AMS.SW",
        "held": False,
        "qty": "0",
        "share_of_book": "0",
        "stale": False,
    }


def test_context_stale_flag_surfaces(conn: sqlite3.Connection) -> None:
    dc.set_state_loader(lambda _conn: _stale_state(stale=True))
    for held in ("IFX.DE", "INTC"):
        assert dc.depot_context(conn, held)["stale"] is True
        assert_no_forbidden_keys(dc.depot_context(conn, held))
    assert dc.depot_context(conn, "AMS.SW")["stale"] is True


def test_context_empty_depot_never_raises(conn: sqlite3.Connection) -> None:
    dc.set_state_loader(lambda _conn: _empty_state())
    out = dc.depot_context(conn, "IFX.DE")
    assert out == {
        "symbol": "IFX.DE",
        "held": False,
        "qty": "0",
        "share_of_book": "0",
        "stale": False,
    }
    assert_no_forbidden_keys(out)
    # Zero-value book must never divide by zero either.
    raw = {
        "as_of": "2026-12-20",
        "currency": "EUR",
        "cash": {"EUR": "0.00"},
        "positions": [{"symbol": "IFX.DE", "qty": "1", "avg_price": "0"}],
    }
    dc.set_state_loader(
        lambda _conn: build_depot_state(
            depot._DepotCfg.model_validate(raw), [], now=NOW
        )
    )
    assert dc.depot_context(conn, "IFX.DE")["share_of_book"] == "0"


def test_context_unknown_symbol_rejected_pre_db(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    touched: list[object] = []

    def spy_loader(c: object) -> DepotState:
        touched.append(c)
        return _stale_state(stale=False)

    dc.set_state_loader(spy_loader)
    with pytest.raises(ValueError, match="not in config allowlist"):
        dc.depot_context(conn, "NOT_A_TICKER")
    assert touched == []  # ValueError raised BEFORE any depot read (§11)
    dc.set_state_loader(None)


def test_context_rejects_float_qty_payload(
    conn: sqlite3.Connection,
) -> None:
    """A DepotState carrying float money is poison — the line raises (§11).

    The strict pydantic contract would already reject this payload upstream;
    here the float rides inside a bare fake state, so the *tool's* decimal
    boundary is what must refuse it.
    """

    class _Pos:
        symbol = "IFX.DE"
        qty = 1517.7  # type: ignore[assignment]
        avg_price = 41.20  # type: ignore[assignment]
        source = "yaml"

    class _FloatState:
        def __init__(self) -> None:
            self.stale = False
            self.positions = [_Pos()]

        def position(self, _symbol: object) -> _Pos:
            """Fake DepotState.position — real one is schema-validated."""
            return _Pos()

    dc.set_state_loader(lambda _conn: _FloatState())  # type: ignore[arg-type]
    with pytest.raises((ValueError, TypeError)):
        dc.depot_context(conn, "IFX.DE")
    dc.set_state_loader(None)


def test_float_probe_audit_writes_ok_false(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    """Same float poison, but asserting the audit line explicitly."""
    dc.set_log_path(tmp_path / "logs" / "tool_calls.jsonl")

    class _Pos:
        symbol = "IFX.DE"
        qty = 1517.7  # type: ignore[assignment]
        avg_price = 41.20  # type: ignore[assignment]
        source = "yaml"

    class _FloatState:
        def __init__(self) -> None:
            self.stale = False
            self.positions = [_Pos()]

        def position(self, _symbol: object) -> _Pos:
            """Fake DepotState.position — real one is schema-validated."""
            return _Pos()

    dc.set_state_loader(lambda _conn: _FloatState())  # type: ignore[arg-type]
    with pytest.raises((ValueError, TypeError)):
        dc.depot_context(conn, "IFX.DE")
    rows = audit_lines(tmp_path)
    assert rows[-1]["ok"] is False and rows[-1]["tool"] == AUDIT_TOOL
    assert_no_forbidden_keys(rows[-1]["args"])  # even error args stay clean
    dc.set_state_loader(None)


# --- audit line (market_client ToolCallLogger pattern) -----------------------------


def test_audit_line_written_and_shape(conn: sqlite3.Connection, tmp_path: Path) -> None:
    dc.set_log_path(tmp_path / "logs" / "tool_calls.jsonl")
    dc.depot_context(conn, "IFX.DE")
    rows = audit_lines(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert set(row) == {"ts", "tool", "args", "latency_ms", "ok"}
    assert row["tool"] == AUDIT_TOOL
    assert row["args"] == {"symbol": "IFX.DE"}
    assert row["ok"] is True
    assert isinstance(row["latency_ms"], int)
    assert row["latency_ms"] >= 0
    assert row["ts"] == FAKE_TS


def test_audit_summary_line_and_failure_line(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    dc.set_log_path(tmp_path / "logs" / "tool_calls.jsonl")
    dc.depot_summary(conn)
    rows = audit_lines(tmp_path)
    assert len(rows) == 1 and rows[0]["tool"] == "depot_summary"
    assert rows[0]["args"] == {} and rows[0]["ok"] is True

    def boom(_conn: object) -> DepotState:
        raise RuntimeError("depot read failed")

    dc.set_state_loader(boom)
    with pytest.raises(RuntimeError, match="depot read failed"):
        dc.depot_summary(conn)
    fail_rows = audit_lines(tmp_path)
    assert len(fail_rows) == 2
    assert fail_rows[-1]["ok"] is False and fail_rows[-1]["tool"] == "depot_summary"


# --- §4.4 no-cash / no-veto guarantee (recursive) -----------------------------------


def test_no_cash_no_veto_fields_in_any_payload(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    payloads = [
        dc.depot_context(conn, "IFX.DE"),
        dc.depot_context(conn, "AMS.SW"),
        dc.depot_summary(conn),
    ]
    for p in payloads:
        assert_no_forbidden_keys(p)


def test_summary_carries_quantities_only(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    out = dc.depot_summary(conn)
    assert out == {
        "symbols": {"IFX.DE": "131.7", "MXL": "88.3", "INTC": "25"},
        "symbol_count": 3,
        "stale": False,
    }
    assert all(isinstance(q, str) for q in out["symbols"].values())


def test_summary_empty_depot(conn: sqlite3.Connection, tmp_path: Path) -> None:
    dc.set_state_loader(lambda _conn: _empty_state())
    assert dc.depot_summary(conn) == {
        "symbols": {},
        "symbol_count": 0,
        "stale": False,
    }


# --- registry -----------------------------------------------------------------------


def test_registry_and_names() -> None:
    assert set(dc.TOOLS) == set(dc.TOOL_NAMES) == {"depot_context", "depot_summary"}
    assert callable(dc.TOOLS["depot_context"]) and callable(dc.TOOLS["depot_summary"])
    assert dc.__tools_version__ == "0.1.0"


def test_set_log_path_restores_real_default(tmp_path: Path) -> None:
    dc.set_log_path(tmp_path / "x.jsonl")
    assert tmp_path / "x.jsonl" == dc.LOG_PATH
    dc.set_state_loader(None)  # teardown shape: mirror=False real loader back
    assert dc._STATE_LOADER.__module__ == "skills.semifin.depot_client"
