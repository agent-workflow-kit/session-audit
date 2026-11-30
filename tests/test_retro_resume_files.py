"""The run files check of ``retro resume`` (#44, PR 2; Retro resume, Run files): every line of the
check gives its documented reason, whether the files were damaged, swapped for links, made
inconsistent with their anchors or written by another release. The files come from a real first
attempt; each test damages one thing and calls ``check_run_files`` (R9 and R13)."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import signal
import socket
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from session_audit import redact, retroartifact, retroresume
from session_audit.fencing import LIMITS
from session_audit.retrofiles import FilesError

from .fake_claude_session import FakeClaudeSession
from .ingesthelp import Corpus
from .resumehelp import (
    MARKER,
    context_of,
    digest_dir,
    fake_cs,
    first_attempt,
    freeze_resume,
    reanchor,
    resume,
    retro_row,
    set_row,
)
from .retrohelp import RetroGateway
from .test_retro_launch import error_of, rows


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> RetroGateway:
    gateway = RetroGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    return gateway


@pytest.fixture
def corpus(_private_environment: Path) -> Corpus:
    return Corpus(_private_environment)


@pytest.fixture
def cs(gw: RetroGateway, tmp_path: Path) -> FakeClaudeSession:
    return fake_cs(gw, tmp_path)


class Stored:
    """A failed retro whose files are on disk, and the check applied to them."""

    def __init__(
        self,
        corpus: Corpus,
        gw: RetroGateway,
        cs: FakeClaudeSession,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self.corpus, self.gw, self.cs, self.capsys, self.tmp = corpus, gw, cs, capsys, tmp_path
        self.monkeypatch = monkeypatch
        freeze_resume(monkeypatch, tmp_path)
        self.id = first_attempt(capsys, gw, corpus, cs, tmp_path)
        self.dir = digest_dir(corpus.home, self.id)
        self.state = str(self.dir.parent.parent)

    def facts(self) -> retroresume.RowFacts:
        row = retro_row(self.corpus.home, self.id)
        return retroresume.RowFacts(
            self.id,
            row["key"],
            row["skill"],
            row["model"],
            row["mode"],
            row["run_token"],
            row["digest_sha256"],
            row["context_sha256"],
        )

    def check(self, marker: str | None = MARKER) -> retroresume.StoredRun:
        return retroresume.check_run_files(self.gw, self.state, self.facts(), marker=marker)

    def refused(self, reason: str, marker: str | None = MARKER) -> None:
        with pytest.raises(retroresume.RunFilesError) as raised:
            self.check(marker)
        assert raised.value.reason == reason

    def manifest(self) -> dict[str, Any]:
        return json.loads((self.dir / "manifest.json").read_text("ascii"))  # type: ignore[no-any-return]

    def rewrite_manifest(self, change: Callable[[dict[str, Any]], object]) -> None:
        """A manifest changed by ``change`` whose hashes are made consistent in the context and
        the row, so only its content can fail."""
        manifest = self.manifest()
        change(manifest)
        data = (json.dumps(manifest, separators=(",", ":")) + "\n").encode("ascii")
        (self.dir / "manifest.json").write_bytes(data)
        context = context_of(self.corpus.home, self.id)
        context["manifest_bytes"] = len(data)
        context["manifest_sha256"] = hashlib.sha256(data).hexdigest()
        reanchor(self.corpus.home, self.id, context)

    def rewrite_context(self, change: Callable[[dict[str, Any]], object]) -> None:
        context = context_of(self.corpus.home, self.id)
        change(context)
        reanchor(self.corpus.home, self.id, context)


@pytest.fixture
def stored(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Stored:
    return Stored(corpus, gw, cs, capsys, tmp_path, monkeypatch)


def test_untouched_files_pass_and_give_the_stored_values(stored: Stored) -> None:
    found = stored.check()
    row = retro_row(stored.corpus.home, stored.id)
    assert found.run_token == row["run_token"] and found.digest_sha256 == row["digest_sha256"]
    assert found.digest_bytes == (stored.dir / "digest.md").stat().st_size
    assert found.manifest["retro_id"] == stored.id
    assert found.digest_path == str(stored.dir / "digest.md")
    assert found.metrics and found.sections


# --- absent ------------------------------------------------------------------------------------


def test_a_missing_directory_is_digest_missing(stored: Stored) -> None:
    shutil.rmtree(stored.dir)
    stored.refused("digest_missing")


def test_a_missing_digests_parent_is_digest_missing(stored: Stored) -> None:
    shutil.rmtree(stored.dir.parent)
    stored.refused("digest_missing")


@pytest.mark.parametrize("name", ["context.json", "digest.md", "manifest.json"])
def test_each_missing_file_is_digest_missing(stored: Stored, name: str) -> None:
    (stored.dir / name).unlink()
    stored.refused("digest_missing")


@pytest.mark.parametrize("column", ["context_sha256", "run_token", "digest_sha256"])
def test_a_null_anchor_column_is_digest_missing(stored: Stored, column: str) -> None:
    set_row(stored.corpus.home, stored.id, **{column: None})
    stored.refused("digest_missing")


def test_a_missing_file_is_reported_before_a_damaged_one(stored: Stored) -> None:
    (stored.dir / "digest.md").write_bytes(b"x")
    (stored.dir / "manifest.json").unlink()
    stored.refused("digest_missing")


# --- not what was written ----------------------------------------------------------------------


def test_a_symlinked_retro_directory_is_digest_mismatch(stored: Stored) -> None:
    moved = stored.dir.with_name("moved")
    stored.dir.rename(moved)
    stored.dir.symlink_to(moved)
    stored.refused("digest_mismatch")


def test_a_symlinked_digests_directory_is_digest_mismatch(stored: Stored) -> None:
    parent = stored.dir.parent
    moved = parent.with_name("digests-moved")
    parent.rename(moved)
    parent.symlink_to(moved)
    stored.refused("digest_mismatch")


@pytest.mark.parametrize("name", ["context.json", "digest.md", "manifest.json"])
def test_a_symlinked_file_is_digest_mismatch(stored: Stored, name: str) -> None:
    path = stored.dir / name
    copy = stored.dir.parent / f"{name}.copy"
    copy.write_bytes(path.read_bytes())
    copy.chmod(0o600)
    path.unlink()
    path.symlink_to(copy)
    stored.refused("digest_mismatch")


@pytest.mark.parametrize("name", ["context.json", "digest.md", "manifest.json"])
def test_a_file_with_two_links_is_digest_mismatch(stored: Stored, name: str) -> None:
    os.link(stored.dir / name, stored.dir / f"{name}.second")
    stored.refused("digest_mismatch")


@pytest.mark.parametrize("name", ["context.json", "digest.md", "manifest.json"])
@pytest.mark.parametrize("mode", [0o644, 0o660, 0o400, 0o700])
def test_a_file_with_the_wrong_mode_is_digest_mismatch(
    stored: Stored, name: str, mode: int
) -> None:
    (stored.dir / name).chmod(mode)
    stored.refused("digest_mismatch")


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o500])
def test_a_retro_directory_with_the_wrong_mode_is_digest_mismatch(
    stored: Stored, mode: int
) -> None:
    stored.dir.chmod(mode)
    try:
        stored.refused("digest_mismatch")
    finally:
        stored.dir.chmod(0o700)


def test_a_digests_directory_with_the_wrong_mode_is_digest_mismatch(stored: Stored) -> None:
    stored.dir.parent.chmod(0o755)
    stored.refused("digest_mismatch")


def test_a_file_of_another_owner_is_digest_mismatch(stored: Stored) -> None:
    stored.monkeypatch.setattr(stored.gw, "uid", lambda: os.getuid() + 1)
    stored.refused("digest_mismatch")


def test_a_fifo_in_place_of_a_file_is_digest_mismatch(stored: Stored) -> None:
    path = stored.dir / "digest.md"
    path.unlink()
    os.mkfifo(path, 0o600)
    stored.refused("digest_mismatch")


def test_a_directory_in_place_of_a_file_is_digest_mismatch(stored: Stored) -> None:
    path = stored.dir / "digest.md"
    path.unlink()
    path.mkdir(mode=0o700)
    stored.refused("digest_mismatch")


_AS_ROOT = os.geteuid() == 0


@pytest.mark.skipif(_AS_ROOT, reason="root opens any file")
@pytest.mark.parametrize("name", ["context.json", "digest.md", "manifest.json"])
@pytest.mark.parametrize("mode", [0o000, 0o200])
def test_an_unreadable_file_is_digest_mismatch(stored: Stored, name: str, mode: int) -> None:
    (stored.dir / name).chmod(mode)
    stored.refused("digest_mismatch")


@pytest.mark.skipif(_AS_ROOT, reason="root opens any directory")
def test_an_unopenable_retro_directory_is_digest_mismatch(stored: Stored) -> None:
    stored.dir.chmod(0o000)
    try:
        stored.refused("digest_mismatch")
    finally:
        stored.dir.chmod(0o700)


def test_a_unix_socket_in_place_of_a_file_is_digest_mismatch(stored: Stored) -> None:
    path = stored.dir / "digest.md"
    path.unlink()
    stored.monkeypatch.chdir(stored.dir)  # a socket path is limited to about 100 bytes
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.bind("digest.md")
        stored.refused("digest_mismatch")
    finally:
        sock.close()


@pytest.mark.parametrize("code", [errno.ENXIO, errno.ENODEV, errno.EACCES, errno.EPERM])
def test_an_open_error_of_a_refusal_errno_is_digest_mismatch(stored: Stored, code: int) -> None:
    assert retroresume._classify(OSError(code, "x")).reason == "digest_mismatch"


def test_another_errno_of_an_open_is_an_io_error(stored: Stored) -> None:
    with pytest.raises(FilesError):
        retroresume._classify(OSError(errno.EIO, "x"))


class _Uid:
    """A ``uid`` that is wrong for one asker only: the n-th directory check (0 is the digests
    directory, 1 the retro's) or the file checks."""

    def __init__(self, kind: str, nth: int = 0) -> None:
        self.kind, self.nth, self.dirs = kind, nth, 0

    def __call__(self) -> int:
        asker = sys._getframe(1).f_code.co_name
        wrong = False
        if asker == "_private_dir":
            wrong = self.kind == "dir" and self.dirs == self.nth
            self.dirs += 1
        elif asker == "_open_file":
            wrong = self.kind == "file"
        return os.geteuid() + 1 if wrong else os.geteuid()


@pytest.mark.parametrize(
    ("kind", "nth"), [("dir", 0), ("dir", 1), ("file", 0)], ids=["digests-dir", "retro-dir", "file"]
)
def test_a_directory_or_file_of_another_owner_is_digest_mismatch_at_each_level(
    stored: Stored, kind: str, nth: int
) -> None:
    stored.monkeypatch.setattr(stored.gw, "uid", _Uid(kind, nth))
    stored.refused("digest_mismatch")


def test_a_fifo_where_an_empty_digest_belongs_is_digest_mismatch_without_blocking(
    stored: Stored,
) -> None:
    """Every other check passes for an empty file (the FIFO has size 0 and no writer), so only
    the regular-file check can tell it from a file."""
    empty = hashlib.sha256(b"").hexdigest()

    def context_change(context: dict[str, Any]) -> None:
        context["digest_bytes"], context["digest_sha256"] = 0, empty

    stored.rewrite_context(context_change)
    set_row(stored.corpus.home, stored.id, digest_sha256=empty)
    stored.rewrite_manifest(lambda manifest: manifest.__setitem__("digest_sha256", empty))
    path = stored.dir / "digest.md"
    path.write_bytes(b"")
    path.chmod(0o600)
    assert stored.check().digest_bytes == 0  # the same shape with a regular file passes
    path.unlink()
    os.mkfifo(path, 0o600)
    signal.alarm(20)
    try:
        stored.refused("digest_mismatch")
    finally:
        signal.alarm(0)


# --- the context -------------------------------------------------------------------------------


def test_a_context_changed_without_the_row_is_digest_mismatch(stored: Stored) -> None:
    path = stored.dir / "context.json"
    path.write_bytes(path.read_bytes().replace(b'"v":1', b'"v":2'))
    stored.refused("digest_mismatch")


def test_an_oversize_context_is_digest_mismatch_without_reading_it_all(stored: Stored) -> None:
    path = stored.dir / "context.json"
    data = b"x" * (retroresume.CONTEXT_LIMIT + 1)
    path.write_bytes(data)
    set_row(stored.corpus.home, stored.id, context_sha256=hashlib.sha256(data).hexdigest())
    stored.refused("digest_mismatch")


@pytest.mark.parametrize(
    "text",
    [
        b'{"v":1,"v":1}\n',
        b"[]\n",
        b"null\n",
        b"\xff\xfe\n",
        b'{"v":NaN}\n',
        b"{" * 40 + b"}" * 40 + b"\n",
        b"",
    ],
    ids=["duplicate-key", "array", "null", "bad-utf8", "nan", "deep", "empty"],
)
def test_a_context_that_is_not_strict_json_is_digest_mismatch(stored: Stored, text: bytes) -> None:
    (stored.dir / "context.json").write_bytes(text)
    set_row(stored.corpus.home, stored.id, context_sha256=hashlib.sha256(text).hexdigest())
    stored.refused("digest_mismatch")


def test_a_context_with_an_extra_or_missing_key_is_digest_mismatch(stored: Stored) -> None:
    stored.rewrite_context(lambda c: c.update(extra=1))
    stored.refused("digest_mismatch")
    stored.rewrite_context(lambda c: (c.pop("extra"), c.pop("skipped")))
    stored.refused("digest_mismatch")


@pytest.mark.parametrize(
    "change",
    [
        lambda c: c.update(retro_id="ra-aaaaaaaa"),
        lambda c: c.update(digest_sha256="0" * 64),
        lambda c: c.update(v=True),
        lambda c: c.update(v=2),
        lambda c: c.update(digest_bytes=-1),
        lambda c: c.update(digest_bytes="5"),
        lambda c: c.update(digest_bytes=True),
        lambda c: c.update(manifest_sha256="G" * 64),
        lambda c: c.update(marker_sha256="short"),
        lambda c: c.update(sections=[]),
        lambda c: c.update(sections=[{"ref": "s1"}]),
        lambda c: c.update(sections=[{"ref": "s0", "session_id": "x", "sha256": "0" * 64}]),
        lambda c: c.update(skipped=[{"session_id": "x", "reason": "live"}]),
        lambda c: c.update(skipped="no"),
        lambda c: c.update(metrics={"s1.tool_calls": -1}),
        lambda c: c.update(metrics={"s1.tool_calls": True}),
        lambda c: c.update(metrics={"bad name": 1}),
        lambda c: c.update(metrics=[]),
    ],
    ids=lambda f: "",
)
def test_a_context_that_breaks_its_closed_shape_is_digest_mismatch(
    stored: Stored, change: Callable[[dict[str, Any]], object]
) -> None:
    stored.rewrite_context(lambda c: change(c))
    stored.refused("digest_mismatch")


def test_a_context_of_another_digest_format_is_format_changed(stored: Stored) -> None:
    stored.monkeypatch.setattr(redact, "DIGEST_FORMAT", redact.DIGEST_FORMAT + 1)
    stored.refused("format_changed")


# --- digest.md ---------------------------------------------------------------------------------


def test_a_changed_digest_byte_is_digest_mismatch(stored: Stored) -> None:
    path = stored.dir / "digest.md"
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 1
    path.write_bytes(bytes(data))
    stored.refused("digest_mismatch")


@pytest.mark.parametrize("change", ["append", "truncate"])
def test_a_changed_digest_size_is_digest_mismatch(stored: Stored, change: str) -> None:
    path = stored.dir / "digest.md"
    data = path.read_bytes()
    path.write_bytes(data + b"\n" if change == "append" else data[:-1])
    stored.refused("digest_mismatch")


# --- manifest.json -----------------------------------------------------------------------------


@pytest.mark.parametrize("change", ["append", "truncate"])
def test_a_changed_manifest_size_is_digest_mismatch(stored: Stored, change: str) -> None:
    path = stored.dir / "manifest.json"
    data = path.read_bytes()
    path.write_bytes(data + b" " if change == "append" else data[:-1])
    stored.refused("digest_mismatch")


@pytest.mark.parametrize(
    "change",
    [
        lambda m: m.update(run_token="X" * 24),
        lambda m: m.update(retro_id="ra-aaaaaaaa"),
        lambda m: m.update(digest_sha256="0" * 64),
        lambda m: m["sessions"][0].update(ref="s2"),
        lambda m: m["sessions"].pop(),
        lambda m: m["sessions"][0].update(csession_id="nope"),
        lambda m: m["sessions"][0].update(items=["s2.i001"]),
        lambda m: m["sessions"][0].update(items=["s1.i001", "s1.i001"]),
        lambda m: m["sessions"][0].update(extra=1),
        lambda m: m.update(extra=1),
        lambda m: m.pop("limits"),
        lambda m: m.update(coverage={}),
        lambda m: m.pop("digest_format"),
        lambda m: m.update(digest_format=redact.DIGEST_FORMAT + 1),
        lambda m: m.update(digest_format=True),
    ],
    ids=lambda f: "",
)
def test_a_manifest_that_does_not_match_the_row_or_its_shape_is_digest_mismatch(
    stored: Stored, change: Callable[[dict[str, Any]], object]
) -> None:
    stored.rewrite_manifest(lambda m: change(m))
    stored.refused("digest_mismatch")


def test_a_manifest_that_is_not_strict_json_is_digest_mismatch(stored: Stored) -> None:
    data = b'{"retro_id":"a","retro_id":"b"}\n'
    (stored.dir / "manifest.json").write_bytes(data)
    stored.rewrite_context(
        lambda c: c.update(
            manifest_bytes=len(data), manifest_sha256=hashlib.sha256(data).hexdigest()
        )
    )
    stored.refused("digest_mismatch")


@pytest.mark.parametrize(
    "change",
    [
        lambda m: m["limits"].update(max_findings=49),
        lambda m: m["limits"]["text_limits"].update(summary=1999),
        lambda m: m.update(limits="no"),
        lambda m: m.update(finding_categories=["went_well"]),
        lambda m: m.update(target_classes=["skill"]),
        lambda m: m.pop("item_kinds"),
        lambda m: m.update(item_kinds=["prompt"]),
        lambda m: m.update(item_kinds=list(reversed(m["item_kinds"]))),
    ],
    ids=lambda f: "",
)
def test_a_manifest_of_another_release_is_format_changed(
    stored: Stored, change: Callable[[dict[str, Any]], object]
) -> None:
    stored.rewrite_manifest(lambda m: change(m))
    stored.refused("format_changed")


def test_the_limits_the_stored_manifest_must_equal_are_this_releases(stored: Stored) -> None:
    assert stored.manifest()["limits"] == LIMITS


# --- the key and the marker --------------------------------------------------------------------


def test_a_key_that_the_sections_do_not_give_is_digest_mismatch(stored: Stored) -> None:
    set_row(stored.corpus.home, stored.id, key="0" * 64)
    stored.refused("digest_mismatch")


@pytest.mark.parametrize(
    "change",
    [
        lambda row: {"skill": "other:skill"},
        lambda row: {"model": "another-model"},
    ],
    ids=["skill", "model"],
)
def test_a_changed_skill_or_model_of_the_row_is_digest_mismatch(
    stored: Stored, change: Callable[[Any], dict[str, Any]]
) -> None:
    set_row(stored.corpus.home, stored.id, **change(None))
    stored.refused("digest_mismatch")


def test_a_changed_mode_of_the_row_is_digest_mismatch(stored: Stored) -> None:
    set_row(stored.corpus.home, stored.id, mode="interactive")
    stored.refused("digest_mismatch")


def test_a_changed_bundled_marker_is_skill_changed(stored: Stored) -> None:
    stored.monkeypatch.setattr(retroartifact, "bundled_marker", lambda _gw, _dir: "other-marker")
    # the expected marker is computed by the caller: the check compares its hash
    stored.refused("skill_changed", marker="other-marker")


def test_no_marker_expected_when_none_was_stored_passes_and_a_new_one_is_skill_changed(
    stored: Stored,
) -> None:
    stored.rewrite_context(lambda c: c.update(marker_sha256=None))
    stored.refused("skill_changed", marker=MARKER)
    assert stored.check(marker=None)  # null equals null: a custom skill with no marker


def test_an_unreadable_bundled_marker_is_the_empty_marker_and_changes_the_skill(
    stored: Stored,
) -> None:
    stored.refused("skill_changed", marker="")


# --- the command: the same reasons as exit 20 envelopes, and I/O errors as exit 12 -------------


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        (lambda s: shutil.rmtree(s.dir), "digest_missing"),
        (lambda s: (s.dir / "digest.md").write_bytes(b"x"), "digest_mismatch"),
        (lambda s: s.monkeypatch.setattr(redact, "DIGEST_FORMAT", 99), "format_changed"),
        (
            lambda s: s.monkeypatch.setattr(
                retroartifact, "bundled_marker", lambda _g, _d: "zz" * 9
            ),
            "skill_changed",
        ),
    ],
    ids=["missing", "mismatch", "format", "skill"],
)
def test_the_command_reports_each_reason_as_exit_20_with_the_retro_id_and_stores_nothing(
    stored: Stored, damage: Callable[[Stored], object], reason: str
) -> None:
    damage(stored)
    before = (rows(stored.corpus.home), rows(stored.corpus.home, "retro_resume_starts"))
    calls = len(stored.cs.calls())
    envelope = error_of(resume(stored.capsys, stored.gw, stored.id), 20, reason)
    assert envelope["code"] == "refused" and envelope["details"]["retro_id"] == stored.id
    assert [tuple(r) for r in rows(stored.corpus.home)] == [tuple(r) for r in before[0]]
    assert rows(stored.corpus.home, "retro_attempts") == []
    assert [c["key"] for c in stored.cs.calls()[calls:]] == ["--version"]


def test_an_io_error_reading_the_run_files_is_exit_12_store_unwritable(stored: Stored) -> None:
    def broken(*_a: Any, **_k: Any) -> Any:
        raise FilesError("a stored run file cannot be read")

    stored.monkeypatch.setattr(retroresume, "check_run_files", broken)
    envelope = error_of(resume(stored.capsys, stored.gw, stored.id), 12, "store_unwritable")
    assert envelope["details"]["retro_id"] == stored.id


def test_a_retro_stored_before_the_release_that_added_resume_is_digest_missing(
    stored: Stored,
) -> None:
    """No ``context.json`` and a null ``context_sha256``: the shape of a migration 800 row."""
    (stored.dir / "context.json").unlink()
    set_row(stored.corpus.home, stored.id, context_sha256=None)
    error_of(resume(stored.capsys, stored.gw, stored.id), 20, "digest_missing")


def test_a_context_changed_in_a_valid_way_without_the_row_is_digest_mismatch(
    stored: Stored,
) -> None:
    """Only the row's ``context_sha256`` anchor tells this context from the one that was stored."""
    path = stored.dir / "context.json"
    old = path.read_bytes()
    new = old.replace(b'"s1.output_tokens":10', b'"s1.output_tokens":11')
    assert new != old
    path.write_bytes(new)
    stored.refused("digest_mismatch")


def test_a_manifest_changed_by_one_byte_in_a_valid_way_is_digest_mismatch(stored: Stored) -> None:
    """Valid JSON of the right shape and size: only the context's ``manifest_sha256`` fails."""
    path = stored.dir / "manifest.json"
    old = path.read_bytes()
    new = old.replace(b'"s1.i002"', b'"s1.i009"')
    assert new != old and len(new) == len(old)
    path.write_bytes(new)
    stored.refused("digest_mismatch")
