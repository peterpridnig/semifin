<<<<<<< HEAD
"""SemiFin reusable library code (proposals-only; see docs/full-proposal.md)."""
=======
"""SemiFin library package.

Pure schema/data layer per docs/full-proposal.md §3/§8: no LLM client, no
DB access, no broker API. Every structured LLM output crosses an agent
boundary through a pydantic model from ``src.schemas``; contract breaches
(including prompt-injection payloads) must raise ``ValidationError`` so the
caller can dead-letter them (§11) instead of rendering anything.
"""

from src.schemas import (
    CandidateBrief,
    MarketBrief,
    NewsBrief,
    Proposal,
    SectorBrief,
    parse_brief,
)

__all__ = [
    "CandidateBrief",
    "MarketBrief",
    "NewsBrief",
    "Proposal",
    "SectorBrief",
    "parse_brief",
]

__version__ = "0.1.0"
>>>>>>> lane/schema
