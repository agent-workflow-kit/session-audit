"""Exactness over seeded random stores (#45, PR 3): ``rolluphelp.build_store`` writes four sessions
with subagents, compactions, errors and denials with and without refs (one to a call in another
session), null timestamps and copies across sessions. After the real ``rollup`` command every
output of every command is the same as before, in every zone, and the Python oracle of the totals
agrees at every batch size."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from session_audit.lease import IngestTarget, acquire
from session_audit.rollup import run_pass
from session_audit.store import open_store

from .ingesthelp import Corpus, TickGateway, connect, scalar, state_dir_of
from .rollupfix import DAY, totals
from .rolluphelp import SESSIONS, build_store
from .test_rollup_e2e import cli, snapshot


def prepare(home: Path, seed: int, events: int) -> Path:
    """The store of ``build_store`` with its files moved under a real transcript root (nothing on
    disk), every file marked gone and the counter above the mark."""
    build_store(home, seed, events_per_session=events)
    corpus = Corpus(home)
    (corpus.root / "proj").mkdir(exist_ok=True, mode=0o700)
    conn = connect(home)
    try:
        for (fid,) in conn.execute("SELECT id FROM files").fetchall():
            conn.execute(
                "UPDATE files SET path = ?, gone_seq = 1 WHERE id = ?",
                (bytes(corpus.root / "proj" / f"{fid}.jsonl"), fid),
            )
        conn.execute("INSERT INTO meta (key, value) VALUES ('clean_ingest_seq', 2)")
        conn.commit()
    finally:
        conn.close()
    return corpus.root


def oracle(home: Path) -> dict[tuple[object, ...], list[object]]:
    conn = sqlite3.connect(state_dir_of(home) / "state.db")
    try:
        return totals(conn)
    finally:
        conn.close()


@pytest.mark.parametrize("seed", [3, 11, 29])
def test_the_command_leaves_every_output_of_every_command_unchanged(
    seed: int, _private_environment: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = _private_environment
    prepare(home, seed, 150)
    gw = TickGateway()
    gw.clock.advance(400 * 86400)
    windows = (("2026-11-16T00:00:00Z", "2026-11-25T12:15:00Z"),)
    zones = ("UTC", "Asia/Kathmandu", "Australia/Lord_Howe")
    before = snapshot(gw, capsys, SESSIONS, zones, windows)
    expected = oracle(home)
    events = scalar(home, "SELECT COUNT(*) FROM events")
    code, out, err = cli(gw, capsys, "rollup", "--yes", "--after", "1d", "--json")
    assert code == 0, err
    after = snapshot(gw, capsys, SESSIONS, zones, windows)
    assert after == before
    assert oracle(home) == expected
    left = scalar(home, "SELECT COUNT(*) FROM events")
    rows = scalar(home, "SELECT COUNT(*) FROM rollups")
    assert 0 < left < events and rows > 0  # events kept (copies, cross-session refs) and rolled
    assert scalar(home, "SELECT COUNT(*) FROM sessions WHERE rolled_at IS NOT NULL") == 4


@pytest.mark.parametrize("batch", [1, 2, 7])
@pytest.mark.parametrize("seed", [5, 8, 13])
def test_the_oracle_totals_are_equal_at_every_batch_size(
    seed: int, batch: int, _private_environment: Path
) -> None:
    home = _private_environment
    prepare(home, seed, 40)
    gw = TickGateway()
    gw.clock.advance(400 * 86400)
    expected = oracle(home)
    store = open_store(gw, str(state_dir_of(home)))
    lease = acquire(store, IngestTarget())
    assert lease is not None
    try:
        counts = run_pass(
            store,
            lease,
            gw,
            [str(Corpus(home).root)],
            after=DAY,
            budget=timedelta(minutes=5),
            batch=batch,
        )
        assert counts.complete and counts.rolled == 4 and counts.events_rolled > 0
        assert totals(store.conn) == expected
        slots = scalar(
            home,
            "SELECT COUNT(*) FROM (SELECT 1 FROM rollups GROUP BY session_id, file_id, agent_id, "
            "slot, kind, model, tool, timed)",
        )
        assert slots <= counts.rows <= slots + counts.events_rolled // batch + 4
    finally:
        lease.release()
        store.close()
