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

from typing import Any, Final

from src.display_time import ts_local
from src.schemas import DISCLAIMER, SUGGESTED_DISCLAIMER

__all__ = ["render"]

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
    lines.append(_sizing_line(proposal))
    lines.append("")

    lines.append("## Levels")
    lines.append("")
    if proposal.get("entry_zone") is not None:
        lines.append("| level | value |")
        lines.append("| --- | --- |")
        lines.append(f"| entry_zone | {proposal.get('entry_zone')} |")
        lines.append(f"| stop | {proposal.get('stop')} |")
        for i, target in enumerate(proposal.get("targets") or [], start=1):
            lines.append(f"| target_{i} | {target} |")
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
    if action == "SELL":
        return f"size_hint **{size}** (exit of the held position, max = qty{capped})"
    return f"size_hint **{size}**{capped}"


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
