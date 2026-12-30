"""Proposal markdown renderer (full-proposal.md §8.2, [S09]).

Renders one assembled proposal dict (as :func:`src.decision.assemble`
returns it) into the ``results/proposals/YYYY-MM-DD-<symbol>.md`` file
content: head line, the "Depot & risk" gate table (every GateResult, in
R1…KS order, as ``- R1 [pass] message`` lines), the §8.1 sizing basis, the
levels table, brief summaries, risks, citations, and the verbatim
:const:`src.schemas.DISCLAIMER`.

Pure string shaping — no I/O, no LLM, no network, no float (§11): every
money value is already a decimal string in the input.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Final

from src.ccy import signed
from src.display_time import ts_local
from src.schemas import DISCLAIMER, SUGGESTED_DISCLAIMER

#: §7.2 suffix heuristic — the venue quote of a level figure (same rule as
#: ``src.depot._mark_ccy`` / ``scripts.propose._quote_currency``; duplicated
#: here because the renderer does no I/O and reads no config).
_QUOTE_CCY_SUFFIX: tuple[tuple[str, str], ...] = ((".DE", "EUR"), (".SW", "CHF"))
_BASE_CCY = "EUR"


def quote_ccy(symbol: str) -> str:
    """Venue quote currency of ``symbol``'s levels (§7.2 heuristic)."""
    text = symbol.strip().upper()
    for suffix, ccy in _QUOTE_CCY_SUFFIX:
        if text.endswith(suffix):
            return ccy
    return "USD"


__all__ = ["quote_ccy", "render"]

SECTION_RULE: Final[str] = "Depot & risk"  # §8.2 test-visible section name

CANDIDATE_BANNER: Final[str] = (
    "candidate — not on watchlist, not analyzed at proposal depth"  # §4.5 banner wording, echoed verbatim above the disclaimer  # noqa: E501
)


def _score_of(proposal: dict[str, Any]) -> str:
    return str(proposal.get("_score", "?"))


def render(  # noqa: PLR0915, PLR0912 — one flat §8.2 rendering pass
    proposal: dict[str, Any],
    gate_results: list[Any] | None = None,
    briefs: dict[str, object] | None = None,
    *,
    short: bool = False,
    proposal_id: int | None = None,
) -> str:
    """Markdown for one proposal (§8.2 "Depot & risk" + DISCLAIMER).

    Args:
        proposal: the assembled dict from :func:`src.decision.assemble`
            (schema-validated fields + ``_score``/``_flags``/
            ``_gate_results`` extras — extras win over ``gate_results``).
        gate_results: optional fresh :class:`src.risk.GateResult` list
            (overrides ``proposal["_gate_results"]`` when given).
        briefs: ``{kind: {"ts", "payload"} | payload | None}`` for the
            brief-summaries section (payloads are echoed verbatim).
        short: one-liner form — ``SYM ACTION score=…`` — for HOLD-only
            cycle notes (§4.4; *where* the one-liner goes stays the
            caller's business; the renderer only shapes it).
        proposal_id: numeric proposals-row id. When given, a
            ``PROPOSAL-ID: <id>`` line follows the head — the §5.2 push
            fire-discipline key (``pushed_<proposal_id>``), without which
            every same-day proposal shares one dedupe id.
    """
    if short:
        return (
            f"{proposal.get('symbol', '?')} "
            f"{proposal.get('action', '?')} "
            f"score={_score_of(proposal)}"
        )

    lines: list[str] = []
    symbol = proposal.get("symbol", "?")
    action = proposal.get("action", "?")
    # S20: the head ts is user-facing — rendered local, storage stays UTC
    lines.append(f"# Proposal {symbol} — {ts_local(proposal.get('created_ts')) or '?'}")
    if proposal_id is not None:
        lines.append("")
        lines.append(f"PROPOSAL-ID: {int(proposal_id)}")
    lines.append("")
    lines.append(
        f"**Action:** {action} · score {_score_of(proposal)} · "
        f"confidence {proposal.get('confidence', '?')}"
    )
    lines.append("")
    lines.append("## Rationale")
    lines.append("")
    lines.append(str(proposal.get("rationale", "")).strip())
    lines.append("")

    lines.append(f"## {SECTION_RULE}")
    lines.append("")
    for gate in _gate_rows(proposal, gate_results):
        ok = "ok" if gate.get("ok", True) else "FLAG"
        lines.append(
            f"- {gate.get('rule_id', '?')} [{gate.get('action', '?')}]"
            f" ({ok}) {gate.get('message', '')}"
        )
    lines.append("")

    lines.append("## Sizing")
    lines.append("")
    # §7.2d: the cash side of sizing is always EUR — restate the EUR
    # balance so no page shows a foreign-currency sum alone.
    cash_eur = proposal.get("_cash_eur")
    if action_size_line := _sizing_line(proposal):
        lines.append(action_size_line)
    if cash_eur is not None:
        lines.append(f"cash (EUR, settled balance): **{signed(cash_eur, 'EUR')}**")
    lines.append("")

    lines.append("## Levels")
    lines.append("")
    # §7.2d: levels are venue-quote figures; when the quote is not EUR the
    # page says so once here, and cash stays EUR (never a foreign sum).
    if note := _levels_note(proposal):
        lines.append(
            f"_levels are in the venue quote **{note}** — the EUR cash is "
            f"converted at the offline §7 rate; EUR balance shown in "
            f"Sizing._"
        )
        lines.append("")
    if action == "SELL" and proposal.get("entry_zone") is not None:
        # SELL legend: the keys above are exit semantics, not BUY-ladder
        # semantics — say so once, right under the table.
        lines.append(
            "_SELL reading: **exit_zone** = suggested exit fill zone "
            "(nearest brief level); **floor** = worse-case sensible fill "
            "(-5%); **upside** = resistances above - only reached if the "
            "downside call proves wrong._"
        )
        lines.append("")
    if proposal.get("entry_zone") is not None:
        quote = quote_ccy(str(symbol))
        lines.append("| level | value |")
        lines.append("| --- | --- |")
        if action == "SELL":
            # SELL display relabel (user-approved): the BUY ladder keys are
            # misleading on an exit page — the storage keys stay canonical
            # (entry_zone/stop/targets); only the table headers change.
            lines.append(f"| exit_zone | {signed(proposal.get('entry_zone'), quote)} |")
            lines.append(f"| floor | {signed(proposal.get('stop'), quote)} |")
            for i, target in enumerate(proposal.get("targets") or [], start=1):
                lines.append(f"| upside_{i} | {signed(target, quote)} |")
        else:
            lines.append(
                f"| entry_zone | {signed(proposal.get('entry_zone'), quote)} |"
            )
            lines.append(f"| stop | {signed(proposal.get('stop'), quote)} |")
            for i, target in enumerate(proposal.get("targets") or [], start=1):
                lines.append(f"| target_{i} | {signed(target, quote)} |")
        if size := proposal.get("size_hint"):
            lines.append(f"| size_hint | {size} |")
    else:
        lines.append("_no levels — deterministic floor (§6.3), nothing invented_")
    lines.append("")

    lines.append("## Briefs")
    lines.append("")
    brief_lines = _brief_lines(briefs)
    if brief_lines:
        lines.extend(brief_lines)
    else:
        lines.append("_no brief payloads available_")
    lines.append("")

    lines.append("## Risks")
    lines.append("")
    risks = proposal.get("risks") or []
    if risks:
        for risk in risks:
            lines.append(f"- {risk}")
    else:
        lines.append("_none_")
    lines.append("")

    lines.append("## Citations")
    lines.append("")
    for citation in proposal.get("citations") or []:
        lines.append(f"- {citation}")
    lines.append("")
    lines.append(f"---\n\n{DISCLAIMER}")
    lines.append("")
    return "\n".join(lines)


def _gate_rows(
    proposal: dict[str, Any],
    gate_results: list[Any] | None,
) -> list[dict[str, Any]]:
    """Normalize GateResults (objects or already-shaped dicts)."""
    if gate_results is None:
        gate_results = proposal.get("_gate_results") or []
    rows: list[dict[str, Any]] = []
    for gate in gate_results:
        if isinstance(gate, dict):
            rows.append(gate)
        else:  # src.risk.GateResult dataclass
            rows.append(
                {
                    "ok": getattr(gate, "ok", True),
                    "rule_id": getattr(gate, "rule_id", "?"),
                    "action": getattr(gate, "action", "?"),
                    "message": getattr(gate, "message", ""),
                }
            )
    return rows


def _levels_note(proposal: dict[str, Any]) -> str | None:
    """§7.2d parenthetical for non-EUR venue quotes; None when quote is EUR.

    Levels/sizes are venue-quote figures (share-count arithmetic needs
    them so); the renderer tags them once, e.g. ``≈ 16.69 CHF/share``,
    so no user page shows a bare foreign currency without saying so."""
    symbol = str(proposal.get("symbol", "?"))
    quote = quote_ccy(symbol)
    return None if quote == _BASE_CCY else quote


def _sizing_line(proposal: dict[str, Any]) -> str:
    """§8.1 wording: what the size rests on (verbatim rationale sentence)."""
    action = proposal.get("action")
    if action in ("HOLD", "WATCH"):
        return (
            f"_{action}: no size — portfolio impact statement only (§8.1); "
            f"nothing is sized, ordered, or executed_."
        )
    size = proposal.get("size_hint")
    rationale = str(proposal.get("rationale", ""))
    capped = ""
    if "capped by" in rationale:
        capped = rationale.split("capped by", 1)[1].split("; ", 1)[0]
        capped = " — capped by" + capped.rstrip()
    note = _levels_note(proposal)
    tag = f" (venue quote {note})" if note else ""
    if action == "SELL":
        return (
            f"size_hint **{size}** (exit of the held position, max = "
            f"qty{capped}){tag}"
        )
    return f"size_hint **{size}**{tag}{capped}"


def _cash_str(value: object) -> str:
    """Compact money string (display only — the payload stays Decimal)."""
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return str(value)
    if not d.is_finite():
        return str(value)
    text = format(d, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _brief_lines(briefs: dict[str, object] | None) -> list[str]:
    """Brief payload echoes: news headline/summary, sector one-liner, market.

    Payload dicts are used as-is (already schema-validated by the analysts
    at write time) so the renderer stays a faithful echo — §10.
    """
    out: list[str] = []
    for kind in ("news", "sector", "market"):
        brief = (briefs or {}).get(kind)
        payload = brief.get("payload") if isinstance(brief, dict) else brief
        if not isinstance(payload, dict):
            continue
        created = payload.get("created_ts", "?")
        if kind == "news":
            headline = payload.get("headline", "")
            summary = payload.get("summary", "")
            out.append(f"- **news** ({created}): {headline}")
            if summary:
                out.append(f"  {summary}")
            continue
        if kind == "sector":
            out.append(
                f"- **sector** ({created}): {payload.get('sector', '?')} —"
                f" {payload.get('direction', '?')} bias"
                f" {payload.get('bias', '?')} conf {payload.get('confidence', '?')}"
            )
            continue
        out.append(
            f"- **market** ({created}): regime {payload.get('regime', '?')},"
            f" direction {payload.get('direction', '?')}, bias"
            f" {payload.get('bias', '?')} conf {payload.get('confidence', '?')}"
        )
    return out


# --------------------------------------------------------------------------- #
# SCOUT candidate brief (§4.5, S10c)                                           #
# --------------------------------------------------------------------------- #


def render_candidates(
    ts: str,
    briefs: list[dict[str, Any]],
    *,
    sector: str = "",
) -> str:
    """Markdown for one SCOUT run (§4.5): header + one section per candidate.

    ``briefs`` are validated :class:`src.schemas.CandidateBrief` payloads
    (``model_dump(mode="json")``) echoed verbatim — scores already
    decimal-strings, no float ever reaches the file (§11). The standard
    candidate banner heads the file and the verbatim
    :const:`src.schemas.SUGGESTED_DISCLAIMER` closes it; pure string
    shaping — no I/O, no LLM, no network.
    """
    lines: list[str] = []
    lines.append(f"# SCOUT candidates — {ts}")
    lines.append("")
    if sector:
        lines.append(f"Sector: {sector}")
        lines.append("")
    lines.append(f"**{CANDIDATE_BANNER}**")
    lines.append("")
    if not briefs:
        lines.append("_no candidates kept this run_")
        lines.append("")
    for b in briefs:
        lines.append(f"## {b.get('symbol', '?')} — {b.get('company', '?')}")
        lines.append("")
        lines.append(
            f"- exchange/currency: {b.get('exchange', '?')} / "
            f"{b.get('currency', '?')}"
        )
        lines.append(f"- momentum: {b.get('momentum_score', '?')}")
        lines.append(f"- news score: {b.get('news_score', '?')}")
        idea = str(b.get("idea", "")).strip()
        lines.append("")
        lines.append(f"**Idea:** {idea}")
        lines.append("")
        lines.append(f"**Bear case:** {str(b.get('bear_case', '')).strip()}")
        lines.append("")
        lines.append(f"**Suggested ticker:** {b.get('suggested_ticker', '?')}")
        lines.append("")
        lines.append("**Sources:**")
        for url in b.get("sources") or []:
            lines.append(f"- {url}")
        lines.append("")
    lines.append(f"---\n\n{SUGGESTED_DISCLAIMER}")
    lines.append("")
    return "\n".join(lines)
