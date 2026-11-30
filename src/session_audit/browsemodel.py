"""The view model of ``browse`` (design.md, Browse TUI, D29): no Textual, no terminal.

Everything the TUI decides lives here as plain data and pure functions, so it is tested without a
terminal: the views and the typed requests they stand for (``readdocs``), the drill rules that turn
a ``usage`` row into a narrower request, the refresh policy, the display text and the equivalent
command line. The only outside inputs are the injected gateway (the clock and ``lstat``) and the
documents ``readdocs`` returns; the model reads nothing itself.

Every string that came from the store reaches a caller only through ``one_line`` (once) and only
as plain text, never markup: the front end wraps it in a text object.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta, tzinfo

from . import derive

_DAY = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_WEEK = re.compile(r"(\d{4})-W(\d{2})")
_MONTH = re.compile(r"(\d{4})-(\d{2})")
_SEARCH = 4 * 24 * 4  # slots looked at around a wall-clock boundary: far more than any zone shifts


def _local_span(key: str, unit: str) -> tuple[date, date]:
    """The first local date of the bucket and of the next one (calendar arithmetic only)."""
    try:
        if unit == "day" and (m := _DAY.fullmatch(key)):
            first = date(int(m[1]), int(m[2]), int(m[3]))
            return first, first + timedelta(days=1)
        if unit == "week" and (m := _WEEK.fullmatch(key)):
            first = date.fromisocalendar(int(m[1]), int(m[2]), 1)
            return first, first + timedelta(days=7)
        if unit == "month" and (m := _MONTH.fullmatch(key)):
            first = date(int(m[1]), int(m[2]), 1)
            following = date(first.year + (first.month == 12), first.month % 12 + 1, 1)
            return first, following
    except (ValueError, OverflowError):
        pass
    raise ValueError(f"not a {unit} bucket")


def _slot_of(moment: datetime) -> int:
    return int(moment.timestamp()) // derive.SLOT_SECONDS


def bucket_window(key: str, unit: derive.Unit, zone: tzinfo) -> tuple[datetime, datetime]:
    """The UTC window ``[start, end)`` of a ``day`` (``2026-11-20``), ISO ``week`` (``2026-W47``)
    or ``month`` (``2026-11``) key in ``zone``. The wall-clock boundaries are the local midnights
    of the bucket and of the next one; the result is then settled on the 15-minute slots, so
    ``start`` is the first slot whose ``derive.bucket_key`` is ``key`` and ``end`` the first slot
    after it whose key differs. That holds across a DST change, a midnight that does not exist and
    a 30- or 45-minute zone, where ``start + 86,400 s`` would not. ``ValueError`` for a key that is
    not a bucket of that unit."""
    first, following = _local_span(key, unit)

    def candidate(day: date) -> int:
        try:
            return _slot_of(datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(UTC))
        except (ValueError, OverflowError, OSError):
            raise ValueError(f"not a {unit} bucket") from None

    def inside(slot: int) -> bool:
        return derive.bucket_key(slot, unit, zone) == key

    start = candidate(first)
    for _ in range(_SEARCH):
        if not inside(start - 1):
            break
        start -= 1
    for _ in range(_SEARCH):
        if inside(start):
            break
        start += 1
    if not inside(start) or inside(start - 1):
        raise ValueError(f"not a {unit} bucket")
    end = max(candidate(following), start + 1)
    for _ in range(_SEARCH):
        if inside(end - 1) or end - 1 <= start:
            break
        end -= 1
    for _ in range(_SEARCH):
        if not inside(end):
            break
        end += 1
    if inside(end) or not inside(end - 1):
        raise ValueError(f"not a {unit} bucket")
    return derive.slot_start(start), derive.slot_start(end)
