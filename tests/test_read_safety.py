"""The read-only open of the store (issue #66): what it creates, what it checks, when it repeats."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from session_audit.command import Context
from session_audit.errors import CliError
from session_audit.sessionquery import read_stream
from session_audit.store import (
    READ_ATTEMPTS,
    StaleRead,
    inspect_store,
    open_read_only,
    open_store,
    read_consistent,
)

from .storehelp import V1, V2, ClockedGateway, state_path


def listing(directory: str) -> list[str]:
    return sorted(os.listdir(directory))


def set_marker(directory: str, value: int) -> None:
    store = open_store(ClockedGateway(), directory)
    with store.transaction() as conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('marker', ?)", (value,))
    store.close()


def marker(conn: sqlite3.Connection | None) -> int:
    assert conn is not None
    return int(conn.execute("SELECT value FROM meta WHERE key = 'marker'").fetchone()[0])


def test_a_read_of_a_closed_store_leaves_no_wal_or_shm_and_migrates_nothing(
    tmp_path: Path,
) -> None:
    directory = state_path(tmp_path)
    open_store(ClockedGateway(), directory, migrations=V1).close()
    before = listing(directory)
    assert before == ["state.db"]
    # The code knows a migration (900) the store lacks: a read leaves it pending.
    assert inspect_store(ClockedGateway(), directory, migrations=V2).state == "pending"
    seen = read_consistent(
        ClockedGateway(), directory, lambda conn: marker_or_none(conn), migrations=V2
    )
    assert seen is None
    assert listing(directory) == before
    peek = sqlite3.connect(f"file:{directory}/state.db?mode=ro&immutable=1", uri=True)
    try:
        found = peek.execute("SELECT name FROM sqlite_master WHERE name = 't_nine'").fetchall()
    finally:
        peek.close()
    assert found == []  # not migrated


def marker_or_none(conn: sqlite3.Connection | None) -> int | None:
    assert conn is not None
    row = conn.execute("SELECT value FROM meta WHERE key = 'marker'").fetchone()
    return None if row is None else int(row[0])


def test_a_read_with_a_live_writer_sees_its_commits_and_creates_nothing(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    writer = open_store(ClockedGateway(), directory)  # stays open: a -wal and -shm exist
    try:
        with writer.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('marker', 7)")
        before = listing(directory)
        assert "state.db-wal" in before and "state.db-shm" in before
        assert read_consistent(ClockedGateway(), directory, marker) == 7  # read through the log
        assert listing(directory) == before
        with writer.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('marker', 8)")
        assert read_consistent(ClockedGateway(), directory, marker) == 8
    finally:
        writer.close()


def test_an_immutable_view_notices_a_writer_that_changed_the_files(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    conn = open_read_only(ClockedGateway(), directory)
    assert conn is not None
    try:
        conn.check()  # nothing changed yet
        set_marker(directory, 2)  # a writer opens, commits, checkpoints and closes
        with pytest.raises(StaleRead):
            conn.check()
    finally:
        conn.close()


def test_a_read_that_a_writer_disturbed_starts_again_and_returns_the_new_state(
    tmp_path: Path,
) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    calls: list[int] = []

    def work(conn: sqlite3.Connection | None) -> int:
        value = marker(conn)
        calls.append(value)
        if len(calls) == 1:
            set_marker(directory, 2)  # a whole ingest runs in the middle of the first read
        return value

    assert read_consistent(ClockedGateway(), directory, work) == 2
    assert calls == [1, 2]
    assert listing(directory) == ["state.db"]


def test_a_read_that_never_settles_is_the_retryable_store_error(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 0)
    calls: list[int] = []

    def work(conn: sqlite3.Connection | None) -> int:
        calls.append(1)
        set_marker(directory, len(calls))
        return len(calls)

    with pytest.raises(CliError) as caught:
        read_consistent(ClockedGateway(), directory, work)
    assert caught.value.exit_code == 12
    assert caught.value.details == {"reason": "store_unwritable", "retryable": True}
    assert len(calls) == READ_ATTEMPTS


def test_a_log_with_no_shm_is_refused_and_no_shm_is_created(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    wal = Path(directory, "state.db-wal")
    wal.write_bytes(b"\x00" * 64)  # what a writer that crashed leaves
    wal.chmod(0o600)
    before = listing(directory)
    with pytest.raises(CliError) as caught:
        read_consistent(ClockedGateway(), directory, marker)
    assert caught.value.exit_code == 12 and caught.value.details["retryable"] is True
    assert listing(directory) == before  # no -shm created, nothing recovered
    assert wal.read_bytes() == b"\x00" * 64


def test_an_empty_log_with_no_shm_is_no_log_and_a_read_creates_no_shm(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 5)
    wal = Path(directory, "state.db-wal")
    wal.write_bytes(b"")
    wal.chmod(0o600)
    before = listing(directory)
    assert read_consistent(ClockedGateway(), directory, marker) == 5
    assert listing(directory) == before  # no -shm created


def test_a_newer_store_is_still_refused_and_a_missing_one_reads_as_none(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    assert read_consistent(ClockedGateway(), directory, lambda conn: conn) is None
    assert not Path(directory).exists()
    open_store(ClockedGateway(), directory, migrations=V2).close()
    with pytest.raises(CliError) as caught:
        read_consistent(ClockedGateway(), directory, marker_or_none, migrations=V1)
    assert caught.value.exit_code == 20


def test_a_stream_that_is_disturbed_after_an_item_ends_with_the_retryable_error(
    tmp_path: Path,
) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    ctx = Context(ClockedGateway(), out=None, state_directory=directory)  # type: ignore[arg-type]

    def work(conn: sqlite3.Connection | None) -> object:
        assert conn is not None
        for number in range(3):
            if number == 1:
                set_marker(directory, 2)  # a writer changes the store after the first item
            yield number

    items: list[int] = []
    with pytest.raises(CliError) as caught:
        for item in read_stream(ctx, work):  # type: ignore[arg-type]
            items.append(item)  # type: ignore[arg-type]
    assert items == [0]  # a consistent prefix, then the error
    assert caught.value.exit_code == 12 and caught.value.details["retryable"] is True


def test_a_stream_disturbed_before_its_first_item_starts_again(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    ctx = Context(ClockedGateway(), out=None, state_directory=directory)  # type: ignore[arg-type]
    runs: list[int] = []

    def work(conn: sqlite3.Connection | None) -> object:
        runs.append(1)
        if len(runs) == 1:
            set_marker(directory, 2)
        yield marker(conn)

    assert list(read_stream(ctx, work)) == [2]  # type: ignore[arg-type]
    assert len(runs) == 2
