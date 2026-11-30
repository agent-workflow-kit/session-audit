"""The reader side of the rollup (#45, PR 2): ``meta.clean_ingest_seq``, ``files.gone_seq``, the
reread of a file that has rolled-up rows, the deletion of those rows inside the reread's batches
and the skip of a new file of a closed session (``docs/design.md``, Rollup, Interplay with the
reader). Nothing here produces rollups by itself (PR 3): the tests roll a session with
``rolluphelp`` and drive real ingests over synthetic transcripts."""

from __future__ import annotations

import argparse
import contextlib
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from session_audit.commands.ingest import is_clean_full
from session_audit.eventstore import delete_file_rollups
from session_audit.lease import IngestTarget, acquire
from session_audit.migrations.m800_initial_schema import MIGRATION as M800
from session_audit.store import open_store

from .eventhelp import SESSION_A, Env, make_env
from .eventhelp import message as env_message
from .ingesthelp import (
    S1,
    S2,
    Corpus,
    TickGateway,
    connect,
    counted_tokens,
    ingest,
    messages,
    meta,
    scalar,
    state_dir_of,
)
from .rolluphelp import roll_session, roll_up


@pytest.fixture
def gw() -> TickGateway:
    return TickGateway()


@pytest.fixture
def corpus(_private_environment: Path) -> Corpus:
    return Corpus(_private_environment)


def seq(home: Path) -> object:
    return meta(home).get("clean_ingest_seq")


def gone_seqs(home: Path) -> dict[bytes, int | None]:
    conn = connect(home)
    try:
        return {bytes(p): g for p, g in conn.execute("SELECT path, gone_seq FROM files")}
    finally:
        conn.close()


def mark_gone(home: Path, value: int, path: Path | None = None) -> None:
    conn = connect(home)
    try:
        if path is None:
            conn.execute("UPDATE files SET gone_seq = ?", (value,))
        else:
            conn.execute("UPDATE files SET gone_seq = ? WHERE path = ?", (value, bytes(path)))
        conn.commit()
    finally:
        conn.close()


def rolled_state(home: Path) -> tuple[int, int, object]:
    """(events, rollup rows, sessions.rolled_at of S1)."""
    return (
        scalar(home, "SELECT COUNT(*) FROM events"),
        scalar(home, "SELECT COUNT(*) FROM rollups"),
        scalar(home, "SELECT rolled_at FROM sessions WHERE session_id = ?", S1),
    )


# --- the counter ------------------------------------------------------------------------------


def test_each_clean_full_ingest_adds_one_and_the_first_one_starts_from_absent(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    corpus.write_main(S1, messages("a", 2))
    assert ingest(capsys, gw).code == 0
    assert seq(_private_environment) == 1
    ingest(capsys, gw)
    assert seq(_private_environment) == 2
    ingest(capsys, gw, "--rebuild", "--yes")  # a rebuild qualifies
    assert seq(_private_environment) == 3


def test_a_partial_or_dry_run_never_advances_the_counter(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    corpus.write_main(S1, messages("a", 2))
    ingest(capsys, gw, "--dry-run")
    ingest(capsys, gw, "--path", str(corpus.root))
    ingest(capsys, gw, "--since", "2021-01-01")
    assert seq(_private_environment) is None  # none of them is a clean full ingest
    ingest(capsys, gw)
    ingest(capsys, gw, "--dry-run")
    ingest(capsys, gw, "--path", str(corpus.root))
    ingest(capsys, gw, "--since", "2021-01-01")
    assert seq(_private_environment) == 1


def test_a_run_over_a_session_flag_or_a_budget_stop_is_not_clean(
    gw: TickGateway, corpus: Corpus
) -> None:
    quiet = SimpleNamespace(warnings=[], stats=SimpleNamespace(unsafe=0))
    full = argparse.Namespace(path=None, since=None, session=None)
    done = SimpleNamespace(complete=True)
    assert is_clean_full(full, done, quiet)  # type: ignore[arg-type]
    assert not is_clean_full(
        argparse.Namespace(path=None, since=None, session="x"),
        done,  # type: ignore[arg-type]
        quiet,  # type: ignore[arg-type]
    )
    assert not is_clean_full(full, SimpleNamespace(complete=False), quiet)  # type: ignore[arg-type]
    for token in ("scan_capped", "root_unusable", "dirs_unreadable"):
        loud = SimpleNamespace(warnings=[token], stats=SimpleNamespace(unsafe=0))
        assert not is_clean_full(full, done, loud)  # type: ignore[arg-type]
    unsafe = SimpleNamespace(warnings=[], stats=SimpleNamespace(unsafe=1))
    assert not is_clean_full(full, done, unsafe)  # type: ignore[arg-type]


def test_an_unsafe_file_keeps_the_counter_still_though_the_run_is_complete(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
    tmp_path: Path,
) -> None:
    corpus.write_main(S1, messages("a", 2))
    (corpus.root / "linked").symlink_to(tmp_path)
    doc = ingest(capsys, gw).doc
    assert doc["files"]["unsafe"] == 1 and doc["complete"] is True
    assert "last_complete_ingest_at" in meta(_private_environment)
    assert seq(_private_environment) is None


def test_an_unusable_root_keeps_the_counter_still(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    corpus.write_main(S1, messages("a", 2))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "gone"))
    doc = ingest(capsys, gw).doc
    assert any(w.startswith("root_unusable") for w in doc["warnings"])
    assert seq(_private_environment) is None


def test_a_budget_stop_does_not_count_and_the_run_that_finishes_counts_once(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    for i, session in enumerate((S1, S2)):
        corpus.write_main(session, messages(f"f{i}", 40), project=f"p{i}")
    gw.tick = 1.0
    first = ingest(capsys, gw, "--budget", "50s").doc
    assert first["complete"] is False
    assert seq(_private_environment) is None
    for _ in range(5):
        if ingest(capsys, gw, "--budget", "50s").doc["complete"]:
            break
    assert seq(_private_environment) == 1


def test_a_tampered_counter_is_replaced_by_one_more_than_a_sane_value(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    corpus.write_main(S1, messages("a", 2))
    ingest(capsys, gw)
    conn = connect(_private_environment)
    conn.execute("UPDATE meta SET value = 'not a number' WHERE key = 'clean_ingest_seq'")
    conn.commit()
    conn.close()
    assert ingest(capsys, gw).code == 0
    assert seq(_private_environment) == 1  # unreadable counts as 0 (gone_seq compares then wait)


@pytest.mark.parametrize("tampered", [9223372036854775807, 1e30, 2**62 + 1, -5])
def test_a_counter_outside_the_safe_range_counts_as_unreadable_and_ingest_succeeds(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
    tampered: float,
) -> None:
    corpus.write_main(S1, messages("a", 2))
    ingest(capsys, gw)
    conn = connect(_private_environment)
    conn.execute("UPDATE meta SET value = ? WHERE key = 'clean_ingest_seq'", (tampered,))
    conn.commit()
    conn.close()
    assert ingest(capsys, gw).code == 0  # no OverflowError from the +1
    assert seq(_private_environment) == 1


def test_an_unmounted_root_is_a_clean_empty_ingest_that_touches_no_mark(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    path = corpus.write_main(S1, messages("a", 2))
    ingest(capsys, gw)
    mark_gone(_private_environment, 1)
    path.unlink()
    path.parent.rmdir()  # the root now lists no project directory, as an unmounted root does
    doc = ingest(capsys, gw).doc
    assert doc["files"]["seen"] == 0 and doc["complete"] is True
    assert seq(_private_environment) == 2  # the pass (PR 3) is what treats the files as present
    assert list(gone_seqs(_private_environment).values()) == [1]


def test_a_live_ingest_while_another_holder_has_the_lease_leaves_the_counter_alone(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    corpus.write_main(S1, messages("a", 2))
    ingest(capsys, gw)
    assert seq(_private_environment) == 1
    store = open_store(gw, str(state_dir_of(_private_environment)))
    lease = acquire(store, IngestTarget())
    assert lease is not None
    try:
        doc = ingest(capsys, gw).doc
    finally:
        lease.release()
        store.close()
    assert doc["already_running"] is True
    assert seq(_private_environment) == 1


def test_a_lease_taken_over_before_the_final_transaction_leaves_counter_and_stamp_alone(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from session_audit.commands import ingest as ingest_module

    corpus.write_main(S1, messages("a", 2))
    ingest(capsys, gw)
    before = meta(_private_environment)
    assert before["clean_ingest_seq"] == 1
    real_scan = ingest_module.scan

    def stealing(*args: object, **kwargs: object) -> object:
        tally = real_scan(*args, **kwargs)  # type: ignore[arg-type]
        conn = connect(_private_environment)
        conn.execute("UPDATE meta SET value = '' WHERE key = 'ingest_lease'")
        conn.commit()
        conn.close()
        return tally

    monkeypatch.setattr(ingest_module, "scan", stealing)
    assert ingest(capsys, gw).code == 1
    after = meta(_private_environment)
    assert after["clean_ingest_seq"] == 1
    assert after["last_ingest_at"] == before["last_ingest_at"]


# --- gone_seq ---------------------------------------------------------------------------------


def test_a_listed_present_file_loses_its_mark_even_when_unchanged(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    here = corpus.write_main(S1, messages("a", 2))
    there = corpus.write_main(S2, messages("b", 2), project="proj-b")
    ingest(capsys, gw)
    mark_gone(_private_environment, 5)
    there.unlink()  # not listed: its mark stays
    doc = ingest(capsys, gw).doc
    assert doc["files"]["unchanged"] == 1
    marks = gone_seqs(_private_environment)
    assert marks[bytes(here)] is None
    assert marks[bytes(there)] == 5


def test_a_dry_run_clears_nothing(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    here = corpus.write_main(S1, messages("a", 2))
    ingest(capsys, gw)
    mark_gone(_private_environment, 5)
    before = (meta(_private_environment), gone_seqs(_private_environment))
    ingest(capsys, gw, "--dry-run")
    assert (meta(_private_environment), gone_seqs(_private_environment)) == before
    assert gone_seqs(_private_environment)[bytes(here)] == 5


def test_a_partial_run_clears_the_files_it_listed_and_no_other(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    a = corpus.write_main(S1, messages("a", 2), project="proj-a")
    b = corpus.write_main(S2, messages("b", 2), project="proj-b")
    ingest(capsys, gw)
    mark_gone(_private_environment, 5)
    ingest(capsys, gw, "--path", str(corpus.root / "proj-a"))
    marks = gone_seqs(_private_environment)
    assert marks[bytes(a)] is None and marks[bytes(b)] == 5


def test_a_file_that_is_read_loses_its_mark_in_every_chunk_write_and_in_a_reset(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    here = corpus.write_main(S1, messages("a", 2))
    ingest(capsys, gw)
    mark_gone(_private_environment, 7)
    corpus.append_main(S1, messages("b", 1))
    ingest(capsys, gw)
    assert gone_seqs(_private_environment)[bytes(here)] is None


def _marks_after_each_transaction(env: Env, value: int) -> list[object]:
    """Wrap ``env.store.transaction``: after each commit record ``files.gone_seq``, then mark the
    file again as a pass running meanwhile would. Returns the list that fills as the run goes."""
    seen: list[object] = []
    env.conn.execute("UPDATE files SET gone_seq = ?", (value,))
    real = env.store.transaction

    @contextlib.contextmanager
    def watching():  # type: ignore[no-untyped-def]
        with real() as conn:
            yield conn
        seen.append(env.conn.execute("SELECT gone_seq FROM files").fetchone()[0])
        env.conn.execute("UPDATE files SET gone_seq = ?", (value,))

    env.store.transaction = watching  # type: ignore[method-assign]
    return seen


def test_every_chunk_commit_clears_a_mark_set_since_the_last_one(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    try:
        env.write("a", _lines("k", 2))
        env.ingest("a", session=SESSION_A)
        env.write("a", _lines("k", 2) + _lines("n", 7))
        seen = _marks_after_each_transaction(env, 9)
        env.ingest("a", session=SESSION_A, chunk_lines=2)
        assert len(seen) >= 3
        assert seen == [None] * len(seen)
    finally:
        env.close()


def test_a_reset_clears_a_mark_set_before_it(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    try:
        env.write("a", _lines("k", 3))
        env.ingest("a", session=SESSION_A)
        seen = _marks_after_each_transaction(env, 9)
        env.ingest("a", session=SESSION_A, force=True)
        assert seen[0] is None  # the first transaction of a reread is the reset
    finally:
        env.close()


def test_the_clear_covers_every_listed_file_of_a_large_corpus(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    sessions = [f"{n:08x}-0000-4000-8000-000000000000" for n in range(1, 61)]
    for s in sessions:
        corpus.write_main(s, messages(s[:4], 1), project="proj-a")
    ingest(capsys, gw)
    mark_gone(_private_environment, 3)
    ingest(capsys, gw)
    assert set(gone_seqs(_private_environment).values()) == {None}


# --- a rolled file is never read on --------------------------------------------------------------


def _roll_s1(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], home: Path, lines: int = 6
) -> Path:
    path = corpus.write_main(S1, messages("a", lines))
    ingest(capsys, gw)
    assert roll_up(home, [S1]) > 0
    events, rollups, rolled_at = rolled_state(home)
    assert events == 0 and rollups > 0 and rolled_at == 3
    return path


def test_a_rolled_file_that_grows_is_reread_and_its_buckets_become_events(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    _roll_s1(gw, corpus, capsys, _private_environment)
    corpus.append_main(S1, messages("b", 2))
    doc = ingest(capsys, gw).doc
    assert doc["files"]["rewritten"] == 1 and doc["files"]["changed"] == 0
    assert rolled_state(_private_environment) == (8, 0, None)
    assert counted_tokens(_private_environment) == 80


def test_lines_repeating_a_rolled_key_are_not_counted_a_second_time(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    _roll_s1(gw, corpus, capsys, _private_environment)
    corpus.append_main(S1, messages("a", 2))  # message ids a-0 and a-1 again (a compaction repeat)
    ingest(capsys, gw)
    assert counted_tokens(_private_environment) == 60  # an incremental read would give 80
    assert rolled_state(_private_environment)[:2] == (6, 0)


def test_an_unchanged_rolled_file_keeps_its_buckets_and_loses_its_mark(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    path = _roll_s1(gw, corpus, capsys, _private_environment)
    _, rollups, _ = rolled_state(_private_environment)
    mark_gone(_private_environment, 4)
    doc = ingest(capsys, gw).doc
    assert doc["files"]["unchanged"] == 1 and doc["files"]["rewritten"] == 0
    assert rolled_state(_private_environment) == (0, rollups, 3)
    assert gone_seqs(_private_environment)[bytes(path)] is None


def test_a_rolled_file_restored_with_the_same_bytes_and_a_new_inode_is_reread(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    path = _roll_s1(gw, corpus, capsys, _private_environment)
    data = path.read_bytes()
    other = path.with_name("restored.tmp")
    other.write_bytes(data)  # created while the old file exists, so the inode differs
    other.replace(path)
    doc = ingest(capsys, gw).doc
    assert doc["files"]["rewritten"] == 1
    assert rolled_state(_private_environment) == (6, 0, None)
    assert counted_tokens(_private_environment) == 60


def test_only_the_returning_files_buckets_go_and_the_others_stay(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    corpus.write_main(S1, messages("a", 4))
    corpus.write_agent(S1, "x1", messages("g", 3), meta={"agentType": "Explore"})
    ingest(capsys, gw)
    roll_up(_private_environment, [S1])
    agent_file = scalar(_private_environment, "SELECT file_id FROM agents WHERE session_id = ?", S1)
    agent_rows = scalar(
        _private_environment, "SELECT COUNT(*) FROM rollups WHERE file_id = ?", agent_file
    )
    assert agent_rows > 0
    corpus.append_main(S1, messages("b", 1))
    ingest(capsys, gw)
    assert (
        scalar(_private_environment, "SELECT COUNT(*) FROM rollups WHERE file_id = ?", agent_file)
        == agent_rows
    )
    assert scalar(_private_environment, "SELECT COUNT(*) FROM rollups") == agent_rows
    assert counted_tokens(_private_environment) == 50  # the main file's 5 messages are events
    assert scalar(_private_environment, "SELECT SUM(events) FROM rollups") == 3  # the agent's


def test_a_dry_run_counts_a_grown_rolled_file_as_rewritten_and_writes_nothing(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    _roll_s1(gw, corpus, capsys, _private_environment)
    corpus.append_main(S1, messages("b", 2))
    before = rolled_state(_private_environment)
    doc = ingest(capsys, gw, "--dry-run").doc
    assert doc["files"]["rewritten"] == 1 and doc["files"]["changed"] == 0
    assert rolled_state(_private_environment) == before


def test_rebuild_rereads_a_returned_rolled_file(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    _roll_s1(gw, corpus, capsys, _private_environment)
    ingest(capsys, gw, "--rebuild", "--yes")
    assert rolled_state(_private_environment) == (6, 0, None)


def test_a_rolled_file_that_is_gone_is_left_alone_by_a_rebuild(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    path = _roll_s1(gw, corpus, capsys, _private_environment)
    state = rolled_state(_private_environment)
    path.unlink()
    ingest(capsys, gw, "--rebuild", "--yes")
    assert rolled_state(_private_environment) == state


def test_a_dry_run_on_a_store_without_migration_4500_exits_0(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    corpus.write_main(S1, messages("a", 2))
    old = open_store(gw, str(state_dir_of(_private_environment)), migrations=(M800,))
    old.conn.execute("INSERT INTO files (id, path, dev, inode) VALUES (1, x'01', 1, 1)")
    old.conn.execute(
        "INSERT INTO sessions (session_id, project_dir, main_file_id, first_ingest_at, "
        "last_ingest_at) VALUES (?, 'p', 1, 1, 2)",
        (S1,),
    )
    old.close()
    run = ingest(capsys, gw, "--dry-run")
    assert run.code == 0, run.err
    assert "no such" not in run.err
    assert run.doc["files"]["new"] == 1  # the corpus file is new to the store
    conn = connect(_private_environment)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    finally:
        conn.close()
    assert "rollups" not in tables  # a dry run migrates nothing


# --- a new file of a closed session ---------------------------------------------------------------


def test_a_new_file_of_a_session_with_rolled_at_is_skipped_and_counted_unchanged(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    _roll_s1(gw, corpus, capsys, _private_environment)
    state = rolled_state(_private_environment)
    corpus.write_main(S1, messages("a", 6), project="proj-copy")  # restored under a new path
    doc = ingest(capsys, gw).doc
    assert doc["files"]["new"] == 0 and doc["files"]["unchanged"] == 2
    assert doc["complete"] is True and seq(_private_environment) == 2
    assert rolled_state(_private_environment) == state
    assert scalar(_private_environment, "SELECT COUNT(*) FROM files") == 1
    assert counted_tokens(_private_environment) == 0


def test_a_new_subagent_file_of_a_closed_session_is_skipped_too(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    _roll_s1(gw, corpus, capsys, _private_environment)
    corpus.write_agent(S1, "late", messages("z", 2), meta={"agentType": "Explore"})
    doc = ingest(capsys, gw).doc
    assert doc["files"]["new"] == 0
    assert scalar(_private_environment, "SELECT COUNT(*) FROM agents") == 0


def test_any_rollup_row_closes_the_session_even_without_rolled_at(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    _roll_s1(gw, corpus, capsys, _private_environment)
    conn = connect(_private_environment)
    conn.execute("UPDATE sessions SET rolled_at = NULL")
    conn.commit()
    conn.close()
    corpus.write_main(S1, messages("a", 6), project="proj-copy")
    assert ingest(capsys, gw).doc["files"]["new"] == 0


def test_the_skip_is_checked_at_every_ingest_and_lifts_when_the_session_opens(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    _roll_s1(gw, corpus, capsys, _private_environment)
    corpus.write_main(S1, messages("c", 3), project="proj-copy")
    assert ingest(capsys, gw).doc["files"]["new"] == 0
    conn = connect(_private_environment)
    conn.execute("DELETE FROM rollups")
    conn.execute("UPDATE sessions SET rolled_at = NULL")
    conn.commit()
    conn.close()
    assert ingest(capsys, gw).doc["files"]["new"] == 1


def test_a_new_file_of_an_open_session_or_a_new_session_is_read_as_before(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    corpus.write_main(S1, messages("a", 2))
    ingest(capsys, gw)
    corpus.write_main(S1, messages("c", 3), project="proj-copy")
    corpus.write_main(S2, messages("d", 3), project="proj-b")
    assert ingest(capsys, gw).doc["files"]["new"] == 2


def test_a_dry_run_skips_a_new_file_of_a_closed_session_like_a_live_run(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    _roll_s1(gw, corpus, capsys, _private_environment)
    corpus.write_main(S1, messages("a", 6), project="proj-copy")
    dry = ingest(capsys, gw, "--dry-run").doc["files"]
    live = ingest(capsys, gw).doc["files"]
    assert dry == live and dry["new"] == 0


def test_a_budget_stop_does_not_leave_a_closed_sessions_new_file_remaining(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    _roll_s1(gw, corpus, capsys, _private_environment)
    corpus.write_main(S1, messages("a", 6), project="proj-copy")
    gw.tick = 100.0
    doc = ingest(capsys, gw, "--budget", "1s").doc
    assert doc["files"]["remaining"] == 0 and doc["complete"] is True


# --- the reread's deletion batches ---------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    e = make_env(tmp_path)
    yield e
    e.close()


def _lines(prefix: str, n: int) -> list[bytes]:
    return [env_message(f"{prefix}-{i}", 10, t=i) for i in range(n)]


def _rolled_env(env: Env, events: int = 16, keep_every: int = 3) -> None:
    env.write("a", _lines("k", events))
    env.ingest("a", session=SESSION_A)
    with env.store.transaction() as conn:
        roll_session(conn, SESSION_A, skip_every=keep_every)  # mixes kept events and buckets
    assert env.stored() > 0
    assert env.conn.execute("SELECT COUNT(*) FROM rollups").fetchone()[0] > 0


def _rows(env: Env) -> tuple[int, int, int, object]:
    c = env.conn
    return (
        c.execute("SELECT COUNT(*) FROM events").fetchone()[0],
        c.execute("SELECT COUNT(*) FROM rollups").fetchone()[0],
        c.execute("SELECT SUM(rereading) FROM files").fetchone()[0],
        c.execute("SELECT rolled_at FROM sessions").fetchone()[0],
    )


def test_a_reread_deletes_events_and_buckets_within_one_shared_limit(env: Env) -> None:
    _rolled_env(env)
    env.write("a", _lines("k", 16) + _lines("n", 2))
    sizes: list[int] = []
    real = env.store.transaction

    @contextlib.contextmanager
    def watching():  # type: ignore[no-untyped-def]
        with real() as conn:
            before = _total(conn)
            yield conn
            sizes.append(before - _total(conn))

    def _total(conn: sqlite3.Connection) -> int:
        return (
            conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            + conn.execute("SELECT COUNT(*) FROM rollups").fetchone()[0]
        )

    env.store.transaction = watching  # type: ignore[method-assign]
    result = env.ingest("a", session=SESSION_A, delete_batch_size=3)
    env.store.transaction = real  # type: ignore[method-assign]
    assert result.reason.value == "rolled"
    deletions = [s for s in sizes if s > 0]
    assert deletions and all(s <= 3 for s in deletions)
    assert _rows(env)[1:] == (0, 0, None)
    assert env.conn.execute("SELECT SUM(counted) FROM events").fetchone()[0] == 18


def test_rereading_stays_set_until_the_buckets_are_gone_too(env: Env) -> None:
    env.write("a", _lines("k", 2))
    env.ingest("a", session=SESSION_A)
    file_id = env.conn.execute("SELECT id FROM files").fetchone()[0]
    with env.store.transaction() as conn:
        conn.execute("DELETE FROM events")  # a file with no events left and many bucket rows
        for n in range(8):
            conn.execute(
                "INSERT INTO rollups (file_id, session_id, kind, timed, events, rolled_at, slot) "
                "VALUES (?, ?, 'message', 0, 1, 3, ?)",
                (file_id, SESSION_A, n),
            )
        conn.execute("UPDATE sessions SET rolled_at = 3")
    env.write("a", _lines("k", 3))
    env.gateway.tick = 10.0
    stop = env.gateway.monotonic()
    first = env.ingest("a", session=SESSION_A, delete_batch_size=3, run_deadline=stop)
    assert not first.reading
    assert _rows(env)[1:3] == (5, 1)  # three buckets went; the flag stays
    env.gateway.tick = 0.0
    assert env.ingest("a", session=SESSION_A, delete_batch_size=3).complete
    assert _rows(env) == (3, 0, 0, None)


def test_delete_file_rollups_touches_only_that_file_and_respects_its_limit(env: Env) -> None:
    env.write("a", _lines("k", 1))
    env.ingest("a", session=SESSION_A)
    with env.store.transaction() as conn:
        for fid in (1, 2):
            for n in range(4):
                conn.execute(
                    "INSERT INTO rollups (file_id, session_id, kind, timed, events, rolled_at, "
                    "slot) VALUES (?, ?, 'message', 0, 1, 3, ?)",
                    (fid, SESSION_A, n),
                )
        assert delete_file_rollups(conn, SESSION_A, 1, 3) == (3, False)
        assert delete_file_rollups(conn, SESSION_A, 1, 0) == (0, False)
        assert delete_file_rollups(conn, SESSION_A, 1, 5) == (1, True)
        assert delete_file_rollups(conn, SESSION_A, 1, 5) == (0, True)
        left = conn.execute("SELECT COUNT(*) FROM rollups WHERE file_id = 2").fetchone()[0]
    assert left == 4


@pytest.mark.parametrize("after_commit", [False, True])
def test_a_crash_at_every_transaction_of_a_rolled_reread_resumes_to_the_same_result(
    tmp_path: Path, after_commit: bool
) -> None:
    def build(name: str) -> Env:
        e = make_env(tmp_path / name)
        _rolled_env(e)
        e.write("a", _lines("k", 16) + _lines("n", 2))
        return e

    reference = build("ref")
    try:
        counter = {"n": 0}
        real = reference.store.transaction

        @contextlib.contextmanager
        def count():  # type: ignore[no-untyped-def]
            counter["n"] += 1
            with real() as conn:
                yield conn

        reference.store.transaction = count  # type: ignore[method-assign]
        assert reference.ingest("a", session=SESSION_A, delete_batch_size=2).complete
        total = counter["n"]
        want = (_rows(reference), reference.counted())
    finally:
        reference.close()
    assert total > 4
    assert want[0][1:] == (0, 0, None)
    for crash_at in range(1, total + 1):
        e = build(f"crash-{after_commit}-{crash_at}")
        try:
            seen = {"n": 0}
            real_tx = e.store.transaction

            @contextlib.contextmanager
            def faulty(real_tx=real_tx, seen=seen, crash_at=crash_at):  # type: ignore[no-untyped-def]
                seen["n"] += 1
                if seen["n"] == crash_at and not after_commit:
                    raise RuntimeError("simulated crash")
                with real_tx() as conn:
                    yield conn
                if seen["n"] == crash_at:
                    raise RuntimeError("simulated crash")

            e.store.transaction = faulty  # type: ignore[method-assign]
            with pytest.raises(RuntimeError, match="simulated crash"):
                e.ingest("a", session=SESSION_A, delete_batch_size=2)
            e.store.transaction = real_tx  # type: ignore[method-assign]
            # every key is still counted exactly once, as events or inside a bucket
            assert e.conn.execute(
                "SELECT COUNT(*) FROM "
                "(SELECT key FROM events GROUP BY key HAVING SUM(counted) <> 1)"
            ).fetchone() == (0,)
            assert e.ingest("a", session=SESSION_A, delete_batch_size=2).complete
            assert (_rows(e), e.counted()) == want, crash_at
        finally:
            e.close()
