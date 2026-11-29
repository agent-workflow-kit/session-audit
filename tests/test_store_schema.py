"""The store holds no conversation text: every column is pinned here, so adding one is a reviewed
change (CLAUDE.md rule 4), and the migration registry follows its own rules."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from session_audit.migrations import MIGRATIONS, Migration
from session_audit.store import column_names, open_store

from .storehelp import ClockedGateway, state_path

N, T, B, R, V = "INTEGER", "TEXT", "BLOB", "REAL", ""

COLUMNS: dict[str, list[tuple[str, str]]] = {
    "files": [("id", N), ("path", B), ("dev", N), ("inode", N), ("size", N), ("offset", N),
        ("head_len", N), ("head_sha", T), ("tail_sha", T), ("rules_version", N), ("skip_to_lf", N),
        ("parse_errors", N), ("unknown_lines", N), ("min_ts", N), ("max_ts", N), ("last_ts", N),
        ("first_cwd", T), ("first_entrypoint", T), ("last_version", T), ("cost_state_usd", R),
        ("cost_invalid", N), ("copies_dropped", N), ("rereading", N), ("last_read", N),
        ("status", T), ("gone_seq", N)],
    "sessions": [("session_id", T), ("project_dir", T), ("main_file_id", N), ("first_ingest_at", N),
        ("last_ingest_at", N), ("rolled_at", N)],
    "agents": [("session_id", T), ("agent_id", T), ("parent_tool_call_id", T), ("agent_type", T),
        ("file_id", N)],
    "events": [("id", N), ("key", T), ("ref", T), ("file_id", N), ("file_path", B),
        ("line_offset", N), ("kind", T), ("ts", N), ("slot", N), ("session_id", T), ("agent_id", T),
        ("model", T), ("tool", T), ("input_tokens", N), ("output_tokens", N),
        ("cache_read_tokens", N), ("cache_write_5m_tokens", N), ("cache_write_1h_tokens", N),
        ("seconds", R), ("native", N), ("counted", N)],
    "pruned_sessions": [("session_id", T), ("pruned_at", N)],
    "rollups": [("id", N), ("file_id", N), ("session_id", T), ("agent_id", T), ("slot", N),
        ("kind", T), ("model", T), ("tool", T), ("timed", N), ("events", N),
        ("input_tokens", N), ("output_tokens", N), ("cache_read_tokens", N),
        ("cache_write_5m_tokens", N), ("cache_write_1h_tokens", N), ("seconds_ms", N),
        ("min_ts", N), ("max_ts", N), ("rolled_at", N)],
    "harness_runs": [("csession_id", T), ("updated_at", T), ("claude_session_ids", T), ("kind", T),
        ("labels", T), ("run", N), ("outcome", T), ("end_reason", T), ("cost_usd", R),
        ("turns", N), ("skill", T), ("repo", T), ("final", N)],
    "retros": [("id", T), ("key", T), ("state", T), ("reason", T), ("scope", T),
        ("resolved_scope", T), ("skill", T), ("model", T), ("created_at", N), ("started_at", N),
        ("finished_at", N), ("csession_id", T), ("session_map", T), ("cost_usd", R), ("turns", N),
        ("outcome", T), ("sandbox", N), ("again_of", T), ("lease_pid", N), ("lease_start", T),
        ("lease_expires_at", N), ("counts", T), ("dropped", T), ("redacted", N), ("warnings", T),
        ("run_token", T), ("digest_sha256", T), ("mode", T), ("agent_id", T), ("attempt", N),
        ("context_sha256", T)],
    "retro_artifacts": [("retro_id", T), ("artifact", T), ("summary", T)],
    "retro_starts": [("day", T), ("retro_id", T)],
    "retro_sessions": [("csession_id", T), ("retro_id", T), ("csession_dir", T), ("private_dir", T),
        ("project_dir", T), ("cleanup_state", T), ("forgotten_at", N), ("created_at", N)],
    "retro_agents": [("agent_id", T), ("retro_id", T), ("csession_id", T), ("teardown_state", T),
        ("torn_down_at", N), ("created_at", N)],
    "retro_attempts": [("retro_id", T), ("attempt", N), ("state", T), ("reason", T),
        ("csession_id", T), ("agent_id", T), ("outcome", T), ("cost_usd", R), ("turns", N),
        ("sandbox", N), ("started_at", N), ("finished_at", N), ("archived_at", N)],
    "retro_resume_starts": [("day", T), ("retro_id", T), ("attempt", N)],
    "retro_publications": [("id", T), ("retro_id", T), ("retro_key", T), ("digest_sha256", T),
        ("target", T), ("target_type", T), ("state", T), ("reason", T), ("payload_sha256", T),
        ("payload_bytes", N), ("payload_format", N), ("target_sha256", T), ("include", T),
        ("actor", T), ("confirmed", T), ("again_of", T), ("ref", T), ("day", T), ("lease_pid", N),
        ("lease_start", T), ("lease_expires_at", N), ("send_started_at", N), ("created_at", N),
        ("finished_at", N)],
    "agent_records": [("agent_id", T), ("csession_id", T), ("status", T), ("kind", T),
        ("run_kind", T), ("placement", T), ("park_reason", T), ("needs_attention", T),
        ("last_outcome", T), ("mode", T), ("last_end_reason", T), ("run", N), ("forked_from", T),
        ("ephemeral", N), ("created_at", N), ("updated_at", N), ("torn_down_at", N)],
    "agent_record_runs": [("agent_id", T), ("run", N), ("csession_id", T),
        ("claude_session_id", T), ("run_kind", T), ("outcome", T), ("mode", T), ("end_reason", T),
        ("promoted", N), ("auto_resumed", N), ("exit_code", N), ("cost_usd", R),
        ("adopted_at", N), ("ended_at", N)],
    "review_records": [("run_id", T), ("agent_id", T), ("csession_id", T), ("previous_run", T),
        ("state", T), ("mode", T), ("phase", T), ("reason", T), ("verdict", T), ("risk", T),
        ("coverage_status", T), ("teardown", T), ("exit_code", N), ("skill", T), ("repo", T),
        ("pr", T), ("severity_counts", T), ("warnings", T), ("created_at", N),
        ("escalated_at", N), ("finished_at", N)],
    "meta": [("key", T), ("value", V)],
    "schema_migrations": [("number", N), ("name", T), ("applied_at", N)],
}  # fmt: skip

# The only columns that may hold model-written text: validated and redacted before they are
# stored (interface.md, Retro artifact). Every other TEXT column holds an id, a name, a hash, a
# date, a path or a small JSON list of those.
UNTRUSTED = {("retro_artifacts", "artifact"), ("retro_artifacts", "summary")}
# Named for the run context file, holds its SHA-256 (a 64-character hash, CHECKed): "context" is
# not conversation text.
NAMED_FOR_TEXT_BUT_A_HASH = {("retros", "context_sha256")}
TEXT_NAMES = re.compile(
    r"text|content|prompt|message|body|output(?!_tokens)|input(?!_tokens)|transcript|line$|stdout|stderr"
)


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    store = open_store(ClockedGateway(), state_path(tmp_path))
    yield store.conn
    store.close()


def test_every_column_is_pinned(conn: sqlite3.Connection) -> None:
    assert column_names(conn) == COLUMNS


def test_no_column_is_named_for_conversation_text() -> None:
    offenders = [
        (t, c)
        for t, cols in COLUMNS.items()
        for c, _ in cols
        if TEXT_NAMES.search(c) and (t, c) not in UNTRUSTED | NAMED_FOR_TEXT_BUT_A_HASH
    ]
    assert offenders == []


def test_the_pin_catches_a_new_text_column(tmp_path: Path) -> None:
    store = open_store(ClockedGateway(), state_path(tmp_path))
    store.conn.execute("ALTER TABLE events ADD COLUMN prompt_text TEXT")
    assert column_names(store.conn) != COLUMNS
    assert TEXT_NAMES.search("prompt_text")
    store.close()


def test_text_columns_that_could_carry_a_message_are_length_limited(
    conn: sqlite3.Connection,
) -> None:
    conn.execute(
        "INSERT INTO events (key, file_id, line_offset, kind) VALUES (?, 1, 0, 'message')",
        ("a" * 16,),
    )
    for column in ("model", "tool", "agent_id"):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                f"INSERT INTO events (key, file_id, line_offset, kind, {column}) "
                "VALUES (?, 2, 0, 'message', ?)",
                ("b" * 16, "x" * 129),
            )
    for bad in ("short", "a whole paragraph of user text, much longer than any hash is " * 2):
        with pytest.raises(sqlite3.IntegrityError):  # a hash is 16 to 64 characters
            conn.execute(
                "INSERT INTO events (key, file_id, line_offset, kind) VALUES (?, 3, 0, 'message')",
                (bad,),
            )
    with pytest.raises(sqlite3.IntegrityError):  # a kind is one of seven words
        conn.execute(
            "INSERT INTO events (key, file_id, line_offset, kind) VALUES (?, 4, 0, 'hello')",
            ("c" * 16,),
        )


# A valid row for each table: the columns without a default that the schema requires.
BASE_ROWS: dict[str, dict[str, object]] = {
    "files": {"path": b"/p", "dev": 1, "inode": 1},
    "sessions": {"session_id": "s", "project_dir": "p", "first_ingest_at": 0, "last_ingest_at": 0},
    "agents": {"session_id": "s", "agent_id": "a"},
    "events": {"key": "k" * 16, "file_id": 1, "line_offset": 0, "kind": "turn"},
    "pruned_sessions": {"session_id": "s", "pruned_at": 0},
    "rollups": {
        "file_id": 1,
        "session_id": "s",
        "kind": "message",
        "timed": 0,
        "events": 1,
        "rolled_at": 0,
    },
    "harness_runs": {"csession_id": "c", "updated_at": "u"},
    "retros": {"id": "ra-aaaaaaaa", "key": "k" * 64, "state": "done", "created_at": 0},
    "retro_artifacts": {"retro_id": "r", "artifact": "{}"},
    "retro_starts": {"day": "2026-01-01", "retro_id": "r"},
    "retro_sessions": {
        "csession_id": "c",
        "retro_id": "r",
        "csession_dir": "d",
        "project_dir": "p",
        "created_at": 0,
    },
    "retro_agents": {
        "agent_id": "ag-aaaaaaaa",
        "retro_id": "ra-aaaaaaaa",
        "teardown_state": "pending",
        "created_at": 0,
    },
    "retro_attempts": {
        "retro_id": "ra-aaaaaaaa",
        "attempt": 1,
        "state": "failed",
        "reason": "session_failed",
        "archived_at": 0,
    },
    "retro_resume_starts": {"day": "2026-01-01", "retro_id": "ra-aaaaaaaa", "attempt": 2},
    "retro_publications": {
        "id": "pb-aaaaaaaa",
        "retro_id": "ra-aaaaaaaa",
        "retro_key": "k" * 64,
        "digest_sha256": "d" * 64,
        "target": "chat",
        "target_type": "command",
        "state": "sending",
        "payload_sha256": "p" * 64,
        "payload_bytes": 10,
        "payload_format": 1,
        "target_sha256": "t" * 64,
        "include": '["summary"]',
        "actor": "human:me",
        "confirmed": "prompt",
        "day": "2026-11-29",
        "created_at": 0,
    },
    "agent_records": {
        "agent_id": "ag-aaaaaaaa",
        "status": "live",
        "mode": "headless",
        "ephemeral": 0,
        "created_at": 0,
        "updated_at": 0,
    },
    "agent_record_runs": {
        "agent_id": "ag-aaaaaaaa",
        "run": 1,
        "csession_id": "cs-aaaaaaaa",
        "mode": "headless",
        "promoted": 0,
        "auto_resumed": 0,
    },
    "review_records": {
        "run_id": "rr-aaaaaaaa",
        "state": "done",
        "mode": "headless",
        "skill": "review",
        "repo": "o/r",
        "pr": "o/r#1",
        "created_at": 0,
    },
    "meta": {"key": "k", "value": "v"},
    "schema_migrations": {"number": 1, "name": "n", "applied_at": 0},
}
JSON_COLUMNS = {
    ("harness_runs", "claude_session_ids"),
    ("harness_runs", "labels"),
    ("retros", "resolved_scope"),
    ("retros", "session_map"),
    ("retros", "counts"),
    ("retros", "dropped"),
    ("retros", "warnings"),
    ("retro_publications", "include"),
    ("review_records", "severity_counts"),
    ("review_records", "warnings"),
}


def _insert(conn: sqlite3.Connection, table: str, row: dict[str, object]) -> None:
    names = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    conn.execute(f"INSERT INTO {table} ({names}) VALUES ({marks})", list(row.values()))


def test_the_base_rows_cover_every_table(conn: sqlite3.Connection) -> None:
    assert set(BASE_ROWS) == set(COLUMNS)
    for table, row in BASE_ROWS.items():
        _insert(conn, table, row)  # a valid row is accepted, so a refusal below is the column


def _oversize_cases() -> list[tuple[str, str]]:
    cases = [
        (t, c)
        for t, cols in COLUMNS.items()
        for c, kind in cols
        if (kind == T or (t, c) == ("meta", "value")) and (t, c) not in UNTRUSTED
    ]
    assert len(cases) > 40
    return cases


@pytest.mark.parametrize(("table", "column"), _oversize_cases())
def test_every_text_column_refuses_an_oversize_value(
    conn: sqlite3.Connection, table: str, column: str
) -> None:
    big = "x" * 70_000
    value = f'"{big}"' if (table, column) in JSON_COLUMNS else big  # valid JSON: only size fails
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, table, {**BASE_ROWS[table], column: value})


@pytest.mark.parametrize(("table", "column"), sorted(JSON_COLUMNS))
def test_a_json_column_refuses_text_that_is_not_json(
    conn: sqlite3.Connection, table: str, column: str
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, table, {**BASE_ROWS[table], column: "not json at all"})


def test_untrusted_columns_are_the_only_unbounded_text(conn: sqlite3.Connection) -> None:
    _insert(
        conn,
        "retro_artifacts",
        {"retro_id": "r", "artifact": "x" * 70_000, "summary": "y" * 70_000},
    )


def test_the_event_key_is_unique_per_file(conn: sqlite3.Connection) -> None:
    sql = (
        "INSERT INTO events (key, file_id, line_offset, kind) "
        "VALUES ('kkkkkkkkkkkkkkkk', ?, 0, 'turn')"
    )
    conn.execute(sql, (1,))
    conn.execute(sql, (2,))  # another file: a copy
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql, (1,))


def test_the_indexes_of_events_exist(conn: sqlite3.Connection) -> None:
    rows = conn.execute("PRAGMA index_list(events)").fetchall()
    columns = {tuple(i[2] for i in conn.execute(f"PRAGMA index_info({r[1]})")) for r in rows}
    assert {("key", "file_id"), ("file_id",), ("session_id", "counted")} <= columns


def test_a_retro_state_is_one_of_the_seven(conn: sqlite3.Connection) -> None:
    sql = "INSERT INTO retros (id, key, state, created_at) VALUES ('ra-aaaaaaaa', ?, ?, 0)"
    conn.execute(sql, ("k" * 64, "digesting"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO retros (id, key, state, created_at) VALUES ('ra-bbbbbbbb', ?, 'oops', 0)",
            ("k" * 64,),
        )


# --- the registry ---------------------------------------------------------------------------


def test_registry_numbers_are_unique_ordered_and_start_with_800() -> None:
    numbers = [m.number for m in MIGRATIONS]
    assert numbers == sorted(set(numbers)) and numbers[0] == 800


def test_every_registered_migration_is_additive() -> None:
    for migration in MIGRATIONS:
        for statement in migration.statements:
            assert not re.search(r"\b(DROP|DELETE|UPDATE|RENAME|REPLACE)\b", statement, re.I)


@pytest.mark.parametrize(
    "statement",
    [
        "DROP TABLE files",
        "ALTER TABLE files RENAME TO f",
        "ALTER TABLE files DROP COLUMN path",
        "DELETE FROM meta",
        "UPDATE meta SET value = 1",
        "CREATE TABLE a (x); DROP TABLE a",
        "CREATE TABLE a (x); CREATE TABLE b (y)",
        "INSERT INTO files VALUES (1)",
        "CREATE TABLE a AS SELECT 1",
        "PRAGMA user_version = 3",
        "",
    ],
)
def test_a_non_additive_statement_is_refused(statement: str) -> None:
    with pytest.raises(ValueError):
        Migration(900, "bad", (statement,))


@pytest.mark.parametrize(
    ("number", "name"),
    [(0, "x"), (99, "x"), (900, "Bad"), (900, ""), (900, "has space"), (1.5, "x")],
)
def test_a_malformed_migration_identity_is_refused(number: int, name: str) -> None:
    with pytest.raises(ValueError):
        Migration(number, name, ("CREATE TABLE a (x)",))


def test_a_migration_may_add_a_column_an_index_and_a_meta_key() -> None:
    Migration(
        901,
        "fine",
        (
            "ALTER TABLE files ADD COLUMN extra INTEGER",
            "CREATE INDEX files_extra ON files (extra)",
            "INSERT INTO meta (key, value) VALUES ('k', 1)",
        ),
    )


# --- what a migration may write -------------------------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO meta (key, value) VALUES ('k', 1) ON CONFLICT (key) DO UPDATE SET value = 2",
        "INSERT INTO meta (key, value) VALUES ('k', 1) ON CONFLICT DO NOTHING",
        "insert into meta (key, value) select name, 1 from sqlite_master",
        "INSERT INTO meta SELECT 'a', 1",
        "INSERT INTO meta (key, value) SELECT key, value FROM meta",
        "INSERT INTO meta (key, value) VALUES ('k', (SELECT count(*) FROM files))",
        "INSERT INTO meta (key, value) VALUES ('k', 1) RETURNING value",
        "INSERT INTO meta (key, value) VALUES ('a', 1), ('b', 2)",
        "INSERT INTO meta (key, value) WITH x AS (SELECT 1) SELECT 'a', 1 FROM x",
        "WITH x AS (SELECT 1) INSERT INTO meta (key, value) SELECT 'a', 1 FROM x",
        "INSERT INTO meta (value, key) VALUES (1, 'k')",
        "INSERT INTO meta VALUES ('k', 1)",
        "INSERT INTO meta (key) VALUES ('k')",
        "INSERT INTO meta_other (key, value) VALUES ('k', 1)",
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('k', 1)",
        "INSERT INTO meta (key, value) VALUES ('k', 1) -- x",
    ],
)
def test_a_meta_write_other_than_a_literal_seed_is_refused(statement: str) -> None:
    with pytest.raises(ValueError):
        Migration(900, "bad", (statement,))


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO meta (key, value) VALUES ('k', 1)",
        "insert  or  ignore into META ( key , value ) values ( 'a b', 'it''s' )",
        "INSERT INTO meta (key, value)\nVALUES ('k', -1.5);",
        "INSERT INTO meta (key, value) VALUES ('k', NULL)",
    ],
)
def test_a_literal_meta_seed_is_accepted(statement: str) -> None:
    Migration(900, "fine", (statement,))


def test_event_hash_columns_accept_16_to_64_characters(conn: sqlite3.Connection) -> None:
    for i, size in enumerate((16, 40, 64)):
        conn.execute(
            "INSERT INTO events (key, ref, file_id, line_offset, kind) VALUES (?, ?, ?, 0, 'turn')",
            ("a" * size, "b" * size, i),
        )
    for size in (15, 65):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO events (key, file_id, line_offset, kind) VALUES (?, 9, 0, 'turn')",
                ("a" * size,),
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO events (key, ref, file_id, line_offset, kind) "
                "VALUES ('a' || hex(randomblob(8)), ?, 9, 0, 'turn')",
                ("b" * size,),
            )


def test_paths_and_names_take_4096_characters(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO sessions (session_id, project_dir, first_ingest_at, last_ingest_at) "
        "VALUES ('s', ?, 0, 0)",
        ("p" * 4096,),
    )


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("harness_runs", "claude_session_ids"),
        ("retros", "counts"),
        ("retros", "dropped"),
        ("retros", "warnings"),
    ],
)
def test_json_lists_take_65536_characters(
    conn: sqlite3.Connection, table: str, column: str
) -> None:
    value = '"' + "x" * (65_536 - 2) + '"'  # valid JSON of exactly 65536 characters
    _insert(conn, table, {**BASE_ROWS[table], column: value})


# --- migration 4000 (the interactive retro, #40) ----------------------------------------------


def test_the_mode_of_a_retro_is_headless_or_interactive(conn: sqlite3.Connection) -> None:
    sql = "INSERT INTO retros (id, key, state, created_at, mode) VALUES (?, ?, 'done', 0, ?)"
    conn.execute(sql, ("ra-aaaaaaaa", "k" * 64, "interactive"))
    for bad in ("", "Interactive", "window", "headless "):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql, ("ra-bbbbbbbb", "k" * 64, bad))
    with pytest.raises(sqlite3.IntegrityError):  # NOT NULL
        conn.execute(sql, ("ra-cccccccc", "k" * 64, None))


def test_the_agent_id_of_a_retro_is_null_or_eleven_characters(conn: sqlite3.Connection) -> None:
    sql = "INSERT INTO retros (id, key, state, created_at, agent_id) VALUES (?, ?, 'done', 0, ?)"
    conn.execute(sql, ("ra-aaaaaaaa", "k" * 64, None))
    conn.execute(sql, ("ra-bbbbbbbb", "k" * 64, "ag-aaaaaaaa"))
    for bad in ("", "ag-aaaaaaa", "ag-aaaaaaaaa"):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql, ("ra-cccccccc", "k" * 64, bad))


@pytest.mark.parametrize(
    "change",
    [
        {"agent_id": "ag-short"},
        {"retro_id": "ra-short"},
        {"teardown_state": "torn_down"},
        {"teardown_state": None},
        {"csession_id": "c" * 129},
        {"created_at": None},
    ],
)
def test_a_retro_agents_row_refuses_what_its_checks_name(
    conn: sqlite3.Connection, change: dict[str, object]
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "retro_agents", {**BASE_ROWS["retro_agents"], **change})


def test_a_retro_agents_row_is_one_per_agent(conn: sqlite3.Connection) -> None:
    _insert(conn, "retro_agents", BASE_ROWS["retro_agents"])
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "retro_agents", BASE_ROWS["retro_agents"])
    for state in ("pending", "done", "skipped"):
        _insert(
            conn,
            "retro_agents",
            {**BASE_ROWS["retro_agents"], "agent_id": f"ag-{state[:8]:a<8}"},
        )


def test_an_old_store_migrates_with_headless_on_every_row(tmp_path: Path) -> None:
    old = [m for m in MIGRATIONS if m.number < 4000]
    directory = state_path(tmp_path)
    store = open_store(ClockedGateway(), directory, migrations=old)
    store.conn.execute(
        "INSERT INTO retros (id, key, state, created_at) VALUES ('ra-aaaaaaaa', ?, 'done', 0)",
        ("k" * 64,),
    )
    store.close()
    store = open_store(ClockedGateway(), directory)
    try:
        assert store.conn.execute("SELECT mode, agent_id FROM retros").fetchall() == [
            ("headless", None)
        ]
        assert store.conn.execute("SELECT COUNT(*) FROM retro_agents").fetchone() == (0,)
        assert 4000 in [r[0] for r in store.conn.execute("SELECT number FROM schema_migrations")]
    finally:
        store.close()


# --- migration 4200 (retro publish, #42) --------------------------------------------------------


def _publication(**change: object) -> dict[str, object]:
    return {**BASE_ROWS["retro_publications"], **change}


@pytest.mark.parametrize(
    "change",
    [
        {"id": None},
        {"id": "pb-short"},
        {"id": "pb-aaaaaaaaa"},
        {"retro_id": "ra-short"},
        {"retro_key": "k" * 63},
        {"digest_sha256": "d" * 65},
        {"digest_sha256": None},
        {"target": ""},
        {"target": "t" * 33},
        {"target_type": "webhook"},
        {"state": "done"},
        {"state": None},
        {"reason": "r" * 65},
        {"payload_sha256": "p" * 63},
        {"payload_bytes": 0},
        {"payload_bytes": 1048577},
        {"payload_format": 2},
        {"target_sha256": "t" * 63},
        {"target_sha256": None},
        {"include": "not json"},
        {"include": '["' + "x" * 70 + '"]'},
        {"actor": "a" * 71},
        {"confirmed": "y"},
        {"again_of": "pb-short"},
        {"ref": "r" * 513},
        {"day": "2026-11-2"},
        {"lease_start": "s" * 65},
        {"created_at": None},
    ],
)
def test_a_publication_row_refuses_what_its_checks_name(
    conn: sqlite3.Connection, change: dict[str, object]
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "retro_publications", _publication(**change))


def test_a_publication_row_keeps_the_boundary_values(conn: sqlite3.Connection) -> None:
    _insert(conn, "retro_publications", _publication(payload_bytes=1048576, state="published"))
    _insert(
        conn,
        "retro_publications",
        _publication(
            id="pb-bbbbbbbb",
            state="published",
            target="t" * 32,
            actor="a" * 70,
            ref="r" * 512,
            reason="r" * 64,
            again_of="pb-aaaaaaaa",
            include='["summary","findings","candidates"]',
            send_started_at=1,
            finished_at=2,
            confirmed="yes",
            target_type="file",
        ),
    )


def test_a_publication_row_outlives_its_retro(conn: sqlite3.Connection) -> None:
    _insert(conn, "retro_publications", _publication())  # no retros row: there is no foreign key


def test_one_sending_row_per_pair_and_any_number_of_final_ones(conn: sqlite3.Connection) -> None:
    _insert(conn, "retro_publications", _publication())
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "retro_publications", _publication(id="pb-bbbbbbbb"))
    _insert(conn, "retro_publications", _publication(id="pb-bbbbbbbb", target="other"))
    for number, state in enumerate(("published", "failed", "unknown", "canceled", "published")):
        _insert(conn, "retro_publications", _publication(id=f"pb-{number:a>8}", state=state))
    _insert(conn, "retro_publications", _publication(id="pb-cccccccc", state="published"))


def test_a_publication_id_is_unique(conn: sqlite3.Connection) -> None:
    _insert(conn, "retro_publications", _publication(state="published"))
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "retro_publications", _publication(state="published"))


def test_the_indexes_of_publications_exist(conn: sqlite3.Connection) -> None:
    names = {r[1]: r for r in conn.execute("PRAGMA index_list(retro_publications)")}
    assert {
        "retro_publications_pair",
        "retro_publications_day",
        "retro_publications_sending",
    } <= set(names)

    def columns(name: str) -> tuple[str, ...]:
        return tuple(i[2] for i in conn.execute(f"PRAGMA index_info({name})"))

    assert columns("retro_publications_pair") == ("retro_id", "target", "created_at")
    assert columns("retro_publications_day") == ("day",)
    assert columns("retro_publications_sending") == ("retro_id", "target")
    assert names["retro_publications_sending"][2] == 1  # unique


def test_an_old_store_migrates_to_an_empty_publications_table(tmp_path: Path) -> None:
    old = [m for m in MIGRATIONS if m.number < 4200]
    directory = state_path(tmp_path)
    open_store(ClockedGateway(), directory, migrations=old).close()
    store = open_store(ClockedGateway(), directory)
    try:
        assert store.conn.execute("SELECT COUNT(*) FROM retro_publications").fetchone() == (0,)
        assert 4200 in [r[0] for r in store.conn.execute("SELECT number FROM schema_migrations")]
    finally:
        store.close()


# --- migration 4400 (retro resume, #44) ------------------------------------------------------


def test_the_attempt_of_a_retro_is_one_to_twenty_and_defaults_to_one(
    conn: sqlite3.Connection,
) -> None:
    sql = "INSERT INTO retros (id, key, state, created_at, attempt) VALUES (?, ?, 'done', 0, ?)"
    conn.execute(
        "INSERT INTO retros (id, key, state, created_at) VALUES ('ra-zzzzzzzz', ?, 'done', 0)",
        ("k" * 64,),
    )
    assert conn.execute("SELECT attempt, context_sha256 FROM retros").fetchall() == [(1, None)]
    for retro_id, good in (("ra-aaaaaaaa", 1), ("ra-bbbbbbbb", 20)):
        conn.execute(sql, (retro_id, "k" * 64, good))
    # every bad value gets its own fresh id so only the CHECK (or NOT NULL) can refuse it
    for n, bad in enumerate((0, 21, -1, None)):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK|NOT NULL"):
            conn.execute(sql, (f"ra-cccccc0{n}", "k" * 64, bad))


def test_the_context_hash_of_a_retro_is_null_or_sixty_four_characters(
    conn: sqlite3.Connection,
) -> None:
    sql = (
        "INSERT INTO retros (id, key, state, created_at, context_sha256) "
        "VALUES (?, ?, 'done', 0, ?)"
    )
    conn.execute(sql, ("ra-aaaaaaaa", "k" * 64, None))
    conn.execute(sql, ("ra-bbbbbbbb", "k" * 64, "c" * 64))
    for bad in ("", "c" * 63, "c" * 65):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(sql, ("ra-cccccccc", "k" * 64, bad))


@pytest.mark.parametrize(
    "change",
    [
        {"retro_id": "ra-short"},
        {"retro_id": None},
        {"attempt": 0},
        {"attempt": 20},
        {"attempt": None},
        {"state": "done"},
        {"state": "canceled"},
        {"state": None},
        {"reason": "r" * 129},
        {"reason": None},
        {"csession_id": "c" * 129},
        {"agent_id": "ag-short"},
        {"agent_id": "ag-aaaaaaaaa"},
        {"outcome": "o" * 129},
        {"archived_at": None},
    ],
)
def test_a_retro_attempts_row_refuses_what_its_checks_name(
    conn: sqlite3.Connection, change: dict[str, object]
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "retro_attempts", {**BASE_ROWS["retro_attempts"], **change})


@pytest.mark.parametrize(
    "change",
    [
        {"attempt": 1},
        {"attempt": 19},
        {"state": "escalated", "reason": "hook_escalated"},
        {"csession_id": "c" * 128, "outcome": "o" * 128, "agent_id": "ag-aaaaaaaa"},
        {"cost_usd": 0.5, "turns": 3, "sandbox": 1, "started_at": 1, "finished_at": 2},
    ],
)
def test_a_retro_attempts_row_takes_its_bounds(
    conn: sqlite3.Connection, change: dict[str, object]
) -> None:
    _insert(conn, "retro_attempts", {**BASE_ROWS["retro_attempts"], **change})


def test_a_retro_attempts_row_is_one_per_retro_and_attempt(conn: sqlite3.Connection) -> None:
    _insert(conn, "retro_attempts", BASE_ROWS["retro_attempts"])
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "retro_attempts", BASE_ROWS["retro_attempts"])
    _insert(conn, "retro_attempts", {**BASE_ROWS["retro_attempts"], "attempt": 2})
    _insert(conn, "retro_attempts", {**BASE_ROWS["retro_attempts"], "retro_id": "ra-bbbbbbbb"})


@pytest.mark.parametrize(
    "change",
    [
        {"day": "2026-01-1"},
        {"day": "2026-01-011"},
        {"day": None},
        {"retro_id": "ra-short"},
        {"retro_id": None},
        {"attempt": 1},
        {"attempt": 21},
        {"attempt": None},
    ],
)
def test_a_retro_resume_starts_row_refuses_what_its_checks_name(
    conn: sqlite3.Connection, change: dict[str, object]
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "retro_resume_starts", {**BASE_ROWS["retro_resume_starts"], **change})


def test_a_resume_start_is_one_per_retro_attempt_and_may_share_a_day(
    conn: sqlite3.Connection,
) -> None:
    row = BASE_ROWS["retro_resume_starts"]
    _insert(conn, "retro_resume_starts", row)
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "retro_resume_starts", {**row, "day": "2026-01-02"})
    _insert(conn, "retro_resume_starts", {**row, "attempt": 3})  # the same day, the next attempt
    _insert(conn, "retro_starts", {"day": "2026-01-01", "retro_id": "ra-aaaaaaaa"})  # its own table


def test_the_resume_indexes_exist(conn: sqlite3.Connection) -> None:
    found = {
        (r[1], tuple(i[2] for i in conn.execute(f"PRAGMA index_info({r[1]})")))
        for table in ("retro_attempts", "retro_resume_starts")
        for r in conn.execute(f"PRAGMA index_list({table})")
    }
    assert ("retro_attempts_csession", ("csession_id",)) in found
    assert ("retro_resume_starts_day", ("day",)) in found


def test_an_old_store_migrates_with_attempt_one_and_a_null_context_hash(tmp_path: Path) -> None:
    old = [m for m in MIGRATIONS if m.number < 4400]
    directory = state_path(tmp_path)
    store = open_store(ClockedGateway(), directory, migrations=old)
    store.conn.execute(
        "INSERT INTO retros (id, key, state, created_at) VALUES ('ra-aaaaaaaa', ?, 'done', 0)",
        ("k" * 64,),
    )
    store.close()
    store = open_store(ClockedGateway(), directory)
    try:
        assert store.conn.execute("SELECT attempt, context_sha256 FROM retros").fetchall() == [
            (1, None)
        ]
        for table in ("retro_attempts", "retro_resume_starts"):
            assert store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
        assert 4400 in [r[0] for r in store.conn.execute("SELECT number FROM schema_migrations")]
    finally:
        store.close()


@pytest.mark.parametrize(
    "order",
    [
        pair
        for other in (4000, 4200, 4300, 4500)
        if other in {m.number for m in MIGRATIONS}
        for pair in ((other, 4400), (4400, other))
    ],
)
def test_migrations_4000_and_4400_apply_in_either_ledger_order(
    tmp_path: Path, order: tuple[int, int]
) -> None:
    by_number = {m.number: m for m in MIGRATIONS}
    base = [m for m in MIGRATIONS if m.number < 4000]
    directory = state_path(tmp_path)
    # a store that took the first of the pair alone: the second one is then applied by the ledger
    first = open_store(ClockedGateway(), directory, migrations=[*base, by_number[order[0]]])
    first.close()
    store = open_store(ClockedGateway(), directory)
    try:
        applied = {r[0] for r in store.conn.execute("SELECT number FROM schema_migrations")}
        assert set(order) <= applied
        names = {c for c, _ in column_names(store.conn)["retros"]}
        assert {"mode", "agent_id", "attempt", "context_sha256"} <= names
    finally:
        store.close()


# --- migration 4300 (record enrichment, #43) -------------------------------------------------

AGENT = "ag-aaaaaaaa"  # an agent id and a csession id are 11 characters
CSESSION = "cs-aaaaaaaa"
UUID = "0" * 8 + "-" + "0" * 4 + "-" + "0" * 4 + "-" + "0" * 4 + "-" + "0" * 12  # 36 characters


def _refused(conn: sqlite3.Connection, table: str, change: dict[str, object]) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, table, {**BASE_ROWS[table], **change})


def _accepted(conn: sqlite3.Connection, table: str, change: dict[str, object]) -> None:
    conn.execute("SAVEPOINT s")
    _insert(conn, table, {**BASE_ROWS[table], **change})
    conn.execute("ROLLBACK TO s")
    conn.execute("RELEASE s")


@pytest.mark.parametrize(
    "change",
    [
        {"agent_id": "ag-short"},
        {"agent_id": None},
        {"csession_id": "cs-short"},
        {"forked_from": "x" * 12},
        {"status": None},
        {"mode": None},
        {"status": "x" * 65},
        {"kind": "x" * 65},
        {"run_kind": "x" * 65},
        {"placement": "x" * 65},
        {"park_reason": "x" * 65},
        {"needs_attention": "x" * 65},
        {"last_outcome": "x" * 65},
        {"mode": "x" * 65},
        {"last_end_reason": "x" * 129},
        {"run": 0},
        {"run": 1_000_001},
        {"ephemeral": 2},
        {"ephemeral": None},
        {"created_at": None},
        {"updated_at": None},
    ],
)
def test_an_agent_records_row_refuses_what_its_checks_name(
    conn: sqlite3.Connection, change: dict[str, object]
) -> None:
    _refused(conn, "agent_records", change)


@pytest.mark.parametrize(
    "change",
    [
        {"status": "x" * 64},
        {"last_end_reason": "x" * 128},
        {"run": 1},
        {"run": 1_000_000},
        {"csession_id": None, "forked_from": None, "torn_down_at": None},
        {"ephemeral": 1},
    ],
)
def test_an_agent_records_row_takes_its_bounds(
    conn: sqlite3.Connection, change: dict[str, object]
) -> None:
    _accepted(conn, "agent_records", change)


# Every bounded column of the three record tables: the accepted extreme and the first refused
# value on each side, so a CHECK moved by one (``<= 64`` to ``< 64`` or ``<= 65``) is caught.
TEXT_CAPS: list[tuple[str, str, int]] = [
    ("agent_records", "status", 64),
    ("agent_records", "kind", 64),
    ("agent_records", "run_kind", 64),
    ("agent_records", "placement", 64),
    ("agent_records", "park_reason", 64),
    ("agent_records", "needs_attention", 64),
    ("agent_records", "last_outcome", 64),
    ("agent_records", "mode", 64),
    ("agent_records", "last_end_reason", 128),
    ("agent_record_runs", "run_kind", 64),
    ("agent_record_runs", "outcome", 64),
    ("agent_record_runs", "mode", 64),
    ("agent_record_runs", "end_reason", 128),
    ("review_records", "state", 64),
    ("review_records", "mode", 64),
    ("review_records", "phase", 64),
    ("review_records", "reason", 64),
    ("review_records", "verdict", 64),
    ("review_records", "risk", 64),
    ("review_records", "coverage_status", 64),
    ("review_records", "teardown", 64),
    ("review_records", "skill", 128),
    ("review_records", "repo", 255),
    ("review_records", "pr", 266),
]
EXACT_COLUMNS: list[tuple[str, str, int]] = [
    ("agent_records", "agent_id", 11),
    ("agent_records", "csession_id", 11),
    ("agent_records", "forked_from", 11),
    ("agent_record_runs", "agent_id", 11),
    ("agent_record_runs", "csession_id", 11),
    ("agent_record_runs", "claude_session_id", 36),
    ("review_records", "run_id", 11),
    ("review_records", "agent_id", 11),
    ("review_records", "csession_id", 11),
    ("review_records", "previous_run", 11),
]
INT_RANGES: list[tuple[str, str, int, int]] = [
    ("agent_records", "run", 1, 1_000_000),
    ("agent_record_runs", "run", 1, 1_000_000),
    ("agent_record_runs", "exit_code", 0, 255),
    ("review_records", "exit_code", 0, 255),
]
FLAGS: list[tuple[str, str]] = [
    ("agent_records", "ephemeral"),
    ("agent_record_runs", "promoted"),
    ("agent_record_runs", "auto_resumed"),
]
JSON_CAPS: list[tuple[str, int]] = [("severity_counts", 1024), ("warnings", 4096)]


def _json_text(length: int) -> str:
    return '"' + "x" * (length - 2) + '"'  # a JSON string of exactly ``length`` characters


@pytest.mark.parametrize(("table", "column", "cap"), TEXT_CAPS)
def test_every_record_text_column_takes_exactly_its_cap(
    conn: sqlite3.Connection, table: str, column: str, cap: int
) -> None:
    _accepted(conn, table, {column: "x" * cap})
    _refused(conn, table, {column: "x" * (cap + 1)})


@pytest.mark.parametrize(("table", "column", "length"), EXACT_COLUMNS)
def test_every_record_id_column_takes_exactly_its_length(
    conn: sqlite3.Connection, table: str, column: str, length: int
) -> None:
    _accepted(conn, table, {column: "x" * length})
    _refused(conn, table, {column: "x" * (length - 1)})
    _refused(conn, table, {column: "x" * (length + 1)})


@pytest.mark.parametrize(("table", "column", "low", "high"), INT_RANGES)
def test_every_record_integer_column_takes_exactly_its_range(
    conn: sqlite3.Connection, table: str, column: str, low: int, high: int
) -> None:
    _accepted(conn, table, {column: low})
    _accepted(conn, table, {column: high})
    _refused(conn, table, {column: low - 1})
    _refused(conn, table, {column: high + 1})


@pytest.mark.parametrize(("table", "column"), FLAGS)
def test_every_record_flag_is_zero_or_one(
    conn: sqlite3.Connection, table: str, column: str
) -> None:
    _accepted(conn, table, {column: 0})
    _accepted(conn, table, {column: 1})
    _refused(conn, table, {column: 2})
    _refused(conn, table, {column: -1})


@pytest.mark.parametrize(("column", "cap"), JSON_CAPS)
def test_a_review_json_column_takes_exactly_its_cap(
    conn: sqlite3.Connection, column: str, cap: int
) -> None:
    assert len(_json_text(cap)) == cap
    _accepted(conn, "review_records", {column: _json_text(cap)})
    _refused(conn, "review_records", {column: _json_text(cap + 1)})


def test_an_agent_records_row_is_one_per_agent(conn: sqlite3.Connection) -> None:
    _insert(conn, "agent_records", BASE_ROWS["agent_records"])
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "agent_records", BASE_ROWS["agent_records"])


@pytest.mark.parametrize(
    "change",
    [
        {"agent_id": "ag-short"},
        {"agent_id": None},
        {"run": 0},
        {"run": 1_000_001},
        {"run": None},
        {"csession_id": None},
        {"csession_id": "cs-short"},
        {"claude_session_id": "0" * 35},
        {"claude_session_id": "0" * 37},
        {"run_kind": "x" * 65},
        {"outcome": "x" * 65},
        {"mode": "x" * 65},
        {"mode": None},
        {"end_reason": "x" * 129},
        {"promoted": 2},
        {"promoted": None},
        {"auto_resumed": -1},
        {"exit_code": -1},
        {"exit_code": 256},
        {"cost_usd": -0.01},
    ],
)
def test_an_agent_record_runs_row_refuses_what_its_checks_name(
    conn: sqlite3.Connection, change: dict[str, object]
) -> None:
    _refused(conn, "agent_record_runs", change)


@pytest.mark.parametrize(
    "change",
    [
        {"claude_session_id": UUID},
        {"claude_session_id": None, "cost_usd": None, "exit_code": None},
        {"exit_code": 0},
        {"exit_code": 255},
        {"cost_usd": 0},
        {"cost_usd": 12.5},
        {"run": 1_000_000},
    ],
)
def test_an_agent_record_runs_row_takes_its_bounds(
    conn: sqlite3.Connection, change: dict[str, object]
) -> None:
    _accepted(conn, "agent_record_runs", change)


def test_an_agent_run_is_one_per_agent_and_run(conn: sqlite3.Connection) -> None:
    _insert(conn, "agent_record_runs", BASE_ROWS["agent_record_runs"])
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "agent_record_runs", BASE_ROWS["agent_record_runs"])
    _insert(conn, "agent_record_runs", {**BASE_ROWS["agent_record_runs"], "run": 2})
    _insert(
        conn, "agent_record_runs", {**BASE_ROWS["agent_record_runs"], "agent_id": "ag-bbbbbbbb"}
    )


@pytest.mark.parametrize(
    "change",
    [
        {"run_id": "rr-short"},
        {"run_id": None},
        {"agent_id": "ag-short"},
        {"csession_id": "cs-short"},
        {"previous_run": "rr-short"},
        {"state": None},
        {"mode": None},
        {"skill": None},
        {"repo": None},
        {"pr": None},
        {"created_at": None},
        {"warnings": None},
        {"state": "x" * 65},
        {"mode": "x" * 65},
        {"phase": "x" * 65},
        {"reason": "x" * 65},
        {"verdict": "x" * 65},
        {"risk": "x" * 65},
        {"coverage_status": "x" * 65},
        {"teardown": "x" * 65},
        {"skill": "x" * 129},
        {"repo": "x" * 256},
        {"pr": "x" * 267},
        {"exit_code": -1},
        {"exit_code": 256},
        {"severity_counts": "not json"},
        {"severity_counts": '"' + "x" * 1024 + '"'},
        {"warnings": "not json"},
        {"warnings": '"' + "x" * 4096 + '"'},
    ],
)
def test_a_review_records_row_refuses_what_its_checks_name(
    conn: sqlite3.Connection, change: dict[str, object]
) -> None:
    _refused(conn, "review_records", change)


@pytest.mark.parametrize(
    "change",
    [
        {"skill": "x" * 128},
        {"repo": "x" * 255},
        {"pr": "x" * 266},
        {"severity_counts": None},
        {"severity_counts": '"' + "x" * 1022 + '"'},
        {"warnings": '"' + "x" * 4094 + '"'},
        {"exit_code": 255},
        {"agent_id": None, "csession_id": None, "previous_run": None},
    ],
)
def test_a_review_records_row_takes_its_bounds(
    conn: sqlite3.Connection, change: dict[str, object]
) -> None:
    _accepted(conn, "review_records", change)


def test_a_review_run_is_one_row_and_warnings_default_to_an_empty_list(
    conn: sqlite3.Connection,
) -> None:
    _insert(conn, "review_records", BASE_ROWS["review_records"])
    assert conn.execute("SELECT warnings FROM review_records").fetchone() == ("[]",)
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "review_records", BASE_ROWS["review_records"])


def test_the_record_indexes_are_partial_and_on_the_join_columns(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT name, tbl_name, sql FROM sqlite_master WHERE type = 'index' "
        "AND name LIKE '%record%' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    found = {name: (table, re.sub(r"\s+", " ", sql)) for name, table, sql in rows}
    expected = {
        "agent_records_csession": ("agent_records", "csession_id"),
        "agent_record_runs_claude": ("agent_record_runs", "claude_session_id"),
        "review_records_agent": ("review_records", "agent_id"),
        "review_records_csession": ("review_records", "csession_id"),
    }
    assert set(found) == set(expected)
    for name, (table, column) in expected.items():
        assert found[name][0] == table
        assert found[name][1].endswith(f"({column}) WHERE {column} IS NOT NULL")


def test_the_record_meta_values_fit_the_meta_bound(conn: sqlite3.Connection) -> None:
    for key in ("records.agent-spawn", "records.agent-spawn.failed", "records.agent-spawn.cursor"):
        _insert(conn, "meta", {"key": key, "value": "x" * 4096})
    with pytest.raises(sqlite3.IntegrityError):
        _insert(conn, "meta", {"key": "records.review-run", "value": "x" * 4097})


def test_a_store_before_4300_migrates_with_empty_record_tables(tmp_path: Path) -> None:
    old = [m for m in MIGRATIONS if m.number < 4300]
    directory = state_path(tmp_path)
    store = open_store(ClockedGateway(), directory, migrations=old)
    store.conn.execute(
        "INSERT INTO sessions (session_id, project_dir, first_ingest_at, last_ingest_at) "
        "VALUES ('s', 'p', 0, 0)"
    )
    store.close()
    store = open_store(ClockedGateway(), directory)
    try:
        for table in ("agent_records", "agent_record_runs", "review_records"):
            assert store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
        assert store.conn.execute("SELECT COUNT(*) FROM sessions").fetchone() == (1,)
        assert 4300 in [r[0] for r in store.conn.execute("SELECT number FROM schema_migrations")]
    finally:
        store.close()


def test_the_record_migration_adds_no_meta_row_and_changes_no_old_table() -> None:
    migration = next(m for m in MIGRATIONS if m.number == 4300)
    assert migration.name == "record_enrichment"
    for statement in migration.statements:
        assert re.match(r"\s*CREATE\s+(TABLE|INDEX)\b", statement, re.I)
        assert not re.search(r"\bmeta\b|\bALTER\b", statement, re.I)
