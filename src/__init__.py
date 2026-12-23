"""SemiFin reusable library code (proposals-only; see docs/full-proposal.md §3).

Pure schema/data layer: no LLM client, no DB access, no broker API. Every
structured LLM output crosses an agent boundary through a pydantic model from
``src.schemas``; contract breaches (including prompt-injection payloads) must
raise so the caller can dead-letter them (§11) instead of rendering anything.
"""

from src.schemas import (
    CandidateBrief,
    MarketBrief,
    NewsBrief,
    Proposal,
    SectorBrief,
    find_injection,
    normalize_for_screening,
    parse_brief,
)

__all__ = [
    "CandidateBrief",
    "MarketBrief",
    "NewsBrief",
    "Proposal",
    "SectorBrief",
    "find_injection",
    "normalize_for_screening",
    "parse_brief",
]

__version__ = "0.1.0"

