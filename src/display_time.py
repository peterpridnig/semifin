"""S20 — display-clock helpers: user-facing timestamps render in CET/CEST.

Storage and internal contracts stay UTC (ISO-8601 strings in state.db and
payloads, §7.1 untouched). Conversion happens ONLY in the display layer:
every user-facing renderer (proposal files, digest HTML, propose list/show,
status output, chat answers) passes timestamps through :func:`to_local`
(:class:`zoneinfo.ZoneInfo("Europe/Vienna")` — DST handled by the zone, no
fixed +1 offset; the R7 off-hours window is evaluated in this same wall
clock, so 22:00-07:00 means 22:00 to 07:00 CET winter / CEST summer).

Any unparseable / naive input renders verbatim — display helpers never
raise (a broken ts must not break a report).
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

__all__ = ["DISPLAY_TZ", "LOCAL_LABEL", "to_local", "ts_local"]

DISPLAY_TZ = ZoneInfo("Europe/Vienna")
#: suffix used on converted stamps so a CET page is self-describing
LOCAL_LABEL = "CET"


def to_local(ts: str | datetime | None) -> datetime | None:
    """Parse a UTC ts (ISO string or datetime) → aware
    ``Europe/Vienna`` datetime; ``None`` when unparseable/naive/absent."""
    if ts is None:
        return None
    if isinstance(ts, datetime):
        dt = ts if ts.tzinfo else None
    else:
        try:
            dt = datetime.fromisoformat(str(ts).strip())
        except ValueError:
            return None
    if dt is None or dt.tzinfo is None:  # naive → refuse, never guess
        return None
    return dt.astimezone(DISPLAY_TZ)


def ts_local(ts: str | datetime | None) -> str:
    """UTC ts → ``YYYY-MM-DDTHH:MM[:SS]`` + zone-abbrev display string
    (``CET`` winter / ``CEST`` summer — the zone's own abbreviation, so
    the label is always accurate; verbatim when unparseable; blank for
    ``None``). Seconds kept only when non-zero."""
    if ts is None:
        return ""
    loc = to_local(ts)
    if loc is None:
        return str(ts)
    base = loc.strftime("%Y-%m-%dT%H:%M")
    if loc.second:
        base += f":{loc.second:02d}"
    return f"{base}{loc.tzname()}"
