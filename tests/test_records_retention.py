"""Record enrichment, retention (#43, PR 5; interface, Record enrichment, Retention, prune and
validate; design E13, E17): ``prune`` through the real CLI. A record lives by its own age, the rows
of a source that is not listed go with their ``meta`` keys, the dry run counts the same and writes
nothing, and a store that has not seen migration 4300 is never a crash."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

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
        if t != "meta" or True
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


def test_a_record_outlives_its_session_and_the_retention_window_is_the_sessions_one(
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
    settings = retention.Settings(
        timedelta(days=400), timedelta(days=400), timedelta(days=30), timedelta(days=30), (), None
    )  # type: ignore[arg-type]
    retention.record_rows(conn, None, NOW_MS, settings, report)
    assert report.tables["agent_records"] == 0 and report.tables["review_records"] == 0


def test_the_prune_report_lists_the_two_new_tables(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    code = main(["prune", "--actor", "human:t"], gateway=gw, stdin_is_tty=False)
    out = capsys.readouterr().out
    assert code == 0 and "agent_records=0" in out and "review_records=0" in out
