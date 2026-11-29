"""The query side of the roll-up (#45, PR 1): every output is the same before and after the events
of a session are replaced by 15-minute totals, for every ``usage`` dimension and ``--tz``, in
``sessions``, ``show`` and ``export``. Tests insert the rollup rows directly (``rolluphelp``)."""

from __future__ import annotations

import itertools
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from session_audit import derive
from session_audit.cli import main
from session_audit.store import open_store

from .ingesthelp import TickGateway, connect, state_dir_of
from .rolluphelp import BASE_SLOT, SESSIONS, SLOT_MS, build_store, roll_up, rolled_ids
from .schemas import validate
from .storehelp import ClockedGateway
from .test_sessions_show import add_run

ZONES = (
    "UTC",
    "Asia/Kolkata",
    "Asia/Kathmandu",
    "Australia/Eucla",
    "Pacific/Chatham",
    "Australia/Lord_Howe",
    "America/St_Johns",
    "America/New_York",
    "Europe/London",
)
DIMENSIONS = (
    "day",
    "week",
    "month",
    "model",
    "tool",
    "kind",
    "session",
    "project",
    "entrypoint",
    "label=k",
)


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> TickGateway:
    gateway = TickGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    # the fake clock is far behind the files' ctime, so every immutable open would sleep through
    # the settle margin (about 0.4 s per command); nothing here races a writer
    monkeypatch.setattr(gateway, "sleep", lambda seconds: None)
    return gateway


class Result:
    def __init__(self, code: int, out: str, err: str) -> None:
        self.code, self.out, self.err = code, out, err

    @property
    def doc(self) -> Any:
        return json.loads(self.out)

    @property
    def lines(self) -> list[Any]:
        return [json.loads(x) for x in self.out.splitlines()]


def run(capsys: pytest.CaptureFixture[str], gw: ClockedGateway, *argv: str) -> Result:
    capsys.readouterr()
    code = main([*argv], gateway=gw, stdin_is_tty=False)
    captured = capsys.readouterr()
    return Result(code, captured.out, captured.err)


def strip_flag(value: Any) -> Any:
    """The output with ``rolled_up`` removed from every ``flags`` list: the one difference."""
    if isinstance(value, dict):
        return {
            k: ([f for f in v if f != "rolled_up"] if k == "flags" else strip_flag(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [strip_flag(v) for v in value]
    return value


def usage(
    capsys: pytest.CaptureFixture[str],
    gw: ClockedGateway,
    by: str,
    *extra: str,
    check: bool = True,
) -> Result:
    result = run(capsys, gw, "usage", "--json", "--by", by, "--limit", "1000", *extra)
    assert result.code == 0, result.err
    if check:  # schema validation is the slow part: the matrix checks only some outputs
        validate(result.doc, "session-audit/cli/usage.json")
    return result


def seed_harness(home: Path) -> None:
    add_run(home, "c1", [SESSIONS[0], SESSIONS[2]], labels=["k=one"], kind="audit")
    add_run(home, "c2", [SESSIONS[1]], labels=["k=two", "k=three"], kind="build")


def collect(
    capsys: pytest.CaptureFixture[str],
    gw: TickGateway,
    monkeypatch: pytest.MonkeyPatch,
    *,
    pairs: bool = True,
) -> dict[str, Any]:
    """Every output the roll-up must keep: usage under the zones, sessions, show, export. With
    ``pairs`` every pair of dimensions is asked under UTC as well as every single one."""
    out: dict[str, Any] = {}
    every = itertools.combinations(DIMENSIONS, 2) if pairs else ()
    for dims in (*DIMENSIONS, *(",".join(p) for p in every)):
        out[f"usage {dims} UTC"] = usage(capsys, gw, dims, "--tz", "UTC", check=False).doc
    for zone in ZONES[1:]:
        for dims in ("day", "week", "month", "day,model", "week,tool", "month,session"):
            out[f"usage {dims} {zone}"] = usage(capsys, gw, dims, "--tz", zone, check=False).doc
    sessions = run(capsys, gw, "sessions", "--json", "--limit", "100")
    assert sessions.code == 0, sessions.err
    out["sessions"] = sessions.doc
    for sid in SESSIONS:
        shown = run(capsys, gw, "show", sid, "--json")
        assert shown.code == 0, shown.err
        out[f"show {sid}"] = shown.doc
    for zone in ("UTC", "Asia/Kathmandu", "America/St_Johns"):
        monkeypatch.setattr(gw, "machine_time_zone", lambda env, z=zone: z)
        out[f"export usage {zone}"] = run(capsys, gw, "export", "usage").lines
        since = run(capsys, gw, "export", "usage", "--since", "2026-11-20")
        assert since.code == 0, since.err
        out[f"export usage since {zone}"] = since.lines
        out[f"show {SESSIONS[0]} {zone}"] = run(capsys, gw, "show", SESSIONS[0], "--json").doc
    out["export sessions"] = run(capsys, gw, "export", "sessions").lines
    monkeypatch.setattr(gw, "machine_time_zone", lambda env: "UTC")
    return out


@pytest.mark.parametrize(
    ("seed", "batch", "skip_every"),
    [(1, 10_000, 0), (2, 1, 3), (3, 7, 0), (4, 2, 5)],
    ids=["whole-session", "batch-1-keep-some", "batch-7", "batch-2-keep-some"],
)
def test_every_output_is_equal_before_and_after_a_rollup(
    seed: int,
    batch: int,
    skip_every: int,
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _private_environment: Path,
) -> None:
    home = _private_environment
    build_store(home, seed)
    seed_harness(home)
    before = collect(capsys, gw, monkeypatch)
    rolled = SESSIONS[:3]  # the last session keeps its events: a store mixes both
    rows = roll_up(home, rolled, batch=batch, skip_every=skip_every)
    assert rows > 0
    after = collect(capsys, gw, monkeypatch)
    assert set(before) == set(after)
    for name in before:
        assert strip_flag(after[name]) == strip_flag(before[name]), name
    conn = sqlite3.connect(state_dir_of(home) / "state.db")
    try:
        events = conn.execute("SELECT COUNT(*) FROM events WHERE session_id = ?", (SESSIONS[0],))
        assert events.fetchone()[0] > 0 or skip_every == 0
        assert conn.execute("SELECT COUNT(*) FROM rollups").fetchone()[0] == rows
    finally:
        conn.close()


def test_the_rolled_up_flag_marks_exactly_the_sessions_with_rows(
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    home = _private_environment
    build_store(home, 5)
    roll_up(home, SESSIONS[:2])
    listing = run(capsys, gw, "sessions", "--json", "--limit", "100")
    validate(listing.doc, "session-audit/cli/sessions.json")
    flags = {s["session_id"]: s["flags"] for s in listing.doc["sessions"]}
    assert {sid for sid, f in flags.items() if "rolled_up" in f} == set(SESSIONS[:2])
    shown = run(capsys, gw, "show", SESSIONS[0], "--json")
    validate(shown.doc, "session-audit/cli/show.json")
    assert "rolled_up" in shown.doc["session"]["flags"]
    by_session = {r["key"][0]: r["flags"] for r in usage(capsys, gw, "session").doc["rows"]}
    assert {sid for sid, f in by_session.items() if "rolled_up" in f} == set(SESSIONS[:2])
    totals = usage(capsys, gw, "kind").doc["totals"]
    assert "rolled_up" in totals["flags"]
    assert derive.FLAGS[-1] == "rolled_up"  # the schema enum and the code agree (below)


def test_the_flag_enum_in_the_schema_is_the_flag_tuple_of_the_code() -> None:
    defs = json.loads(Path("schemas/defs.json").read_text(encoding="utf-8"))
    assert tuple(defs["$defs"]["flag"]["enum"]) == derive.FLAGS


# --- the window -----------------------------------------------------------------------------------


def moment(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def window_oracle(
    conn: sqlite3.Connection, rolled: set[int], since: int | None, until: int | None
) -> tuple[int, int]:
    """``(output tokens, tool calls)`` of every counted event in ``[since, until)`` where each
    event of a rolled bucket that has a bound strictly inside it moves to its slot start."""
    rows = conn.execute(
        "SELECT e.id, e.session_id, e.file_id, e.agent_id, e.slot, e.kind, e.ts, e.output_tokens, "
        "COALESCE(e.model, (SELECT c.model FROM events c WHERE c.key = e.ref "
        "ORDER BY c.counted DESC, c.id LIMIT 1)), "
        "COALESCE(e.tool, (SELECT c.tool FROM events c WHERE c.key = e.ref "
        "ORDER BY c.counted DESC, c.id LIMIT 1)) FROM events e WHERE e.counted = 1"
    ).fetchall()
    low, high = (since, until)
    buckets: dict[tuple[object, ...], list[int]] = {}
    for eid, sid, fid, agent, slot, kind, ts, _out, model, tool in rows:
        if eid in rolled and ts is not None:
            buckets.setdefault((sid, fid, agent, slot, kind, model, tool), []).append(ts)
    tokens = calls = 0
    for eid, sid, fid, agent, slot, kind, ts, out, model, tool in rows:
        if ts is None:
            continue  # a null ts never matches a time filter
        if eid in rolled:
            first, last = (
                min(buckets[(sid, fid, agent, slot, kind, model, tool)]),
                max(buckets[(sid, fid, agent, slot, kind, model, tool)]),
            )
            straddles = any(b is not None and first < b <= last for b in (low, high))
            if straddles:
                ts = slot * SLOT_MS
        if (low is None or ts >= low) and (high is None or ts < high):
            tokens += out
            calls += kind == "tool_call"
    return tokens, calls


@pytest.mark.parametrize("seed", [11, 12, 13])
def test_a_window_counts_rolled_events_by_slot_start_as_the_oracle_says(
    seed: int,
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    import random

    home = _private_environment
    build_store(home, seed)
    conn = sqlite3.connect(state_dir_of(home) / "state.db")
    try:
        rolled = {i for sid in SESSIONS[:3] for i in rolled_ids(conn, sid)}
        rng = random.Random(seed)
        windows: list[tuple[int | None, int | None]] = []
        for _ in range(8):
            low = (
                BASE_SLOT + rng.randrange(2880 if rng.random() < 0.3 else 4)
            ) * SLOT_MS + rng.randrange(900) * 1000
            high = low + rng.randrange(1, 700) * SLOT_MS + rng.randrange(900) * 1000
            windows += [(low, high), (low, None), (None, high)]
        expected = [window_oracle(conn, rolled, *w) for w in windows]
        exact_before = [window_oracle(conn, set(), *w) for w in windows]
    finally:
        conn.close()
    roll_up(home, SESSIONS[:3], mark_session=False)
    saw_rounding = saw_difference = False
    for (low, high), (tokens, calls), exact in zip(windows, expected, exact_before, strict=True):
        extra = []
        if low is not None:
            extra += ["--since", moment(low)]
        if high is not None:
            extra += ["--until", moment(high)]
        result = usage(capsys, gw, "kind", *extra)
        totals = result.doc["totals"]
        assert (totals["tokens"]["output"] if totals["tokens"] else 0, totals["tool_calls"]) == (
            tokens,
            calls,
        ), (low, high)
        by_model = usage(capsys, gw, "model", *extra)  # the other dimensions: same window rule
        by_tool = usage(capsys, gw, "tool", *extra)
        assert by_model.doc["totals"] == totals, (low, high)
        assert by_model.doc["window_rounded"] == result.doc["window_rounded"], (low, high)
        assert by_tool.doc["window_rounded"] == result.doc["window_rounded"], (low, high)
        assert sum(r["tool_calls"] for r in by_tool.doc["rows"]) == calls, (low, high)
        saw_rounding |= result.doc["window_rounded"]
        saw_difference |= (tokens, calls) != exact
        if not result.doc["window_rounded"]:
            assert (tokens, calls) == exact  # no bound inside a bucket: exact
    assert saw_rounding and saw_difference  # the corpus does exercise both rules


def seed_tiny(home: Path) -> int:
    """One session with three hand-made buckets and no events; the first slot's start (ms)."""
    directory = state_dir_of(home)
    directory.parent.mkdir(parents=True, exist_ok=True)
    store = open_store(ClockedGateway(), str(directory))
    start = (BASE_SLOT + 10) * SLOT_MS
    conn = store.conn
    conn.execute(
        "INSERT INTO files (id, path, dev, inode, rules_version) VALUES (1, x'01', 1, 1, 1)"
    )
    conn.execute(
        "INSERT INTO sessions (session_id, project_dir, main_file_id, first_ingest_at, "
        "last_ingest_at) VALUES (?, 'p', 1, 1, 2)",
        (SESSIONS[0],),
    )
    insert = (
        "INSERT INTO rollups (file_id, session_id, slot, kind, model, timed, events, "
        "output_tokens, min_ts, max_ts, rolled_at) "
        "VALUES (1, ?, ?, 'message', 'm', ?, ?, ?, ?, ?, 3)"
    )
    # A: slot 10, three events between +60 s and +600 s; B: slot 11, two events (+10 s, +20 s);
    # C: no timestamps (never matches a window)
    conn.execute(insert, (SESSIONS[0], BASE_SLOT + 10, 1, 3, 30, start + 60_000, start + 600_000))
    conn.execute(
        insert,
        (SESSIONS[0], BASE_SLOT + 11, 1, 2, 20, start + SLOT_MS + 10_000, start + SLOT_MS + 20_000),
    )
    conn.execute(insert, (SESSIONS[0], None, 0, 4, 40, None, None))
    store.close()
    return start


@pytest.mark.parametrize(
    ("since", "until", "output", "rounded"),
    [
        (None, None, 90, False),  # no window: every bucket, with the untimed one
        (0, None, 50, False),  # a bound before every ts: the untimed bucket never matches
        (60_000, None, 50, False),  # on A's first event: A is inside
        (61_000, None, 20, True),  # inside A: A moves to its slot start, before the bound
        (600_000, None, 20, True),  # on A's last event: still straddles (first < S <= last)
        (601_000, None, 20, False),  # after A: A is outside, nothing straddles
        (None, 60_000, 0, False),  # until at A's first event: A is after the bound
        (None, 61_000, 30, True),  # inside A: A counts at its slot start, before the bound
        (None, 600_000, 30, True),  # until on A's last event: it is excluded, A straddles
        (None, 601_000, 30, False),  # A is wholly inside
        (900_000, None, 20, False),  # on B's slot start; A ends before it
        (None, 910_000, 30, False),  # until on B's first event: B is after the bound
        (61_000, 915_000, 20, True),  # A and B both straddle: A before S, B at its slot start
    ],
)
def test_the_window_rule_by_hand(
    since: int | None,
    until: int | None,
    output: int,
    rounded: bool,
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    start = seed_tiny(_private_environment)
    extra: list[str] = []
    if since is not None:
        extra += ["--since", moment(start + since)]
    if until is not None:
        extra += ["--until", moment(start + until)]
    result = usage(capsys, gw, "kind", *extra)
    assert result.doc["totals"]["tokens"]["output"] == output
    assert result.doc["window_rounded"] is rounded
    by_model = usage(capsys, gw, "model", *extra)
    assert by_model.doc["totals"]["tokens"]["output"] == output
    assert sum(r["tokens"]["output"] for r in by_model.doc["rows"]) == output
    assert by_model.doc["window_rounded"] is rounded
    by_tool = usage(capsys, gw, "tool", *extra)  # no bucket here has a tool: no row
    assert by_tool.doc["rows"] == [] and by_tool.doc["window_rounded"] is rounded
    assert ("windowed by 15-minute slot" in result.err) is rounded
    if rounded:
        quiet = run(capsys, gw, "usage", "--json", "--by", "kind", *extra, "--quiet")
        assert quiet.err == ""


def test_a_bucket_at_the_exclusive_until_bound_is_outside(
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    home = _private_environment
    start = seed_tiny(home)
    bound = start + 20 * SLOT_MS + 5_000
    conn = connect(home)
    try:  # D: two events, both exactly at the bound (a bucket with min_ts = max_ts = U)
        conn.execute(
            "INSERT INTO rollups (file_id, session_id, slot, kind, model, timed, events, "
            "output_tokens, min_ts, max_ts, rolled_at) "
            "VALUES (1, ?, ?, 'message', 'm', 1, 2, 7, ?, ?, 3)",
            (SESSIONS[0], BASE_SLOT + 20, bound, bound),
        )
        conn.commit()
    finally:
        conn.close()
    inside = usage(capsys, gw, "kind", "--until", moment(bound + 1_000))
    assert inside.doc["totals"]["tokens"]["output"] == 57  # 50 + 7: D is inside a later bound
    result = usage(capsys, gw, "kind", "--until", moment(bound))
    # D is outside; the untimed bucket never matches
    assert result.doc["totals"]["tokens"]["output"] == 50
    both = usage(capsys, gw, "kind", "--since", moment(start), "--until", moment(bound))
    assert both.doc["totals"]["tokens"]["output"] == 50


# --- buckets that sit beside events, and nulls ---------------------------------------------------


def hand_store(home: Path, buckets: list[dict[str, Any]], events: list[dict[str, Any]]) -> None:
    """A store of hand-made rows. Each row names its session by index ``s`` (file ``s + 1``);
    an event row takes ``seconds_ms`` as milliseconds like a bucket (stored as seconds)."""
    directory = state_dir_of(home)
    directory.parent.mkdir(parents=True, exist_ok=True)
    store = open_store(ClockedGateway(), str(directory))
    conn = store.conn
    for n in sorted({r["s"] for r in (*buckets, *events)}):
        conn.execute(
            "INSERT INTO files (id, path, dev, inode, rules_version) VALUES (?, ?, 1, ?, 1)",
            (n + 1, f"/h/{n}".encode(), n + 1),
        )
        conn.execute(
            "INSERT INTO sessions (session_id, project_dir, main_file_id, first_ingest_at, "
            "last_ingest_at) VALUES (?, 'p', ?, 1, 2)",
            (SESSIONS[n], n + 1),
        )
    for bucket in buckets:
        row = {"timed": 0 if bucket.get("min_ts") is None else 1, "rolled_at": 3, **bucket}
        row.update(file_id=row["s"] + 1, session_id=SESSIONS[row.pop("s")])
        conn.execute(
            f"INSERT INTO rollups ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
            list(row.values()),
        )
    for number, event in enumerate(events):
        insert_event(conn, number, event)
    store.close()


def insert_event(conn: sqlite3.Connection, number: int, event: dict[str, Any]) -> None:
    row = {"counted": 1, "key": f"{number + 1:016x}", "line_offset": number + 1, **event}
    row.update(file_id=row["s"] + 1, session_id=SESSIONS[row.pop("s")])
    millis = row.pop("seconds_ms", None)
    if millis is not None:
        row["seconds"] = millis / 1000
    row.pop("events", None)
    conn.execute(
        f"INSERT INTO events ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        list(row.values()),
    )


def unroll(home: Path) -> None:
    """Replace every bucket by the events it stands for (the oracle of the same store)."""
    conn = connect(home)
    try:
        counter = 10_000
        columns = "slot, kind, model, tool, input_tokens, output_tokens, cache_read_tokens, " + (
            "cache_write_5m_tokens, cache_write_1h_tokens, seconds_ms, min_ts, max_ts, events"
        )
        names = columns.split(", ")
        for raw in conn.execute(f"SELECT {columns}, file_id FROM rollups ORDER BY id").fetchall():
            row = dict(zip(names, raw, strict=False))
            file_index = raw[-1] - 1
            for i in range(row["events"]):
                counter += 1
                first = i == 0
                event = {
                    "s": file_index,
                    "slot": row["slot"],
                    "kind": row["kind"],
                    "model": row["model"],
                    "tool": row["tool"],
                    "ts": None if row["min_ts"] is None else row["min_ts" if first else "max_ts"],
                }
                for column in names[4:9]:
                    event[column] = row[column] if first else 0
                if first:
                    event["seconds_ms"] = row["seconds_ms"]
                insert_event(conn, counter, event)
        conn.execute("DELETE FROM rollups")
        conn.commit()
    finally:
        conn.close()


def hand_outputs(capsys: pytest.CaptureFixture[str], gw: TickGateway) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for by in ("day", "model", "tool", "kind", "session", "day,model", "week,tool"):
        out[f"usage {by}"] = usage(capsys, gw, by, "--tz", "UTC").doc
    listing = run(capsys, gw, "sessions", "--json", "--limit", "100")
    assert listing.code == 0, listing.err
    out["sessions"] = listing.doc
    for sid in SESSIONS:
        shown = run(capsys, gw, "show", sid, "--json")
        if shown.code == 0:
            out[f"show {sid}"] = shown.doc
    out["export usage"] = run(capsys, gw, "export", "usage").lines
    out["export sessions"] = run(capsys, gw, "export", "sessions").lines
    return out


def same_before_and_after_unrolling(
    home: Path, capsys: pytest.CaptureFixture[str], gw: TickGateway
) -> dict[str, Any]:
    """The outputs of the store as written, then of the same store with its buckets as events
    (equal but for the flag); returns the first."""
    before = hand_outputs(capsys, gw)
    unroll(home)
    after = hand_outputs(capsys, gw)
    assert set(before) == set(after)
    for name in before:
        assert strip_flag(before[name]) == strip_flag(after[name]), name
    return before


SLOT = BASE_SLOT + 5
TS = SLOT * SLOT_MS + 1_000


def test_a_kept_event_and_an_equal_bucket_are_both_counted(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    """Per session, slot, agent, model and kind, one kept event and one rolled bucket with the same
    values: the arms of every ``UNION ALL`` yield equal rows, and none may be folded into one."""
    specs: list[dict[str, Any]] = [
        {"kind": "message", "model": "m1", "input_tokens": 10, "output_tokens": 20,
         "cache_read_tokens": 30, "cache_write_5m_tokens": 40, "cache_write_1h_tokens": 50},
        {"kind": "tool_call", "model": "m1", "tool": "Bash"},
        {"kind": "tool_error"},
        {"kind": "denial"},
        {"kind": "interruption"},
        {"kind": "compaction"},
        {"kind": "turn", "seconds_ms": 2500},
    ]  # fmt: skip
    events = [{"s": 0, "slot": SLOT, "ts": TS, **spec} for spec in specs]
    buckets = []
    for spec in specs:
        bucket = {"s": 0, "slot": SLOT, "events": 1, "min_ts": TS, "max_ts": TS, **spec}
        buckets.append(bucket)
    hand_store(_private_environment, buckets, events)
    before = same_before_and_after_unrolling(_private_environment, capsys, gw)
    lines = before["export usage"]
    for field in ("interruptions", "tool_calls", "tool_errors", "denials"):
        assert sum(x[field] for x in lines) == 2, field
    assert sum(x["tokens"]["output"] for x in lines) == 40
    assert sum(x["active_seconds"] or 0 for x in lines) == 5.0
    session = before["sessions"]["sessions"][0]
    assert session["interruptions"] == 2 and session["compactions"] == 2
    by_model = {r["key"][0]: r for r in before["usage model"]["rows"]}
    assert by_model["m1"]["tokens"]["input"] == 20


def test_turns_without_seconds_keep_active_seconds_null_through_a_rollup(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    """A rolled session whose turns all have no ``seconds`` stays null (not 0); a mixed one sums
    the turns that have it."""
    buckets = [
        {"s": 0, "slot": SLOT, "kind": "turn", "events": 2, "min_ts": TS, "max_ts": TS + 500},
        {"s": 1, "slot": SLOT, "kind": "turn", "events": 2, "min_ts": TS, "max_ts": TS + 500},
        {"s": 1, "slot": SLOT + 1, "kind": "turn", "events": 1, "seconds_ms": 4000,
         "min_ts": TS + SLOT_MS, "max_ts": TS + SLOT_MS},
    ]  # fmt: skip
    hand_store(_private_environment, buckets, [])
    before = same_before_and_after_unrolling(_private_environment, capsys, gw)
    lines = {x["session_id"]: x["active_seconds"] for x in before["export usage"]}
    assert lines == {SESSIONS[0]: None, SESSIONS[1]: 4.0}  # a turn with no seconds adds nothing
    rows = {r["key"][0]: r["active_seconds"] for r in before["usage session"]["rows"]}
    assert rows == {SESSIONS[0]: 0.0, SESSIONS[1]: 4.0}  # the usage row has the turns, not null


def test_the_no_timestamps_flag_follows_the_untimed_buckets(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    buckets = [
        {"s": 0, "slot": SLOT, "kind": "message", "model": "m", "events": 2,
         "min_ts": TS, "max_ts": TS + 5},
        {"s": 1, "slot": None, "kind": "message", "model": "m", "events": 2},
    ]  # fmt: skip
    hand_store(_private_environment, buckets, [])
    before = same_before_and_after_unrolling(_private_environment, capsys, gw)
    flags = {s["session_id"]: s["flags"] for s in before["sessions"]["sessions"]}
    assert "no_timestamps" not in flags[SESSIONS[0]]
    assert "no_timestamps" in flags[SESSIONS[1]]
