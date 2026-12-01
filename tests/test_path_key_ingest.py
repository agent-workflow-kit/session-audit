"""A compacted file that comes back, through every ingest path (D30, #127 PR 2). Nothing in the
product writes a key row yet, so each test ingests real transcripts, rolls the session up with the
test oracle and turns the file rows into key rows by hand. Each path must restore the row before it
looks anything up: one ``files`` row per file, its buckets replaced by its events, equal totals."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from session_audit import pathkey
from session_audit.commands import ingest as ingest_module
from session_audit.lease import IngestTarget, acquire
from session_audit.reader import open_discovery, store_closed, store_excluded, store_pruned_at
from session_audit.store import open_memory_copy, open_store

from .ingesthelp import (
    S1,
    S2,
    Corpus,
    TickGateway,
    connect,
    ingest,
    messages,
    state_dir_of,
)
from .pathkeyhelp import add_file, to_key_row
from .rollupfix import totals
from .rolluphelp import roll_up
from .storehelp import ClockedGateway
from .test_harness import CS1, fake, world  # noqa: F401 - the fixtures of the ``--session`` run


@pytest.fixture
def gw() -> TickGateway:
    return TickGateway()


@pytest.fixture
def corpus(_private_environment: Path) -> Corpus:
    return Corpus(_private_environment)


class Rolled:
    """A rolled-up session S1 (a main file and a subagent file) whose file rows are key rows, and
    a plain session S2 beside it."""

    def __init__(self, home: Path, corpus: Corpus, gw: TickGateway, capsys: Any) -> None:
        self.home, self.corpus = home, corpus
        self.main = corpus.write_main(S1, messages("a", 6), project="proj-a")
        self.agent = corpus.write_agent(S1, "a1b2", messages("g", 4), project="proj-a")
        self.other = corpus.write_main(S2, messages("o", 3), project="proj-b")
        assert ingest(capsys, gw).code == 0
        roll_up(home, [S1])
        conn = self.conn()
        assert (
            conn.execute("SELECT COUNT(*) FROM events WHERE session_id = ?", (S1,)).fetchone()[0]
            == 0
        )
        self.baseline = totals(conn)
        self.ids = {
            bytes(p): i
            for i, p in conn.execute(
                "SELECT id, path FROM files WHERE path IN (?, ?)",
                (bytes(self.main), bytes(self.agent)),
            )
        }
        assert len(self.ids) == 2
        for file_id in self.ids.values():
            to_key_row(conn, file_id, gone=1)
        conn.commit()
        conn.close()

    def conn(self) -> sqlite3.Connection:
        return connect(self.home)

    def snapshot(self) -> tuple[Any, ...]:
        conn = self.conn()
        try:
            return (
                [
                    tuple(r)
                    for r in conn.execute("SELECT id, path, gone_seq FROM files ORDER BY id")
                ],
                conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM rollups").fetchone()[0],
            )
        finally:
            conn.close()

    def assert_restored(self) -> None:
        conn = self.conn()
        try:
            rows = {int(i): bytes(p) for i, p in conn.execute("SELECT id, path FROM files")}
            for path, file_id in self.ids.items():
                assert rows[file_id] == path  # the same row, its path back
            assert len(rows) == 3  # no second files row for a returning file
            assert (
                conn.execute("SELECT COUNT(*) FROM rollups WHERE session_id = ?", (S1,)).fetchone()[
                    0
                ]
                == 0
            )
            assert (
                conn.execute(
                    "SELECT rolled_at FROM sessions WHERE session_id = ?", (S1,)
                ).fetchone()[0]
                is None
            )
            assert totals(conn) == self.baseline  # events replaced the buckets: nothing twice
        finally:
            conn.close()


@pytest.fixture
def rolled(
    _private_environment: Path, corpus: Corpus, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> Rolled:
    return Rolled(_private_environment, corpus, gw, capsys)


def test_a_full_ingest_restores_both_files_rereads_them_once_and_counts_nothing_twice(
    rolled: Rolled, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = ingest(capsys, gw).doc
    assert doc["files"]["rewritten"] == 2 and doc["files"]["new"] == 0
    assert doc["files"]["unsafe"] == 0 and doc["warnings"] == []
    rolled.assert_restored()
    again = ingest(capsys, gw).doc  # the next run has nothing to do
    assert again["files"]["rewritten"] == 0 and again["files"]["unchanged"] == 3
    rolled.assert_restored()


def test_a_dry_run_reports_what_the_real_run_does_and_writes_nothing(
    rolled: Rolled, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    before = rolled.snapshot()
    dry = ingest(capsys, gw, "--dry-run").doc
    assert rolled.snapshot() == before  # key rows stay, buckets stay
    assert dry["files"]["rewritten"] == 2 and dry["files"]["new"] == 0
    real = ingest(capsys, gw).doc
    for field in ("files", "lines", "sessions", "warnings"):
        assert dry[field] == real[field], field


def test_a_dry_run_knows_a_file_held_only_by_its_agent_row_or_only_by_the_main_file_id(
    rolled: Rolled, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = rolled.conn()
    conn.execute("DELETE FROM rollups")  # no bucket names a file: the other two links decide
    conn.commit()
    conn.close()
    dry = ingest(capsys, gw, "--dry-run").doc
    assert dry["files"]["rewritten"] == 2 and dry["files"]["new"] == 0
    real = ingest(capsys, gw).doc
    assert real["files"] == dry["files"]
    conn = rolled.conn()
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 3
    conn.close()


def test_a_path_run_restores_the_files_it_lists_and_leaves_the_others(
    rolled: Rolled, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = ingest(capsys, gw, "--path", str(rolled.corpus.root / "proj-b")).doc
    assert doc["files"]["rewritten"] == 0
    conn = rolled.conn()
    assert all(
        pathkey.is_key(bytes(p))
        for (p,) in conn.execute(
            "SELECT path FROM files WHERE id IN (?, ?)", tuple(rolled.ids.values())
        )
    )
    conn.close()
    doc = ingest(capsys, gw, "--path", str(rolled.corpus.root / "proj-a")).doc
    assert doc["files"]["rewritten"] == 2 and doc["files"]["new"] == 0
    rolled.assert_restored()


def test_a_since_run_that_leaves_the_file_out_still_restores_it_and_the_next_run_rereads_it(
    rolled: Rolled, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    ingest(capsys, gw, "--since", "2999-01-01")
    conn = rolled.conn()
    paths = {bytes(p) for (p,) in conn.execute("SELECT path FROM files")}
    conn.close()
    assert bytes(rolled.main) in paths and not any(pathkey.is_key(p) for p in paths)
    doc = ingest(capsys, gw).doc
    assert doc["files"]["rewritten"] == 2 and doc["files"]["new"] == 0
    rolled.assert_restored()


def test_a_rebuild_restores_before_it_marks_the_files_for_a_reread(
    rolled: Rolled, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    doc = ingest(capsys, gw, "--rebuild", "--yes").doc
    assert doc["files"]["new"] == 0 and doc["files"]["rewritten"] == 3
    rolled.assert_restored()


def test_a_returning_file_of_another_session_is_not_given_the_row_and_the_run_goes_on(
    rolled: Rolled, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = rolled.conn()
    conn.execute("UPDATE rollups SET session_id = ?", (S2,))
    conn.execute("UPDATE sessions SET main_file_id = NULL WHERE session_id = ?", (S1,))
    conn.execute("DELETE FROM agents")
    conn.commit()
    conn.close()
    # the key rows now belong to S2 (through rollups); the listed files are S1's: a false match
    rolled.corpus.append_main(S2, messages("o2", 2), project="proj-b")
    before = rolled.snapshot()
    dry = ingest(capsys, gw, "--dry-run").doc
    doc = ingest(capsys, gw).doc
    assert doc["complete"] is True  # a per-file error, not a failure of the run
    assert doc["files"]["unsafe"] == 2 and doc["warnings"] == ["path_key_unmatched"]
    assert dry["files"] == doc["files"] and dry["warnings"] == doc["warnings"]
    assert rolled.snapshot()[0][:2] == before[0][:2]  # the key rows are still there
    conn = rolled.conn()
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 3  # no second row
    assert (
        conn.execute("SELECT COUNT(*) FROM events WHERE session_id = ?", (S1,)).fetchone()[0] == 0
    )
    # the other session's file was read in the same run
    assert (
        conn.execute("SELECT COUNT(*) FROM events WHERE session_id = ?", (S2,)).fetchone()[0] == 5
    )
    conn.close()
    seq = conn_meta(rolled, "clean_ingest_seq")
    ingest(capsys, gw)
    assert conn_meta(rolled, "clean_ingest_seq") == seq  # an unmatched file is not a clean run


def conn_meta(rolled: Rolled, name: str) -> object:
    conn = rolled.conn()
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (name,)).fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


def conflict(rolled: Rolled, link: str) -> None:
    """The main file's key row is referenced only through ``link`` and a second row already holds
    its real path (a state only an earlier bug reaches)."""
    conn = rolled.conn()
    main_id = rolled.ids[bytes(rolled.main)]
    conn.execute("DELETE FROM rollups")
    conn.execute("UPDATE sessions SET main_file_id = NULL WHERE session_id = ?", (S1,))
    if link == "rollups":
        conn.execute(
            "INSERT INTO rollups (file_id, session_id, agent_id, slot, kind, model, tool, timed, "
            "events, input_tokens, output_tokens, cache_read_tokens, cache_write_5m_tokens, "
            "cache_write_1h_tokens, seconds_ms, min_ts, max_ts, rolled_at) "
            "VALUES (?, ?, NULL, 5, 'message', 'm', NULL, 1, 1, 1, 1, 0, 0, 0, NULL, 5, 6, 3)",
            (main_id, S1),
        )
    elif link == "main_file_id":
        conn.execute("UPDATE sessions SET main_file_id = ? WHERE session_id = ?", (main_id, S1))
    elif link == "agents":
        conn.execute(
            "INSERT INTO agents (session_id, agent_id, file_id) VALUES (?, 'zz', ?)",
            (S1, main_id),
        )
    else:
        conn.execute(
            "INSERT INTO events (key, ref, file_id, file_path, line_offset, kind, ts, slot, "
            "session_id, agent_id, model, tool, input_tokens, output_tokens, cache_read_tokens, "
            "cache_write_5m_tokens, cache_write_1h_tokens, seconds, native, counted) "
            "VALUES ('k1k1k1k1k1k1k1k1k1', NULL, ?, NULL, 1, 'message', 5, 0, ?, NULL, 'm', NULL, "
            "1, 1, 0, 0, 0, "
            "NULL, 1, 1)",
            (main_id, S1),
        )
    add_file(conn, bytes(rolled.main))  # the second row, at the real path
    conn.commit()
    conn.close()


@pytest.mark.parametrize("link", ["events", "agents", "main_file_id", "rollups"])
def test_a_referenced_conflict_is_reported_and_not_clean_in_a_dry_run_and_a_real_run(
    rolled: Rolled, gw: TickGateway, capsys: pytest.CaptureFixture[str], link: str
) -> None:
    conflict(rolled, link)
    seq = conn_meta(rolled, "clean_ingest_seq")
    dry = ingest(capsys, gw, "--dry-run")
    assert dry.code == 0, dry.err  # the snapshot answers _referenced like the store
    real = ingest(capsys, gw)
    assert real.code == 0, real.err
    assert "path_key_conflict" in real.doc["warnings"]
    assert dry.doc["warnings"] == real.doc["warnings"]
    assert real.doc["files"]["unsafe"] >= 1  # not a clean full ingest
    assert dry.doc["files"]["unsafe"] == real.doc["files"]["unsafe"]
    assert conn_meta(rolled, "clean_ingest_seq") == seq  # the gate cannot advance


@pytest.mark.parametrize("link", ["agents", "main_file_id"])
def test_a_dry_run_matches_the_real_run_when_another_session_holds_the_key_rows_by_one_link(
    rolled: Rolled, gw: TickGateway, capsys: pytest.CaptureFixture[str], link: str
) -> None:
    conn = rolled.conn()
    conn.execute("DELETE FROM rollups")
    conn.execute("UPDATE sessions SET main_file_id = NULL WHERE session_id = ?", (S1,))
    conn.execute("DELETE FROM agents WHERE session_id = ?", (S1,))
    for n, file_id in enumerate(rolled.ids.values()):
        other = f"cccccccc-cccc-4ccc-8ccc-ccccccccc{n:03d}"
        if link == "agents":
            conn.execute(
                "INSERT INTO agents (session_id, agent_id, file_id) VALUES (?, ?, ?)",
                (S2, f"x{n}", file_id),
            )
        else:
            conn.execute(
                "INSERT INTO sessions (session_id, project_dir, main_file_id, first_ingest_at, "
                "last_ingest_at) VALUES (?, 'proj-a', ?, 1, 2)",
                (other, file_id),
            )
    conn.commit()
    conn.close()
    dry = ingest(capsys, gw, "--dry-run").doc
    real = ingest(capsys, gw).doc
    assert real["files"]["unsafe"] == 2 and real["warnings"] == ["path_key_unmatched"]
    assert dry["files"] == real["files"] and dry["warnings"] == real["warnings"]


def test_the_scan_check_of_a_key_row_the_restore_missed_counts_the_file_unmatched(
    rolled: Rolled,
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pre-check misses (patched), so ``read_file`` raises ``KeyRowNotRestored`` and the
    handler of ``scan`` counts the file like the pre-check would."""
    conn = rolled.conn()
    conn.execute("UPDATE rollups SET session_id = ?", (S2,))
    conn.execute("UPDATE sessions SET main_file_id = NULL WHERE session_id = ?", (S1,))
    conn.execute("DELETE FROM agents")
    conn.commit()
    conn.close()
    monkeypatch.setattr(ingest_module.pathkey, "key_row_exists", lambda *_a, **_k: False)
    doc = ingest(capsys, gw).doc
    assert doc["files"]["unsafe"] == 2 and doc["warnings"] == ["path_key_unmatched"]
    conn = rolled.conn()
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 3  # nothing inserted
    conn.close()


def test_ingest_of_a_claude_session_restores_the_files_it_lists_and_leaves_the_others(
    rolled: Rolled,
    capsys: pytest.CaptureFixture[str],
    world: Any,  # noqa: F811
) -> None:
    gw = ClockedGateway()  # runs the scripted claude-session program
    gw.clock.advance(30 * 86400)
    world.add(CS1, [S1]).publish()
    run = ingest(capsys, gw, "--session", CS1, "--path", str(rolled.corpus.root / "proj-b"))
    assert run.code == 0, run.err
    doc = run.doc
    assert doc["files"]["rewritten"] == 0
    conn = rolled.conn()
    keyed = [
        pathkey.is_key(bytes(p))
        for (p,) in conn.execute(
            "SELECT path FROM files WHERE id IN (?, ?)", tuple(rolled.ids.values())
        )
    ]
    conn.close()
    assert keyed == [True, True]  # the files below ``--path`` are the only ones listed
    doc = ingest(capsys, gw, "--session", CS1).doc
    assert doc["files"]["rewritten"] == 2 and doc["files"]["new"] == 0
    rolled.assert_restored()


# --- the refresh of a retro run ---------------------------------------------------------------


def ctx_for(gw: TickGateway, directory: Path) -> Any:
    return SimpleNamespace(
        gateway=gw,
        actor="auto:test",
        settings=SimpleNamespace(
            ingest=SimpleNamespace(file_budget=timedelta(seconds=60)),
            harness=SimpleNamespace(records=()),
            transcript_roots=(str(directory),),
        ),
    )


def test_the_dry_run_of_retro_run_restores_in_its_private_copy_only(
    rolled: Rolled, gw: TickGateway
) -> None:
    directory = str(state_dir_of(rolled.home))
    before = rolled.snapshot()
    memory = open_memory_copy(gw, directory)
    try:
        discovery = open_discovery(
            gw,
            [str(rolled.corpus.root)],
            excluded=store_excluded(memory),
            pruned_at=store_pruned_at(memory),
            closed=store_closed(memory),
        )
        with discovery:
            complete = ingest_module.run_files_memory(
                ctx_for(gw, rolled.corpus.root),
                memory,
                discovery,
                gw.monotonic() + 600,
                frozenset({S1}),
            )
        assert complete
        rows = memory.conn.execute("SELECT id, path FROM files").fetchall()
        assert len(rows) == 3 and not any(pathkey.is_key(bytes(p)) for _, p in rows)
        assert memory.conn.execute("SELECT COUNT(*) FROM rollups").fetchone()[0] == 0
        assert totals(memory.conn) == rolled.baseline
    finally:
        memory.close()
    assert rolled.snapshot() == before


def test_the_live_refresh_of_retro_run_restores_before_it_reads(
    rolled: Rolled, gw: TickGateway
) -> None:
    store = open_store(gw, str(state_dir_of(rolled.home)))
    try:
        lease = acquire(store, IngestTarget())
        assert lease is not None
        discovery = open_discovery(
            gw,
            [str(rolled.corpus.root)],
            excluded=store_excluded(store),
            pruned_at=store_pruned_at(store),
            closed=store_closed(store),
        )
        with discovery, lease:
            report = ingest_module.run_files(
                ctx_for(gw, rolled.corpus.root),
                store,
                lease,
                discovery,
                gw.monotonic() + 600,
                frozenset({S1}),
            )
        lease.release()
    finally:
        store.close()
    assert report["files"]["rewritten"] == 2 and report["files"]["new"] == 0
    rolled.assert_restored()


# --- readers that never see a key, or leave it alone ------------------------------------------


def test_retention_deletes_key_rows_by_id_with_the_rest_of_their_session(
    rolled: Rolled, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    from .test_prune_rollup import config
    from .test_rollup_e2e import cli

    config(rolled.home, "retention:\n  sessions: 30d\n")
    code, _, err = cli(gw, capsys, "prune", "--json")
    assert code == 0, err
    conn = rolled.conn()
    try:
        left = {bytes(p) for (p,) in conn.execute("SELECT path FROM files")}
        assert not any(pathkey.is_key(p) for p in left)
        assert conn.execute("SELECT COUNT(*) FROM rollups").fetchone()[0] == 0
    finally:
        conn.close()


def test_the_digest_of_a_session_with_a_key_row_skips_it_as_transcript_missing(
    rolled: Rolled, gw: TickGateway
) -> None:
    """``candidate_for(key)`` finds no candidate: no ``lstat``, no ``ValueError``, no read."""
    from session_audit import digest
    from session_audit.digest import DigestScope

    from .digesthelp import make_ctx

    # a rolled session is skipped before its files are looked at; clear that to reach the file row
    conn = rolled.conn()
    conn.execute("DELETE FROM rollups")
    conn.execute("UPDATE sessions SET rolled_at = NULL")
    conn.commit()
    conn.close()
    ctx = make_ctx(gw, rolled.home, rolled.corpus)
    out = digest.build_digest(ctx, DigestScope(max_sessions=500), env={})
    reasons = {s.session_id: s.reason for s in out.skipped}
    assert reasons.get(S1) == "transcript_missing"


def test_the_dry_run_of_retro_run_keeps_the_gone_mark_of_a_pathed_row(
    rolled: Rolled, gw: TickGateway
) -> None:
    conn = rolled.conn()
    conn.execute("UPDATE files SET gone_seq = 7 WHERE path = ?", (bytes(rolled.other),))
    conn.commit()
    conn.close()
    memory = open_memory_copy(gw, str(state_dir_of(rolled.home)))
    try:
        discovery = open_discovery(
            gw,
            [str(rolled.corpus.root)],
            excluded=store_excluded(memory),
            pruned_at=store_pruned_at(memory),
            closed=store_closed(memory),
        )
        with discovery:
            ingest_module.run_files_memory(
                ctx_for(gw, rolled.corpus.root),
                memory,
                discovery,
                gw.monotonic() + 600,
                frozenset({S2}),
            )
        mark = memory.conn.execute(
            "SELECT gone_seq FROM files WHERE path = ?", (bytes(rolled.other),)
        ).fetchone()[0]
        assert mark == 7  # a private copy's marks are not the live store's to clear
    finally:
        memory.close()
