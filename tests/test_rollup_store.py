"""The store side of the roll-up (#45, PR 1): migration 4500, reads of a store that has not taken
it, the read rules, prune of rolled-up rows, the digest skip and the zone property."""

from __future__ import annotations

import itertools
import json
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, available_timezones

import pytest

from session_audit import aggregate, derive, retention
from session_audit.config import Settings
from session_audit.migrations import MIGRATIONS
from session_audit.migrations.m800_initial_schema import MIGRATION as M800
from session_audit.migrations.m4500_rollups import MIGRATION as M4500
from session_audit.retention import Report, epoch_ms
from session_audit.store import has_rollups, inspect_store, open_store, read_consistent

from .digesthelp import build, prompt, write
from .eventhelp import SESSION_A, SESSION_B, Env, make_env, message
from .ingesthelp import S1, S2, Corpus, TickGateway, connect, state_dir_of
from .rolluphelp import BASE_SLOT, SESSIONS, SLOT_MS, build_store, roll_session, roll_up
from .storehelp import ClockedGateway, ledger, state_path
from .test_rollup_query import collect, run, seed_harness, strip_flag, usage

DAY = timedelta(days=1)


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> TickGateway:
    gateway = TickGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    # the fake clock is far behind the files' ctime, so every immutable open would sleep through
    # the settle margin (about 0.4 s per command); nothing here races a writer
    monkeypatch.setattr(gateway, "sleep", lambda seconds: None)
    return gateway


# --- migration 4500 -------------------------------------------------------------------------------


def test_the_number_is_the_issue_times_100_and_the_registry_lists_it() -> None:
    assert M4500.number == 4500
    assert M4500 in MIGRATIONS
    assert [m.number for m in MIGRATIONS] == sorted(m.number for m in MIGRATIONS)


REGISTRY = [m.number for m in MIGRATIONS]


def test_a_fresh_store_records_every_migration_of_the_registry(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    open_store(ClockedGateway(), directory).close()
    assert ledger(directory) == REGISTRY and 800 in REGISTRY and 4500 in REGISTRY


def test_a_store_at_800_takes_4500_once_and_keeps_its_rows(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    gateway = ClockedGateway()
    old = open_store(gateway, directory, migrations=(M800,))
    old.conn.execute(
        "INSERT INTO files (id, path, dev, inode) VALUES (1, x'01', 1, 1)",
    )
    old.conn.execute(
        "INSERT INTO sessions (session_id, project_dir, main_file_id, first_ingest_at, "
        "last_ingest_at) VALUES ('s', 'p', 1, 1, 2)"
    )
    assert not has_rollups(old.conn)
    old.close()
    assert ledger(directory) == [800]
    gateway.clock.advance(60)
    new = open_store(gateway, directory)
    try:
        assert has_rollups(new.conn)
        assert new.conn.execute("SELECT gone_seq FROM files").fetchall() == [(None,)]
        assert new.conn.execute("SELECT rolled_at FROM sessions").fetchall() == [(None,)]
        applied = new.conn.execute("SELECT applied_at FROM schema_migrations ORDER BY 1").fetchall()
    finally:
        new.close()
    again = open_store(ClockedGateway(), directory)  # a second open applies nothing
    try:
        assert (
            again.conn.execute("SELECT applied_at FROM schema_migrations ORDER BY 1").fetchall()
            == applied
        )
        count = again.conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        assert count == len(REGISTRY)
    finally:
        again.close()
    assert ledger(directory) == REGISTRY


def test_a_read_only_inspection_leaves_a_store_at_800_pending(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    open_store(ClockedGateway(), directory, migrations=(M800,)).close()
    assert inspect_store(ClockedGateway(), directory).state == "pending"
    assert ledger(directory) == [800]


def test_the_migration_is_additive_only() -> None:
    for statement in M4500.statements:
        assert (
            statement.lstrip().upper().startswith(("CREATE TABLE", "CREATE INDEX", "ALTER TABLE"))
        )


@pytest.fixture
def store_conn(tmp_path: Path):  # noqa: ANN201
    store = open_store(ClockedGateway(), state_path(tmp_path))
    yield store.conn
    store.close()


def test_the_events_ref_index_is_partial_and_serves_a_ref_lookup(
    store_conn: sqlite3.Connection,
) -> None:
    sql = store_conn.execute("SELECT sql FROM sqlite_master WHERE name = 'events_ref'").fetchone()[
        0
    ]
    assert "WHERE ref IS NOT NULL" in sql
    plan = " ".join(
        r[3]
        for r in store_conn.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM events WHERE ref = ? LIMIT 9", ("k" * 16,)
        )
    )
    assert "events_ref" in plan


def test_the_rollup_statements_use_the_session_index(store_conn: sqlite3.Connection) -> None:
    marks = "?,?"
    statements = [
        (derive.ROLLUP_COUNTS_SQL.format(marks=marks), ("a", "b")),
        (derive.ROLLUP_TOKENS_SQL.format(marks=marks), ("a", "b")),
        (derive.ROLLED_SQL.format(marks=marks), ("a", "b")),
        (
            aggregate.rollup_usage_sql(model="dimension", tool=True, marks=2, window=True),
            ("a", "b", *[0] * 6),
        ),
        ("SELECT * FROM rollups e WHERE e.session_id = ?", ("a",)),
    ]
    for sql, params in statements:
        plan = " ".join(r[3] for r in store_conn.execute("EXPLAIN QUERY PLAN " + sql, params))
        assert "rollups_session_file" in plan, sql


def insert_rollup(conn: sqlite3.Connection, **over: object) -> None:
    row: dict[str, object] = {
        "file_id": 1,
        "session_id": "s",
        "kind": "message",
        "timed": 0,
        "events": 1,
        "rolled_at": 0,
    }
    row.update(over)
    conn.execute(
        f"INSERT INTO rollups ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        list(row.values()),
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"kind": "hello"},
        {"timed": 2},
        {"events": 0},
        {"input_tokens": -1},
        {"seconds_ms": -1},
        {"timed": 1},  # a timed bucket needs both bounds
        {"timed": 1, "min_ts": 5, "max_ts": 4},
        {"timed": 0, "min_ts": 1, "max_ts": 1},  # an untimed bucket has none
        {"session_id": "x" * 129},
        {"model": "x" * 129},
        {"tool": "x" * 129},
        {"agent_id": "x" * 129},
    ],
)
def test_the_table_refuses_a_row_the_design_forbids(
    store_conn: sqlite3.Connection, bad: dict[str, object]
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        insert_rollup(store_conn, **bad)


def test_the_table_takes_two_rows_with_one_key(store_conn: sqlite3.Connection) -> None:
    insert_rollup(store_conn, slot=5, model="m")
    insert_rollup(store_conn, slot=5, model="m")
    assert store_conn.execute("SELECT COUNT(*) FROM rollups").fetchone()[0] == 2


# --- a store that has not taken the migration -----------------------------------------------------


def test_reads_of_a_store_at_800_equal_those_of_a_migrated_one_and_migrate_nothing(
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _private_environment: Path,
) -> None:
    home = _private_environment
    build_store(home, 21)
    seed_harness(home)
    migrated = collect(capsys, gw, monkeypatch, pairs=False)
    shutil.rmtree(state_dir_of(home))
    build_store(home, 21, migrations=(M800,))
    seed_harness(home)
    directory = str(state_dir_of(home))
    assert ledger(directory) == [800]
    old = collect(capsys, gw, monkeypatch, pairs=False)
    assert old == migrated  # no flag, no rolled data, the same figures
    window = usage(capsys, gw, "day", "--since", "2026-11-20")
    assert window.doc["window_rounded"] is False
    assert ledger(directory) == [800]  # reading never applied the migration
    conn = connect(home)
    try:
        assert "rollups" not in {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    finally:
        conn.close()


def test_prune_dry_run_on_a_store_at_800_counts_zero_rollups(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    build_store(_private_environment, 22, migrations=(M800,))
    result = run(capsys, gw, "prune", "--dry-run", "--json")
    assert result.code == 0, result.err
    assert result.doc["tables"]["rollups"] == 0


def test_prune_dry_run_on_a_store_at_800_with_an_old_settled_retro_session(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    """``retro_agents`` exists only from migration 4000: the held-by-pending-agent check must
    not query it on a store that never took it (a read-only plan migrates nothing)."""
    home = _private_environment
    build_store(home, 23, migrations=(M800,))
    conn = connect(home)
    try:
        conn.execute(
            "INSERT INTO retro_sessions (csession_id, retro_id, csession_dir, project_dir, "
            "cleanup_state, created_at) VALUES ('c', 'r', '/c', '/p', 'done', 0)"
        )
        conn.commit()
    finally:
        conn.close()
    result = run(capsys, gw, "prune", "--dry-run", "--json")
    assert result.code == 0, result.err
    assert result.doc["tables"]["retro_sessions"] == 1
    assert result.doc["tables"].get("retro_agents", 0) == 0
    assert ledger(str(state_dir_of(home))) == [800]


# --- the read rules -------------------------------------------------------------------------------


def session_totals(conn: sqlite3.Connection | None) -> dict[str, tuple[object, ...]]:
    assert conn is not None
    settings = Settings()
    return {
        v.session_id: (
            v.tool_calls,
            v.tool_errors,
            v.denials,
            v.interruptions,
            v.compactions,
            v.active_ms,
            v.started_ms,
            v.ended_ms,
            v.tokens,
            v.subagent_tokens,
            v.models,
            v.cost.estimated,
            v.agents,
        )
        for v in derive.iter_session_values(conn, settings)
    }


def test_a_read_that_a_rollup_batch_commits_into_returns_the_totals_of_one_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch commits between the first and the last statement of one read: the read returns the
    totals of before or of after (equal, since a rollup keeps every figure), never a mix."""
    home = tmp_path
    build_store(home, 23)
    directory = str(state_dir_of(home))
    gateway = ClockedGateway()
    expected = read_consistent(gateway, directory, session_totals)
    fired: list[int] = []

    from session_audit import derive as derive_module

    real = derive_module.has_rollups

    def commit_a_batch_after_the_first_read(conn: sqlite3.Connection) -> bool:
        found = real(conn)  # the read transaction now holds its snapshot
        if not fired:
            fired.append(1)
            roll_up(home, SESSIONS[:1], batch=3)  # a writer commits batches meanwhile
        return found

    monkeypatch.setattr(derive_module, "has_rollups", commit_a_batch_after_the_first_read)
    seen = read_consistent(gateway, directory, session_totals)
    assert fired
    assert seen == expected
    monkeypatch.undo()
    assert read_consistent(gateway, directory, session_totals) == expected  # and after it


def test_no_product_code_opens_the_store_with_a_bare_connect() -> None:
    """Every read of rollups goes through ``store.read_consistent`` or the write connection of
    ``Store``: the new query code never calls ``sqlite3.connect``."""
    root = Path(__file__).resolve().parent.parent / "src" / "session_audit"
    for name in ("derive.py", "aggregate.py", "sessionquery.py", "retention.py"):
        assert "sqlite3.connect" not in (root / name).read_text(encoding="utf-8"), name


# --- prune ----------------------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path):  # noqa: ANN201
    e = make_env(tmp_path)
    yield e
    e.lease.release()
    e.close()


def now_ms(env: Env) -> int:
    return epoch_ms(env.gateway.now())


def settings(sessions: timedelta = 400 * DAY) -> retention.Settings:
    return retention.Settings(sessions, 180 * DAY, 7 * DAY, 90 * DAY, (), ZoneInfo("UTC"), ())


def prune(env: Env, cfg: retention.Settings | None = None, *, batch: int = 2000) -> Report:
    report = Report()
    retention.session_retention(
        env.store, env.lease, lambda: now_ms(env), cfg or settings(), report, batch=batch
    )
    return report


def rows(env: Env, sql: str, *params: object) -> list[tuple]:
    return [tuple(r) for r in env.conn.execute(sql, params).fetchall()]


def rolled_session(env: Env, session: str = SESSION_A, count: int = 12) -> int:
    """A session whose events are all rolled up (one bucket per message: distinct models)."""
    env.write(session, [message(f"m{i}", 5, t=i * 10, model=f"model-{i}") for i in range(count)])
    env.ingest(session, session=session)
    with env.store.transaction() as conn:
        return roll_session(conn, session)


def test_prune_removes_the_rows_of_a_rolled_session_and_counts_them(env: Env) -> None:
    made = rolled_session(env)
    assert made == 12 and rows(env, "SELECT COUNT(*) FROM events") == [(0,)]
    report = prune(env, settings(timedelta(seconds=1)))
    assert report.tables["rollups"] == 12
    assert report.tables["events"] == 0 and report.tables["sessions"] == 1
    assert rows(env, "SELECT COUNT(*) FROM rollups") == [(0,)]
    assert rows(env, "SELECT COUNT(*) FROM files") == [(0,)]  # a files row goes with its rows
    assert rows(env, "SELECT session_id FROM pruned_sessions") == [(SESSION_A,)]


def test_the_age_of_a_rolled_session_is_the_end_of_its_buckets(env: Env) -> None:
    rolled_session(env)
    ended = rows(env, "SELECT MAX(max_ts) FROM rollups")[0][0]
    assert ended is not None
    exactly = timedelta(milliseconds=now_ms(env) - ended)
    assert prune(env, settings(exactly)).tables["sessions"] == 0  # at the cutoff it stays
    assert rows(env, "SELECT COUNT(*) FROM rollups") == [(12,)]
    assert prune(env, settings(exactly - timedelta(milliseconds=1))).tables["sessions"] == 1


def test_the_age_counts_a_kept_event_newer_than_every_bucket(env: Env) -> None:
    rolled_session(env, count=6)
    newest = rows(env, "SELECT MAX(max_ts) FROM rollups")[0][0]
    with env.store.transaction() as conn:
        conn.execute(
            "INSERT INTO events (key, file_id, line_offset, kind, ts, slot, session_id, counted) "
            "SELECT ?, MIN(file_id), 1, 'interruption', ?, ?, ?, 1 FROM rollups",
            ("e" * 16, newest + 10 * 86_400_000, 1, SESSION_A),
        )
    exactly = timedelta(milliseconds=now_ms(env) - (newest + 10 * 86_400_000))
    assert prune(env, settings(exactly)).tables["sessions"] == 0


def test_a_shared_limit_keeps_the_session_until_events_and_buckets_are_exhausted(env: Env) -> None:
    rolled_session(env, count=12)
    with env.store.transaction() as conn:  # four events stay beside twelve buckets
        for n in range(4):
            conn.execute(
                "INSERT INTO events (key, file_id, line_offset, kind, ts, slot, session_id, "
                "counted) SELECT ?, MIN(file_id), ?, 'interruption', 1, 1, ?, 1 FROM rollups",
                (f"{n:016x}", n, SESSION_A),
            )
    steps: list[tuple[int, int]] = []
    real = retention.delete_session_rollups

    def spy(conn: sqlite3.Connection, session_id: str, limit: int):  # noqa: ANN202
        got = real(conn, session_id, limit)
        steps.append((limit, got[0]))
        return got

    retention.delete_session_rollups = spy  # type: ignore[assignment]
    try:
        report = prune(env, settings(timedelta(seconds=1)), batch=5)
    finally:
        retention.delete_session_rollups = real  # type: ignore[assignment]
    assert report.tables["events"] == 4 and report.tables["rollups"] == 12
    # a transaction touches at most 5 rows in all: 4 events + 1 bucket, then 5, 5, 1
    assert [limit for limit, _ in steps][0] == 1
    assert all(n <= limit for limit, n in steps)
    assert sum(n for _, n in steps) == 12
    assert rows(env, "SELECT COUNT(*) FROM sessions") == [(0,)]


def test_a_file_that_only_buckets_name_keeps_its_row_until_they_are_gone(env: Env) -> None:
    rolled_session(env, count=6)
    file_id = rows(env, "SELECT id FROM files")[0][0]
    with env.store.transaction() as conn:
        conn.execute("UPDATE sessions SET main_file_id = NULL")  # no session names the file now
    with env.store.transaction() as conn:
        from session_audit.retention import _drop_unreferenced_files

        assert _drop_unreferenced_files(conn, [file_id]) == 0  # the buckets still name it
        conn.execute("DELETE FROM rollups")
        assert _drop_unreferenced_files(conn, [file_id]) == 1


def test_the_dry_run_plan_counts_what_the_real_prune_deletes(env: Env) -> None:
    rolled_session(env, SESSION_A, 9)
    rolled_session(env, SESSION_B, 4)
    cfg = settings(timedelta(seconds=1))
    plan = Report()
    retention.plan_sessions(env.conn, now_ms(env), cfg, plan)
    real = prune(env, cfg)
    assert plan.tables == real.tables
    assert plan.tables["rollups"] == 13 and plan.tables["files"] == 2


def test_the_age_follows_the_buckets_when_the_files_row_is_older(env: Env) -> None:
    rolled_session(env)
    ended = rows(env, "SELECT MAX(max_ts) FROM rollups")[0][0]
    with env.store.transaction() as conn:
        conn.execute("UPDATE files SET max_ts = 1")  # the files say the session ended long ago
    exactly = timedelta(milliseconds=now_ms(env) - ended)
    assert prune(env, settings(exactly)).tables["sessions"] == 0
    assert prune(env, settings(exactly - timedelta(milliseconds=1))).tables["sessions"] == 1


def test_a_file_named_by_the_buckets_of_an_unplanned_session_is_kept_by_the_plan(
    env: Env,
) -> None:
    rolled_session(env, SESSION_A, 5)
    rolled_session(env, SESSION_B, 5)
    shared = rows(env, "SELECT main_file_id FROM sessions WHERE session_id = ?", SESSION_B)[0][0]
    with env.store.transaction() as conn:
        # A's buckets and B's buckets both name B's file; only the rollups name it for B now, and
        # B is recent (not planned)
        conn.execute("UPDATE sessions SET main_file_id = NULL WHERE session_id = ?", (SESSION_B,))
        conn.execute("UPDATE rollups SET file_id = ? WHERE session_id = ?", (shared, SESSION_A))
        conn.execute(
            "UPDATE rollups SET min_ts = ?, max_ts = ? WHERE session_id = ?",
            (now_ms(env), now_ms(env), SESSION_B),
        )
    cfg = settings(timedelta(seconds=1))
    plan = Report()
    retention.plan_sessions(env.conn, now_ms(env), cfg, plan)
    assert plan.tables["sessions"] == 1 and plan.tables["files"] == 1  # A's own file, not B's
    real = prune(env, cfg)
    assert plan.tables == real.tables
    assert rows(env, "SELECT id FROM files") == [(shared,)]


def crash_state(env: Env) -> dict[str, int]:
    tables = ("events", "rollups", "files", "sessions", "agents")
    return {t: rows(env, f"SELECT COUNT(*) FROM {t}")[0][0] for t in tables}


@pytest.mark.parametrize("crash_at", range(1, 15))
def test_a_prune_interrupted_between_batches_resumes_to_empty(
    env: Env, monkeypatch: pytest.MonkeyPatch, crash_at: int
) -> None:
    """Events done and rollups half deleted, or a session of rollups only: a crash at any batch
    boundary leaves work behind, and the next run (and its dry-run plan) finish the job and clear
    the marker."""
    rolled_session(env, SESSION_A, 12)
    rolled_session(env, SESSION_B, 7)  # buckets only
    with env.store.transaction() as conn:
        for n in range(4):  # A also keeps four events
            conn.execute(
                "INSERT INTO events (key, file_id, line_offset, kind, ts, slot, session_id, "
                "counted) SELECT ?, MIN(file_id), ?, 'interruption', 1, 1, ?, 1 FROM rollups "
                "WHERE session_id = ?",
                (f"{n:016x}", n, SESSION_A, SESSION_A),
            )
    cfg = settings(timedelta(seconds=1))
    calls: list[int] = []
    real = retention.ensure_margin

    def boom(store, lease):  # noqa: ANN001, ANN202
        calls.append(1)
        if len(calls) == crash_at:
            raise RuntimeError("crash")
        return real(store, lease)

    monkeypatch.setattr(retention, "ensure_margin", boom)
    crashed = False
    try:
        prune(env, cfg, batch=5)
    except RuntimeError:
        crashed = True
    monkeypatch.undo()
    assert crashed == (len(calls) >= crash_at)
    if crashed:
        assert sum(crash_state(env).values()) > 0
    plan = Report()
    retention.plan_sessions(env.conn, now_ms(env), cfg, plan)
    resumed = prune(env, cfg, batch=5)
    assert {k: plan.tables[k] for k in ("events", "rollups", "files")} == {
        k: resumed.tables[k] for k in ("events", "rollups", "files")
    }
    assert set(crash_state(env).values()) == {0}
    assert rows(env, "SELECT value FROM meta WHERE key = ?", retention.MARKER) == []


def test_prune_json_has_a_rollups_count_of_zero_when_nothing_is_rolled(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    build_store(_private_environment, 24)
    result = run(capsys, gw, "prune", "--json")
    assert result.code == 0, result.err
    assert result.doc["tables"]["rollups"] == 0
    assert list(result.doc["tables"])[-1] == "rollups"


def test_the_log_entry_of_a_prune_names_the_rollups_count(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    build_store(_private_environment, 25)
    assert run(capsys, gw, "prune", "--json").code == 0
    log = (state_dir_of(_private_environment) / "log.jsonl").read_text(encoding="utf-8")
    entry = json.loads(log.splitlines()[-1])
    assert entry["action"] == "prune" and entry["tables"]["rollups"] == 0


# --- the digest -----------------------------------------------------------------------------------


def test_a_session_with_a_rollup_row_is_skipped_as_transcript_missing(
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    corpus = Corpus(_private_environment)
    write(corpus, S1, [prompt("one", 1)])
    write(corpus, S2, [prompt("two", 1)], project="p2")
    out = build(capsys, gw, corpus)
    assert {s.session_id for s in out.sections} == {S1, S2} and out.skipped == ()
    conn = connect(_private_environment)
    try:
        conn.execute(
            "INSERT INTO rollups (file_id, session_id, kind, timed, events, rolled_at) "
            "VALUES (1, ?, 'message', 0, 1, 3)",
            (S1,),
        )
        conn.commit()
    finally:
        conn.close()
    out = build(capsys, gw, corpus, ingest_first=False)  # the transcript is still on disk
    assert {s.session_id: s.reason for s in out.skipped} == {S1: "transcript_missing"}
    assert [s.session_id for s in out.sections] == [S2]


# --- time zones -----------------------------------------------------------------------------------


def test_every_utc_offset_of_every_zone_is_a_multiple_of_fifteen_minutes() -> None:
    """The claim the 900-second bucket rests on (design.md, Rollup): offsets, not instants (a
    transition may sit off a 15-minute boundary, as ``Antarctica/Casey``'s do). Every zone is read
    from 2020-01-01 to 2040-01-01 at a step of one day, and hour by hour across any day whose
    offset differs from the day before (so both sides of every transition are read)."""
    start = datetime(2020, 1, 1, tzinfo=UTC)
    stop = datetime(2040, 1, 1, tzinfo=UTC)
    day, hour = timedelta(days=1), timedelta(hours=1)
    count = changes = 0
    for name in sorted(available_timezones()):
        zone = ZoneInfo(name)
        previous = start.astimezone(zone).utcoffset()
        moment = start
        while moment < stop:
            offset = moment.astimezone(zone).utcoffset()
            assert offset is not None and offset.total_seconds() % 900 == 0, (name, moment)
            if offset != previous:
                changes += 1
                for step in range(25):  # the day that changed, hour by hour
                    inside = (moment - day + step * hour).astimezone(zone).utcoffset()
                    assert inside is not None and inside.total_seconds() % 900 == 0, (name, step)
                previous = offset
            moment += day
        count += 1
    assert count > 400 and changes > 1000  # the corpus of zones has many transitions


def test_local_midnights_week_and_month_starts_are_whole_slots_in_utc() -> None:
    """For the zones the design names, every local day, ISO week and month start of 2020 to 2030
    is a multiple of 900 seconds in UTC (so a slot is never split by a day boundary)."""
    names = (
        "Asia/Kolkata",
        "Asia/Kathmandu",
        "Australia/Eucla",
        "Pacific/Chatham",
        "Australia/Lord_Howe",
        "America/St_Johns",
        "America/New_York",
        "Europe/London",
    )
    for name in names:
        zone = ZoneInfo(name)
        day = datetime(2020, 1, 1)
        while day.year < 2031:
            local = day.replace(tzinfo=zone)
            assert local.timestamp() % 900 == 0, (name, day)
            day += timedelta(days=1)


def test_a_rollup_changes_no_slot_that_a_zone_maps_to_a_day() -> None:
    """``Bucketer`` keys a slot by its start: the same key whether the slot came from an event or
    from a bucket (the slot number is the only input)."""
    bucketer = derive.Bucketer(ZoneInfo("Asia/Kathmandu"))
    slots = [BASE_SLOT + n for n in range(0, 96 * 3, 7)]
    for unit in ("day", "week", "month"):
        assert [bucketer.key(s, unit) for s in slots] == [  # type: ignore[arg-type]
            derive.bucket_key(s, unit, ZoneInfo("Asia/Kathmandu"))
            for s in slots  # type: ignore[arg-type]
        ]
    assert SLOT_MS == 900 * 1000 and itertools


def test_the_session_flag_does_not_depend_on_the_events_left(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    build_store(_private_environment, 26)
    roll_up(_private_environment, SESSIONS[:1], skip_every=2)
    listing = run(capsys, gw, "sessions", "--json", "--limit", "100")
    flags = {s["session_id"]: s["flags"] for s in listing.doc["sessions"]}
    assert "rolled_up" in flags[SESSIONS[0]] and "rolled_up" not in flags[SESSIONS[3]]
    assert strip_flag(flags) == strip_flag(flags)
