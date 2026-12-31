#!/usr/bin/env python
"""S09 on-demand proposal builder + S13 proposal tracking CLI (§4.4, §8, §12).

Usage::

    .venv/bin/python scripts/propose.py [--symbol SYM | --all]      # S09 build
                                        [--cfg PATH] [--db PATH]
                                        [--force-stale]

    .venv/bin/python scripts/propose.py list   [--status STATUS]
                                               [--symbol SYM] [--limit N]
                                               [--db PATH]
    .venv/bin/python scripts/propose.py show   <ID | SYMBOL> [--json]
    .venv/bin/python scripts/propose.py mark   <ID> ACTED|DISMISSED [--note "..."]
    .venv/bin/python scripts/propose.py week   [--iso YYYY-Www] [--db PATH]

Proposals only — **this CLI never places an order** and makes no LLM call
(§6.3 deterministic floor). The default (S09) mode reads the state DB's
briefs, runs :func:`src.decision.assemble` (weights from kv, levels from
briefs, §8.1 sizing, §8.2 gate R1…KS), and renders
``results/proposals/YYYY-MM-DD-<symbol>.md`` plus one ``proposals`` row per
non-HOLD symbol (levels as decimal strings; the full payload incl. the gate
table goes into the row's ``json`` column). A cycle that produces only
HOLD/WATCH symbols (or none) writes one ``CYCLE …`` line to
``results/briefs/cycle-<ts>.txt`` instead (§4.4; §12 S09 Done).

Depot: :func:`src.depot.load_depot_state(conn, mirror=False)` — the mirror
is a supervisor-thread DB write this CLI must not make (§5.3 single-writer
runtime plan); the SUPERVISOR's proposal cycle passes ``mirror=True`` plus
the offline ``data/candles`` marks directory, so the mirrored snapshot
also carries ``value_*``/``total_equity`` marks for the §5.3 digest. A
missing ``config/depot.yaml`` (FileNotFoundError) falls back to
:func:`src.decision.empty_depot_state` (schema-valid, stale) so
tests and HOLD cycles work without a depot (documented §12 fallback).

S13 tracking subcommands (§12 Stage D; every lifecycle value the code
produces — ``open``/``acted``/``dismissed``/``superseded``/``expired`` — is
exposed, ``expired`` is the §8 auto-expire write):

- ``list`` — newest-first table of proposal rows, filterable by status and
  symbol. Runs the §8 auto-expire write first: :func:`src.db.
  expire_stale_proposals` flips ``open`` rows older than the expiry age
  (``PROPOSAL_EXPIRE_MAX_AGE_DAYS`` env or the 7 d default; §8.2 R3
  ">72h ⇒ auto-expire", config/risk.yaml R3) to ``expired`` and reports
  the count.
- ``show`` — the rendered proposal file path plus row summary (score, size,
  levels, risk flags, status, timestamps). Accepts a numeric row id (exact)
  or a symbol (newest row of that symbol, any status).
- ``mark`` — persisted §8 transition ``acted``/``dismissed`` (open or
  superseded rows only; ``--force`` also allows superseded rows) with an
  optional note stored in the row payload (``_note``); a ``mark`` note is
  appended to the weekly review file. Marking auto-closed rows
  (``expired``) or ``superseded`` requires ``--force``.
- ``week`` — appends one weekly-review block (§12 Stage D) to
  ``notes/experiments.md`` (created if absent; repo-tracked) with the
  per-status and per-action counts of the ISO week (``--iso YYYY-Www``
  override, default the week containing now). A ``mark`` note is
  additionally appended as its own line.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from skills.semifin.config import load_watchlist_config
from src.db import (
    PROPOSAL_STATUSES,
    brief_latest,
    brief_list_rows,
    default_path,
    expire_max_age_days,
    expire_stale_proposals,
    proposal_get,
    proposal_list,
    proposal_set_note,
    proposal_set_status,
    proposal_write,
)
from src.db import open as open_db
from src.decision import assemble, empty_depot_state
from src.depot import load_depot_state
from src.display_time import DISPLAY_TZ, ts_local
from src.proposal_render import render
from src.risk import load_risk_config

REPO_ROOT = Path(__file__).resolve().parents[1]

_KINDS: tuple[str, ...] = ("market", "news", "sector")

#: §12 Stage D: the weekly review file lives under ``notes/`` (repo-tracked,
#: created with the repo if absent). Derived from REPO_ROOT per call (tests
#: monkeypatch REPO_ROOT to a tmp dir).
WEEKLY_REVIEW_FILE = "experiments.md"


def _weekly_review_path() -> Path:
    return REPO_ROOT / "notes" / WEEKLY_REVIEW_FILE


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="S09 deterministic proposal builder + S13 proposal"
        " tracking (proposals only)"
    )
    sub = parser.add_subparsers(dest="command")

    # S13 tracking: list / show / mark / week (§12 Stage D).
    p_list = sub.add_parser("list", help="list proposal rows (newest first)")
    p_list.add_argument(
        "--status",
        choices=PROPOSAL_STATUSES,
        help="filter by lifecycle status (§8: open/acted/dismissed/superseded"
        "/expired)",
    )
    p_list.add_argument("--symbol", help="filter by symbol, e.g. IFX.DE")
    p_list.add_argument("--limit", type=int, default=30, help="max rows (default 30)")
    p_list.add_argument("--db", help="path to state.db (default data/state.db)")
    p_list.add_argument(
        "--no-expire", action="store_true", help="skip the §8 auto-expire write"
    )

    p_show = sub.add_parser("show", help="one proposal row: file path + summary")
    p_show.add_argument("target", help="numeric proposal id or symbol")
    p_show.add_argument("--db", help="path to state.db (default data/state.db)")
    p_show.add_argument(
        "--json", action="store_true", help="print the full row as JSON"
    )

    p_mark = sub.add_parser("mark", help="set lifecycle status: acted/dismissed")
    p_mark.add_argument("id", type=int, help="numeric proposal row id")
    p_mark.add_argument(
        "status",
        choices=("acted", "dismissed"),
        help="§8 lifecycle target (superseded/expired are auto-writes)",
    )
    p_mark.add_argument("--note", help="optional note stored in the row payload")
    p_mark.add_argument("--db", help="path to state.db (default data/state.db)")
    p_mark.add_argument(
        "--force",
        action="store_true",
        help="allow marking superseded/expired rows (auto-closed rows)",
    )

    p_week = sub.add_parser(
        "week", help="append the §12 weekly-review block to notes/experiments.md"
    )
    p_week.add_argument(
        "--iso",
        help="ISO week label like 2026-W52 (default: the week containing now)",
    )
    p_week.add_argument("--db", help="path to state.db (default data/state.db)")
    p_week.add_argument("--no-expire", action="store_true", help="skip auto-expire")
    p_week.add_argument(
        "--note", help="append this note line to the weekly review file"
    )

    # S09 build (default mode, flags only — kept additively).
    build = sub.add_parser("build", help="S09 on-demand proposal build run")
    group = build.add_mutually_exclusive_group(required=True)
    group.add_argument("--symbol", help="single symbol, e.g. IFX.DE")
    group.add_argument("--all", action="store_true", help="all cfg watchlist symbols")
    _add_build_flags(build)

    # Flag-only default mode: `propose.py --symbol SYM` (no subcommand) keeps
    # the original S09 argparse behavior (tests/scripts rely on it).
    group = parser.add_mutually_exclusive_group(required=False)
    group.add_argument("--symbol")
    group.add_argument("--all", action="store_true")
    _add_build_flags(parser)
    return parser.parse_args(argv)


def _add_build_flags(parser: argparse.ArgumentParser) -> None:
    """The original S09 flags, shared by the build subparser and default mode."""
    parser.add_argument("--cfg", help="path to watchlist.yaml (default repo cfg)")
    parser.add_argument("--db", help="path to state.db (default data/state.db)")
    parser.add_argument(
        "--force-stale",
        action="store_true",
        help="bypass the §4.4 freshness gates (manual override)",
    )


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


# --- S13 tracking helpers (§12 Stage D) -------------------------------------------

_ISO_WEEK_RE = re.compile(r"^(\d{4})[-]?W(\d{1,2})$", re.IGNORECASE)


def _iso_week_label(dt: datetime) -> str:
    iso = dt.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _parse_iso_week(label: str) -> tuple[datetime, datetime]:
    """ISO ``YYYY-Www`` → (week_start, week_end_exclusive) UTC datetimes.

    S29: week days start at Europe/Vienna midnight (CET/CEST), not UTC —
    the label rolls over at 00:00 local Monday, matching the user's clock.
    """
    match = _ISO_WEEK_RE.match(label.strip())
    if match is None:
        raise ValueError(f"invalid ISO week label (YYYY-Www): {label!r}")
    monday = date.fromisocalendar(int(match.group(1)), int(match.group(2)), 1)
    start_local = datetime(monday.year, monday.month, monday.day, tzinfo=DISPLAY_TZ)
    start = start_local.astimezone(UTC)
    return start, start + timedelta(days=7)


# --- S13: expire (§8 auto-expire) + list/show/mark/week ---------------------------


def expire_stale_proposals_run(conn, now: datetime) -> int:
    """Apply the §8 auto-expire write; returns the number of expired rows.

    The age comes from :func:`src.db.expire_max_age_days` (env-overridable,
    default 7 d ≥ the §8.2 R3 72 h floor); the expired set is printed line
    by line for the audit trail.
    """
    max_age = expire_max_age_days()
    rows = expire_stale_proposals(conn, now=now, max_age_days=max_age)
    for row in rows:
        print(
            f"expired proposal {row['id']} ({row['symbol']} {row['action']}"
            f" ts={row['ts']}) — > {max_age}d open (§8 auto-expire)"
        )
    return len(rows)


def _proposal_file_path(row: dict) -> Path:
    """Rendered markdown file for a row (same shape the S09 writer uses)."""
    return (
        REPO_ROOT
        / "results"
        / "proposals"
        / f"{str(row['ts'])[:10]}-{row['symbol']}.md"
    )


def _payload_of(row: dict) -> dict:
    try:
        payload = json.loads(row["json"]) if row["json"] else {}
    except json.JSONDecodeError:
        payload = {}
    return payload if isinstance(payload, dict) else {}


def _score_of_row(row: dict) -> str:
    score = _payload_of(row).get("proposal", {}).get("_score")
    return "?" if score is None else str(score)


def _gate_results_of(row: dict) -> list[dict]:
    gates = _payload_of(row).get("gate_results") or []
    return [g for g in gates if isinstance(g, dict)]


def run_list(conn, args) -> int:
    """S13 ``list``: §8 auto-expire, then a newest-first filtered table."""
    if not args.no_expire:
        expired_n = expire_stale_proposals_run(conn, datetime.now(UTC))
        if expired_n:
            age = expire_max_age_days()
            print(f"auto-expired {expired_n} open proposal(s) (§8, > {age}d)")
        conn.commit()
    rows = proposal_list(
        conn,
        symbol=args.symbol,
        status=args.status,
        limit=max(0, int(args.limit)),
    )
    if not rows:
        scope = []
        if args.status:
            scope.append(f"status={args.status}")
        if args.symbol:
            scope.append(f"symbol={args.symbol}")
        suffix = f" ({', '.join(scope)})" if scope else ""
        print(f"no proposals{suffix}")
        return 0
    print(f"{'id':>6}  {'status':<10} {'action':<6} {'symbol':<8} {'score':<7} ts")
    for row in rows:
        print(
            f"{row['id']:>6}  {row['status']:<10} {row['action']:<6} "
            f"{row['symbol']:<8} {_score_of_row(row):<7}"
            f" {ts_local(row['ts'])}"
        )
    print(f"{len(rows)} row(s) shown (limit {args.limit})")
    return 0


def run_show(conn, args) -> int:
    """S13 ``show``: id or symbol → summary + rendered file path.

    Numeric targets resolve as exact row ids; anything else resolves as the
    newest proposal row for that symbol (any lifecycle status).
    """
    row: dict | None = None
    target = str(args.target).strip()
    if target.isdigit():
        row = proposal_get(conn, int(target))
    else:
        matches = proposal_list(conn, symbol=target, limit=1)
        row = matches[0] if matches else None
    if row is None:
        print(f"no proposal row for {args.target!r}")
        return 1
    if args.json:
        print(json.dumps(row, indent=2, default=str, sort_keys=True))
        return 0
    payload = _payload_of(row)
    file_path = _proposal_file_path(row)
    print(f"id {row['id']} · status {row['status']}")
    print(
        f"symbol {row['symbol']} · action {row['action']} · "
        f"score {_score_of_row(row)} · confidence {row['confidence'] or '-'}"
    )
    created = f"horizon: {row['horizon'] or '-'} · created {ts_local(row['ts'])}"
    if payload.get("_note"):
        created += f" · note: {payload['_note']}"
    print(created)
    if row["action"] in ("BUY", "SELL"):
        print(
            f"size_hint {row['size_hint'] or '-'} · "
            f"risk_flags {row['risk_flags'] or '[]'}"
        )
        print(
            f"entry {row['entry_zone'] or '-'} · stop {row['stop'] or '-'} · "
            f"t1 {row['target_1'] or '-'} · t2 {row['target_2'] or '-'}"
        )
        gates = [
            f"{g.get('rule_id', '?')}[{g.get('action', '?')}]"
            for g in _gate_results_of(row)
        ]
        if gates:
            print("gates: " + " ".join(gates))
    print(f"file: {file_path}" + (" (missing)" if not file_path.exists() else ""))
    return 0


def run_mark(conn, args) -> int:
    """S13 ``mark``: persisted status change + optional payload note.

    Refuses §8 auto-closed rows (``superseded``/``expired``) unless
    ``--force``; an explicit note (§12 "with note") is stored in the row's
    ``json`` payload under ``_note`` and echoed into the weekly review file.
    Never places an order (§6.3).
    """
    row = proposal_get(conn, args.id)
    if row is None:
        print(f"no proposal row with id {args.id}")
        return 1
    if row["status"] in ("superseded", "expired") and not args.force:
        print(
            f"refusing to mark {args.id}: row is {row['status']} (§8 auto-closed;"
            " pass --force to override)"
        )
        return 1
    proposal_set_status(conn, args.id, args.status)
    if args.note:
        proposal_set_note(conn, args.id, args.note)
    conn.commit()
    confirmation = f"proposal {args.id}: {row['status']} → {args.status}"
    if args.note:
        confirmation += f" · note: {args.note}"
    print(confirmation)
    if args.note:
        stamp = _iso_week_label(datetime.now(UTC))
        path = append_note(f"[{stamp}] mark #{args.id} {args.status}: {args.note}")
        print(f"note appended to {path}")
    return 0


def append_note(text: str) -> Path:
    """Append one line to the weekly review file (creates ``notes/`` + file).

    §12 S13: ``notes/experiments.md`` is "created with the repo if absent" —
    the append path mkdirs + creates on demand (fresh checkouts get it on
    the first note/block write).
    """
    path = _weekly_review_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(text.rstrip("\n") + "\n")
    return path


def _week_counts(
    conn, start: datetime, end: datetime
) -> tuple[dict[str, int], dict[str, int], int]:
    """§12 weekly block input: status counts, action counts, row total.

    ``proposals_in_week`` covers rows whose ``ts`` (ISO text, §10) falls in
    [start, end): the per-action counts and the total. Per-status counts
    cover the **same rows** — a row created this week and already marked
    shows its current status (the §12 "count by status/action" wording).
    """
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT status, action FROM proposals WHERE ts >= ? AND ts < ?",
            (start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds")),
        ).fetchall()
    ]
    by_status = {status: 0 for status in PROPOSAL_STATUSES}
    by_action: dict[str, int] = {}
    for row in rows:
        by_status[row["status"]] = by_status.get(row["status"], 0) + 1
        by_action[row["action"]] = by_action.get(row["action"], 0) + 1
    return by_status, by_action, len(rows)


def append_week_block(conn, label: str | None = None) -> str:
    """Append one §12 weekly-review block to ``notes/experiments.md`` (S13).

    Auto-expires first (counted inside the block), counts the week's
    proposal rows by status/action (``--iso YYYY-Www`` overrides the week;
    default = the week containing now), and appends the block. Returns the
    file path; the file is created when absent (§12 S13).
    """
    if label is None:
        label = _iso_week_label(datetime.now(UTC))
    start, end = _parse_iso_week(label)
    n_expired = expire_stale_proposals_run(conn, datetime.now(UTC))
    if n_expired:
        age = expire_max_age_days()
        print(f"auto-expired {n_expired} open proposal(s) (§8, > {age}d)")
    conn.commit()
    by_status, by_action, total = _week_counts(conn, start, end)
    status_bits = " · ".join(f"{k} {v}" for k, v in by_status.items() if v)
    action_bits = " · ".join(f"{k} {v}" for k, v in by_action.items())
    body = "\n".join(
        [
            f"## Weekly review {label}",
            "",
            f"- proposals created: {total}",
            f"- status: {status_bits or 'none'}",
            f"- action counts: {action_bits or 'none'}",
            f"- auto-expired this run: {n_expired}",
        ]
    )
    path = _weekly_review_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(body + "\n")
    print(f"weekly review appended to {path}")
    return str(path)


def _proposal_path(proposal: dict) -> Path:
    return (
        REPO_ROOT
        / "results"
        / "proposals"
        / f"{proposal['created_ts'][:10]}-{proposal['symbol']}.md"
    )


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv if argv is not None else sys.argv[1:])
    command = getattr(args, "command", None)
    if command == "build":
        # `build --symbol/--all ...` — the S09 subform of the default mode.
        args.symbol = args.symbol if getattr(args, "symbol", None) else None
        return _run_build(args)
    if command == "list":
        return _run_list(args)
    if command == "show":
        return _run_show(args)
    if command == "mark":
        return _run_mark(args)
    if command == "week":
        return _run_week(args)
    return _run_build(args)


def _open_tracker_db(args) -> sqlite3.Connection:
    db_path = Path(args.db) if getattr(args, "db", None) else default_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return open_db(db_path)


def _run_list(args) -> int:
    conn = _open_tracker_db(args)
    try:
        return run_list(conn, args)
    finally:
        conn.commit()
        conn.close()


def _run_show(args) -> int:
    conn = _open_tracker_db(args)
    try:
        return run_show(conn, args)
    finally:
        conn.close()


def _run_mark(args) -> int:
    conn = _open_tracker_db(args)
    try:
        return run_mark(conn, args)
    finally:
        conn.close()


def _run_week(args) -> int:
    conn = _open_tracker_db(args)
    try:
        append_week_block(conn, args.iso)
    finally:
        conn.close()
    if getattr(args, "note", None):
        append_note(args.note)
    return 0


def _run_build(args) -> int:
    """S09 on-demand build run (default mode + the `build` subcommand)."""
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
        # The §5.2 push key: the rendered file carries the proposals-row id
        # so openpaw_send's fire discipline dedupes per proposal, not per
        # head-date (without it, same-day rebuilds share one pushed id).
        file_path.write_text(
            render(proposal, gate_results, briefs, proposal_id=row_id),
            encoding="utf-8",
        )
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
