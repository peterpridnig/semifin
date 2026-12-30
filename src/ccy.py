"""Currency display helpers — every user-facing money figure carries its
currency sign (user request 2026-12-30): ``€45.39`` instead of a bare
``45.39``. Storage and arithmetic stay plain decimal strings (§11) — this
module only shapes display copy at the edge (CLI, markdown, HTML).

The account is EUR-settled (§7.2d). Per-symbol figures are in the venue
quote (suffix heuristic :func:`ccy_of`), cash-side figures are EUR.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

#: ISO code → display sign, kept to the currencies the workspace produces.
CCY_SIGNS: dict[str, str] = {"EUR": "€", "CHF": "CHF", "USD": "$"}

_BASE_CCY = "EUR"

#: §7.2 suffix heuristic — the venue quote of a symbol's per-share figures
#: (same rule as src.depot._mark_ccy / src.proposal_render.quote_ccy).
_CCY_SUFFIX: tuple[tuple[str, str], ...] = ((".DE", "EUR"), (".SW", "CHF"))


def ccy_of(symbol: str) -> str:
    """Venue quote currency of ``symbol`` (§7.2 heuristic)."""
    text = symbol.strip().upper()
    for suffix, ccy in _CCY_SUFFIX:
        if text.endswith(suffix):
            return ccy
    return "USD"


CCY_OF_BASE: str = _BASE_CCY


def sign(ccy: str) -> str:
    """Display sign for an ISO currency code (falls back to the code)."""
    return CCY_SIGNS.get(ccy.strip().upper(), ccy.strip().upper())


def signed(value: object, ccy: str) -> str:
    """Money display copy: sign+amount, e.g. ``€45.39`` / ``CHF 16.69``.

    The amount text is the caller's — signed only attaches the sign and
    keeps every digit as given (``€50.00`` stays ``€50.00``; the caller
    quantizes). Unparsable input is returned unchanged (never
    "n/a"-rewritten here). Thousands grouping (``2,360.00``) is accepted
    so pre-grouped display copy carries its sign too.
    """
    iso = ccy.strip().upper()
    text = str(value).strip()
    plain = text.replace(",", "") if _dec(text.replace(",", "")) is not None else text
    d = _dec(plain)
    if d is None:
        return text
    glyph = CCY_SIGNS.get(iso)
    if glyph == "€":
        return f"€{text}"
    if glyph:
        return f"{glyph} {text}"
    return f"{ccy} {text}"


def _dec(value: object) -> Decimal | None:
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


__all__ = ["CCY_OF_BASE", "CCY_SIGNS", "ccy_of", "sign", "signed"]
