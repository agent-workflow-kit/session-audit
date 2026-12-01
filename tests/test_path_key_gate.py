"""The rollup gate and a key row (D30, #127 PR 2). A key cannot be ``lstat``-ed, so the gate lists
every project directory of every root once with the reader's discovery and compares keys.
Only a clean walk of every configured root that finds no match says "gone"; every doubt is
"present"."""

from __future__ import annotations

import errno
import os
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from session_audit.pathkey import key
from session_audit.rollup import Presence, plan_pass

from .fake_gateway import FakeGateway
from .pathkeyhelp import OTHER, SESSION, record_roots
from .rollupfix import DAY, T0, A, Fixture, drop, make, touch

REAL = b"/r/proj/" + SESSION.encode() + b".jsonl"
KEY = key(REAL)


def tree(*projects: str) -> FakeGateway:
    gw = FakeGateway()
    gw.add_dir("/", uid=0, mode=0o755)
    gw.add_dir("/r", mode=0o700)
    for name in projects or ("proj",):
        gw.add_dir(f"/r/{name}", mode=0o700)
    return gw


def gone(gw: FakeGateway, target: bytes = KEY, roots: tuple[str, ...] = ("/r",), **kw) -> bool:  # noqa: ANN003
    presence = Presence(gw, roots, **kw)
    presence.refresh()
    return presence.key_absent(target)


# --- the walk, on a scripted file system -------------------------------------------------------


def test_a_clean_walk_that_finds_no_match_is_gone_and_a_match_is_present() -> None:
    gw = tree()
    assert gone(gw) is True
    gw.add_file(REAL.decode(), "x")
    assert gone(gw) is False


def test_another_file_of_the_session_or_another_session_does_not_keep_the_key_present() -> None:
    gw = tree()
    gw.add_file(f"/r/proj/{OTHER}.jsonl", "x")  # another session's main file
    gw.add_dir(f"/r/proj/{SESSION}", mode=0o700)
    gw.add_dir(f"/r/proj/{SESSION}/subagents", mode=0o700)
    gw.add_file(f"/r/proj/{SESSION}/subagents/agent-x.jsonl", "x")  # another file of the session
    assert gone(gw) is True


def test_an_unsafe_file_that_the_walk_drops_counts_as_present() -> None:
    for build in (
        lambda g: g.add_symlink(REAL.decode(), "/elsewhere"),
        lambda g: g.add_fifo(REAL.decode()),
        lambda g: g.add_file(REAL.decode(), "x", nlink=2),
        lambda g: g.add_file(REAL.decode(), "x", uid=0),
    ):
        gw = tree()
        build(gw)
        assert gone(gw) is False


def test_a_project_directory_that_is_a_symlink_is_present() -> None:
    gw = tree(*[])
    del gw.files["/r/proj"]
    gw.add_dir("/elsewhere", mode=0o700)
    gw.add_symlink("/r/proj", "/elsewhere")
    gw.add_dir("/r/other", mode=0o700)  # the root stays populated
    assert gone(gw) is False


def test_a_project_directory_that_is_gone_from_a_populated_root_is_gone() -> None:
    gw = tree("other")
    assert gone(gw) is True


def test_an_unpopulated_unmounted_missing_or_absent_root_is_present() -> None:
    empty = FakeGateway()
    empty.add_dir("/", uid=0, mode=0o755)
    empty.add_dir("/r", mode=0o700)  # an unmounted mount point: an empty directory
    assert gone(empty) is False
    assert gone(tree(), roots=("/missing",)) is False
    assert gone(tree(), roots=()) is False  # no root walked clean: nothing proves it gone


def test_every_configured_root_must_be_populated_and_walk_clean() -> None:
    gw = tree()
    gw.add_dir("/m", mode=0o700)  # a second root, unmounted
    assert gone(gw, roots=("/r", "/m")) is False
    gw.add_dir("/m/other", mode=0o700)
    assert gone(gw, roots=("/r", "/m")) is True  # the project is in neither root
    gw.add_dir("/m/proj", mode=0o700)  # another root's file is another path, another key ...
    gw.add_file(f"/m/proj/{SESSION}.jsonl", "x")
    assert gone(gw, roots=("/r", "/m")) is True
    gw.add_symlink(f"/m/proj/{OTHER}.jsonl", "/x")  # ... but an unsafe file there is a doubt
    assert gone(gw, roots=("/r", "/m")) is False
    gw2 = tree()
    gw2.add_dir("/m", mode=0o777)  # unusable (writable by others): present
    gw2.add_dir("/m/other", mode=0o777)
    assert gone(gw2, roots=("/r", "/m")) is False


def test_a_capped_root_is_present() -> None:
    gw = tree("a", "b", "c", "proj")
    assert gone(gw) is True
    assert gone(gw, scan_cap=2) is False


def test_an_unreadable_directory_and_a_vanished_entry_are_present() -> None:
    class Unreadable(FakeGateway):
        def list_dir(self, path: str | bytes | os.PathLike[str]) -> list[str]:
            if os.fsdecode(path) == "/r/proj":
                raise PermissionError(errno.EACCES, "scripted")
            return super().list_dir(path)

    gw = Unreadable()
    gw.add_dir("/", uid=0, mode=0o755)
    gw.add_dir("/r", mode=0o700)
    gw.add_dir("/r/proj", mode=0o700)
    assert gone(gw) is False

    class Vanishing(FakeGateway):
        def lstat(self, path: str | bytes | os.PathLike[str]) -> os.stat_result:
            if os.fsdecode(path).endswith(".jsonl"):
                raise FileNotFoundError(errno.ENOENT, "gone meanwhile")
            return super().lstat(path)

    gw = Vanishing()
    gw.add_dir("/", uid=0, mode=0o755)
    gw.add_dir("/r", mode=0o700)
    gw.add_dir("/r/proj", mode=0o700)
    gw.add_file(f"/r/proj/{OTHER}.jsonl", "x")
    assert gone(gw) is False


def test_a_key_is_never_looked_up_on_the_file_system_and_is_never_gone_by_path() -> None:
    class Strict(FakeGateway):
        def path_absent(self, path: str | bytes | os.PathLike[str]) -> bool:
            raise AssertionError("a key must never be stat-ed")

    gw = Strict()
    gw.add_dir("/", uid=0, mode=0o755)
    gw.add_dir("/r", mode=0o700)
    gw.add_dir("/r/proj", mode=0o700)
    presence = Presence(gw, ("/r",))
    presence.refresh()
    assert presence.absent(KEY) is False
    assert presence.key_absent(KEY) is True


def test_a_dry_run_walks_once_and_then_answers_from_memory() -> None:
    gw = tree()
    presence = Presence(gw, ("/r",))
    presence.freeze([], [KEY])
    gw.add_file(REAL.decode(), "now it exists")  # changes nothing for a frozen answer
    presence.refresh()
    assert presence.key_absent(KEY) is True
    assert presence.key_absent(key(b"/r/proj/zz")) is False  # unknown


def test_a_file_in_another_project_directory_of_the_same_session_is_present() -> None:
    gw = tree("proj", "elsewhere")
    gw.add_file(f"/r/elsewhere/{SESSION}.jsonl", "x")
    assert gone(gw, key(b"/r/elsewhere/" + SESSION.encode() + b".jsonl")) is False
    assert gone(gw, KEY) is True  # the key of a path that is not listed


def test_keys_of_different_sessions_are_judged_on_their_own_path() -> None:
    gw = tree()
    gw.add_file(f"/r/proj/{OTHER}.jsonl", "x")
    presence = Presence(gw, ("/r",))
    presence.refresh()
    assert presence.key_absent(key(f"/r/proj/{OTHER}.jsonl".encode())) is False
    assert presence.key_absent(KEY) is True


def test_a_cached_listing_answers_present_without_walking_again() -> None:
    class Counting(FakeGateway):
        opened = 0

        def open_root(self, path: str | bytes):  # noqa: ANN201
            Counting.opened += 1
            return super().open_root(path)

    gw = Counting()
    gw.add_dir("/", uid=0, mode=0o755)
    gw.add_dir("/r", mode=0o700)
    gw.add_dir("/r/proj", mode=0o700)
    gw.add_file(REAL.decode(), "x")
    presence = Presence(gw, ("/r",))
    presence.refresh()
    Counting.opened = 0
    assert presence.key_absent(KEY) is False
    once = Counting.opened
    assert once > 0
    for _ in range(50):
        assert presence.key_absent(KEY) is False
    assert Counting.opened == once  # a present answer comes from the cached listing


def test_a_file_restored_after_the_first_walk_is_found_by_the_fresh_walk() -> None:
    gw = tree()
    presence = Presence(gw, ("/r",))
    presence.refresh()
    other = key(f"/r/proj/{OTHER}.jsonl".encode())
    assert presence.key_absent(other) is True  # first walk: nothing there
    gw.add_file(f"/r/proj/{OTHER}.jsonl", "back")
    assert presence.key_absent(other) is False  # cached absent, the fresh walk finds it
    assert presence.key_absent(KEY) is True  # still absent after a fresh walk
    assert presence.key_absent(other) is False  # and the replaced cache answers present


def test_a_fresh_walk_that_doubts_keeps_the_key_present() -> None:
    gw = tree()
    presence = Presence(gw, ("/r",))
    presence.refresh()
    assert presence.key_absent(KEY) is True
    gw.add_fifo(f"/r/proj/{OTHER}.jsonl")  # an unsafe entry appears: a doubt
    assert presence.key_absent(KEY) is False


def test_the_frozen_memo_never_walks_again() -> None:
    gw = tree()
    presence = Presence(gw, ("/r",))
    presence.freeze([], [KEY])
    gw.add_file(REAL.decode(), "x")

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("walked under the frozen memo")

    presence._walk = boom  # type: ignore[method-assign]
    assert presence.key_absent(KEY) is True


def test_every_fresh_walk_calls_the_lease_hook() -> None:
    calls: list[int] = []
    gw = tree()
    presence = Presence(gw, ("/r",), after_walk=lambda: calls.append(1))
    presence.refresh()
    presence.key_absent(KEY)  # first walk
    presence.key_absent(KEY)  # confirming fresh walk
    assert len(calls) == 2


def test_a_gateway_that_raises_while_listing_makes_every_key_present() -> None:
    class Boom(FakeGateway):
        def list_dir(self, path: str | bytes | os.PathLike[str]) -> list[str]:
            if os.fsdecode(path) == "/r/proj":  # the root lists; a project directory raises
                raise RuntimeError("scripted")
            return super().list_dir(path)

    gw = Boom()
    gw.add_dir("/", uid=0, mode=0o755)
    gw.add_dir("/r", mode=0o700)
    gw.add_dir("/r/proj", mode=0o700)
    assert gone(gw) is False


# --- the pass over a store with key rows -------------------------------------------------------


@pytest.fixture
def fx(tmp_path: Path) -> Iterator[Fixture]:
    fixture = make(tmp_path)
    fixture.root.chmod(0o700)
    yield fixture
    fixture.close()


def seed_key_session(fx: Fixture) -> Path:
    """Session A: its main file is a key row (file 1), its agent file an ordinary absent row."""
    real = fx.root / "proj" / f"{A}.jsonl"
    fx.file(1, A)
    fx.file(2, A, agent="ag")
    fx.conn.execute("UPDATE files SET path = ? WHERE id = 1", (key(bytes(real)),))
    for i in range(6):
        fx.event(
            A,
            1 + i % 2,
            ts=T0 + i * 400_000,
            tokens=(i, 1, 0, 0, 0),
            agent=None if i % 2 == 0 else "ag",
        )
    fx.gone(seq=1, clean=2)
    record_roots(fx.conn, str(fx.root))
    return real


def plan(fx: Fixture):  # noqa: ANN201
    return plan_pass(
        fx.env.gateway,
        fx.env.store.directory,
        [str(fx.root)],
        after=DAY,
        budget=timedelta(seconds=60),
    )


def test_a_key_row_the_walk_finds_no_file_for_rolls_and_a_dry_run_says_so(fx: Fixture) -> None:
    seed_key_session(fx)
    before = fx.totals()
    dry = plan(fx)
    assert dry.rolled == 1 and dry.events_rolled == 6
    real = fx.run()
    assert real.document() == dry.document()
    assert fx.ids() == set() and fx.totals() == before


def test_a_key_row_whose_file_is_on_disk_keeps_the_session_and_clears_the_mark(fx: Fixture) -> None:
    real = seed_key_session(fx)
    touch(real)
    dry = plan(fx)
    assert dry.waiting["present"] == 1 and dry.events_rolled == 0
    out = fx.run()
    assert out.document() == dry.document()
    marks = dict(fx.conn.execute("SELECT id, gone_seq FROM files"))
    assert marks[1] is None  # the next ingest restores the path
    assert len(fx.ids()) == 6
    drop(real)
    assert fx.run().waiting["first_seen_gone"] == 1  # marked again, a clean ingest must follow


def test_an_unsafe_file_or_a_symlinked_project_directory_keeps_a_key_row_present(
    fx: Fixture, tmp_path: Path
) -> None:
    real = seed_key_session(fx)
    real.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(tmp_path, real)  # a symlink the walk drops but lstat would see
    assert plan(fx).waiting["present"] == 1 and fx.run().waiting["present"] == 1
    assert len(fx.ids()) == 6
    real.unlink()
    fx.conn.execute("UPDATE files SET gone_seq = 1")  # the present result cleared the marks
    real.parent.rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    os.symlink(elsewhere, real.parent)  # the project directory is a symlink: never entered
    (fx.root / "other").mkdir()
    assert plan(fx).waiting["present"] == 1 and fx.run().waiting["present"] == 1
    assert len(fx.ids()) == 6


def test_a_session_whose_project_directory_is_gone_rolls_by_its_key_rows(fx: Fixture) -> None:
    seed_key_session(fx)
    (fx.root / "proj").rmdir()
    (fx.root / "elsewhere").mkdir()  # the root stays populated
    assert plan(fx).rolled == 1
    assert fx.run().rolled == 1
