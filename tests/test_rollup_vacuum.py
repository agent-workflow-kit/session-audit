"""``rollup --vacuum`` and ``Gateway.disk_free`` (#45, PR 5; design, Rollup, Vacuum).

The vacuum is destructive only in the sense that it takes the write lock for the whole copy, so
the properties are: it runs only when every check passes (each refusal reason), it never runs in a
dry run, it leaves every output exact, a failing ``VACUUM`` leaves the store as it was, and a
reader that opened the old file notices the swap."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from session_audit import vacuum as vacuum_module
from session_audit.cli import main
from session_audit.errors import CliError
from session_audit.gateway import SystemGateway
from session_audit.lease import IngestTarget, acquire
from session_audit.store import StaleRead, open_read_only, open_store

from .fake_gateway import FakeGateway
from .ingesthelp import Corpus, TickGateway, connect, ingest, state_dir_of
from .schemas import validate
from .test_rollup_e2e import cli, counts, read_log, ready, snapshot, wrapped_corpus  # noqa: F401


class VGateway(TickGateway):
    """The real file system with a scripted ``disk_free`` (the paths it was asked about)."""

    def __init__(self) -> None:
        super().__init__()
        self.free: int | Exception = 1 << 40
        self.asked: list[str] = []

    def disk_free(self, path: Any) -> int:
        self.asked.append(os.fsdecode(path))
        if isinstance(self.free, Exception):
            raise self.free
        return self.free


@pytest.fixture
def gw() -> VGateway:
    return VGateway()


@pytest.fixture
def corpus(_private_environment: Path) -> Corpus:
    return Corpus(_private_environment)


def bloat(home: Path) -> None:
    """Free about 4 MB inside ``state.db`` (a table filled and dropped)."""
    conn = connect(home)
    try:
        conn.execute("CREATE TABLE junk (b BLOB)")
        conn.executemany("INSERT INTO junk VALUES (zeroblob(2000))", [()] * 2000)
        conn.commit()
        conn.execute("DROP TABLE junk")
        conn.commit()
    finally:
        conn.close()


def pages(home: Path) -> tuple[int, int]:
    conn = connect(home)
    try:
        size = conn.execute("PRAGMA page_size").fetchone()[0]
        return conn.execute("PRAGMA page_count").fetchone()[0] * size, size
    finally:
        conn.close()


def vacuum_run(
    gw: VGateway, capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, dict[str, Any]]:
    code, out, err = cli(gw, capsys, "rollup", "--vacuum", "--json", "--yes", "--after", "1d", *argv)
    assert code == 0, err
    return code, json.loads(out)


def db_size(home: Path) -> int:
    return (state_dir_of(home) / "state.db").stat().st_size


def test_a_vacuum_after_the_rollup_shrinks_state_db_and_every_output_stays_exact(
    gw: VGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    home = _private_environment
    files = wrapped_corpus(corpus)
    ingest(capsys, gw)
    before = snapshot(gw, capsys)
    for path in files:
        path.unlink()
    ingest(capsys, gw)
    assert cli(gw, capsys, "rollup", "--yes", "--after", "1d")[0] == 0  # the marks
    ingest(capsys, gw)
    bloat(home)
    allocated, _ = pages(home)
    size_before = db_size(home)
    _, doc = vacuum_run(gw, capsys)
    validate(doc, "session-audit/cli/rollup.json")
    assert doc["complete"] and doc["sessions"]["rolled"] == 2
    assert doc["vacuum"]["ran"] is True and doc["vacuum"]["reason"] is None
    assert doc["vacuum"]["bytes_before"] == allocated
    assert 0 < doc["vacuum"]["bytes_after"] < allocated // 4
    assert doc["vacuum"]["bytes_after"] == pages(home)[0]
    assert db_size(home) < size_before // 4
    assert not (state_dir_of(home) / "state.db-wal").exists() or (
        (state_dir_of(home) / "state.db-wal").stat().st_size == 0
    )
    assert gw.asked == [str(state_dir_of(home))]
    assert snapshot(gw, capsys) == before
    entries = [e for e in read_log(home) if e["action"] == "rollup"]
    assert len(entries) == 1 and entries[-1]["vacuumed"] is True  # the marks pass logs none
    assert entries[-1]["complete"] is True
    validate(entries[-1], "session-audit/log.json")
    assert sorted(p.name for p in state_dir_of(home).iterdir() if "journal" in p.name) == []


def test_the_human_output_names_the_shrink(
    gw: VGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    ready(gw, corpus, capsys)
    bloat(_private_environment)
    code, out, err = cli(gw, capsys, "rollup", "--vacuum", "--yes", "--after", "1d")
    assert code == 0, err
    assert "rollup: vacuum shrank state.db from " in out and out.rstrip().endswith("bytes")


def test_a_vacuum_with_nothing_to_roll_runs_and_is_logged(
    gw: VGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    home = _private_environment
    ready(gw, corpus, capsys)
    cli(gw, capsys, "rollup", "--yes", "--after", "1d")  # rolls everything
    bloat(home)
    _, doc = vacuum_run(gw, capsys)
    assert doc["sessions"]["rolled"] == 0 and doc["vacuum"]["ran"] is True
    last = read_log(home)[-1]
    assert last["action"] == "rollup" and last["vacuumed"] is True and last["sessions"] == 0


def test_no_space_skips_the_vacuum_and_the_rollup_still_commits(
    gw: VGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    home = _private_environment
    ready(gw, corpus, capsys)
    bloat(home)
    size = db_size(home)
    gw.free = 1  # less than the live data plus 64 MiB
    _, doc = vacuum_run(gw, capsys)
    validate(doc, "session-audit/cli/rollup.json")
    assert doc["sessions"]["rolled"] == 2 and counts(home)[0] == 0
    assert doc["vacuum"]["ran"] is False and doc["vacuum"]["reason"] == "no_space"
    assert doc["vacuum"]["bytes_before"] == doc["vacuum"]["bytes_after"] > 0
    assert db_size(home) >= size - 1  # nothing shrank (the checkpoint may have grown it)
    assert read_log(home)[-1]["vacuumed"] is False
    code, out, err = cli(gw, capsys, "rollup", "--vacuum", "--yes", "--after", "1d")
    assert code == 0 and out.rstrip().endswith("rollup: vacuum skipped (no_space)")


def test_a_file_system_that_cannot_be_asked_counts_as_no_space(
    gw: VGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    ready(gw, corpus, capsys)
    gw.free = OSError(5, "boom")
    _, doc = vacuum_run(gw, capsys)
    assert doc["vacuum"]["ran"] is False and doc["vacuum"]["reason"] == "no_space"


def test_an_incomplete_pass_is_not_vacuumed(
    gw: VGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from session_audit.commands import rollup as command

    ready(gw, corpus, capsys)
    real = command.run_pass

    def stopped(*args: Any, **kwargs: Any) -> Any:
        out = real(*args, **kwargs)
        kwargs["counts"].remaining = 1  # the budget left a session
        return out

    monkeypatch.setattr(command, "run_pass", stopped)
    _, doc = vacuum_run(gw, capsys)
    assert doc["complete"] is False
    assert doc["vacuum"]["ran"] is False and doc["vacuum"]["reason"] == "incomplete"
    assert gw.asked == []  # decided before the disk is looked at


def test_a_held_ingest_lease_exits_0_without_a_vacuum(
    gw: VGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str]
) -> None:
    ready(gw, corpus, capsys)
    with open_store(gw, str(state_dir_of(Path(os.environ["HOME"])))) as store:
        held = acquire(store, IngestTarget())
        assert held is not None
        _, doc = vacuum_run(gw, capsys)
        held.release()
    assert doc["already_running"] is True and doc["complete"] is False
    assert doc["vacuum"]["ran"] is False and doc["vacuum"]["reason"] == "incomplete"
    validate(doc, "session-audit/cli/rollup.json")


def test_a_dry_run_never_vacuums_and_never_asks_the_disk(
    gw: VGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str]
) -> None:
    ready(gw, corpus, capsys)
    code, out, err = cli(gw, capsys, "rollup", "--dry-run", "--vacuum", "--json", "--after", "1d")
    assert code == 0, err
    assert json.loads(out)["vacuum"] is None and gw.asked == []


def test_without_the_flag_vacuum_is_null_and_prune_has_no_such_flag(
    gw: VGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str]
) -> None:
    ready(gw, corpus, capsys)
    code, out, _ = cli(gw, capsys, "rollup", "--json", "--yes", "--after", "1d")
    assert code == 0 and json.loads(out)["vacuum"] is None and gw.asked == []
    assert cli(gw, capsys, "prune", "--vacuum")[0] == 2


def _retro(
    home: Path, gw: VGateway, state: str, *, live: bool, rid: str = "ra-abcdefgh"
) -> None:
    pid = os.getpid()
    start = gw.process_start(pid)
    assert start is not None
    now = int(gw.now().timestamp() * 1000)
    expires = now + 60_000 if live else now - 1
    conn = connect(home)
    try:
        conn.execute(
            "INSERT INTO retros (id, key, state, created_at, lease_pid, lease_start, "
            "lease_expires_at) VALUES (?, ?, ?, 0, ?, ?, ?)",
            (rid, "k" * 64, state, pid, start, expires),
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("state", "live", "reason"),
    [
        ("running", True, "retro_running"),
        ("digesting", True, "retro_running"),
        ("validating", True, "retro_running"),
        ("running", False, None),  # an expired lease is not live
        ("done", True, None),  # a final retro never blocks
    ],
)
def test_only_a_live_non_final_retro_lease_blocks_the_vacuum(
    gw: VGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
    state: str,
    live: bool,
    reason: str | None,
) -> None:
    ready(gw, corpus, capsys)
    _retro(_private_environment, gw, state, live=live)
    _, doc = vacuum_run(gw, capsys)
    assert doc["vacuum"]["reason"] == reason and doc["vacuum"]["ran"] is (reason is None)
    validate(doc, "session-audit/cli/rollup.json")


def test_a_retro_lease_of_a_dead_process_does_not_block(
    gw: VGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    ready(gw, corpus, capsys)
    conn = connect(_private_environment)
    now = int(gw.now().timestamp() * 1000)
    conn.execute(
        "INSERT INTO retros (id, key, state, created_at, lease_pid, lease_start, "
        "lease_expires_at) VALUES ('ra-abcdefgh', ?, 'running', 0, ?, 'not-this-start', ?)",
        ("k" * 64, os.getpid(), now + 60_000),
    )
    conn.commit()
    conn.close()
    _, doc = vacuum_run(gw, capsys)
    assert doc["vacuum"]["ran"] is True


def test_live_data_over_the_cap_is_too_large_and_exactly_the_cap_is_not(
    gw: VGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _private_environment: Path,
) -> None:
    ready(gw, corpus, capsys)
    monkeypatch.setattr(vacuum_module, "LIVE_MAX", 0)
    _, doc = vacuum_run(gw, capsys)
    assert doc["vacuum"]["ran"] is False and doc["vacuum"]["reason"] == "too_large"
    assert gw.asked == []  # the cap is checked before the disk
    # Nothing is left to roll, so the live size is stable: a cap exactly that size allows it.
    with open_store(gw, str(state_dir_of(_private_environment))) as store:
        live = vacuum_module.sizes(store.conn)[1]
    monkeypatch.setattr(vacuum_module, "LIVE_MAX", live)
    _, doc = vacuum_run(gw, capsys)
    assert doc["vacuum"]["ran"] is True


# --- the free-disk boundary and a failing VACUUM, on a store opened directly ----------------------


@pytest.fixture
def held(
    gw: VGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> Any:
    ready(gw, corpus, capsys)
    store = open_store(gw, str(state_dir_of(_private_environment)))
    lease = acquire(store, IngestTarget())
    assert lease is not None
    yield store, lease
    lease.release()
    store.close()


def test_the_disk_needs_the_live_data_plus_64_mib_exactly(held: Any, gw: VGateway) -> None:
    store, lease = held
    live = vacuum_module.sizes(store.conn)[1]
    need = live + 64 * 1024 * 1024
    gw.free = need - 1
    refused = vacuum_module.vacuum(store, lease)
    assert refused.reason == "no_space" and not refused.ran
    gw.free = need
    assert vacuum_module.vacuum(store, lease).ran is True


class Failing:
    """A connection whose ``VACUUM`` raises; everything else is the real connection."""

    def __init__(self, conn: sqlite3.Connection, error: sqlite3.Error) -> None:
        self.conn, self.error = conn, error
        self.vacuum_in_transaction: bool | None = None

    def execute(self, sql: str, *params: Any) -> Any:
        if sql == "VACUUM":
            self.vacuum_in_transaction = self.conn.in_transaction
            raise self.error
        return self.conn.execute(sql, *params)


@pytest.mark.parametrize(
    ("message", "retryable"),
    [("database or disk is full", False), ("database is locked", True)],
)
def test_a_failing_vacuum_is_a_store_error_and_leaves_the_store_as_it_was(
    held: Any,
    gw: VGateway,
    _private_environment: Path,
    message: str,
    retryable: bool,
) -> None:
    store, lease = held
    home = _private_environment
    rows = {t: counts(home)[i] for i, t in enumerate(("events", "rollups"))}
    before = (state_dir_of(home) / "state.db").read_bytes()
    real = store.conn
    failing = Failing(real, sqlite3.OperationalError(message))
    store.conn = failing
    with pytest.raises(CliError) as caught:
        vacuum_module.vacuum(store, lease)
    store.conn = real
    assert caught.value.details["reason"] == "store_unwritable"
    assert failing.vacuum_in_transaction is False  # VACUUM cannot run inside a transaction
    assert caught.value.details["retryable"] is retryable
    assert real.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert counts(home) == (rows["events"], rows["rollups"])
    assert (state_dir_of(home) / "state.db").read_bytes() == before
    assert not any("journal" in p.name for p in state_dir_of(home).iterdir())


def test_a_vacuum_failure_after_a_complete_pass_keeps_the_pass_logged_complete(
    gw: VGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _private_environment: Path,
) -> None:
    from session_audit import store as store_module
    from session_audit.commands import rollup as command

    home = _private_environment
    ready(gw, corpus, capsys)

    def boom(store: Any, lease: Any) -> Any:
        raise store_module.unwritable("the disk is full")

    monkeypatch.setattr(command, "vacuum", boom)
    code, out, _ = cli(gw, capsys, "rollup", "--vacuum", "--json", "--yes", "--after", "1d")
    assert code == 12 and json.loads(out)["error"]["details"]["reason"] == "store_unwritable"
    assert counts(home)[0] == 0  # the rollup itself is committed
    entry = read_log(home)[-1]
    assert entry["action"] == "rollup" and entry["complete"] is True
    assert entry["vacuumed"] is False and entry["sessions"] == 2
    wal = state_dir_of(home) / "state.db-wal"
    assert not wal.exists() or wal.stat().st_size == 0  # the checkpoint still ran


# --- readers --------------------------------------------------------------------------------------


def test_an_immutable_view_opened_before_the_vacuum_notices_the_swap(
    gw: VGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    home = _private_environment
    ready(gw, corpus, capsys)  # no process holds the store now: no -wal, so the view is immutable
    bloat(home)
    directory = str(state_dir_of(home))
    view = open_read_only(gw, directory)
    assert view is not None and view.guard is not None
    view.check()
    with open_store(gw, directory) as store:
        lease = acquire(store, IngestTarget())
        assert lease is not None
        assert vacuum_module.vacuum(store, lease).ran
        store.checkpoint()
        lease.release()
    with pytest.raises(StaleRead):
        view.check()
    view.close()
    again = open_read_only(gw, directory)
    assert again is not None
    again.check()
    again.close()


def test_a_reader_during_the_vacuum_window_sees_the_same_data_after_it(
    held: Any, gw: VGateway, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    store, lease = held  # a writer is open: a read follows the log (mode=ro)
    home = _private_environment
    directory = str(state_dir_of(home))
    view = open_read_only(gw, directory)
    assert view is not None and view.guard is None
    query = "SELECT COUNT(*), COALESCE(SUM(output_tokens), 0) FROM rollups"
    expected = view.execute(query).fetchone()
    view.close()
    assert vacuum_module.vacuum(store, lease).ran
    after = open_read_only(gw, directory)
    assert after is not None
    assert after.execute(query).fetchone() == expected
    after.close()
    store.checkpoint()
    code, out, err = cli(gw, capsys, "usage", "--json", "--by", "model")
    assert code == 0, err
    assert json.loads(out)["totals"]


# --- Gateway.disk_free ----------------------------------------------------------------------------


def test_the_system_gateway_reports_the_free_bytes_of_the_file_system(tmp_path: Path) -> None:
    info = os.statvfs(tmp_path)
    free = SystemGateway().disk_free(tmp_path)
    assert free == info.f_bavail * info.f_frsize or abs(free - info.f_bavail * info.f_frsize) < (
        1 << 30
    )
    assert isinstance(free, int) and free >= 0


def test_the_system_gateway_raises_for_a_path_that_does_not_exist(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        SystemGateway().disk_free(tmp_path / "missing")


def test_the_fake_gateway_scripts_the_free_space() -> None:
    fake = FakeGateway()
    assert fake.disk_free("/state") == 1 << 40
    fake.disk_free_bytes = 7
    assert fake.disk_free("/state") == 7 and fake.disk_free_asked == ["/state", "/state"]
