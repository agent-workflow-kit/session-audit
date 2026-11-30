"""``rollup.Presence``: which stored paths count as gone from disk (#45, PR 3). Only a plain
absence below a root that lists a project directory is "gone"; everything else is present."""

from __future__ import annotations

import errno
import os

import pytest

from session_audit import rollup
from session_audit.gateway import DirHandle
from session_audit.rollup import Presence
from tests.fake_gateway import FakeGateway


def tree(*, project: bool = True) -> FakeGateway:
    gw = FakeGateway()
    gw.add_dir("/", uid=0, mode=0o755)
    gw.add_dir("/r", mode=0o700)
    if project:
        gw.add_dir("/r/proj", mode=0o700)
    return gw


def absent(gw: FakeGateway, path: str, roots: tuple[str, ...] = ("/r",)) -> bool:
    presence = Presence(gw, roots)
    presence.refresh()
    return presence.absent(os.fsencode(path))


def test_a_missing_file_below_a_root_with_a_project_is_gone() -> None:
    gw = tree()
    assert absent(gw, "/r/proj/s.jsonl") is True
    gw.add_file("/r/proj/s.jsonl", "x")
    assert absent(gw, "/r/proj/s.jsonl") is False


def test_an_empty_root_a_root_of_plain_files_and_a_missing_root_hold_everything_present() -> None:
    assert absent(tree(project=False), "/r/proj/s.jsonl") is False  # an unmounted mount point
    gw = tree(project=False)
    gw.add_file("/r/notes.txt", "x")
    assert absent(gw, "/r/proj/s.jsonl") is False
    assert absent(tree(), "/m/proj/s.jsonl", ("/m",)) is False  # the root does not exist


def test_a_path_below_no_configured_root_is_present_even_when_it_does_not_exist() -> None:
    gw = tree()
    assert absent(gw, "/elsewhere/proj/s.jsonl") is False
    assert absent(gw, "/rx/proj/s.jsonl") is False  # a longer name is not below /r
    assert absent(gw, "/r") is False  # the root itself is not below itself
    assert absent(gw, "/r/proj/s.jsonl", ()) is False


def test_a_root_given_with_a_slash_or_as_a_symlink_matches_the_stored_real_path() -> None:
    gw = tree()
    assert absent(gw, "/r/proj/s.jsonl", ("/r/",)) is True
    gw.add_symlink("/link", "/r")
    assert absent(gw, "/r/proj/s.jsonl", ("/link",)) is True  # stored under the real path
    assert absent(gw, "/link/proj/s.jsonl", ("/link",)) is True  # or under the configured one


def test_any_error_but_a_plain_absence_is_present() -> None:
    class Failing(FakeGateway):
        code = errno.EACCES

        def lstat(self, path: str | bytes | os.PathLike[str]) -> os.stat_result:
            if os.fsdecode(path).endswith("/bad.jsonl"):
                raise OSError(self.code, "scripted")
            return super().lstat(path)

    gw = Failing()
    gw.add_dir("/", uid=0, mode=0o755)
    gw.add_dir("/r", mode=0o700)
    gw.add_dir("/r/proj", mode=0o700)
    for code in (errno.EACCES, errno.EIO, errno.ELOOP, errno.ENAMETOOLONG):
        gw.code = code
        assert absent(gw, "/r/proj/bad.jsonl") is False
    gw.code = errno.ENOTDIR
    assert absent(gw, "/r/proj/bad.jsonl") is True


def test_a_root_that_cannot_be_opened_for_another_reason_is_present() -> None:
    class Denied(FakeGateway):
        def open_root(self, path: str | bytes) -> DirHandle:
            raise PermissionError(errno.EACCES, "scripted")

    gw = Denied()
    gw.add_dir("/", uid=0, mode=0o755)
    gw.add_dir("/r", mode=0o700)
    gw.add_dir("/r/proj", mode=0o700)
    assert absent(gw, "/r/proj/s.jsonl") is False


def test_a_listing_with_no_directory_within_the_limit_is_not_enough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gw = tree(project=False)
    for i in range(5):
        gw.add_file(f"/r/f{i}", "x")
    gw.add_dir("/r/zz", mode=0o700)  # sorts after the limit
    monkeypatch.setattr(rollup, "ENTRY_LIMIT", 3)
    assert absent(gw, "/r/proj/s.jsonl") is False


def test_a_dry_run_looks_every_path_up_once_and_then_answers_from_memory() -> None:
    class Counting(FakeGateway):
        lstats = 0

        def lstat(self, path: str | bytes | os.PathLike[str]) -> os.stat_result:
            self.lstats += 1
            return super().lstat(path)

    gw = Counting()
    gw.add_dir("/", uid=0, mode=0o755)
    gw.add_dir("/r", mode=0o700)
    gw.add_dir("/r/proj", mode=0o700)
    gw.add_file("/r/proj/here.jsonl", "x")
    presence = Presence(gw, ("/r",))
    paths = [b"/r/proj/here.jsonl", b"/r/proj/gone.jsonl"]
    presence.freeze(paths)
    seen = gw.lstats
    gw.add_file("/r/proj/gone.jsonl", "now it exists")  # changes nothing for a frozen answer
    gw.files.pop("/r/proj/here.jsonl")
    presence.refresh()
    assert presence.absent(paths[0]) is False and presence.absent(paths[1]) is True
    assert presence.absent(b"/r/proj/unknown.jsonl") is False  # never looked up: present
    assert gw.lstats == seen


def test_a_looked_up_root_is_looked_at_again_before_every_decision() -> None:
    gw = tree()
    presence = Presence(gw, ("/r",))
    presence.refresh()
    assert presence.absent(b"/r/proj/s.jsonl") is True
    gw.files.pop("/r/proj")  # the root is unmounted meanwhile
    presence.refresh()
    assert presence.absent(b"/r/proj/s.jsonl") is False
