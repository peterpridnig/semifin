#!/usr/bin/env python
"""S09 on-demand proposal builder CLI (full-proposal.md §4.4, §12).

Usage::

    .venv/bin/python scripts/propose.py [--symbol SYM | --all]
                                        [--cfg PATH] [--db PATH]
                                        [--force-stale]

Proposals only — **this CLI never places an order** and makes no LLM call
(§6.3 deterministic floor). It reads the state DB's briefs, runs
:func:`src.decision.assemble` (weights from kv, levels from briefs, §8.1
sizing, §8.2 gate R1…KS), and renders ``results/proposals/
YYYY-MM-DD-<symbol>.md`` plus one ``proposals`` row per non-HOLD symbol
(levels as decimal strings; the full payload incl. the gate table goes
into the row's ``json`` column). A cycle that produces only HOLD/WATCH
symbols (or none) writes one ``CYCLE …`` line to
``results/briefs/cycle-<ts>.txt`` instead (§4.4; §12 S09 Done).

Depot: :func:`src.depot.load_depot_state(conn, mirror=False)` — the mirror
is a supervisor-thread DB write this CLI must not make (§5.3 single-writer
runtime plan); a missing ``config/depot.yaml`` (FileNotFoundError) falls
back to :func:`src.decision.empty_depot_state` (schema-valid, stale) so
tests and HOLD cycles work without a depot (documented §12 fallback).
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from skills.semifin.config import load_watchlist_config
from src.db import (
    brief_latest,
    brief_list_rows,
    default_path,
    proposal_list,
    proposal_set_status,
    proposal_write,
)
from src.db import open as open_db
from src.decision import assemble, empty_depot_state
from src.depot import load_depot_state
from src.proposal_render import render
from src.risk import load_risk_config

REPO_ROOT = Path(__file__).resolve().parents[1]

_KINDS: tuple[str, ...] = ("market", "news", "sector")


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="S09 deterministic proposal builder (proposals only)"
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--symbol", help="single symbol, e.g. IFX.DE")
    group.add_argument("--all", action="store_true", help="all cfg watchlist symbols")
    parser.add_argument("--cfg", help="path to watchlist.yaml (default repo cfg)")
    parser.add_argument("--db", help="path to state.db (default data/state.db)")
    parser.add_argument(
        "--force-stale",
        action="store_true",
        help="bypass the §4.4 freshness gates (manual override)",
    )
    return parser.parse_args(argv)


def _quote_currency(symbol: str, cfg: object) -> str | None:
    """Symbol's quote currency for the §8.1 cash cap.

    Watchlist rows in config/watchlist.yaml do not carry a currency field,
    so the documented §7.2 suffix heuristic applies: .DE → EUR, .SW → CHF,
    otherwise USD (INTC/MXL). Config-agnostic (never invented levels, only
    a currency label; a wrong label merely loosens/tightens the cash cap
    that the gate double-checks against depot cash).
    """
    del cfg  # explicit: the heuristic is cfg-independent today
    text = symbol.strip().upper()
    if text.endswith(".DE"):
        return "EUR"
    if text.endswith(".SW"):
        return "CHF"
    return "USD"


def _load_briefs(conn, symbol: str) -> dict[str, object]:
    """Newest brief of each kind **for ``symbol``** (None when absent).

    News/sector briefs are portfolio-wide payloads; a news brief listing
    ``affected_symbols`` that excludes this symbol is excluded from its
    scoring (deterministic, no drift). An empty/missing ``affected_symbols``
    list applies portfolio-wide (agent contract §7.1).

    Market briefs are per-symbol: walking newest-first until the first
    payload with a matching ``symbol`` (C-review F1 — ``brief_latest`` is
    symbol-blind and would feed another symbol's row into assembly when
    multiple symbols are analyzed in one cycle). Rows keep their exact
    ``ts`` for the §4.4 freshness gate; no match in the newest 50 ⇒ None
    (treated like a missing brief).
    """
    briefs: dict[str, object] = {}
    for kind in _KINDS:
        latest = None
        if kind == "market":
            for row in brief_list_rows(conn, kind, limit=50):
                payload = row["payload"]
                if isinstance(payload, dict) and payload.get("symbol") == symbol:
                    latest = row  # newest row for this symbol
                    break
        else:
            latest = brief_latest(conn, kind)
        if latest and isinstance(latest.get("payload"), dict):
            payload = latest["payload"]
            if kind != "market":
                affected = payload.get("affected_symbols")
                if isinstance(affected, list) and affected and symbol not in affected:
                    briefs[kind] = None
                    continue
            briefs[kind] = latest
    return briefs


def supersede_open_proposals(conn, symbol: str, keep_id: int) -> int:
    """Mark every other open symbol row ``superseded``; keep ``keep_id``.

    C-review F3: the deterministic CLI proposal writer is the one writer,
    so after inserting a fresh non-HOLD row the §8.2 R3 "auto-supersede"
    outcome becomes an act: older open non-HOLD rows for the same symbol
    close here (HOLD-status rows are excluded from the §8 R3 count, so
    they need no closing). Returns the number of superseded rows.
    """
    superseded = 0
    for row in proposal_list(conn, symbol=symbol, status="open"):
        row_id = int(row["id"])
        if row_id != int(keep_id):
            proposal_set_status(conn, row_id, "superseded")
            superseded += 1
    return superseded


def _write_proposal_row(conn, proposal: dict, gate_results: list) -> int:
    """One ``proposals`` row (§10): levels as decimal strings, full payload."""
    targets = [str(t) for t in proposal.get("targets") or []]
    return proposal_write(
        conn,
        ts=str(proposal.get("created_ts", "")),
        symbol=str(proposal.get("symbol", "")),
        action=str(proposal.get("action", "HOLD")),
        entry_zone=proposal.get("entry_zone"),
        stop=proposal.get("stop"),
        target_1=targets[0] if targets else None,
        target_2=targets[1] if len(targets) > 1 else None,
        horizon=str(proposal.get("horizon", "")),
        size_hint=proposal.get("size_hint"),
        confidence=float(Decimal(str(proposal.get("confidence", "0")))),
        risk_flags=[str(risk) for risk in proposal.get("risks") or []],
        payload={
            "proposal": proposal,
            "gate_results": [
                {
                    "ok": gate.ok,
                    "rule_id": gate.rule_id,
                    "action": gate.action,
                    "message": gate.message,
                }
                for gate in gate_results
            ],
        },
    )


def _cycle_note_path(now: str) -> Path:
    return REPO_ROOT / "results" / "briefs" / f"cycle-{now}.txt"


def _proposal_path(proposal: dict) -> Path:
    return (
        REPO_ROOT
        / "results"
        / "proposals"
        / f"{proposal['created_ts'][:10]}-{proposal['symbol']}.md"
    )


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv if argv is not None else sys.argv[1:])
    cfg = load_watchlist_config(args.cfg)
    db_path = Path(args.db) if args.db else default_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = open_db(db_path)
    try:
        depot = load_depot_state(conn, mirror=False)
    except (OSError, ValueError, TypeError):
        # Missing config/depot.yaml (FileNotFoundError is an OSError), unreadable
        # or invalid yaml: fall back to a schema-valid stale empty DepotState so
        # the CLI still works for tests / fresh environments (documented).
        print("depot: config/depot.yaml unavailable — stale empty depot fallback")
        depot = empty_depot_state()
    risk_cfg = load_risk_config()

    watchlist = [str(s) for s in cfg.watchlist]
    symbols = [args.symbol] if args.symbol else watchlist
    if args.symbol and args.symbol not in watchlist:
        print(
            f"note: {args.symbol} is not on the watchlist "
            "(proposals remain proposals; allowlist is advisory)"
        )

    now_text = datetime.now(UTC).isoformat(timespec="seconds")
    now = datetime.fromisoformat(now_text)
    written: list[tuple[str, str, Path]] = []
    holds: list[str] = []
    for symbol in symbols:
        briefs = _load_briefs(conn, symbol)
        outcome = assemble(
            symbol,
            briefs,
            now=now,
            depot=depot,
            risk_cfg=risk_cfg,
            conn=conn,
            quote_currency=_quote_currency(symbol, cfg),
            force=args.force_stale,
        )
        if outcome is None:
            # §4.4 skip row: every brief kind stale/absent ⇒ nothing to do
            # beyond the message (the runner is on-demand, §12).
            holds.append(f"{symbol}: no briefs — run the analysts first")
            continue
        proposal, gate_results = outcome
        if proposal["action"] in ("HOLD", "WATCH"):
            holds.append(render(proposal, short=True))
            continue
        file_path = _proposal_path(proposal)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(render(proposal, gate_results, briefs), encoding="utf-8")
        row_id = _write_proposal_row(conn, proposal, gate_results)
        superseded = supersede_open_proposals(conn, symbol, row_id)
        written.append((symbol, proposal["action"], file_path))
        if superseded:
            print(f"{symbol}: superseded {superseded} older open proposal(s)")
    for symbol, action, file_path in written:
        print(f"{symbol} {action} file={file_path}")
    for note in holds:
        print(f"HOLD note: {note}")
    if not written:
        note_path = _cycle_note_path(now_text)
        note_path.parent.mkdir(parents=True, exist_ok=True)
        body = " | ".join(holds) if holds else "no actionable symbols this cycle"
        note_path.write_text(f"CYCLE {now_text}: {body}\n", encoding="utf-8")
        print(f"cycle note: {note_path}")
    conn.commit()
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
