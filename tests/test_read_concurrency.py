"""Reads never fail or return torn data while a live writer works (issue #66).

A real writer process opens the store, commits transactions that keep six multi-page ``meta`` rows
equal, checkpoints, closes (which checkpoints and deletes the ``-wal`` and ``-shm`` files) and
opens again, while this process reads in a bounded loop through every read path. A read must
return rows that are all equal, or fail with the retryable store error (exit 12); it must never
return rows of two different transactions. Every process is recorded at launch and waited for; a
hung one is killed by its exact pid only."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

from session_audit.command import Context
from session_audit.errors import CliError
from session_audit.gateway import SystemGateway
from session_audit.sessionquery import read_store, read_stream
from session_audit.store import open_store

from .storehelp import state_path

KEYS = tuple(f"torn{n}" for n in range(6))
PAD = "x" * 3900  # one row per 4 KiB page

WRITER = textwrap.dedent(
    f"""
    import os, sys, time
    from session_audit.gateway import SystemGateway
    from session_audit.store import open_store

    directory, ready, stop, cycles = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
    keys = {KEYS!r}
    counter = 0
    for cycle in range(cycles):
        store = open_store(SystemGateway(), directory)
        for _ in range(2):
            counter += 1
            value = f"{{counter:08d}}" + {PAD!r}
            with store.transaction() as conn:
                for key in keys:
                    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                                 (key, value))
            if True:
                store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if cycle == 0 and counter == 1:
                open(ready, "w").close()
        store.close()  # checkpoints and deletes the -wal and -shm files
        if os.path.exists(stop):
            break
        time.sleep(0.011)  # the store is quiet (no -wal file) for a moment, as between ingests
    """
)


def seed(directory: str) -> None:
    store = open_store(SystemGateway(), directory)
    with store.transaction() as conn:
        for key in KEYS:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, "00000000" + PAD)
            )
    store.close()


def torn_rows(conn: sqlite3.Connection | None) -> list[str]:
    """One query per row with a short pause between them: a read phase that is long enough for a
    writer to start, checkpoint and close in the middle of it."""
    assert conn is not None
    found = []
    for key in KEYS:
        found.append(conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()[0][:8])
        time.sleep(0.004)
    return found


def start_writer(
    tmp_path: Path, directory: str, cycles: int
) -> tuple[subprocess.Popen[bytes], Path]:
    script = tmp_path / "writer.py"
    script.write_text(WRITER, encoding="utf-8")
    ready, stop = tmp_path / "ready", tmp_path / "stop"
    proc = subprocess.Popen(
        [sys.executable, "-I", str(script), directory, str(ready), str(stop), str(cycles)],
        env=dict(os.environ),
    )
    end = time.monotonic() + 30
    while not ready.exists() and time.monotonic() < end and proc.poll() is None:
        time.sleep(0.01)
    assert ready.exists(), "the writer did not start"
    return proc, stop


def stop_writer(proc: subprocess.Popen[bytes], stop: Path) -> None:
    stop.write_text("stop", encoding="utf-8")
    try:
        assert proc.wait(timeout=30) == 0
    except subprocess.TimeoutExpired:
        proc.kill()  # the exact process this test started
        proc.wait()
        raise


def hammer(
    tmp_path: Path, read: object, *, iterations: int = 100, cycles: int = 400
) -> tuple[int, int]:
    """Run ``read`` (no argument; raises ``CliError`` or returns the list of row prefixes) in a
    bounded loop while the writer runs. Returns (good reads, retryable errors)."""
    directory = state_path(tmp_path)
    seed(directory)
    proc, stop = start_writer(tmp_path, directory, cycles)
    good = retried = 0
    try:
        deadline = time.monotonic() + 10
        for _ in range(iterations):
            if time.monotonic() > deadline or proc.poll() is not None:
                break
            try:
                rows = read()  # type: ignore[operator]
            except CliError as exc:
                assert exc.details["reason"] == "store_unwritable"
                assert exc.details["retryable"] is True, exc
                retried += 1
                continue
            assert len(set(rows)) == 1 and len(rows) == len(KEYS), rows  # never torn
            good += 1
            time.sleep(0.0073)  # readers come and go: some start while no -wal file exists
    finally:
        stop_writer(proc, stop)
    assert good > 0
    return good, retried


def ctx_of(tmp_path: Path) -> Context:
    return Context(SystemGateway(), out=None, state_directory=state_path(tmp_path))  # type: ignore[arg-type]


def test_read_store_is_never_torn_while_a_writer_opens_writes_and_closes(tmp_path: Path) -> None:
    ctx = ctx_of(tmp_path)
    hammer(tmp_path, lambda: read_store(ctx, torn_rows))


def test_read_stream_is_never_torn_while_a_writer_opens_writes_and_closes(tmp_path: Path) -> None:
    ctx = ctx_of(tmp_path)

    def read() -> list[str]:
        return list(read_stream(ctx, lambda conn: iter(torn_rows(conn))))

    hammer(tmp_path, read)
