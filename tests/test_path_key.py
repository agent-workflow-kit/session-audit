"""The path key and its restore (D30, #127 PR 2): the predicate, the lookups by path or key, the
restore step on hand-built key rows (nothing in the product writes one yet), its safety (the
``UNIQUE`` index, the session guard) and the fail-closed read."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from session_audit.incremental import load_progress, stale_first, stale_rules_paths
from session_audit.pathkey import (
    KEY_ROWS_SQL,
    KeyRowNotRestored,
    file_in_session,
    is_key,
    key,
    key_row_exists,
    restore_listed,
    restore_snapshot,
    session_of_file,
)
from session_audit.reader import store_closed

from .eventhelp import Env, make_env, message
from .pathkeyhelp import (
    OTHER,
    SESSION,
    add_bucket,
    add_file,
    candidate,
    paths,
    to_key_row,
)
from .rollupfix import Crash, Fixture, crash_at, make


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    environment = make_env(tmp_path)
    yield environment
    environment.lease.release()
    environment.close()


@pytest.fixture
def fx(tmp_path: Path) -> Iterator[Fixture]:
    fixture = make(tmp_path)
    yield fixture
    fixture.close()


P = b"/root/proj/" + SESSION.encode() + b".jsonl"


# --- the key and its predicate ----------------------------------------------------------------


def test_a_key_is_seventeen_bytes_a_nul_and_a_domain_separated_hash() -> None:
    k = key(P)
    assert len(k) == 17 and k[0] == 0
    assert k[1:] == hashlib.sha256(b"session-audit files.path 1\x00" + P).digest()[:16]
    assert key(P) == k and key(P + b"x") != k


def test_no_real_path_is_a_key_and_the_predicate_rejects_look_alikes() -> None:
    assert is_key(key(P))
    assert not is_key(P)
    assert not is_key(b"")  # an empty blob
    assert not is_key("\x00" * 17)  # TEXT of the same length
    assert not is_key(b"\x01" + key(P)[1:])  # the wrong marker
    assert not is_key(key(P)[:16]) and not is_key(key(P) + b"\x00")
    assert not is_key(None) and not is_key(17)


def test_the_sql_predicate_agrees_with_the_python_one(env: Env) -> None:
    rows = {
        "key": key(P),
        "other key": key(P + b"2"),
        "path": P,
        "empty": b"",
        "nul run": b"\x00" * 16,  # 16 bytes
        "short": b"\x00",
        "text": "\x00" * 17,
        "marker 1": b"\x01" * 17,
    }
    ids = {}
    for name, value in rows.items():
        ids[name] = env.conn.execute(
            "INSERT INTO files (path, dev, inode) VALUES (?, 1, 1)", (value,)
        ).lastrowid
    found = {r[0] for r in env.conn.execute(f"SELECT id FROM files WHERE {KEY_ROWS_SQL}")}
    assert found == {ids["key"], ids["other key"]}
    for name, value in rows.items():
        assert (ids[name] in found) == is_key(value), name


def test_a_lookup_by_path_or_key_finds_the_row_in_either_form(env: Env) -> None:
    file_id = add_file(env.conn, P, session=SESSION)
    assert not key_row_exists(env.conn, P)
    to_key_row(env.conn, file_id)
    assert key_row_exists(env.conn, P)
    assert not key_row_exists(env.conn, P + b"2")


# --- the session of a file --------------------------------------------------------------------


def test_the_session_of_a_file_is_found_through_rollups_agents_or_the_main_file(
    env: Env,
) -> None:
    main = add_file(env.conn, b"/r/p/m", session=SESSION)
    agent = add_file(env.conn, b"/r/p/a", session=SESSION, agent="ag")
    bucket = add_file(env.conn, b"/r/p/b")
    add_bucket(env.conn, bucket, OTHER)
    none = add_file(env.conn, b"/r/p/n")
    assert session_of_file(env.conn, main) == SESSION
    assert session_of_file(env.conn, agent) == SESSION
    assert session_of_file(env.conn, bucket) == OTHER
    assert session_of_file(env.conn, none) is None
    assert file_in_session(env.conn, main, SESSION) and not file_in_session(env.conn, main, OTHER)
    assert file_in_session(env.conn, agent, SESSION)
    assert file_in_session(env.conn, bucket, OTHER) and not file_in_session(
        env.conn, bucket, SESSION
    )
    assert not file_in_session(env.conn, none, SESSION)


# --- restore_listed ---------------------------------------------------------------------------


def restore(env: Env, *listed, **options):  # noqa: ANN001, ANN201
    return restore_listed(env.store, env.lease, list(listed), **options)


def test_a_listed_file_gets_its_path_back_and_keeps_its_id_and_its_buckets(env: Env) -> None:
    file_id = add_file(env.conn, P, session=SESSION)
    add_bucket(env.conn, file_id, SESSION)
    to_key_row(env.conn, file_id)
    done = restore(env, candidate(P))
    assert done.restored == 1 and done.unmatched == 0
    assert paths(env.conn) == {file_id: P}
    row = env.conn.execute(
        "SELECT gone_seq, dev, inode, offset, head_sha FROM files WHERE id = ?", (file_id,)
    ).fetchone()
    assert tuple(row) == (None, 0, 0, 0, None)  # no progress: the file is read from the start
    assert env.conn.execute("SELECT COUNT(*) FROM rollups").fetchone()[0] == 1
    assert restore(env, candidate(P)).restored == 0  # a second run has nothing to do


def test_a_key_row_of_a_file_that_is_not_listed_stays(env: Env) -> None:
    file_id = add_file(env.conn, P, session=SESSION)
    stored = to_key_row(env.conn, file_id)
    done = restore(env, candidate(P + b"2"))
    assert done.restored == 0 and paths(env.conn) == {file_id: stored}
    assert restore(env).restored == 0


def test_a_pathed_marked_row_loses_its_mark_only_when_listed_and_asked(env: Env) -> None:
    here = add_file(env.conn, b"/r/p/here", session=SESSION, gone=4)
    there = add_file(env.conn, b"/r/p/there", session=OTHER, gone=4)
    unmarked = add_file(env.conn, b"/r/p/free", session=None)
    assert restore(env, candidate(b"/r/p/here"), clear_marks=False).cleared == 0
    marks = dict(env.conn.execute("SELECT id, gone_seq FROM files"))
    assert marks == {here: 4, there: 4, unmarked: None}
    done = restore(env, candidate(b"/r/p/here"), candidate(b"/r/p/free"))
    assert done.cleared == 1
    marks = dict(env.conn.execute("SELECT id, gone_seq FROM files"))
    assert marks == {here: None, there: 4, unmarked: None}


@pytest.mark.parametrize("via", ["main", "agent", "rollups"])
def test_a_key_row_is_restored_for_its_own_session_through_any_of_the_three_links(
    env: Env, via: str
) -> None:
    if via == "rollups":
        file_id = add_file(env.conn, P)
        add_bucket(env.conn, file_id, SESSION)
    else:
        file_id = add_file(env.conn, P, session=SESSION, agent="ag" if via == "agent" else None)
    to_key_row(env.conn, file_id)
    assert restore(env, candidate(P, OTHER)).unmatched == 1  # a false hash match: not restored
    assert paths(env.conn) == {file_id: key(P)}
    assert restore(env, candidate(P, SESSION)).restored == 1
    assert paths(env.conn) == {file_id: P}


def test_a_key_row_no_table_refers_to_is_restored_for_any_session(env: Env) -> None:
    file_id = add_file(env.conn, P)
    to_key_row(env.conn, file_id)
    assert session_of_file(env.conn, file_id) is None
    assert restore(env, candidate(P, OTHER)).restored == 1
    assert paths(env.conn) == {file_id: P}


def test_a_row_already_at_the_real_path_keeps_it_and_drops_an_unreferenced_key_row(
    env: Env,
) -> None:
    pathed = add_file(env.conn, P, session=SESSION)
    stale = add_file(env.conn, b"/r/p/other")
    env.conn.execute("UPDATE files SET path = ? WHERE id = ?", (key(P), stale))
    done = restore(env, candidate(P))  # must not raise on the UNIQUE index
    assert (done.restored, done.dropped, done.conflicts) == (0, 1, 0)
    assert paths(env.conn) == {pathed: P}


def test_a_referenced_key_row_beside_a_pathed_one_is_skipped_with_a_warning(env: Env) -> None:
    pathed = add_file(env.conn, P, session=SESSION)
    keyed = add_file(env.conn, b"/r/p/other", session=SESSION, agent="ag")
    env.conn.execute("UPDATE files SET path = ? WHERE id = ?", (key(P), keyed))
    done = restore(env, candidate(P))
    assert (done.restored, done.dropped, done.conflicts) == (0, 0, 1)
    assert done.warnings == ["path_key_conflict"]
    assert paths(env.conn) == {pathed: P, keyed: key(P)}


def test_hostile_stored_paths_never_stop_the_step(env: Env) -> None:
    env.conn.execute("INSERT INTO files (path, dev, inode, gone_seq) VALUES ('text', 1, 1, 3)")
    env.conn.execute("INSERT INTO files (path, dev, inode, gone_seq) VALUES (x'', 1, 1, 3)")
    good = add_file(env.conn, P, session=SESSION)
    to_key_row(env.conn, good)
    assert restore(env, candidate(b"text"), candidate(P)).restored == 1


def test_the_step_runs_in_short_chunks_and_each_chunk_checks_the_lease(env: Env) -> None:
    listed = []
    for n in range(7):
        path = f"/r/proj/{n:08d}-aaaa-4aaa-8aaa-aaaaaaaaaaaa.jsonl".encode()
        to_key_row(env.conn, add_file(env.conn, path))
        listed.append(candidate(path))
    seen: list[int] = []

    class Counting:
        def check_still_holder(self, conn: sqlite3.Connection) -> None:
            seen.append(1)

    done = restore_listed(env.store, Counting(), listed, chunk=3)
    assert done.restored == 7 and len(seen) == 3  # 3 + 3 + 1
    assert all(not is_key(p) for p in paths(env.conn).values())


def test_a_lost_lease_writes_nothing(env: Env) -> None:
    file_id = add_file(env.conn, P, session=SESSION)
    stored = to_key_row(env.conn, file_id)

    class Lost:
        def check_still_holder(self, conn: sqlite3.Connection) -> None:
            raise RuntimeError("lease lost")

    with pytest.raises(RuntimeError):
        restore_listed(env.store, Lost(), [candidate(P)])
    assert paths(env.conn) == {file_id: stored}


@pytest.mark.parametrize("where", ["before", "inside", "after"])
def test_a_crash_in_the_restore_leaves_either_form_and_the_next_run_finishes(
    fx: Fixture, where: str
) -> None:
    file_id = add_file(fx.conn, P, session=SESSION)
    stored = to_key_row(fx.conn, file_id)
    with crash_at(fx, (1, where)), pytest.raises(Crash):
        restore_listed(fx.env.store, fx.env.lease, [candidate(P)])
    assert paths(fx.conn) == {file_id: stored if where != "after" else P}
    restore_listed(fx.env.store, fx.env.lease, [candidate(P)])
    assert paths(fx.conn) == {file_id: P}


def test_the_snapshot_form_restores_key_rows_in_a_plain_connection(env: Env) -> None:
    file_id = add_file(env.conn, P, session=SESSION, gone=2)
    to_key_row(env.conn, file_id)
    mem = sqlite3.connect(":memory:", isolation_level=None)
    for table in ("files", "sessions", "agents"):
        sql = env.conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[
            0
        ]
        mem.execute(sql)
        cursor = env.conn.execute(f"SELECT * FROM {table}")
        marks = ",".join("?" * len(cursor.description))
        mem.executemany(f"INSERT INTO {table} VALUES ({marks})", cursor)
    mem.execute("CREATE TABLE rollups (session_id TEXT, file_id INTEGER)")
    assert restore_snapshot(mem, [candidate(P, OTHER)]).unmatched == 1
    assert restore_snapshot(mem, [candidate(P)]).restored == 1
    assert paths(mem) == {file_id: P}  # type: ignore[arg-type]


# --- read_file fails closed -------------------------------------------------------------------


def test_read_file_with_no_progress_and_a_key_row_raises_and_writes_nothing(env: Env) -> None:
    path = env.write("a", [message("m1", 5)])
    file_id = add_file(env.conn, bytes(path), session="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
    add_bucket(env.conn, file_id, SESSION)
    to_key_row(env.conn, file_id)
    before = (
        env.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0],
        env.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
        env.conn.execute("SELECT COUNT(*) FROM rollups").fetchone()[0],
    )
    with pytest.raises(KeyRowNotRestored):
        env.ingest("a", session=SESSION)
    after = (
        env.conn.execute("SELECT COUNT(*) FROM files").fetchone()[0],
        env.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],
        env.conn.execute("SELECT COUNT(*) FROM rollups").fetchone()[0],
    )
    assert before == after == (1, 0, 1)


def test_read_file_after_the_restore_rereads_the_file_once_and_replaces_the_buckets(
    env: Env,
) -> None:
    path = env.write("a", [message("m1", 5), message("m2", 7)])
    file_id = add_file(env.conn, bytes(path), session=SESSION)
    add_bucket(env.conn, file_id, SESSION, events=2)
    to_key_row(env.conn, file_id)
    restore(env, candidate(bytes(path)))
    result = env.ingest("a", session=SESSION)
    assert result.reason.reread  # no stored identity: read from the start
    assert paths(env.conn) == {file_id: bytes(path)}
    assert env.conn.execute("SELECT COUNT(*) FROM rollups").fetchone()[0] == 0
    assert env.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2


# --- the key-aware lookups made before the restore --------------------------------------------


def test_stale_first_counts_a_key_row_of_a_stale_file_as_stale(env: Env) -> None:
    old = add_file(env.conn, P, session=SESSION, rules=0)
    to_key_row(env.conn, old)
    fresh = b"/r/proj/" + OTHER.encode() + b".jsonl"
    add_file(env.conn, fresh, session=OTHER, rules=5)
    stale = stale_rules_paths(env.conn, 5)
    ordered = stale_first([candidate(fresh, OTHER), candidate(P)], stale)
    assert [c.path for c in ordered] == [P, fresh]
    # a store with no key row is unchanged: plain membership
    assert [c.path for c in stale_first([candidate(fresh, OTHER)], set())] == [fresh]


def test_a_key_row_counts_as_known_so_a_file_of_a_closed_session_is_not_skipped_as_new(
    env: Env,
) -> None:
    file_id = add_file(env.conn, P, session=SESSION)
    env.conn.execute("UPDATE sessions SET rolled_at = 3 WHERE session_id = ?", (SESSION,))
    closed = store_closed(env.store)
    assert closed(SESSION, b"/r/proj/new.jsonl") is True  # a new file of a rolled session
    assert closed(SESSION, P) is False  # known by its path
    to_key_row(env.conn, file_id)
    assert closed(SESSION, P) is False  # known by its key: reread, never skipped
    assert closed(SESSION, b"/r/proj/new.jsonl") is True


def test_every_reader_that_runs_after_the_restore_finds_the_row_once_it_ran(env: Env) -> None:
    from session_audit import eventstore
    from session_audit.commands import ingest as ing
    from session_audit.incremental import file_has_rollups

    file_id = add_file(env.conn, P, session=SESSION)
    add_bucket(env.conn, file_id, SESSION)
    env.conn.execute("UPDATE files SET rereading = 1 WHERE id = ?", (file_id,))
    to_key_row(env.conn, file_id)

    def found() -> dict[str, object]:
        c = candidate(P)
        return {
            "load_progress": load_progress(env.conn, P) is not None,
            "file_has_rollups": file_has_rollups(env.conn, SESSION, P),
            "load_facts": eventstore.load_facts(env.conn, P).min_ts == 1000,
            "file_ref": env.conn.execute(
                "SELECT id FROM files WHERE path = ?", (c.path,)
            ).fetchone()
            is not None,
            "rereading": ing._rereading(env.conn, P),
            "pending_deletion": eventstore._pending_deletion(env.store, P),
        }

    before = found()
    assert not any(before.values())  # a key row is invisible to every lookup by path
    restore(env, candidate(P))
    assert all(found().values())
    ing.mark_for_rebuild(env.store, env.lease, [candidate(P)])
    assert env.conn.execute("SELECT rules_version FROM files").fetchone()[0] == 0
