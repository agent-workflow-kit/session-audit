"""D30 PR 3 (#127): the compaction of the file rows of rolled sessions, migration 12700 and the
root fence. Stores are built directly (fast); the end-to-end round trip uses the real CLI."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from session_audit import pathcompact, rollup
from session_audit.errors import CliError
from session_audit.migrations import MIGRATIONS
from session_audit.migrations.m12700_path_key import MIGRATION as M12700
from session_audit.pathkey import KEY_ROWS_SQL, is_key, key
from session_audit.rollup import plan_pass, run_pass
from session_audit.store import (
    inspect_store,
    open_memory_copy,
    open_read_only,
    open_store,
    read_consistent,
)

from .ingesthelp import Corpus, TickGateway, ingest, scalar
from .pathkeyhelp import record_roots, to_key_row
from .rollupfix import DAY, T0, A, B, Crash, Fixture, crash_at, make
from .storehelp import ClockedGateway, ledger, state_path
from .test_rollup_e2e import ready, snapshot, vanish, wrapped_corpus
from .test_rollup_e2e import rollup as rollup_cli

OLD_REGISTRY = tuple(m for m in MIGRATIONS if m.number != 12700)
PROGRESS = "dev, inode, size, offset, head_len, head_sha, tail_sha, last_read, skip_to_lf"
B2 = (0, 0, 0, 0, 0, None, None, None, 0)


# --- migration 12700 ------------------------------------------------------------------------------


def test_the_migration_is_one_meta_seed_and_the_last_in_the_registry() -> None:
    assert M12700.number == 12700 and MIGRATIONS[-1] is M12700
    assert len(M12700.statements) == 1 and M12700.statements[0].startswith("INSERT OR IGNORE")


def test_a_fresh_store_is_seeded(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    with open_store(ClockedGateway(), directory) as store:
        assert store.conn.execute("SELECT value FROM meta WHERE key = 'path_key'").fetchone() == (
            1,
        )
    assert ledger(directory) == [m.number for m in MIGRATIONS]


def test_a_pre_12700_store_upgrades_in_place_and_keeps_its_rows(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    old = open_store(ClockedGateway(), directory, migrations=OLD_REGISTRY)
    old.conn.execute("INSERT INTO files (id, path, dev, inode) VALUES (1, x'0102', 1, 1)")
    old.close()
    assert inspect_store(ClockedGateway(), directory).pending == (12700,)
    new = open_store(ClockedGateway(), directory)
    try:
        assert new.conn.execute("SELECT path FROM files").fetchall() == [(b"\x01\x02",)]
        assert new.conn.execute("SELECT 1 FROM meta WHERE key = 'path_key'").fetchone() == (1,)
    finally:
        new.close()


def refused(action: object) -> None:
    with pytest.raises(CliError) as caught:
        action()  # type: ignore[operator]
    assert caught.value.exit_code == 20 and caught.value.details["reason"] == "store_newer"


def test_an_older_registry_refuses_a_12700_store_through_every_door(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    open_store(ClockedGateway(), directory).close()
    gateway = ClockedGateway()
    refused(lambda: open_store(gateway, directory, migrations=OLD_REGISTRY))
    refused(lambda: open_read_only(gateway, directory, migrations=OLD_REGISTRY))
    refused(lambda: read_consistent(gateway, directory, lambda c: 1, migrations=OLD_REGISTRY))
    refused(lambda: open_memory_copy(gateway, directory, migrations=OLD_REGISTRY))
    assert inspect_store(gateway, directory, migrations=OLD_REGISTRY).state == "newer"
    assert ledger(directory) == [m.number for m in MIGRATIONS]


# --- direct stores --------------------------------------------------------------------------------


@pytest.fixture
def fx(tmp_path: Path) -> Iterator[Fixture]:
    fixture = make(tmp_path)
    yield fixture
    fixture.close()


def seed(fx: Fixture, session: str = A, first: int = 1, agents: int = 1, n: int = 6) -> list[int]:
    """A session of a main file and ``agents`` agent files with progress state, ``n`` events in
    each, every file marked gone and a clean ingest after the mark."""
    ids = [first]
    fx.file(first, session)
    for k in range(agents):
        fx.file(first + 1 + k, session, agent=f"ag{k}")
        ids.append(first + 1 + k)
    for fid in ids:
        for i in range(n):
            fx.event(
                session,
                fid,
                ("message", "turn", "compaction")[i % 3],
                ts=T0 + i * 400_000,
                tokens=(i + 1, 2, 0, 0, 1),
                seconds=(1.25 if i % 3 == 1 else None),
                agent=None if fid == first else f"ag{fid - first - 1}",
            )
        fx.conn.execute(
            "UPDATE files SET head_sha = 'h', tail_sha = 't', last_read = 9, offset = 5, "
            "head_len = 4, skip_to_lf = 1, min_ts = 7, max_ts = 8, first_cwd = '/w' WHERE id = ?",
            (fid,),
        )
    fx.gone()
    return ids


def rows(fx: Fixture) -> dict[int, tuple[object, ...]]:
    return {
        int(r[0]): tuple(r[1:])
        for r in fx.conn.execute(
            f"SELECT id, path, {PROGRESS}, gone_seq, min_ts, max_ts, first_cwd, rules_version "
            "FROM files ORDER BY id"
        )
    }


def key_ids(fx: Fixture) -> list[int]:
    return [r[0] for r in fx.conn.execute(f"SELECT id FROM files WHERE {KEY_ROWS_SQL} ORDER BY id")]


def recorded(fx: Fixture) -> object:
    return pathcompact.recorded_roots(fx.conn)


def test_the_last_batch_of_a_session_compacts_every_file_no_event_names(fx: Fixture) -> None:
    ids = seed(fx)
    before = rows(fx)
    totals = fx.totals()
    out = fx.run()
    assert out.rolled == 1 and fx.ids() == set()
    after = rows(fx)
    for fid in ids:
        old, new = before[fid], after[fid]
        assert new[0] == key(old[0])  # type: ignore[arg-type]
        assert new[1:10] == B2  # the progress columns
        assert new[10:] == old[10:]  # gone_seq, min_ts, max_ts, first_cwd, rules_version stay
    assert key_ids(fx) == ids and fx.totals() == totals
    assert recorded(fx) == pathcompact.root_digests([str(fx.root)])


def test_a_file_that_an_event_still_names_keeps_its_path(fx: Fixture) -> None:
    ids = seed(fx)
    # a counted event whose key has two stored copies is kept as an event: its file keeps the path
    shared = fx.key()
    fx.event(A, ids[0], key=shared, ts=T0)
    fx.event(A, ids[1], key=shared, ts=T0, counted=0, agent="ag0")
    before = rows(fx)
    fx.run()
    left = {r[0] for r in fx.conn.execute("SELECT DISTINCT file_id FROM events")}
    assert left and all(not is_key(before[f][0]) and rows(fx)[f][0] == before[f][0] for f in left)  # type: ignore[arg-type]
    assert set(key_ids(fx)) == set(ids) - left


def test_a_file_under_no_configured_root_is_not_compacted(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    uncompacted_rolled(fx, monkeypatch, sessions=1)
    fx.conn.execute("UPDATE files SET path = ? WHERE id = 2", (b"/elsewhere/x.jsonl",))
    assert catch_up(fx) == 2
    assert key_ids(fx) == [1, 3]
    assert fx.conn.execute("SELECT path FROM files WHERE id = 2").fetchone() == (
        b"/elsewhere/x.jsonl",
    )
    assert recorded(fx) == pathcompact.root_digests([str(fx.root)])


def test_a_file_that_is_not_marked_gone_or_is_being_reread_is_left(fx: Fixture) -> None:
    ids = seed(fx)
    fx.run()
    other = seed(fx, B, first=10)
    fx.conn.execute("UPDATE files SET gone_seq = NULL WHERE id = ?", (other[0],))
    fx.conn.execute("UPDATE files SET rereading = 1 WHERE id = ?", (other[1],))
    fx.conn.execute("UPDATE sessions SET rolled_at = 5 WHERE session_id = ?", (B,))
    fx.conn.execute("DELETE FROM events WHERE session_id = ?", (B,))
    fx.run()
    assert set(key_ids(fx)) == set(ids)


def test_a_dry_run_writes_nothing_and_reports_the_same_counts(fx: Fixture) -> None:
    seed(fx)
    seed(fx, B, first=10)
    dump = [tuple(r) for r in fx.conn.execute("SELECT * FROM files ORDER BY id")]
    meta = list(fx.conn.execute("SELECT key, value FROM meta ORDER BY key"))
    dry = plan_pass(
        fx.env.gateway,
        fx.env.store.directory,
        [str(fx.root)],
        after=DAY,
        budget=timedelta(seconds=60),
    )
    assert [tuple(r) for r in fx.conn.execute("SELECT * FROM files ORDER BY id")] == dump
    assert list(fx.conn.execute("SELECT key, value FROM meta ORDER BY key")) == meta
    real = fx.run()
    assert real.document() == dry.document() and key_ids(fx)


# --- crash safety ---------------------------------------------------------------------------------


def uncompacted_rolled(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch, sessions: int = 3, agents: int = 2
) -> None:
    """Sessions rolled by an older release: the pass runs with compaction switched off."""
    for i in range(sessions):
        seed(fx, f"{i + 1:08x}-aaaa-4aaa-8aaa-aaaaaaaaaaaa", first=1 + i * 10, agents=agents, n=4)
    with monkeypatch.context() as m:
        m.setattr(pathcompact, "compact_files", lambda *a, **k: 0)
        m.setattr(pathcompact, "catch_up", lambda *a, **k: 0)
        assert fx.run().rolled == sessions
    assert key_ids(fx) == [] and fx.conn.execute("SELECT COUNT(*) FROM events").fetchone() == (0,)


def catch_up_with(fx: Fixture, roots: list[str], **kw: int) -> int:
    presence = rollup.Presence(fx.env.gateway, roots)
    presence.refresh()
    return pathcompact.catch_up(
        fx.env.store,
        fx.env.lease,
        presence.roots_of,
        presence.absent,
        presence.root_digests(),
        lambda conn, sid: rollup.session_file_ids(conn, sid, True),
        late=lambda: False,
        **kw,
    )


def catch_up(fx: Fixture, **kw: int) -> int:
    return catch_up_with(fx, [str(fx.root)], **kw)


def cursor_of(fx: Fixture) -> object:
    row = fx.conn.execute("SELECT value FROM meta WHERE key = 'path_key_cursor'").fetchone()
    return None if row is None else row[0]


def test_the_catch_up_compacts_earlier_rolled_sessions_in_bounded_resumable_steps(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    uncompacted_rolled(fx, monkeypatch)  # 9 files in 3 sessions
    totals = fx.totals()
    with crash_at(fx, None) as count:
        done = catch_up(fx, chunk=4, transactions=1)
    assert count[0] == 1 and done == 4  # one transaction, at most 4 files
    assert len(key_ids(fx)) == 4
    cursor = fx.conn.execute("SELECT value FROM meta WHERE key = 'path_key_cursor'").fetchone()
    assert cursor is not None
    assert catch_up(fx, chunk=4, transactions=1) == 4
    assert len(key_ids(fx)) == 8
    assert catch_up(fx, chunk=4, transactions=5) == 1  # the last file; the walk ends
    assert len(key_ids(fx)) == 9 and fx.totals() == totals
    assert fx.conn.execute("SELECT value FROM meta WHERE key = 'path_key_cursor'").fetchone() == (
        "",
    )  # a finished cycle starts over
    assert catch_up(fx) == 0  # nothing left; idempotent


def test_a_crash_at_every_boundary_of_the_catch_up_leaves_a_consistent_rerunnable_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = make(tmp_path / "ref")
    try:
        uncompacted_rolled(ref, monkeypatch)
        original = ref.totals()
        with crash_at(ref, None) as count:
            catch_up(ref, chunk=2)
        steps = count[0]
    finally:
        ref.close()
    assert steps >= 5
    for n in range(1, steps + 1):
        for where in ("before", "inside", "after"):
            fx = make(tmp_path / f"{n}-{where}")
            try:
                uncompacted_rolled(fx, monkeypatch)
                with crash_at(fx, (n, where)), pytest.raises(Crash):
                    catch_up(fx, chunk=2)
                assert fx.totals() == original
                keys = key_ids(fx)
                if keys:  # a key row never exists without the record that covers it
                    assert recorded(fx) == pathcompact.root_digests([str(fx.root)])
                catch_up(fx, chunk=2)
                catch_up(fx, chunk=2)
                assert len(key_ids(fx)) == 9 and fx.totals() == original
            finally:
                fx.close()


def test_a_crash_inside_the_roll_leaves_the_files_as_they_were(
    tmp_path: Path,
) -> None:
    ref = make(tmp_path / "ref")
    seed(ref)
    with crash_at(ref, None) as count:
        ref.run(batch=4)
    ref.close()
    for n in range(1, count[0] + 1):
        for where in ("before", "inside"):
            fx = make(tmp_path / f"{n}-{where}")
            try:
                seed(fx)
                original = fx.totals()
                before = rows(fx)
                with crash_at(fx, (n, where)), pytest.raises(Crash):
                    fx.run(batch=4)
                done = fx.conn.execute("SELECT rolled_at FROM sessions").fetchone()[0]
                assert fx.totals() == original
                assert done is None or key_ids(fx)  # the roll and its compaction commit together
                if done is None:
                    assert rows(fx) == before or not key_ids(fx)
                fx.run(batch=4)
                assert len(key_ids(fx)) == 2 and fx.totals() == original
            finally:
                fx.close()


# --- the root fence -------------------------------------------------------------------------------


def reopen(fx: Fixture) -> None:
    """What a sibling file that returns and is reread does: the session is a candidate again,
    every file is marked gone (an earlier pass did) and a clean ingest followed."""
    fx.conn.execute("UPDATE sessions SET rolled_at = NULL")
    fx.gone(seq=1, clean=3)


def run_with(fx: Fixture, roots: list[str]) -> rollup.Counts:
    return run_pass(
        fx.env.store, fx.env.lease, fx.env.gateway, roots, after=DAY, budget=timedelta(seconds=60)
    )


def populated(path: Path) -> str:
    (path / "proj").mkdir(parents=True)
    path.chmod(0o700)
    return str(path)


@pytest.mark.parametrize(
    ("roots", "rolls"),
    [
        ("same", True),  # control: an unchanged config rolls the reopened session again
        ("added", True),  # a superset is walked: harmless
        ("removed", False),  # the root the file lay under is gone from the config
        ("respelled", False),  # the same directory under another spelling
        ("replaced", False),
    ],
)
def test_a_root_change_after_compaction_keeps_the_key_rows_present(
    fx: Fixture, tmp_path: Path, roots: str, rolls: bool
) -> None:
    other = populated(tmp_path / "other")
    detour = f"{fx.root}/proj/.."  # the same real directory, spelled through a `..` detour
    configured = {
        "same": [str(fx.root), other],
        "added": [str(fx.root), other, populated(tmp_path / "third")],
        "removed": [other],
        "respelled": [detour, other],
        "replaced": [populated(tmp_path / "fourth"), other],
    }[roots]
    seed(fx)
    assert run_with(fx, [str(fx.root), other]).rolled == 1
    assert len(key_ids(fx)) == 2
    reopen(fx)
    out = run_with(fx, configured)
    assert (out.rolled == 1) == rolls
    if not rolls:
        assert out.waiting["present"] == 1 and out.rolled == 0
        assert len(key_ids(fx)) == 2  # nothing was restored or deleted
        again = run_with(fx, configured)  # and the mark is cleared, so it only waits
        assert again.rolled == 0


def test_a_blocked_fence_compacts_nothing_new(fx: Fixture, tmp_path: Path) -> None:
    other = populated(tmp_path / "other")
    seed(fx)
    run_with(fx, [str(fx.root), other])
    second = seed(fx, B, first=10)
    assert run_with(fx, [other]).rolled == 0  # B's files are under a removed root: not rolled
    fx.conn.execute("UPDATE sessions SET rolled_at = 5 WHERE session_id = ?", (B,))
    fx.conn.execute("DELETE FROM events WHERE session_id = ?", (B,))
    assert catch_up_with(fx, [other]) == 0
    assert not any(is_key(rows(fx)[f][0]) for f in second)  # type: ignore[arg-type]


def test_the_record_grows_with_a_new_root_and_restarts_when_no_key_row_is_left(
    fx: Fixture, tmp_path: Path
) -> None:
    other = populated(tmp_path / "other")
    seed(fx)
    run_with(fx, [str(fx.root), other])
    first = pathcompact.root_digests([str(fx.root)])
    assert recorded(fx) == first
    # a second session under the second root: the record covers both
    path = Path(other) / "proj" / "x.jsonl"
    seed(fx, B, first=10)
    fx.conn.execute("UPDATE files SET path = ? WHERE id = 10", (bytes(path),))
    run_with(fx, [str(fx.root), other])
    assert recorded(fx) == pathcompact.root_digests([str(fx.root), other])
    # every key row leaves (restored or pruned): the old record no longer fences
    fx.conn.execute(f"DELETE FROM files WHERE {KEY_ROWS_SQL}")
    fx.conn.execute("UPDATE sessions SET main_file_id = NULL")
    fx.conn.execute("DELETE FROM agents")
    seed(fx, "cccccccc-cccc-4ccc-8ccc-cccccccccccc", first=20)
    run_with(fx, [other, str(fx.root)])
    assert pathcompact.keys_trusted(fx.conn, pathcompact.root_digests([other, str(fx.root)]))


@pytest.mark.parametrize("value", [None, "not json", "[]", '["x"]', '{"a": 1}', "5"])
def test_a_missing_empty_or_damaged_record_with_key_rows_is_not_trusted(
    fx: Fixture, value: str | None
) -> None:
    ids = seed(fx)
    fx.run()
    if value is None:
        fx.conn.execute("DELETE FROM meta WHERE key = 'path_key_roots'")
    else:
        fx.conn.execute("UPDATE meta SET value = ? WHERE key = 'path_key_roots'", (value,))
    current = pathcompact.root_digests([str(fx.root)])
    assert not pathcompact.keys_trusted(fx.conn, current)
    reopen(fx)
    out = fx.run()
    assert out.waiting["present"] == 1 and len(key_ids(fx)) == len(ids)


def test_a_store_with_no_key_row_has_no_fence(fx: Fixture) -> None:
    assert pathcompact.keys_trusted(fx.conn, frozenset())
    record_roots(fx.conn, "/nowhere")  # a stale record with no key row to guard
    assert pathcompact.keys_trusted(fx.conn, frozenset())


def test_a_hand_made_key_row_under_a_matching_record_is_judged_absent(fx: Fixture) -> None:
    ids = seed(fx)
    for fid in ids:
        to_key_row(fx.conn, fid, gone=1)
    record_roots(fx.conn, str(fx.root))
    assert fx.run().rolled == 1


# --- root attribution (R1, R2) --------------------------------------------------------------------


def test_a_file_under_nested_roots_records_every_root_and_dropping_the_outer_one_blocks_the_keys(
    fx: Fixture,
) -> None:
    inner = fx.root / "proj"  # listed by the outer root as a project directory, by itself as a root
    (inner / "sub").mkdir()
    both = [str(fx.root), str(inner)]
    presence = rollup.Presence(fx.env.gateway, both)
    presence.refresh()
    assert presence.roots_of(bytes(inner / "1.jsonl")) == both
    seed(fx)
    assert run_with(fx, both).rolled == 1
    assert len(key_ids(fx)) == 2 and recorded(fx) == pathcompact.root_digests(both)
    reopen(fx)
    out = run_with(fx, [str(inner)])  # the outer root alone would never list the file
    assert out.rolled == 0 and out.waiting["present"] == 1 and len(key_ids(fx)) == 2


def test_a_root_configured_as_a_symlink_never_compacts_files_stored_under_its_target(
    fx: Fixture, tmp_path: Path
) -> None:
    link = tmp_path / "link"
    link.symlink_to(fx.root)
    presence = rollup.Presence(fx.env.gateway, [str(link)])
    presence.refresh()
    assert presence.roots_of(bytes(fx.root / "proj" / "1.jsonl")) == []  # the resolved spelling
    assert presence.roots_of(bytes(link / "proj" / "1.jsonl")) == [str(link)]
    ids = seed(fx)
    before = rows(fx)
    run_with(fx, [str(link)])
    assert key_ids(fx) == [] and recorded(fx) == frozenset()
    assert {i: rows(fx)[i][0] for i in ids} == {i: before[i][0] for i in ids}


# --- the catch-up: collisions, the disk, the read-only step (R3, R4, R10) ---------------------


def test_a_key_collision_skips_its_session_and_the_pass_goes_on(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    uncompacted_rolled(fx, monkeypatch, sessions=2, agents=0)  # files 1 and 11, one per session
    clash = key(bytes(fx.files[1]))
    fx.conn.execute(
        "INSERT INTO files (id, path, dev, inode, gone_seq) VALUES (99, ?, 0, 0, 1)", (clash,)
    )
    record_roots(fx.conn, str(fx.root))
    assert catch_up(fx, chunk=1, transactions=1) == 0  # the first session's only file is refused
    assert cursor_of(fx) == "00000001-aaaa-4aaa-8aaa-aaaaaaaaaaaa"  # the cursor passed it
    assert catch_up(fx, chunk=1, transactions=1) == 1  # and the next session is compacted
    assert key_ids(fx) == [11, 99] and rows(fx)[1][0] == bytes(fx.files[1])


def test_a_record_too_large_for_meta_stops_the_catch_up(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    uncompacted_rolled(fx, monkeypatch, sessions=2, agents=0)
    monkeypatch.setattr(pathcompact, "_RECORD_MAX", 5)
    with crash_at(fx, None) as count:
        assert catch_up(fx) == 0
    assert count[0] == 1 and key_ids(fx) == [] and cursor_of(fx) in (None, "")


def test_the_catch_up_leaves_a_file_that_is_back_on_disk(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    uncompacted_rolled(fx, monkeypatch, sessions=2, agents=0)
    before = rows(fx)
    fx.files[1].write_bytes(b"{}\n")  # restored, not ingested yet: gone_seq is still set
    assert catch_up(fx) == 1
    assert key_ids(fx) == [11] and rows(fx)[1] == before[1]
    fx.files[1].unlink()
    assert catch_up(fx) == 1 and key_ids(fx) == [1, 11]


def test_a_catch_up_pass_over_restored_files_leaves_the_next_ingest_nothing_to_reread(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _private_environment: Path,
) -> None:
    home = _private_environment
    files = wrapped_corpus(corpus)
    data = {p: p.read_bytes() for p in files}
    ingest(capsys, gw)
    vanish(files)
    ingest(capsys, gw)
    rollup_cli(gw, capsys)  # the marks
    ingest(capsys, gw)
    with monkeypatch.context() as m:  # rolled by an older release: no key anywhere
        m.setattr(pathcompact, "compact_files", lambda *a, **k: 0)
        m.setattr(pathcompact, "catch_up", lambda *a, **k: 0)
        assert rollup_cli(gw, capsys)["sessions"]["rolled"] == 2
    rollups = scalar(home, "SELECT COUNT(*) FROM rollups")
    for path, content in data.items():  # every transcript is back, not yet ingested
        path.write_bytes(content)
    rollup_cli(gw, capsys)  # the catch-up looks at rows whose gone_seq is stale
    assert scalar(home, f"SELECT COUNT(*) FROM files WHERE {KEY_ROWS_SQL}") == 0
    assert scalar(home, "SELECT COUNT(*) FROM rollups") == rollups


def test_a_pass_that_has_nothing_to_compact_opens_no_write_transaction(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    uncompacted_rolled(fx, monkeypatch, sessions=1)
    fx.conn.execute("UPDATE files SET path = ? WHERE id = 2", (b"/elsewhere/x.jsonl",))
    fx.run()  # compacts the two others and ends the cycle (the cursor is the empty string)
    assert key_ids(fx) == [1, 3] and cursor_of(fx) in (None, "")
    with crash_at(fx, None) as count:
        assert fx.run().rolled == 0
    assert count[0] == 0  # a row that cannot be compacted costs no transaction


def test_a_cursor_that_must_move_costs_one_transaction(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    uncompacted_rolled(fx, monkeypatch, sessions=2, agents=0)
    fx.conn.execute("UPDATE files SET path = '/elsewhere/' || id")
    monkeypatch.setattr(pathcompact, "SESSIONS", 1)
    with crash_at(fx, None) as count:
        assert catch_up(fx, transactions=1) == 0  # session one: nothing, but the cursor moves
    assert count[0] == 1 and cursor_of(fx) == "00000001-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


# --- the bounds of a pass (R5) and the roll's own compaction (R6, R7) --------------------------


def test_the_bounds_of_a_pass_are_pinned(fx: Fixture) -> None:
    assert (pathcompact.CHUNK, pathcompact.TRANSACTIONS, pathcompact.SESSIONS) == (500, 20, 100)


def test_a_real_pass_compacts_at_most_chunk_files_per_transaction_and_transactions_per_pass(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    uncompacted_rolled(fx, monkeypatch)  # 9 files in 3 sessions
    monkeypatch.setattr(pathcompact, "CHUNK", 3)
    monkeypatch.setattr(pathcompact, "TRANSACTIONS", 2)
    seen: list[int] = []
    for _ in range(2):
        with crash_at(fx, None) as count:
            fx.run()
        assert count[0] <= 2
        seen.append(len(key_ids(fx)))
    assert seen == [6, 9]  # three files per transaction, two transactions per pass
    with crash_at(fx, None) as count:
        fx.run()
    assert count[0] <= 2 and len(key_ids(fx)) == 9


def test_a_transaction_looks_at_sessions_in_windows_of_sessions(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    uncompacted_rolled(fx, monkeypatch)
    monkeypatch.setattr(pathcompact, "SESSIONS", 1)
    assert catch_up(fx, transactions=1) == 3  # one session of three, though 500 files fit
    assert len(key_ids(fx)) == 3


def test_the_roll_compacts_in_its_own_transaction_without_the_catch_up(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = seed(fx)
    monkeypatch.setattr(pathcompact, "catch_up", lambda *a, **k: 0)
    assert fx.run().rolled == 1
    assert key_ids(fx) == ids  # every file row is a key in the commit that sets rolled_at
    assert recorded(fx) == pathcompact.root_digests([str(fx.root)])
    assert fx.conn.execute("SELECT rolled_at FROM sessions").fetchone()[0] is not None


def test_a_budget_stop_ends_the_catch_up_and_the_next_pass_resumes(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    uncompacted_rolled(fx, monkeypatch)
    totals = fx.totals()
    monkeypatch.setattr(pathcompact, "CHUNK", 3)
    store = fx.env.store
    real = store.transaction
    clock = fx.env.gateway.clock

    @contextlib.contextmanager
    def spending() -> Iterator[sqlite3.Connection]:
        with real() as conn:
            yield conn
        clock.advance(1000)  # the budget is gone once the first transaction commits

    store.transaction = spending  # type: ignore[method-assign]
    try:
        fx.run()
    finally:
        store.transaction = real  # type: ignore[method-assign]
    assert len(key_ids(fx)) == 3 and cursor_of(fx)  # a partial result and a cursor
    fx.run()
    assert len(key_ids(fx)) == 9 and fx.totals() == totals


def test_a_pass_with_no_budget_left_does_not_start_the_catch_up(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    uncompacted_rolled(fx, monkeypatch, sessions=1)
    with crash_at(fx, None) as count:
        fx.run(budget=timedelta(0))
    assert count[0] == 0 and key_ids(fx) == []


# --- end to end -----------------------------------------------------------------------------------


@pytest.fixture
def gw() -> TickGateway:
    return TickGateway()


@pytest.fixture
def corpus(_private_environment: Path) -> Corpus:
    return Corpus(_private_environment)


def test_compaction_and_restore_round_trip_with_equal_outputs(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    home = _private_environment
    files = wrapped_corpus(corpus)
    data = {p: p.read_bytes() for p in files}
    ingest(capsys, gw)
    before = snapshot(gw, capsys)
    events = scalar(home, "SELECT COUNT(*) FROM events")
    vanish(files)
    ingest(capsys, gw)
    rollup_cli(gw, capsys)
    ingest(capsys, gw)
    done = rollup_cli(gw, capsys)
    assert done["sessions"]["rolled"] == 2
    keyed = scalar(home, f"SELECT COUNT(*) FROM files WHERE {KEY_ROWS_SQL}")
    assert keyed == 3 == scalar(home, "SELECT COUNT(*) FROM files")  # every file is a key row
    assert snapshot(gw, capsys) == before  # byte-identical outputs after compaction
    for path, content in data.items():  # the files come back, byte for byte
        path.write_bytes(content)
    out = ingest(capsys, gw)
    assert out.doc["files"]["rewritten"] == 3  # a compacted file is always reread in full
    assert scalar(home, "SELECT COUNT(*) FROM files") == 3  # no second row
    assert scalar(home, f"SELECT COUNT(*) FROM files WHERE {KEY_ROWS_SQL}") == 0
    assert scalar(home, "SELECT COUNT(*) FROM rollups") == 0  # deleted first, exactly once
    assert scalar(home, "SELECT COUNT(*) FROM events") == events
    assert snapshot(gw, capsys) == before  # totals equal; the rolled_up flag cleared
    again = ingest(capsys, gw)
    assert again.doc["files"]["rewritten"] == 0  # a file on disk is never compacted again
    assert scalar(home, "SELECT COUNT(*) FROM events") == events


def test_a_dry_run_ingest_of_a_returned_compacted_file_reports_what_the_real_run_does(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    home = _private_environment
    files = wrapped_corpus(corpus)
    data = {p: p.read_bytes() for p in files}
    ingest(capsys, gw)
    ready(gw, corpus, capsys)
    rollup_cli(gw, capsys)
    for path, content in data.items():
        path.write_bytes(content)
    dump = [
        tuple(r)
        for r in sqlite3.connect(home / ".local/state/session-audit/state.db").execute(
            "SELECT * FROM files ORDER BY id"
        )
    ]
    dry = ingest(capsys, gw, "--dry-run")
    after = [
        tuple(r)
        for r in sqlite3.connect(home / ".local/state/session-audit/state.db").execute(
            "SELECT * FROM files ORDER BY id"
        )
    ]
    assert after == dump
    real = ingest(capsys, gw)
    assert dry.doc["files"]["rewritten"] == real.doc["files"]["rewritten"] == 3
    assert dry.doc["files"]["new"] == real.doc["files"]["new"] == 0


def test_the_log_line_of_a_pass_is_unchanged_by_compaction(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    ready(gw, corpus, capsys)
    out = rollup_cli(gw, capsys)
    assert set(out) >= {"sessions", "events", "rows", "waiting"}
    assert json.dumps(out)  # no field was added for the compaction
    assert not [k for k in out if "key" in k or "compact" in k]
