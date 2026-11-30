"""``browsemodel.bucket_window`` (#41, PR 2): the UTC bounds of a ``day``/``week``/``month`` bucket
key, found by wall-clock arithmetic in the zone and checked against ``derive.bucket_key``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from session_audit import browsemodel, derive

UTC_ZONE = ZoneInfo("UTC")


def utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)


@pytest.mark.parametrize(
    ("zone", "key", "unit", "start", "end"),
    [
        ("UTC", "2026-11-20", "day", utc(2026, 11, 20), utc(2026, 11, 21)),
        ("UTC", "2026-11", "month", utc(2026, 11, 1), utc(2026, 12, 1)),
        ("UTC", "2026-12", "month", utc(2026, 12, 1), utc(2027, 1, 1)),
        ("UTC", "2026-W47", "week", utc(2026, 11, 16), utc(2026, 11, 23)),
        ("UTC", "2026-W53", "week", utc(2026, 12, 28), utc(2027, 1, 4)),
        ("UTC", "2027-W01", "week", utc(2027, 1, 4), utc(2027, 1, 11)),
        ("Asia/Kolkata", "2026-11-20", "day", utc(2026, 11, 19, 18, 30), utc(2026, 11, 20, 18, 30)),
        (
            "Asia/Kathmandu",
            "2026-11-20",
            "day",
            utc(2026, 11, 19, 18, 15),
            utc(2026, 11, 20, 18, 15),
        ),
        (
            "America/St_Johns",
            "2026-11-20",
            "day",
            utc(2026, 11, 20, 3, 30),
            utc(2026, 11, 21, 3, 30),
        ),
        # the US fall-back day is 25 hours, the spring-forward day 23: never start + 86,400 s
        ("America/New_York", "2026-11-01", "day", utc(2026, 11, 1, 4), utc(2026, 11, 2, 5)),
        ("America/New_York", "2026-03-08", "day", utc(2026, 3, 8, 5), utc(2026, 3, 9, 4)),
        ("America/New_York", "2026-11", "month", utc(2026, 11, 1, 4), utc(2026, 12, 1, 5)),
        # a midnight that does not exist (Sao Paulo 2018-11-04: 00:00 became 01:00): the day
        # starts at the first slot of the key
        ("America/Sao_Paulo", "2018-11-04", "day", utc(2018, 11, 4, 3), utc(2018, 11, 5, 2)),
        # Lord Howe: a 30-minute DST step
        (
            "Australia/Lord_Howe",
            "2026-10-04",
            "day",
            utc(2026, 10, 3, 13, 30),
            utc(2026, 10, 4, 13),
        ),
    ],
)
def test_bucket_bounds(zone: str, key: str, unit: str, start: datetime, end: datetime) -> None:
    assert browsemodel.bucket_window(key, unit, ZoneInfo(zone)) == (start, end)  # type: ignore[arg-type]


@pytest.mark.parametrize("zone", ["UTC", "Asia/Kathmandu", "America/St_Johns", "America/New_York"])
@pytest.mark.parametrize("unit", ["day", "week", "month"])
def test_bounds_are_the_first_slots_of_the_key_and_the_first_slot_after_it(
    zone: str, unit: str
) -> None:
    tz = ZoneInfo(zone)
    probe = datetime(2026, 11, 1, 12, tzinfo=UTC)
    slot = int(probe.timestamp()) // derive.SLOT_SECONDS
    key = derive.bucket_key(slot, unit, tz)  # type: ignore[arg-type]
    assert key is not None
    start, end = browsemodel.bucket_window(key, unit, tz)  # type: ignore[arg-type]
    seconds = derive.SLOT_SECONDS
    assert start.timestamp() % seconds == 0 and end.timestamp() % seconds == 0
    first, after = int(start.timestamp()) // seconds, int(end.timestamp()) // seconds
    assert derive.bucket_key(first, unit, tz) == key  # type: ignore[arg-type]
    assert derive.bucket_key(first - 1, unit, tz) != key  # type: ignore[arg-type]
    assert derive.bucket_key(after - 1, unit, tz) == key  # type: ignore[arg-type]
    assert derive.bucket_key(after, unit, tz) != key  # type: ignore[arg-type]
    assert start <= probe < end


def test_a_spring_forward_day_is_not_86400_seconds() -> None:
    start, end = browsemodel.bucket_window("2026-03-08", "day", ZoneInfo("America/New_York"))
    assert end - start == timedelta(hours=23)


@pytest.mark.parametrize(
    ("key", "unit"),
    [
        ("2026-13", "month"),
        ("2026-02-30", "day"),
        ("2026-W54", "week"),
        ("nope", "day"),
        ("2026-11-20", "week"),
        ("2026-11-20", "year"),
        ("", "day"),
        ("0000-01-01", "day"),
    ],
)
def test_a_key_that_is_not_a_bucket_is_refused(key: str, unit: str) -> None:
    with pytest.raises(ValueError, match="bucket"):
        browsemodel.bucket_window(key, unit, UTC_ZONE)  # type: ignore[arg-type]


@pytest.mark.parametrize("key", ["2010-11-06", "2010-11-07"])
def test_a_bucket_split_by_a_clock_change_is_refused(key: str) -> None:
    # St. John's 2010-11-07: 00:01 daylight time became 23:01 of the 6th, so a slot of the 7th
    # sits between two slots of the 6th and neither day is one run of slots
    with pytest.raises(ValueError, match="bucket"):
        browsemodel.bucket_window(key, "day", ZoneInfo("America/St_Johns"))
