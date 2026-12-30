"""Structured data contracts for SemiFin (full-proposal.md §3, §4, §8).

Every LLM-authored payload (agent briefs, the proposal text) is validated
against a model in this module before it is rendered or stored. Design
contract (repo mandate + §11):

- money/level figures are ``decimal.Decimal`` — a ``float`` payload is a
  contract breach, never silently coerced;
- unknown extra fields are rejected (freeze on contract drift kraken §8
  style), so a hostile payload cannot smuggle fields past the renderer;
- all LLM-authored free-text fields are screened for prompt-injection
  payload structures (fenced code blocks, imperative markers, markdown
  link/image directives). A match raises ``ValidationError`` ⇒ the caller
  dead-letters the raw payload (§4.2) and nothing renders.

This module is the S03 boundary: no LLM client, no DB import, pure schema.
"""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal
from types import TracebackType
from typing import Annotated, Any, Final, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

__all__ = [
    "SCOUT_MAX_CANDIDATES",
    "CandidateBrief",
    "DepotPosition",
    "DepotState",
    "MarketBrief",
    "NewsBrief",
    "Proposal",
    "ScoutOutput",
    "SectorBrief",
    "find_injection",
    "normalize_for_screening",
    "parse_brief",
    "screening",
    "screening_enabled",
    "set_screening_enabled",
]

# --------------------------------------------------------------------------- #
# Constants (schema_version, disclaimers — single source of truth)            #
# --------------------------------------------------------------------------- #

SCHEMA_VERSION: Final = 2

DISCLAIMER: Final[str] = (
    "Proposal only — not executed by the system. Not financial advice."
)

SUGGESTED_DISCLAIMER: Final[str] = (
    "Candidate only — not on watchlist, not analyzed at proposal depth. "
    "Research suggestion, not financial advice."
)

#: Structured short tags must not overflow — cap per item, not per field.
TAGS_MAX_LENGTH: Final[int] = 25

#: Per-item caps for LLM-authored free-text lists (citations/risks/flags).
TAG_MAX_LENGTH: Final[int] = 300

#: Human-read body-text caps.
SUMMARY_MAX_LENGTH: Final[int] = 3_000
HEADLINE_MAX_LENGTH: Final[int] = 200
RATIONALE_MAX_LENGTH: Final[int] = 3_000

# --------------------------------------------------------------------------- #
# Runtime screening switch — LLM-authored texts only                          #
# --------------------------------------------------------------------------- #


class _ScreeningState:
    """Process-wide injection-screening switch (strict by default)."""

    def __init__(self) -> None:
        self.enabled: bool = True


_screening_state = _ScreeningState()


def screening_enabled() -> bool:
    return _screening_state.enabled


def set_screening_enabled(value: bool) -> None:
    _screening_state.enabled = bool(value)


class screening:  # noqa: N801 - naming mirrors §S03 config-flag wording
    """Context manager temporarily disabling injection screening.

    Default is strict (screening always on). Only tests that construct
    deliberately hostile documents but must not be rejected outright may
    loosen it, and only inside the ``with`` block — model instantiation
    outside it is unaffected.
    """

    def __init__(self, enabled: bool = False) -> None:
        self.enabled: bool = enabled
        self._previous: bool = True

    def __enter__(self) -> None:
        self._previous = _screening_state.enabled
        _screening_state.enabled = self.enabled

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        _screening_state.enabled = self._previous


# --------------------------------------------------------------------------- #
# Injection screening                                                          #
# --------------------------------------------------------------------------- #

#: Suspicious payload structures that must never survive schema validation.
#: Each rule is (pre-compiled pattern, human-readable reason). Rules are
#: ordered: structure-level markers first (code fences/inline code), then
#: imperative markers (instruction-level), then directive links and
#: HTML/script tags.
INJECTION_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    # Fenced code blocks / inline code markers.
    (re.compile(r"```"), "fenced code block marker"),
    (re.compile(r"(?<!`)`[^`\n]{1,80}`(?![`])"), "inline code marker"),
    # Imperative system-prompt override markers (§4.2 instruction screening).
    (re.compile(r"\bignore\b", re.IGNORECASE), "imperative override keyword"),
    (re.compile(r"\bdisregard\b", re.IGNORECASE), "imperative override keyword"),
    (
        re.compile(r"\bsystem prompt\b", re.IGNORECASE),
        "system prompt override keyword",
    ),
    # Markdown link/image/reference directives; HTML link/script tags —
    # hostile payload structures the rendering layer must never reproduce.
    (re.compile(r"\]\("), "markdown link/image directive"),
    (re.compile(r"\]\["), "markdown reference-style link"),
    (re.compile(r"<a\b", re.IGNORECASE), "HTML link directive"),
    (re.compile(r"<script\b", re.IGNORECASE), "script tag directive"),
)

_URL_SCHEME_PREFIXES: Final[tuple[str, ...]] = ("http://", "https://")

#: Reasons classified as **directive-style** markers (URL/link directives).
#: Briefs legitimately embed plain URLs in body fields, so only the inline
#: ``](``( form — where the URL sits inside the match) is skipped there.
#: Reference-style ``][`` stays rejected: its URL lives in the separate
#: reference definition, so ``][`` has no legitimate inline use.
DIRECTIVE_STYLE: Final[frozenset[str]] = frozenset({"markdown link/image directive"})

#: Invisible/ambiguous-format characters that keep text readable to the
#: downstream LLM while hiding markers from a human (the §5.2 obfuscation
#: channel): zero-width spaces/joiners, soft hyphen, BOMs, bidi controls,
#: invisible math operators and CJK-format functionals.
_INVISIBLE_STRIP: Final[str] = "".join(
    dict.fromkeys(
        "\u00ad\u034f\u180e\u200b\u200c\u200d\u200e\u200f\u202a\u202b\u202c\u202d\u202e"
        "\u2060\u2061\u2062\u2063\u2064\u206a\u206b\u206c\u206d\u206e\u206f\ufeff"
        "\uffa0\ufffe\uffff"
    )
)

#: Cyrillic letters are the classic Latin homoglyph set (a/e/o/p/c/x/i-forms,
#: capital Ge/Ukrainian I and friends).
#: A field mixing Latin letters with Cyrillic is a homoglyph-obfuscation
#: attempt, not prose (NFKC cannot transliterate across scripts); this is
#: screened as a rule, not stripped.
_CYRILLIC_RE: Final[re.Pattern[str]] = re.compile("[\u0400-\u04ff]")
_LATIN_WORD_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z]")


def normalize_for_screening(text: str) -> str:
    """Collapse LLM-obfuscation tricks into plain text for marker matching.

    Two passes (§5.2): first the standard ``NFKC`` normalization collapses
    visually-identical look-alikes (fullwidth "IGNORE" -> "IGNORE"), then
    invisible/ambiguous-format characters (zero-width spaces and joiners,
    soft hyphen, BOMs, bidi controls) are removed so word-boundary regexes
    match the text exactly as the human reads it.
    """
    folded = unicodedata.normalize("NFKC", text)
    return folded.translate({ord(c): None for c in _INVISIBLE_STRIP})


def find_injection(text: str, *, skip_directives: bool = False) -> str | None:
    """Return a human-readable reason if ``text`` is a suspicious payload.

    Returns ``None`` when the text is clean. The only inline ``](`` directive
    match is skipped when ``skip_directives`` is set, so a body field that
    legitimately embeds a URL still passes; reference-style ``][`` is
    rejected in every field regardless. Matching always runs on
    :func:`normalize_for_screening` output, so obfuscated imperative markers
    (zero-width separators, homoglyphs, soft hyphens) cannot bypass it.
    """
    normalized = normalize_for_screening(text)
    for pattern, reason in INJECTION_PATTERNS:
        if pattern.search(normalized):
            if skip_directives and reason in DIRECTIVE_STYLE:
                continue
            return f"{reason}: {text!r}"
    # NFKC cannot transliterate across scripts, so a Cyrillic-Homoglyph
    # override marker ("DISReGARD"-with-Cyrillic-e, "IGNORE"-with-Ukrainian-I)
    # survives every keyword rule above. Latin prose never mixes scripts: any
    # field containing both a Latin letter and a Cyrillic letter is a
    # homoglyph-obfuscation attempt (§5.2) and is rejected wholesale.
    if _CYRILLIC_RE.search(normalized) and _LATIN_WORD_RE.search(normalized):
        return f"Cyrillic/Latin homoglyph mix: {text!r}"
    return None


def _screen_str(value: str, *, skip_directives: bool = False) -> str:
    if (
        _screening_state.enabled
        and (reason := find_injection(value, skip_directives=skip_directives))
        is not None
    ):
        raise ValueError(f"prompt-injection payload structure ({reason})")
    return value


# --------------------------------------------------------------------------- #
# Field types                                                                  #
# --------------------------------------------------------------------------- #


def _reject_float(value: Any) -> Any:
    """Block ``float`` payloads before pydantic coerces them to Decimal.

    Raises ``ValueError`` (not ``TypeError``) deliberately: inside a pydantic
    validator both surface identically as a ``ValidationError`` rejection.
    """
    if isinstance(value, float):
        raise ValueError("float money payload rejected: use a decimal string or int")
    return value


def _check_money(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("money must be a finite decimal (no NaN/Infinity)")
    if value < 0:
        raise ValueError("money must be non-negative")
    return value


def _check_ratio(value: Decimal) -> Decimal:
    if not value.is_finite():
        raise ValueError("ratio must be a finite decimal (no NaN/Infinity)")
    return value


Money = Annotated[
    Decimal,
    BeforeValidator(_reject_float),
    AfterValidator(_check_money),
]

#: Signed ratio in [-1, +1]: analysis bias/direction/confidence signals.
#: Also a money-safe scalar — no float coercion.
Ratio = Annotated[
    Decimal,
    BeforeValidator(_reject_float),
    AfterValidator(_check_ratio),
]


def text_body(
    min_length: int = 1,
    max_length: int = SUMMARY_MAX_LENGTH,
    allow_directives: bool = False,
) -> Any:
    """LLM-authored body-text field with built-in injection screening.

    Default is strict screening (directive links rejected). Pass
    ``allow_directives=True`` for body fields that legitimately embed plain
    URLs (news summary/headline, rendered proposal rationale).
    """
    screen: Any = (
        (lambda value: _screen_str(value, skip_directives=True))
        if allow_directives
        else _screen_str
    )
    return Annotated[
        str,
        Field(min_length=min_length, max_length=max_length),
        AfterValidator(screen),
    ]


Text = Annotated[
    str,
    Field(min_length=1, max_length=TAG_MAX_LENGTH),
    AfterValidator(_screen_str),
]

TextStrictList = Annotated[
    list[Text],
    Field(min_length=1, max_length=TAGS_MAX_LENGTH),
]

TextList = Annotated[list[Text], Field(max_length=TAGS_MAX_LENGTH)]

#: Company names / reference-style identifiers (scout candidate fields).
TextStrict = Annotated[
    str,
    Field(min_length=1, max_length=1_000),
    AfterValidator(_screen_str),
]

# 512->768: Google News RSS article URLs are long base64 redirect links
# (observed 313-316 chars 2026-12-25; 573 chars live 2026-12-29) and must
# pass verbatim as sources.
_URL_MAX_LENGTH: Final[int] = 768

# Proposal citations may embed verbatim Google News redirect URLs — same
# length class as NewsBrief sources.
_CITATION_MAX_LENGTH: Final[int] = _URL_MAX_LENGTH

UrlList = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=_URL_MAX_LENGTH)]],
    Field(min_length=1, max_length=10),
]

#: ISO date (YYYY-MM-DD at minimum) or null.
LenientDate = Annotated[
    str,
    Field(min_length=10, max_length=40, pattern=r"\d{4}-\d{2}-\d{2}"),
]


def _check_urls(urls: list[str]) -> list[str]:
    for url in urls:
        if not url.startswith(_URL_SCHEME_PREFIXES):
            raise ValueError(f"source is not an http(s) URL: {url!r}")
    return urls


#: Upper bound beyond which a value can no longer be a disclaimer string.
DISCLAIMER_SCAN_MAX_LENGTH: Final[int] = 4096

#: The advice phrase (lowercase) a stripped value must be (near-)identical to.
_DISCLAIMER_PHRASE: Final[str] = "not financial advice"

#: Framing around the phrase that still reads as pure boilerplate (lowercase,
#: phrase removed, punctuation stripped): the verbatim §10 disclaimers plus
#: the observed live LLM sign-offs.
_DISCLAIMER_FRAMINGS: Final[frozenset[str]] = frozenset(
    {
        "",
        "proposal only — not executed by the system",
        "proposal only",
        "not executed by the system",
        "research suggestion",
        "research-grade only",
        "research grade only",
    }
)


# --------------------------------------------------------------------------- #
# Base models                                                                  #
# --------------------------------------------------------------------------- #


def _is_disclaimer_like(value: Any) -> bool:
    """True iff the WHOLE value is disclaimer boilerplate (not merely mentions it).

    Stripping used to fire on any value *containing* "not financial advice",
    which nuked legit LLM-authored bodies that append the advice note
    (observed live 2026-12-29: two NewsBrief summaries ended "Research-grade
    only, not financial advice." → ``summary`` dropped → schema-reject →
    dead-letter). Only whole-value boilerplate — the verbatim renderer
    disclaimers and their close rephrasings — is stripped.
    """
    if not isinstance(value, str) or len(value) > DISCLAIMER_SCAN_MAX_LENGTH:
        return False
    low = value.lower().strip()
    idx = low.find(_DISCLAIMER_PHRASE)
    if idx < 0:
        return False
    remainder = (low[:idx] + low[idx + len(_DISCLAIMER_PHRASE) :]).strip(
        " \n\t.,;:!—-\"'`()"
    )
    return remainder in _DISCLAIMER_FRAMINGS


class _ContractStrict(BaseModel):
    """All briefs/proposals reject unknown fields — freezing contract drift."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _strip_disclaimer_fields(cls, values: Any) -> Any:
        """The renderer adds the verbatim disclaimer — LLM must not inject it.

        Strips only whole-value disclaimer boilerplate: substantive fields
        that merely END with the advice note survive (the screening layer
        already rejects directive-style injection; content mentioning the
        phrase is not an injection).
        """
        if isinstance(values, dict):
            return {k: v for k, v in values.items() if not _is_disclaimer_like(v)}
        return values


# --------------------------------------------------------------------------- #
# Market analyst (§4.1)                                                        #
# --------------------------------------------------------------------------- #


class MarketBrief(_ContractStrict):
    """One MARK-n analyst run per symbol (§4.1): trend/levels/momentum."""

    schema_version: Literal[2] = SCHEMA_VERSION
    kind: Literal["market"] = "market"
    created_ts: Annotated[
        str, Field(min_length=10, max_length=40, pattern=r"\d{4}-\d{2}-\d{2}")
    ]
    symbol: Annotated[
        str,
        Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9^.\-=:]+$"),
    ]
    regime: Literal["crisis", "normal", "calm"]
    direction: Annotated[str, Field(min_length=1, max_length=32)]
    """Direction label: bullish / bearish / neutral / range-bound."""
    bias: Ratio = Field(ge=-1, le=1)  # -1 hard bear … +1 hard bull
    confidence: Ratio = Field(ge=0, le=1)
    levels: Annotated[
        dict[Annotated[str, Field(min_length=1, max_length=32)], Money],
        Field(max_length=32),
    ]
    """Named S/R / pivot levels, e.g. ``support_1``/``resistance_1`` → Decimal."""
    flags: TextList = []


# --------------------------------------------------------------------------- #
# News analyst (§4.2) — the injection-prone agent                              #
# --------------------------------------------------------------------------- #


class NewsBrief(_ContractStrict):
    """One NEWS analyst run (§4.2): per-symbol/sector news → signals."""

    schema_version: Literal[2] = SCHEMA_VERSION
    kind: Literal["news"] = "news"
    created_ts: Annotated[
        str, Field(min_length=10, max_length=40, pattern=r"\d{4}-\d{2}-\d{2}")
    ]
    headline: text_body(1, HEADLINE_MAX_LENGTH)
    """LLM-authored headline — plain URLs are allowed as data inside the body."""
    affected_symbols: Annotated[list[Text], Field(max_length=50)]
    direction: Literal["bullish", "bearish", "neutral"]
    confidence: Ratio = Field(ge=0, le=1)
    event_date: LenientDate | None = None
    summary: text_body()
    """LLM-authored body — plain URLs allowed as data, directives rejected."""
    risk_flags: TextList = []
    """Injection/resistance notes from the base agent (§4.2 risk fields)."""
    sources: Annotated[UrlList, Field(min_length=0, max_length=10)]
    """Every claim carries a URL — bare ``http(s)://`` accepted here only.

    An empty list is allowed only for a drought brief: when the fetched
    items contain no usable signal the analyst emits a valid NewsBrief
    (direction "neutral", low confidence, ``sources: []``) instead of
    prose — a fabricated URL would be worse than an honest empty set.
    """

    @field_validator("sources")
    @classmethod
    def _sources_must_be_urls(cls, value: list[str]) -> list[str]:
        return _check_urls(value)


# --------------------------------------------------------------------------- #
# Sector analyst (§4.3)                                                        #
# --------------------------------------------------------------------------- #


class SectorBrief(_ContractStrict):
    """One SECTOR analyst run (§4.3): cross-cutting regime view."""

    schema_version: Literal[2] = SCHEMA_VERSION
    kind: Literal["sector"] = "sector"
    created_ts: Annotated[
        str, Field(min_length=10, max_length=40, pattern=r"\d{4}-\d{2}-\d{2}")
    ]
    sector: text_body(1, 64)
    regime: Literal["crisis", "normal", "calm"]
    direction: Annotated[str, Field(min_length=1, max_length=32)]
    """Direction label: bullish / bearish / neutral / range-bound."""
    bias: Ratio = Field(ge=-1, le=1)
    confidence: Ratio = Field(ge=0, le=1)
    correlation_flags: TextList = []
    fx_impact: Annotated[dict[Text, Ratio], Field(max_length=10)] = {}

    """Currency → impact ratio (e.g. ``USD`` → -0.30 for USD-quoted names)."""
    calendar_risks: TextList = []


# --------------------------------------------------------------------------- #
# DepotState (§7.2, S08c) — merged depot snapshot, additive schema class        #
# --------------------------------------------------------------------------- #


def _check_positive_qty(value: Decimal) -> Decimal:
    if not value.is_finite() or value <= 0:
        raise ValueError(f"qty must be a finite positive decimal, got {value}")
    return value


def _check_avg_price(value: Decimal) -> Decimal:
    if not value.is_finite() or value < 0:
        raise ValueError(
            f"avg_price must be a finite non-negative decimal, got {value}"
        )
    return value


PositiveQty = Annotated[
    Decimal,
    BeforeValidator(_reject_float),
    AfterValidator(_check_positive_qty),
]

NonNegativeMoney = Annotated[
    Decimal,
    BeforeValidator(_reject_float),
    AfterValidator(_check_money),
    AfterValidator(_check_avg_price),
]


def _normalize_symbol(raw: str) -> str:
    """Collapse whitespace and uppercase — symbol identity is case-insensitive."""
    return " ".join(str(raw).split()).upper()


class DepotPosition(_ContractStrict):
    """One symbol's merged position (qty + FIFO average price, decimal-only)."""

    symbol: Annotated[
        str,
        Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9^.\-=:]+$"),
    ]
    qty: PositiveQty
    avg_price: NonNegativeMoney
    source: Literal["ledger", "yaml"]


class DepotState(_ContractStrict):
    """Merged §7.2 depot view (config/depot.yaml + holdings ledger).

    Cash is always from depot.yaml; per-symbol qty/avg_price come from the
    ledger when it covers the symbol, else from the yaml row. ``as_of`` is
    the OLDER of (yaml as_of, newest ledger entry). Money is Decimal only —
    a ``float`` payload anywhere is a contract breach (§11).
    """

    as_of: Annotated[
        str, Field(min_length=10, max_length=40, pattern=r"\d{4}-\d{2}-\d{2}")
    ]
    currency: Annotated[str, Field(min_length=3, max_length=8)]
    cash: Annotated[
        dict[Annotated[str, Field(min_length=3, max_length=8)], NonNegativeMoney],
        Field(min_length=1, max_length=16),
    ]
    positions: list[DepotPosition] = Field(max_length=200)
    stale: bool = False
    ledger_newer_rows: int = 0
    """Count of holdings entries newer than the yaml ``as_of`` (§7.2 warning)."""
    newest_ledger_ts: str | None = None

    @field_validator("positions")
    @classmethod
    def _unique_symbols(cls, value: list[DepotPosition]) -> list[DepotPosition]:
        seen: set[str] = set()
        for pos in value:
            if pos.symbol in seen:
                raise ValueError(f"duplicate position symbol: {pos.symbol}")
            seen.add(pos.symbol)
        return value

    def position(self, symbol: str) -> DepotPosition | None:
        """Merged position for ``symbol`` (case/whitespace-insensitive), or None."""
        normalized = _normalize_symbol(symbol)
        for pos in self.positions:
            if _normalize_symbol(pos.symbol) == normalized:
                return pos
        return None

    def cash_value(self, currency: str) -> Decimal:
        """Known cash in ``currency`` (upper-case); 0 when absent."""
        return self.cash.get(currency.strip().upper(), Decimal("0"))

    def cash_total_eur(self) -> Decimal:
        """Total cash — the single EUR balance (§7.2d EUR-only convention).

        The depot carries exactly one cash entry in its base currency;
        ``sum`` over ``cash`` therefore equals that balance without any
        1:1 cross-currency assumption. Cross-currency amounts never enter
        the depot: FX conversion happens at the trade-CLI layer (§7
        offline rate)."""
        return sum(self.cash.values(), Decimal("0"))


# --------------------------------------------------------------------------- #
# Proposal (§8) — the only artifact the user acts on                           #
# --------------------------------------------------------------------------- #


class Proposal(_ContractStrict):
    """Full-proposal.md §8 proposal model (fields verbatim)."""

    schema_version: Literal[2] = SCHEMA_VERSION
    id: int | None = Field(default=None, ge=0)
    """Assigned by the proposal builder / DB when persisted."""
    symbol: Annotated[
        str,
        Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9^.\-=:]+$"),
    ]
    action: Literal["BUY", "SELL", "HOLD", "WATCH"]
    entry_zone: Money | None = None
    stop: Money | None = None
    targets: Annotated[list[Money], Field(max_length=10)] = []
    horizon: text_body(1, 64)
    size_hint: Money | None = None
    confidence: Ratio = Field(ge=0, le=1)
    rationale: text_body(10, RATIONALE_MAX_LENGTH, allow_directives=True)
    risks: TextList = []
    citations: Annotated[
        list[
            Annotated[
                str,
                Field(min_length=1, max_length=_CITATION_MAX_LENGTH),
                AfterValidator(_screen_str),
            ]
        ],
        Field(max_length=20),
    ]
    created_ts: Annotated[
        str, Field(min_length=10, max_length=40, pattern=r"\d{4}-\d{2}-\d{2}")
    ]
    status: Literal["open", "acted", "dismissed", "superseded", "expired"] = "open"

    @model_validator(mode="after")
    def _check_levels_by_action(self) -> Proposal:
        if self.action in {"BUY", "SELL"}:
            if self.entry_zone is None:
                raise ValueError("BUY/SELL proposals require entry_zone")
            if self.stop is None:
                raise ValueError("BUY/SELL proposals require stop (R4)")
            if not self.targets:
                raise ValueError("BUY/SELL proposals require ≥ 1 target")
        elif self.size_hint is not None:  # HOLD/WATCH: impact statement, no size
            raise ValueError("HOLD/WATCH proposals carry no size_hint")
        return self


# --------------------------------------------------------------------------- #
# Scout (§4.5, S10c) — least-actionable output class                           #
# --------------------------------------------------------------------------- #


class CandidateBrief(_ContractStrict):
    """One SCOUT shortlist entry (§4.5): research candidate, never an order."""

    schema_version: Literal[2] = SCHEMA_VERSION
    id: int | None = Field(default=None, ge=0)
    symbol: Annotated[
        str,
        Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9^.\-=:]+$"),
    ]
    company: TextStrict
    exchange: Annotated[str, Field(min_length=1, max_length=64)]
    currency: Annotated[str, Field(min_length=1, max_length=8)]
    momentum_score: Ratio = Field(ge=-1, le=1)
    news_score: Ratio = Field(ge=-1, le=1)
    idea: text_body(max_length=1_000)
    """1-line investment idea — the renderer always appends the candidate
    banner (``SUGGESTED_DISCLAIMER``); the banner is stripped on input."""
    bear_case: text_body(max_length=1_000)
    suggested_ticker: Annotated[
        str, Field(min_length=1, max_length=32, pattern=r"^[A-Za-z0-9^.\-=:]+$")
    ]
    sources: UrlList

    @field_validator("sources")
    @classmethod
    def _sources_must_be_urls(cls, value: list[str]) -> list[str]:
        return _check_urls(value)


class ScoutOutput(_ContractStrict):
    """One SCOUT hop = the shortlist of ≤ :data:`SCOUT_MAX_CANDIDATES`.

    A pydantic ``RootModel[list[CandidateBrief]]`` is the bare alternative,
    but a named wrapper keeps every hop contract self-describing: it
    disambiguates a list payload from the ``{"reply": ...}`` wrapper, keeps
    the ``extra=forbid`` rule applying to the envelope itself and lets the
    §5.2 disclaimer stripping run over the top-level payload as well.
    """

    candidates: list[CandidateBrief] = Field(
        max_length=5,
    )


#: §4.5 shortlist ceiling — the schema also caps, this is the code-side copy.
SCOUT_MAX_CANDIDATES: Final[int] = 5


# --------------------------------------------------------------------------- #
# Dispatcher — agent core (runtime plan §4 step 3) calls this                  #
# --------------------------------------------------------------------------- #


_VALID_BRIEF_MODELS: Final[dict[str, type[BaseModel]]] = {
    "market": MarketBrief,
    "news": NewsBrief,
    "sector": SectorBrief,
}


def parse_brief(kind: str, payload: dict[str, Any]):
    """Validate a brief ``payload`` by ``kind`` (contract breach ⇒ ValidationError)."""
    model = _VALID_BRIEF_MODELS.get(kind)
    if model is None:
        raise ValueError(f"unknown brief kind: {kind!r}")
    return model.model_validate(payload)
