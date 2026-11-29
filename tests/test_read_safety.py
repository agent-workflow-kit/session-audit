"""The read-only open of the store (issue #66): what it creates, what it checks, when it repeats."""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from session_audit import retroscope
from session_audit import store as store_module
from session_audit.command import Context
from session_audit.errors import CliError
from session_audit.gateway import SystemGateway
from session_audit.sessionquery import read_stream
from session_audit.store import (
    READ_ATTEMPTS,
    RETRY_SECONDS,
    STAMP_MARGIN_SECONDS,
    StaleRead,
    inspect_store,
    open_read_only,
    open_store,
    read_consistent,
)

from .storehelp import V1, V2, ClockedGateway, state_path


class StampGateway(ClockedGateway):
    """A gateway whose clock is set by the test and moves only when something sleeps; every sleep
    is recorded."""

    def __init__(self, at: datetime) -> None:
        super().__init__()
        self.at = at
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.at += timedelta(seconds=seconds)


class SleepGateway(ClockedGateway):
    def __init__(self) -> None:
        super().__init__()
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


class RealSleepGateway(SystemGateway):
    """The real clock and real sleeps (the racy-stamp wait needs both); records the sleeps."""

    def __init__(self) -> None:
        super().__init__()
        self.sleeps: list[float] = []

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        super().sleep(seconds)


def last_change(directory: str) -> datetime:
    info = os.stat(f"{directory}/state.db")
    return datetime.fromtimestamp(info.st_ctime_ns / 1e9, UTC)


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

    assert read_consistent(SystemGateway(), directory, work) == 2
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
        read_consistent(SystemGateway(), directory, work)
    assert caught.value.exit_code == 12
    assert caught.value.details == {"reason": "store_unwritable", "retryable": True}
    assert len(calls) == READ_ATTEMPTS


def test_a_database_written_just_now_makes_the_open_wait_out_the_margin(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    gateway = StampGateway(last_change(directory) + timedelta(milliseconds=10))
    assert read_consistent(gateway, directory, marker) == 1
    assert gateway.sleeps  # it did not trust the stamp inside one timestamp tick
    assert sum(gateway.sleeps) >= STAMP_MARGIN_SECONDS - 0.01


def test_an_old_database_is_trusted_at_once(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    gateway = StampGateway(last_change(directory) + timedelta(seconds=5))
    assert read_consistent(gateway, directory, marker) == 1
    assert gateway.sleeps == []


def test_a_future_ctime_waits_only_a_bounded_number_of_looks(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    gateway = StampGateway(last_change(directory) - timedelta(seconds=30))  # clock stepped back
    assert read_consistent(gateway, directory, marker) == 1
    # at most four looks per settled stamp (the open takes two), not a wait for the clock
    assert 0 < len(gateway.sleeps) <= 8


def test_a_recent_mtime_with_an_old_ctime_does_not_make_the_open_wait(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    path = f"{directory}/state.db"
    old = os.stat(path).st_ctime_ns
    now = datetime.fromtimestamp(old / 1e9, UTC) + timedelta(seconds=5)
    gateway = StampGateway(now)
    mtime_ns = int(now.timestamp() * 1e9) - 1_000_000  # 1 ms before "now"
    os.utime(path, ns=(mtime_ns, mtime_ns))  # a program can set the mtime, not the ctime
    assert read_consistent(gateway, directory, marker) == 1
    assert gateway.sleeps == []


class WriterAppearsGateway(ClockedGateway):
    """Starts a writer (which commits a marker and stays open) when the ``-shm`` file is looked at
    for the first time: after the decision about the log would have been taken."""

    def __init__(self, directory: str) -> None:
        super().__init__()
        self.directory = directory
        self.writer: object | None = None

    def lstat(self, path: str | bytes | os.PathLike[str]) -> os.stat_result:
        if str(path).endswith("state.db-shm") and self.writer is None:
            store = open_store(ClockedGateway(), self.directory)
            with store.transaction() as conn:
                conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('marker', 9)")
            self.writer = store
        return super().lstat(path)


def test_a_writer_that_appears_between_the_log_lstats_is_caught_by_the_guard_and_retried(
    tmp_path: Path,
) -> None:
    # The three lstats of a stamp are not atomic. The writer starts after the -wal lstat saw no
    # log, so the first view is immutable (the log decision was taken without it); the guard sees
    # the changed files and the read starts again. What is proved: the result is the new state,
    # reached through a retry, not that the log decision itself was right.
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    gateway = WriterAppearsGateway(directory)
    try:
        assert read_consistent(gateway, directory, marker) == 9  # the new state, via a retry
    finally:
        if gateway.writer is not None:
            gateway.writer.close()  # type: ignore[attr-defined]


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
    hint = caught.value.hint or ""
    assert "writer is closing" in hint and "run ingest" in hint
    assert "crashed" not in hint and "stopped" not in hint


def test_a_symlinked_log_with_no_shm_is_refused_for_good_without_waiting(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    target = tmp_path / "elsewhere"
    target.write_bytes(b"\x00" * 64)
    os.symlink(target, f"{directory}/state.db-wal")
    gateway = SleepGateway()
    with pytest.raises(CliError) as caught:
        read_consistent(gateway, directory, marker)
    assert caught.value.exit_code == 12
    assert caught.value.details == {"reason": "store_unwritable", "retryable": False}
    assert gateway.sleeps == []


def test_a_failing_pragma_closes_the_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    opened: list[sqlite3.Connection] = []
    real = store_module._connect_view

    def spy(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn = real(*args, **kwargs)  # type: ignore[arg-type]
        opened.append(conn)
        original = conn.execute

        def execute(sql: str, *a: Any) -> sqlite3.Cursor:
            if sql.startswith("PRAGMA query_only"):
                raise sqlite3.OperationalError("injected")
            return original(sql, *a)

        conn.execute = execute  # type: ignore[method-assign,assignment]
        return conn

    monkeypatch.setattr(store_module, "_connect_view", spy)
    with pytest.raises(CliError):
        open_read_only(ClockedGateway(), directory)
    assert opened
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")  # closed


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
    ctx = Context(SystemGateway(), out=None, state_directory=directory)  # type: ignore[arg-type]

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


def test_a_stream_disturbed_after_its_last_item_ends_with_the_retryable_error(
    tmp_path: Path,
) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    ctx = Context(SystemGateway(), out=None, state_directory=directory)  # type: ignore[arg-type]

    def work(conn: sqlite3.Connection | None) -> object:
        yield 0
        set_marker(directory, 2)  # a writer changes the store after the last row was produced

    items: list[int] = []
    with pytest.raises(CliError) as caught:
        for item in read_stream(ctx, work):  # type: ignore[arg-type]
            items.append(item)  # type: ignore[arg-type]
    assert items == [0]
    assert caught.value.exit_code == 12 and caught.value.details["retryable"] is True


def test_a_stream_disturbed_before_its_first_item_waits_and_starts_again(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    gateway = RealSleepGateway()
    ctx = Context(gateway, out=None, state_directory=directory)  # type: ignore[arg-type]
    runs: list[int] = []

    def work(conn: sqlite3.Connection | None) -> object:
        runs.append(1)
        if len(runs) == 1:
            set_marker(directory, 2)
        yield marker(conn)

    assert list(read_stream(ctx, work)) == [2]  # type: ignore[arg-type]
    assert len(runs) == 2
    assert RETRY_SECONDS in gateway.sleeps


def test_a_lookup_that_is_read_again_does_not_repeat_its_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = state_path(tmp_path)
    set_marker(directory, 1)
    ctx = Context(ClockedGateway(), out=None, state_directory=directory)  # type: ignore[arg-type]
    full = "a" * retroscope.FULL_ID_LENGTH
    other = "b" * retroscope.FULL_ID_LENGTH
    calls: list[str] = []

    def resolve(conn: object, prefix: str) -> str:
        calls.append(prefix)
        if len(calls) == 2:
            raise StaleRead  # the first read breaks halfway
        if prefix == other:
            raise retroscope.PrefixNotFoundError("not found", "SESSION")
        return prefix

    monkeypatch.setattr(retroscope, "resolve_session", resolve)
    found, unknown = retroscope._lookup(ctx, [full, other])
    assert found == [full]
    assert unknown == [other]
