"""Record enrichment, retention (#43, PR 5; interface, Record enrichment, Retention, prune and
validate; design E13, E17): ``prune`` through the real CLI. A record lives by its own age, the rows
of a source that is not listed go with their ``meta`` keys, the dry run counts the same and writes
nothing, and a store that has not seen migration 4300 is never a crash."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from session_audit.cli import main
from session_audit.store import open_store

from .ingesthelp import TickGateway, connect, state_dir_of
from .schemas import validate

DAY_MS = 86_400_000
NOW = datetime(2026, 1, 1, tzinfo=UTC)  # the fake clock's start
NOW_MS = int(NOW.timestamp() * 1000)
CUTOFF_MS = NOW_MS - 400 * DAY_MS  # retention.sessions defaults to 400 days
A = ["ag-aaaaaaaa", "ag-bbbbbbbb", "ag-cccccccc", "ag-dddddddd"]
R = ["rr-aaaaaaaa", "rr-bbbbbbbb", "rr-cccccccc", "rr-dddddddd"]
CS = "cs-aaaaaaaa"
SOURCES = ("agent-spawn", "review-run")
META_KEYS = (
    "records.agent-spawn",
    "records.agent-spawn.failed",
    "records.agent-spawn.cursor",
    "records.review-run",
)


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> TickGateway:
    gateway = TickGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    return gateway


@pytest.fixture
def home(_private_environment: Path) -> Path:
    return _private_environment


def configure(home: Path, listed: str) -> None:
    directory = home / ".config" / "session-audit"
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = directory / "config.yaml"
    path.write_text(f"harness:\n  records: {listed}\n", encoding="utf-8")
    path.chmod(0o600)


def db(home: Path) -> sqlite3.Connection:
    open_store(TickGateway(), str(state_dir_of(home))).close()
    conn = connect(home)
    conn.isolation_level = None
    return conn


def add_agent(conn: sqlite3.Connection, agent: str, updated: int, runs: int = 2) -> None:
    conn.execute(
        "INSERT INTO agent_records (agent_id, csession_id, status, mode, ephemeral, created_at, "
        "updated_at) VALUES (?, ?, 'torn_down', 'headless', 0, ?, ?)",
        (agent, CS, updated - 1000, updated),
    )
    for run in range(1, runs + 1):
        conn.execute(
            "INSERT INTO agent_record_runs (agent_id, run, csession_id, mode, promoted, "
            "auto_resumed) VALUES (?, ?, ?, 'headless', 0, 0)",
            (agent, run, CS),
        )


def add_review(
    conn: sqlite3.Connection,
    run: str,
    created: int,
    *,
    escalated: int | None = None,
    finished: int | None = None,
) -> None:
    conn.execute(
        "INSERT INTO review_records (run_id, state, mode, skill, repo, pr, created_at, "
        "escalated_at, finished_at) VALUES (?, 'done', 'headless', 'review-pr', "
        "'git.example.com/team/app', 'git.example.com/team/app#1', ?, ?, ?)",
        (run, created, escalated, finished),
    )


def add_meta(conn: sqlite3.Connection, *keys: str) -> None:
    for key in keys:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, '{}')", (key,))


def state(conn: sqlite3.Connection, sql: str) -> list[Any]:
    return [r[0] for r in conn.execute(sql)]


class Out:
    def __init__(self, code: int, out: str, err: str) -> None:
        self.code, self.out, self.err = code, out, err

    @property
    def doc(self) -> dict[str, Any]:
        return json.loads(self.out)  # type: ignore[no-any-return]


def prune(capsys: pytest.CaptureFixture[str], gw: TickGateway, *argv: str) -> Out:
    capsys.readouterr()
    code = main(
        ["prune", "--json", "--actor", "human:tester", *argv], gateway=gw, stdin_is_tty=False
    )
    captured = capsys.readouterr()
    return Out(code, captured.out, captured.err)


def dump(conn: sqlite3.Connection) -> dict[str, list[Any]]:
    return {
        t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2")]
        for t in ("agent_records", "agent_record_runs", "review_records", "meta")
    }


# --- the age rules ------------------------------------------------------------------------------


def test_agent_records_go_by_their_own_updated_at_with_their_runs(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    configure(home, "[agent-spawn]")
    conn = db(home)
    add_agent(conn, A[0], CUTOFF_MS)  # exactly at the cutoff: stays
    add_agent(conn, A[1], CUTOFF_MS - 1)  # one millisecond older: goes
    add_agent(conn, A[2], NOW_MS)
    run = prune(capsys, gw)
    assert run.code == 0, run.err
    validate(run.doc, "session-audit/cli/prune.json")
    assert run.doc["tables"]["agent_records"] == 1
    assert state(conn, "SELECT agent_id FROM agent_records ORDER BY 1") == [A[0], A[2]]
    assert state(conn, "SELECT DISTINCT agent_id FROM agent_record_runs ORDER BY 1") == [A[0], A[2]]
    assert state(conn, "SELECT COUNT(*) FROM agent_record_runs") == [4]


def test_review_records_go_by_finished_then_escalated_then_created(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    configure(home, "[review-run]")
    conn = db(home)
    old, new = CUTOFF_MS - 1, NOW_MS
    add_review(conn, R[0], old, finished=new)  # finished wins: recent, stays
    add_review(conn, R[1], new, finished=old)  # finished wins: old, goes
    add_review(conn, "rr-eeeeeeee", old, escalated=new)  # no finished: escalated wins, stays
    add_review(conn, "rr-ffffffff", new, escalated=old)  # no finished: escalated, goes
    add_review(conn, "rr-gggggggg", old)  # only created: goes
    add_review(conn, "rr-hhhhhhhh", CUTOFF_MS)  # exactly at the cutoff: stays
    run = prune(capsys, gw)
    assert run.doc["tables"]["review_records"] == 3
    assert state(conn, "SELECT run_id FROM review_records ORDER BY 1") == [
        R[0],
        "rr-eeeeeeee",
        "rr-hhhhhhhh",
    ]


def test_the_retention_window_is_the_sessions_one(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    (home / ".config" / "session-audit").mkdir(parents=True, mode=0o700)
    path = home / ".config" / "session-audit" / "config.yaml"
    path.write_text(
        "harness:\n  records: [agent-spawn]\nretention:\n  sessions: 10d\n", encoding="utf-8"
    )
    path.chmod(0o600)
    conn = db(home)
    add_agent(conn, A[0], NOW_MS - 10 * DAY_MS)
    add_agent(conn, A[1], NOW_MS - 10 * DAY_MS - 1)
    run = prune(capsys, gw)
    assert run.doc["tables"]["agent_records"] == 1
    assert state(conn, "SELECT agent_id FROM agent_records") == [A[0]]


S_OLD = "11111111-1111-4111-8111-111111111111"
S_NEW = "22222222-2222-4222-8222-222222222222"


def add_session(conn: sqlite3.Connection, session: str, last_ingest_at: int) -> None:
    conn.execute(
        "INSERT INTO sessions (session_id, project_dir, main_file_id, first_ingest_at, "
        "last_ingest_at) VALUES (?, 'p', NULL, 0, ?)",
        (session, last_ingest_at),
    )


def join_run(conn: sqlite3.Connection, agent: str, session: str) -> None:
    conn.execute(
        "UPDATE agent_record_runs SET claude_session_id = ? WHERE agent_id = ? AND run = 1",
        (session, agent),
    )


def test_a_record_outlives_its_session_and_a_session_outlives_its_record(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    (home / ".config" / "session-audit").mkdir(parents=True, mode=0o700)
    path = home / ".config" / "session-audit" / "config.yaml"
    path.write_text(
        "harness:\n  records: [agent-spawn]\nretention:\n  sessions: 10d\n", encoding="utf-8"
    )
    path.chmod(0o600)
    conn = db(home)
    add_session(conn, S_OLD, NOW_MS - 20 * DAY_MS)  # expired session, joined to a fresh record
    add_agent(conn, A[0], NOW_MS)
    join_run(conn, A[0], S_OLD)
    add_session(conn, S_NEW, NOW_MS)  # fresh session, joined to an expired record
    add_agent(conn, A[1], NOW_MS - 11 * DAY_MS)
    join_run(conn, A[1], S_NEW)
    run = prune(capsys, gw)
    assert run.code == 0, run.err
    assert run.doc["tables"]["sessions"] == 1 and run.doc["tables"]["agent_records"] == 1
    assert state(conn, "SELECT session_id FROM sessions") == [S_NEW]
    assert state(conn, "SELECT session_id FROM pruned_sessions") == [S_OLD]
    assert state(conn, "SELECT agent_id FROM agent_records") == [A[0]]
    assert state(conn, "SELECT DISTINCT agent_id FROM agent_record_runs") == [A[0]]


def test_the_retention_deletes_in_pages_and_counts_every_row(
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from session_audit import retention

    monkeypatch.setattr(retention, "_PAGE", 3)
    configure(home, "[agent-spawn, review-run]")
    conn = db(home)
    for n in range(8):
        add_agent(conn, f"ag-{'a' * 7}{'abcdefgh'[n]}", CUTOFF_MS - 10 - n, runs=1)
        add_review(conn, f"rr-{'a' * 7}{'abcdefgh'[n]}", CUTOFF_MS - 10 - n)
    add_agent(conn, A[2], NOW_MS)
    run = prune(capsys, gw)
    assert run.doc["tables"]["agent_records"] == 8 and run.doc["tables"]["review_records"] == 8
    assert state(conn, "SELECT agent_id FROM agent_records") == [A[2]]
    assert state(conn, "SELECT COUNT(*) FROM agent_record_runs") == [2]


# --- sources that are not listed ----------------------------------------------------------------


def test_every_row_and_meta_row_of_an_unlisted_source_goes_and_is_counted(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    configure(home, "[review-run]")  # agent-spawn was removed from the list
    conn = db(home)
    add_agent(conn, A[0], NOW_MS)  # recent: goes anyway
    add_agent(conn, A[1], CUTOFF_MS - 1)  # old and unlisted: counted once
    add_review(conn, R[0], NOW_MS, finished=NOW_MS)
    add_meta(conn, *META_KEYS)
    run = prune(capsys, gw)
    assert run.doc["tables"]["agent_records"] == 2
    assert run.doc["tables"]["review_records"] == 0
    assert state(conn, "SELECT COUNT(*) FROM agent_records") == [0]
    assert state(conn, "SELECT COUNT(*) FROM agent_record_runs") == [0]
    assert state(conn, "SELECT run_id FROM review_records") == [R[0]]
    keys = state(conn, "SELECT key FROM meta WHERE key LIKE 'records.%' ORDER BY 1")
    assert keys == ["records.review-run"]


def test_an_empty_list_removes_both_sources_and_leaves_other_meta_keys_alone(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    conn = db(home)
    add_agent(conn, A[0], NOW_MS)
    add_review(conn, R[0], NOW_MS)
    add_meta(conn, *META_KEYS, "records.agent-spawnX", "records", "recordsX.agent-spawn")
    run = prune(capsys, gw)
    assert run.doc["tables"]["agent_records"] == 1 and run.doc["tables"]["review_records"] == 1
    keys = state(conn, "SELECT key FROM meta WHERE key LIKE '%records%' ORDER BY 1")
    assert keys == ["records", "records.agent-spawnX", "recordsX.agent-spawn"]


def test_a_source_listed_again_after_its_prune_reads_not_collected(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    conn = db(home)
    add_meta(conn, "records.review-run")
    conn.execute(
        "UPDATE meta SET value = ? WHERE key = 'records.review-run'",
        (json.dumps({"state": "ok", "checked_at": NOW_MS, "last_ok_at": NOW_MS}),),
    )
    add_review(conn, R[0], NOW_MS)
    assert prune(capsys, gw).code == 0  # review-run is not listed: its rows and state go
    configure(home, "[review-run]")
    capsys.readouterr()
    code = main(["usage", "--json", "--by", "review_state"], gateway=gw, stdin_is_tty=False)
    document = json.loads(capsys.readouterr().out)
    assert code == 0
    assert document["store"]["records"]["review_run"] == {
        "state": None,
        "checked_at": None,
        "last_ok_at": None,
    }
    assert state(conn, "SELECT COUNT(*) FROM review_records") == [0]


# --- the dry run and a store without the tables -------------------------------------------------


def test_the_dry_run_counts_what_the_real_run_deletes_and_writes_nothing(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    configure(home, "[review-run]")
    conn = db(home)
    add_agent(conn, A[0], NOW_MS)  # unlisted
    add_agent(conn, A[1], CUTOFF_MS - 1)  # unlisted
    add_review(conn, R[0], CUTOFF_MS - 1)  # listed, old
    add_review(conn, R[1], NOW_MS)
    add_meta(conn, *META_KEYS)
    before = dump(conn)
    dry = prune(capsys, gw, "--dry-run")
    assert dry.code == 0, dry.err
    validate(dry.doc, "session-audit/cli/prune.json")
    assert dump(conn) == before
    assert dry.doc["tables"]["agent_records"] == 2 and dry.doc["tables"]["review_records"] == 1
    real = prune(capsys, gw)
    assert real.doc["tables"] == dry.doc["tables"]
    assert dump(conn) != before


def test_the_log_entry_carries_the_record_counts(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    conn = db(home)
    add_agent(conn, A[0], NOW_MS)
    prune(capsys, gw)
    lines = (state_dir_of(home) / "log.jsonl").read_text(encoding="utf-8").splitlines()
    entry = json.loads(lines[-1])
    validate(entry, "session-audit/log.json")
    assert entry["tables"]["agent_records"] == 1 and entry["tables"]["review_records"] == 0


def drop_record_tables(home: Path) -> None:
    """Make the store look as if migration 4300 never ran (a pre-4300 store)."""
    conn = db(home)
    for table in ("agent_record_runs", "agent_records", "review_records"):
        conn.execute(f"DROP TABLE {table}")
    conn.execute("DELETE FROM schema_migrations WHERE number = 4300")
    conn.close()


def test_a_store_before_migration_4300_does_not_crash_the_dry_run(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    configure(home, "[agent-spawn]")
    drop_record_tables(home)
    dry = prune(capsys, gw, "--dry-run")
    assert dry.code == 0, dry.err
    assert dry.doc["tables"]["agent_records"] == 0 and dry.doc["tables"]["review_records"] == 0
    conn = connect(home)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    conn.close()
    assert "agent_records" not in names  # the dry run migrated nothing


def test_a_store_without_the_tables_survives_the_retention_functions(
    gw: TickGateway, home: Path
) -> None:
    """Called on a connection that has no record tables (a read-only store before 4300, or a
    caller that skipped the migration), the rules are no-ops and never raise."""
    from session_audit import retention

    conn = sqlite3.connect(":memory:")
    report = retention.Report()
    day = timedelta(days=400)
    settings = retention.Settings(day, day, day, day, (), ZoneInfo("UTC"), ())
    retention.record_rows(conn, None, NOW_MS, settings, report)
    assert report.tables["agent_records"] == 0 and report.tables["review_records"] == 0


def test_the_prune_report_lists_the_two_new_tables(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    code = main(["prune", "--actor", "human:t"], gateway=gw, stdin_is_tty=False)
    out = capsys.readouterr().out
    assert code == 0 and "agent_records=0" in out and "review_records=0" in out


# --- keys that are not text, ages that are not numbers ------------------------------------------

BAD_KEY = b"\xff" + b"a" * 10  # 11 bytes (passes the length CHECK), not valid UTF-8


def add_bad_keyed(conn: sqlite3.Connection, updated: int) -> None:
    conn.execute(
        "INSERT INTO agent_records (agent_id, csession_id, status, mode, ephemeral, created_at, "
        "updated_at) VALUES (CAST(? AS TEXT), ?, 'torn_down', 'headless', 0, ?, ?)",
        (BAD_KEY, CS, updated - 1000, updated),
    )
    conn.execute(
        "INSERT INTO agent_record_runs (agent_id, run, csession_id, mode, promoted, "
        "auto_resumed) VALUES (CAST(? AS TEXT), 1, ?, 'headless', 0, 0)",
        (BAD_KEY, CS),
    )
    conn.execute(
        "INSERT INTO review_records (run_id, state, mode, skill, repo, pr, created_at, "
        "finished_at) VALUES (CAST(? AS TEXT), 'done', 'headless', 'review-pr', "
        "'git.example.com/team/app', 'git.example.com/team/app#1', ?, ?)",
        (BAD_KEY, updated, updated),
    )


@pytest.mark.parametrize("listed", ["[agent-spawn, review-run]", "[]"])
def test_a_key_that_is_not_utf8_is_pruned_like_any_other(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path, listed: str
) -> None:
    configure(home, listed)
    conn = db(home)
    add_bad_keyed(conn, CUTOFF_MS - 1)  # old (unlisted: goes whatever its age)
    add_agent(conn, A[0], NOW_MS)
    add_review(conn, R[0], NOW_MS, finished=NOW_MS)
    dry = prune(capsys, gw, "--dry-run")
    assert dry.code == 0, dry.err
    real = prune(capsys, gw)
    assert real.code == 0, real.err
    assert real.doc["tables"] == dry.doc["tables"]
    gone = 1 if listed != "[]" else 2
    assert real.doc["tables"]["agent_records"] == gone
    assert real.doc["tables"]["review_records"] == gone
    left = state(conn, "SELECT CAST(agent_id AS BLOB) FROM agent_records ORDER BY 1")
    assert BAD_KEY not in left
    assert state(conn, "SELECT COUNT(*) FROM agent_record_runs") == ([2] if listed != "[]" else [0])
    assert state(conn, "SELECT CAST(run_id AS BLOB) FROM review_records").count(BAD_KEY) == 0


BLOB_KEY = b"abcdefghijk"  # 11 bytes, stored as a BLOB (TEXT affinity keeps it one)


@pytest.fixture
def bounded() -> Iterator[None]:
    """A loop that does not terminate fails the test instead of hanging the suite."""
    import signal

    def expired(signum: int, frame: object) -> None:
        raise TimeoutError("prune did not terminate")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(60)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


@pytest.mark.usefixtures("bounded")
@pytest.mark.parametrize("listed", ["[agent-spawn, review-run]", "[]"])
def test_a_blob_typed_key_ends_the_run_and_is_pruned(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path, listed: str
) -> None:
    configure(home, listed)
    conn = db(home)
    old = CUTOFF_MS - 1
    conn.execute(
        "INSERT INTO agent_records (agent_id, csession_id, status, mode, ephemeral, created_at, "
        "updated_at) VALUES (?, ?, 'torn_down', 'headless', 0, ?, ?)",
        (BLOB_KEY, CS, old - 1000, old),
    )
    for run in (1, 2):
        conn.execute(
            "INSERT INTO agent_record_runs (agent_id, run, csession_id, mode, promoted, "
            "auto_resumed) VALUES (?, ?, ?, 'headless', 0, 0)",
            (BLOB_KEY, run, CS),
        )
    conn.execute(
        "INSERT INTO review_records (run_id, state, mode, skill, repo, pr, created_at, "
        "finished_at) VALUES (?, 'done', 'headless', 'review-pr', "
        "'git.example.com/team/app', 'git.example.com/team/app#1', ?, ?)",
        (BLOB_KEY, old, old),
    )
    add_agent(conn, A[0], NOW_MS)
    add_review(conn, R[0], NOW_MS, finished=NOW_MS)
    unlisted = listed == "[]"
    dry = prune(capsys, gw, "--dry-run")
    assert dry.code == 0, dry.err
    real = prune(capsys, gw)
    assert real.code == 0, real.err
    assert real.doc["tables"] == dry.doc["tables"]
    gone = 2 if unlisted else 1
    assert real.doc["tables"]["agent_records"] == gone
    assert real.doc["tables"]["review_records"] == gone
    left = state(conn, "SELECT CAST(agent_id AS BLOB) FROM agent_records")
    assert BLOB_KEY not in left and (left == [] if unlisted else left == [A[0].encode()])
    assert state(conn, "SELECT COUNT(*) FROM agent_record_runs") == ([0] if unlisted else [2])
    left = state(conn, "SELECT CAST(run_id AS BLOB) FROM review_records")
    assert BLOB_KEY not in left and (left == [] if unlisted else left == [R[0].encode()])


def test_a_non_integer_age_never_survives_and_is_counted_in_the_dry_run(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    configure(home, "[agent-spawn, review-run]")
    conn = db(home)
    add_agent(conn, A[0], NOW_MS)
    add_agent(conn, A[1], NOW_MS)
    conn.execute("UPDATE agent_records SET updated_at = 'abc' WHERE agent_id = ?", (A[1],))
    add_review(conn, R[0], NOW_MS, finished=NOW_MS)
    add_review(conn, R[1], NOW_MS, finished=NOW_MS)
    conn.execute("UPDATE review_records SET finished_at = 'abc' WHERE run_id = ?", (R[1],))
    dry = prune(capsys, gw, "--dry-run")
    assert dry.code == 0, dry.err
    assert dry.doc["tables"]["agent_records"] == 1 and dry.doc["tables"]["review_records"] == 1
    real = prune(capsys, gw)
    assert real.doc["tables"] == dry.doc["tables"]
    assert state(conn, "SELECT agent_id FROM agent_records") == [A[0]]
    assert state(conn, "SELECT run_id FROM review_records") == [R[0]]
    assert state(conn, "SELECT DISTINCT agent_id FROM agent_record_runs") == [A[0]]


# --- compare-and-delete, the guards and the collect boundary -------------------------------------


def apply_with_bump(
    conn: sqlite3.Connection,
    listed: tuple[str, ...],
    bump: Callable[[sqlite3.Connection], object],
) -> tuple[Any, bool]:
    """Run the real rule over ``conn`` (autocommit); ``bump`` runs once, inside the first
    transaction, that is after the page was read and before its DELETE."""
    from session_audit import retention

    fired: list[bool] = []

    @contextlib.contextmanager
    def transaction() -> Iterator[sqlite3.Connection]:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not fired:
                fired.append(True)
                bump(conn)
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    day = timedelta(days=400)
    settings = retention.Settings(day, day, day, day, (), ZoneInfo("UTC"), listed)
    report = retention.Report()
    retention.record_rows(conn, transaction, NOW_MS, settings, report)
    return report, bool(fired)


@pytest.mark.parametrize("listed", [("agent-spawn", "review-run"), ("review-run",)])
def test_an_agent_whose_age_moved_after_the_read_stays_with_its_runs(
    gw: TickGateway, home: Path, listed: tuple[str, ...]
) -> None:
    conn = db(home)
    add_agent(conn, A[0], CUTOFF_MS - 10)  # unlisted when listed is only review-run
    report, fired = apply_with_bump(
        conn,
        listed,
        lambda c: c.execute("UPDATE agent_records SET updated_at = ?", (NOW_MS,)),
    )
    assert fired and report.tables["agent_records"] == 0
    assert state(conn, "SELECT agent_id FROM agent_records") == [A[0]]
    assert state(conn, "SELECT COUNT(*) FROM agent_record_runs") == [2]


@pytest.mark.parametrize("listed", [("agent-spawn", "review-run"), ("agent-spawn",)])
def test_a_run_whose_age_moved_after_the_read_stays(
    gw: TickGateway, home: Path, listed: tuple[str, ...]
) -> None:
    conn = db(home)
    add_review(conn, R[0], CUTOFF_MS - 10, finished=CUTOFF_MS - 10)
    report, fired = apply_with_bump(
        conn,
        listed,
        lambda c: c.execute("UPDATE review_records SET finished_at = ?", (NOW_MS,)),
    )
    assert fired and report.tables["review_records"] == 0
    assert state(conn, "SELECT run_id FROM review_records") == [R[0]]


def test_a_store_without_the_run_table_keeps_its_agents(gw: TickGateway, home: Path) -> None:
    """The child guard: with ``agent_record_runs`` missing the agents are not touched (their
    runs could not go with them), and the other source is still pruned."""
    from session_audit import retention

    conn = db(home)
    add_agent(conn, A[0], CUTOFF_MS - 10)
    add_review(conn, R[0], CUTOFF_MS - 10)
    conn.execute("DROP TABLE agent_record_runs")
    day = timedelta(days=400)
    settings = retention.Settings(
        day, day, day, day, (), ZoneInfo("UTC"), ("agent-spawn", "review-run")
    )
    report = retention.Report()
    retention.record_rows(conn, conn_transaction(conn), NOW_MS, settings, report)
    assert state(conn, "SELECT agent_id FROM agent_records") == [A[0]]
    assert report.tables["agent_records"] == 0 and report.tables["review_records"] == 1


def conn_transaction(
    conn: sqlite3.Connection,
) -> Callable[[], contextlib.AbstractContextManager[sqlite3.Connection]]:
    @contextlib.contextmanager
    def transaction() -> Iterator[sqlite3.Connection]:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    return transaction


def test_a_store_without_the_meta_table_prunes_an_unlisted_source_without_crashing(
    gw: TickGateway,
) -> None:
    """The meta guard: a real transaction on a store that has the record table but no ``meta``."""
    from session_audit import retention

    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute(
        "CREATE TABLE review_records (run_id TEXT, created_at INTEGER, "
        "escalated_at INTEGER, finished_at INTEGER)"
    )
    conn.execute("INSERT INTO review_records VALUES ('rr-aaaaaaaa', ?, NULL, NULL)", (NOW_MS,))
    day = timedelta(days=400)
    settings = retention.Settings(day, day, day, day, (), ZoneInfo("UTC"), ())
    report = retention.Report()
    retention.record_rows(conn, conn_transaction(conn), NOW_MS, settings, report)
    assert report.tables["review_records"] == 1
    assert state(conn, "SELECT COUNT(*) FROM review_records") == [0]
