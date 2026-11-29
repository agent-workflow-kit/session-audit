"""The senders of ``retro publish`` (issue #42, step 3): ``send_command`` with a fake command and
the real gateway, the exit mapping with scripted results, ``parse_ref``, ``send_file`` and
``resolve_file``. Processes started here are recorded by pid and killed by exactly that pid."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import signal
import stat
import sys
import threading
from pathlib import Path
from typing import Any, cast

import pytest

from session_audit import publishtarget as pt
from session_audit.gateway import CallResult, CallStatus, SystemGateway

from .fake_gateway import FakeGateway
from .procs import gone, wait_until_gone

FAKE = str(Path(__file__).resolve().parent / "fakebin" / "publish-command")
RETRO = "ra-k3v7q2xa"
PUB = "pb-m4rq7c2d"
PAYLOAD = b'{"x":"payload"}'


def real() -> SystemGateway:
    return SystemGateway(kill_grace=1.0)


def command_env(tmp_path: Path, mode: str = "ok", **more: str) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "FAKE_PUBLISH_MODE": mode,
        "FAKE_PUBLISH_RECORD": str(tmp_path / "record.json"),
        "FAKE_PUBLISH_PIDS": str(tmp_path / "pids"),
        "SESSION_AUDIT_PUBLICATION_ID": PUB,
        **more,
    }


def send(
    tmp_path: Path,
    mode: str = "ok",
    *,
    payload: bytes = PAYLOAD,
    timeout: float = 20,
    cancel: threading.Event | None = None,
    **more: str,
) -> pt.SendResult:
    return pt.send_command(
        real(),
        [sys.executable, FAKE, "--channel", "retros"],
        timeout=timeout,
        payload=payload,
        env=command_env(tmp_path, mode, **more),
        cancel=cancel,
    )


def recorded(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / "record.json").read_text())  # type: ignore[no-any-return]


def pids(tmp_path: Path) -> list[int]:
    return [int(p) for p in (tmp_path / "pids").read_text().split()]


def reap(numbers: list[int]) -> None:
    for number in numbers:
        if not gone(number):
            os.kill(number, signal.SIGKILL)  # an exact pid this test saw the command write


# --- the real command ----------------------------------------------------------------------------


def test_the_command_gets_the_exact_argv_stdin_cwd_umask_and_a_scrubbed_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INHERITED_SECRET", "s3cret")
    result = send(tmp_path)
    seen = recorded(tmp_path)
    assert result.state == "published" and result.ref == "https://chat.example.org/m/1"
    assert seen["argv"][1:] == ["--channel", "retros"]
    assert seen["stdin"] == PAYLOAD.decode()
    assert seen["cwd"] == "/" and seen["umask"] == 0o077 and seen["pgid_is_pid"] is True
    assert "INHERITED_SECRET" not in seen["env"] and "HOME" not in seen["env"]
    assert seen["env"]["SESSION_AUDIT_PUBLICATION_ID"] == PUB


def test_the_tools_own_umask_is_unchanged_by_the_send(tmp_path: Path) -> None:
    before = os.umask(0o022)
    try:
        send(tmp_path)
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(before)


def test_exit_zero_with_empty_stdout_is_published_without_a_ref(tmp_path: Path) -> None:
    result = send(tmp_path, "out:")
    assert result.state == "published" and result.ref is None and result.warnings == ()


@pytest.mark.parametrize(
    "stdout",
    ["not json", '{"ref": 5}', '{"ref": "has space"}', '{"ref": "a", "ref": "b"}', "[1]", "NaN",
     '{"ref": NaN}', '{"a":{"b":{"c":{"d":{"e":1}}}}}', '{"ref": "' + "a" * 513 + '"}',
     '{"ref": "x"} trailing'],
)  # fmt: skip
def test_hostile_stdout_keeps_it_published_with_the_ref_ignored(
    tmp_path: Path, stdout: str
) -> None:
    result = send(tmp_path, "out:" + stdout)
    assert result.state == "published" and result.ref is None
    assert result.warnings == ("publish_ref_ignored",)


def test_other_keys_are_ignored_and_a_valid_ref_is_kept(tmp_path: Path) -> None:
    result = send(tmp_path, 'out:{"other": [1, 2], "ref": "m/42?x=1#y"}')
    assert result.state == "published" and result.ref == "m/42?x=1#y" and result.warnings == ()


@pytest.mark.parametrize(
    ("mode", "state", "reason"),
    [
        ("exit:75", "failed", "not_sent"),
        ("exit:1", "unknown", "command_failed"),
        ("exit:2", "unknown", "command_failed"),
        ("signal", "unknown", "command_signaled"),
        ("flood", "unknown", "output_limit"),
    ],
)
def test_exit_mapping_with_a_real_process(
    tmp_path: Path, mode: str, state: str, reason: str
) -> None:
    result = send(tmp_path, mode)
    assert (result.state, result.reason, result.ref) == (state, reason, None)


def test_a_timeout_is_unknown_and_the_group_is_ended(tmp_path: Path) -> None:
    result = send(tmp_path, "sleep", timeout=1)
    assert (result.state, result.reason) == ("unknown", "command_timeout")
    assert wait_until_gone(pids(tmp_path)[0])


def test_a_cancelled_send_is_unknown_interrupted(tmp_path: Path) -> None:
    cancel = threading.Event()
    timer = threading.Timer(0.5, cancel.set)
    timer.start()
    try:
        result = send(tmp_path, "sleep", cancel=cancel)
    finally:
        timer.cancel()
    assert (result.state, result.reason) == ("unknown", "interrupted")


def test_a_member_left_in_the_group_is_ended_and_the_send_stays_published(tmp_path: Path) -> None:
    result = send(tmp_path, "child")
    numbers: list[int] = []
    try:
        numbers = pids(tmp_path)
        assert result.state == "published"
        assert result.notes and "1 process" in result.notes[0]
        assert wait_until_gone(numbers[1])
    finally:
        reap(numbers)


def test_exit_zero_without_reading_a_payload_larger_than_the_pipe_is_stdin_incomplete(
    tmp_path: Path,
) -> None:
    payload = b'{"x":"' + b"a" * 600_000 + b'"}'
    result = send(tmp_path, "noread", payload=payload)
    assert (result.state, result.reason) == ("unknown", "stdin_incomplete")


def test_a_command_that_closes_stdin_early_with_a_large_payload_is_stdin_incomplete(
    tmp_path: Path,
) -> None:
    payload = b'{"x":"' + b"a" * 600_000 + b'"}'
    result = send(tmp_path, "closed", payload=payload)
    assert (result.state, result.reason) == ("unknown", "stdin_incomplete")


def test_exit_75_without_reading_is_still_not_sent_and_exit_1_is_command_failed(
    tmp_path: Path,
) -> None:
    big = b'{"x":"' + b"a" * 600_000 + b'"}'
    assert send(tmp_path, "exit:75", payload=big).reason in ("not_sent",)
    assert send(tmp_path, "exit:1", payload=big).reason == "command_failed"


def test_a_missing_program_is_spawn_failed(tmp_path: Path) -> None:
    result = pt.send_command(
        real(),
        [str(tmp_path / "missing")],
        timeout=5,
        payload=PAYLOAD,
        env={"PATH": os.environ["PATH"]},
    )
    assert (result.state, result.reason) == ("failed", "spawn_failed")


def test_stderr_is_kept_for_the_caller_and_cut_to_4_kib(tmp_path: Path) -> None:
    code = "import sys; sys.stderr.write('e' * 100000); sys.exit(3)"
    result = pt.send_command(
        real(), [sys.executable, "-c", code], timeout=20, payload=PAYLOAD,
        env={"PATH": os.environ["PATH"]},
    )  # fmt: skip
    assert result.reason == "command_failed" and len(result.stderr) == pt.STDERR_SHOWN


def test_a_forged_argument_in_the_payload_never_reaches_argv(tmp_path: Path) -> None:
    send(tmp_path, payload=b'{"x":"; rm -rf / $(id) --flag"}')
    assert recorded(tmp_path)["argv"][1:] == ["--channel", "retros"]


# --- the mapping with scripted results (the fake gateway) ----------------------------------------


def scripted(result: CallResult) -> tuple[FakeGateway, pt.SendResult]:
    gateway = FakeGateway()
    gateway.on(["/opt/post"], result)
    sent = pt.send_command(gateway, ["/opt/post", "-x"], timeout=9, payload=PAYLOAD, env={"A": "b"})
    return gateway, sent


def test_the_call_is_made_with_the_fixed_arguments() -> None:
    gateway, _ = scripted(CallResult(CallStatus.EXITED, 0, stdout=""))
    (call,) = gateway.calls
    assert call["argv"] == ["/opt/post", "-x"] and call["stdin"] == PAYLOAD.decode()
    assert call["cwd"] == "/" and call["env"] == {"A": "b"} and call["reap_group"] is True
    assert call["umask"] == 0o077 and call["stdout_limit"] == 64 * 1024 and call["timeout"] == 9


@pytest.mark.parametrize(
    ("result", "state", "reason"),
    [
        (CallResult(CallStatus.EXITED, 0, stdin_complete=False), "unknown", "stdin_incomplete"),
        (CallResult(CallStatus.EXITED, 75, stdin_complete=False), "failed", "not_sent"),
        (CallResult(CallStatus.EXITED, 1, stdin_complete=False), "unknown", "command_failed"),
        (CallResult(CallStatus.EXITED, 127), "unknown", "command_failed"),
        (CallResult(CallStatus.TIMEOUT, stdin_complete=False), "unknown", "command_timeout"),
        (CallResult(CallStatus.SIGNALED, signal=9), "unknown", "command_signaled"),
        (CallResult(CallStatus.OUTPUT_LIMIT), "unknown", "output_limit"),
        (CallResult(CallStatus.SPAWN_FAILED), "failed", "spawn_failed"),
    ],
)
def test_every_status_maps_to_one_state(result: CallResult, state: str, reason: str) -> None:
    _, sent = scripted(result)
    assert (sent.state, sent.reason) == (state, reason)


def test_only_an_exit_zero_with_complete_stdin_is_published() -> None:
    _, sent = scripted(CallResult(CallStatus.EXITED, 0, stdout='{"ref":"r1"}'))
    assert (sent.state, sent.ref) == ("published", "r1")


# --- the files -----------------------------------------------------------------------------------


def fake_dir(path: str = "/notes") -> tuple[FakeGateway, Any]:
    gateway = FakeGateway()
    gateway.add_dir(path)
    return gateway, gateway.open_root(path)


def test_the_note_is_written_exactly_with_mode_0600_and_no_temp_left() -> None:
    gateway, handle = fake_dir()
    result = pt.send_file(gateway, handle, RETRO, PUB, b"# body\n")
    final = f"/notes/{RETRO}-{PUB}.md"
    assert result.state == "published" and result.reason is None
    assert gateway.files[final].data == b"# body\n"
    assert stat.S_IMODE(gateway.files[final].mode) == 0o600
    assert f"/notes/.{PUB}.tmp" not in gateway.files
    assert handle.synced == 1  # the directory is synced after the link


def test_an_existing_note_is_target_exists_and_is_never_replaced() -> None:
    gateway, handle = fake_dir()
    gateway.add_file(f"/notes/{RETRO}-{PUB}.md", b"mine")
    result = pt.send_file(gateway, handle, RETRO, PUB, b"new")
    assert (result.state, result.reason) == ("failed", "target_exists")
    assert gateway.files[f"/notes/{RETRO}-{PUB}.md"].data == b"mine"
    assert f"/notes/.{PUB}.tmp" not in gateway.files


@pytest.mark.parametrize("code", [errno.EPERM, errno.ENOTSUP, errno.ENOSYS, errno.EXDEV])
def test_a_refused_link_is_link_unsupported_with_no_rename_fallback(code: int) -> None:
    gateway, handle = fake_dir()
    gateway.link_errors = [code]
    result = pt.send_file(gateway, handle, RETRO, PUB, b"x")
    assert (result.state, result.reason) == ("failed", "link_unsupported")
    assert not [p for p in gateway.files if p.startswith("/notes/")]


def test_another_link_error_with_a_matching_final_note_is_published() -> None:
    gateway, handle = fake_dir()
    gateway.link_errors = [errno.EIO]
    gateway.add_file(f"/notes/{RETRO}-{PUB}.md", b"same")
    assert pt.send_file(gateway, handle, RETRO, PUB, b"same").state == "published"


@pytest.mark.parametrize("content", [b"other", b"samesame"])
def test_another_link_error_with_a_different_final_note_is_write_failed(content: bytes) -> None:
    gateway, handle = fake_dir()
    gateway.link_errors = [errno.EIO]
    gateway.add_file(f"/notes/{RETRO}-{PUB}.md", content)
    result = pt.send_file(gateway, handle, RETRO, PUB, b"same")
    assert (result.state, result.reason) == ("failed", "write_failed")
    assert gateway.files[f"/notes/{RETRO}-{PUB}.md"].data == content


def test_another_link_error_with_a_final_note_of_another_user_is_write_failed() -> None:
    gateway, handle = fake_dir()
    gateway.link_errors = [errno.EIO]
    gateway.add_file(f"/notes/{RETRO}-{PUB}.md", b"same", uid=0)
    assert pt.send_file(gateway, handle, RETRO, PUB, b"same").reason == "write_failed"


def test_a_failed_unlink_after_the_link_stays_published_with_a_note() -> None:
    gateway, handle = fake_dir()
    gateway.unlink_errors = [errno.EACCES]
    result = pt.send_file(gateway, handle, RETRO, PUB, b"x")
    assert result.state == "published" and result.notes


def test_a_leftover_temp_name_is_not_ours_and_is_left_alone() -> None:
    gateway, handle = fake_dir()
    gateway.add_file(f"/notes/.{PUB}.tmp", b"planted")
    result = pt.send_file(gateway, handle, RETRO, PUB, b"x")
    assert (result.state, result.reason) == ("failed", "write_failed")
    assert gateway.files[f"/notes/.{PUB}.tmp"].data == b"planted"


def test_a_symlink_planted_at_the_temp_name_is_never_followed(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep")
    notes = tmp_path / "notes"
    notes.mkdir()
    os.symlink(victim, notes / f".{PUB}.tmp")
    gateway = real()
    handle = gateway.open_root(str(notes))
    try:
        result = pt.send_file(gateway, handle, RETRO, PUB, b"overwrite")
    finally:
        handle.close()
    assert (result.state, result.reason) == ("failed", "write_failed")
    assert victim.read_text() == "keep" and (notes / f".{PUB}.tmp").is_symlink()


def test_the_real_note_has_mode_0600_whatever_the_umask(tmp_path: Path) -> None:
    notes = tmp_path / "notes"
    notes.mkdir()
    gateway = real()
    handle = gateway.open_root(str(notes))
    before = os.umask(0)
    try:
        result = pt.send_file(gateway, handle, RETRO, PUB, "ünï\n".encode())
    finally:
        os.umask(before)
        handle.close()
    final = notes / f"{RETRO}-{PUB}.md"
    assert result.state == "published" and final.read_bytes() == "ünï\n".encode()
    assert stat.S_IMODE(final.stat().st_mode) == 0o600 and final.stat().st_nlink == 1
    assert [p.name for p in notes.iterdir()] == [final.name]


def test_a_directory_renamed_after_it_was_opened_still_gets_the_note(tmp_path: Path) -> None:
    notes = tmp_path / "notes"
    notes.mkdir()
    gateway = real()
    handle = gateway.open_root(str(notes))
    moved = tmp_path / "elsewhere"
    notes.rename(moved)
    (tmp_path / "notes").mkdir()  # a lookalike where the path points now
    try:
        result = pt.send_file(gateway, handle, RETRO, PUB, b"x")
    finally:
        handle.close()
    assert result.state == "published"
    assert (moved / f"{RETRO}-{PUB}.md").exists()
    assert not list((tmp_path / "notes").iterdir())


class ShortWriter:
    """Accepts at most 3 bytes per write, then fails after ``fail_after`` writes when set."""

    def __init__(self, inner: Any, fail_after: int | None = None) -> None:
        self._inner, self._fail_after, self.writes = inner, fail_after, 0

    def write(self, data: Any) -> int:
        self.writes += 1
        if self._fail_after is not None and self.writes > self._fail_after:
            raise OSError(errno.ENOSPC, "no space")
        return self._inner.write(bytes(data[:3]))  # type: ignore[no-any-return]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class Shortening:
    def __init__(self, inner: Any, fail_after: int | None) -> None:
        self._inner, self._fail_after = inner, fail_after

    def create_exclusive(self, name: bytes, mode: int) -> Any:
        return ShortWriter(self._inner.create_exclusive(name, mode), self._fail_after)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def test_partial_writes_are_looped_until_the_whole_payload_is_written() -> None:
    gateway, handle = fake_dir()
    result = pt.send_file(gateway, cast(Any, Shortening(handle, None)), RETRO, PUB, b"0123456789")
    assert result.state == "published"
    assert gateway.files[f"/notes/{RETRO}-{PUB}.md"].data == b"0123456789"


def test_a_write_failure_is_write_failed_and_the_temp_is_removed() -> None:
    gateway, handle = fake_dir()
    result = pt.send_file(gateway, cast(Any, Shortening(handle, 1)), RETRO, PUB, b"0123456789")
    assert (result.state, result.reason) == ("failed", "write_failed")
    assert not [p for p in gateway.files if p.startswith("/notes/")]


def test_a_writer_that_writes_nothing_is_write_failed() -> None:
    class Stuck(ShortWriter):
        def write(self, data: Any) -> int:
            return 0

    class Handle(Shortening):
        def create_exclusive(self, name: bytes, mode: int) -> Any:
            return Stuck(self._inner.create_exclusive(name, mode))

    gateway, handle = fake_dir()
    assert (
        pt.send_file(gateway, cast(Any, Handle(handle, None)), RETRO, PUB, b"abc").reason
        == "write_failed"
    )
    assert not [p for p in gateway.files if p.startswith("/notes/")]


def test_a_failed_create_is_write_failed_for_a_hostile_id() -> None:
    gateway, handle = fake_dir()
    with pytest.raises(ValueError):
        pt.send_file(gateway, handle, "ra-../../x", PUB, b"x")
    with pytest.raises(ValueError):
        pt.send_file(gateway, handle, RETRO, "pb-../../x", b"x")


class Crashed(BaseException):
    """What a signal does to the sender: a ``BaseException`` out of the middle of a write."""


def real_notes(tmp_path: Path) -> tuple[Path, SystemGateway, Any]:
    notes = tmp_path / "notes"
    notes.mkdir()
    gateway = real()
    return notes, gateway, gateway.open_root(str(notes))


class Dying(Shortening):
    """A directory whose created file raises ``Crashed`` on its first write."""

    def create_exclusive(self, name: bytes, mode: int) -> Any:
        inner = self._inner.create_exclusive(name, mode)

        class Writer:
            def write(self, data: Any) -> int:
                raise Crashed

            def __getattr__(self, attr: str) -> Any:
                return getattr(inner, attr)

        return Writer()


def test_a_signal_during_the_write_removes_the_temp_note_it_created(tmp_path: Path) -> None:
    notes, gateway, handle = real_notes(tmp_path)
    try:
        with pytest.raises(Crashed):
            pt.send_file(gateway, cast(Any, Dying(handle, None)), RETRO, PUB, b"secret payload")
    finally:
        handle.close()
    assert list(notes.iterdir()) == []


def test_a_signal_during_the_sync_removes_the_temp_note(tmp_path: Path) -> None:
    class Syncing(SystemGateway):
        def fsync_file(self, handle: Any) -> None:
            raise Crashed

    notes = tmp_path / "notes"
    notes.mkdir()
    gateway = Syncing(kill_grace=1.0)
    handle = gateway.open_root(str(notes))
    try:
        with pytest.raises(Crashed):
            pt.send_file(gateway, handle, RETRO, PUB, b"secret payload")
    finally:
        handle.close()
    assert list(notes.iterdir()) == []


def test_a_signal_during_the_link_removes_the_temp_note(tmp_path: Path) -> None:
    class Linking(Shortening):
        def link(self, src: bytes, dst: bytes) -> None:
            raise Crashed

    notes, gateway, handle = real_notes(tmp_path)
    try:
        with pytest.raises(Crashed):
            pt.send_file(gateway, cast(Any, Linking(handle, None)), RETRO, PUB, b"secret payload")
    finally:
        handle.close()
    assert list(notes.iterdir()) == []


def test_a_signal_after_the_link_keeps_the_note(tmp_path: Path) -> None:
    class Syncing(Shortening):
        def fsync(self) -> None:
            raise Crashed

    notes, gateway, handle = real_notes(tmp_path)
    try:
        with pytest.raises(Crashed):
            pt.send_file(gateway, cast(Any, Syncing(handle, None)), RETRO, PUB, b"payload")
    finally:
        handle.close()
    assert [p.name for p in notes.iterdir()] == [f"{RETRO}-{PUB}.md"]
    assert (notes / f"{RETRO}-{PUB}.md").read_bytes() == b"payload"


def test_a_signal_never_removes_a_temp_name_it_did_not_create(tmp_path: Path) -> None:
    notes, gateway, handle = real_notes(tmp_path)
    planted = notes / f".{PUB}.tmp"
    planted.write_text("planted")
    try:
        result = pt.send_file(gateway, cast(Any, Dying(handle, None)), RETRO, PUB, b"payload")
    finally:
        handle.close()
    assert (result.state, result.reason) == ("failed", "write_failed")
    assert planted.read_text() == "planted"


def test_a_regular_file_at_the_temp_name_is_write_failed_and_unchanged(tmp_path: Path) -> None:
    notes, gateway, handle = real_notes(tmp_path)
    planted = notes / f".{PUB}.tmp"
    planted.write_text("planted")
    try:
        result = pt.send_file(gateway, handle, RETRO, PUB, b"overwrite")
    finally:
        handle.close()
    assert (result.state, result.reason) == ("failed", "write_failed")
    assert planted.read_text() == "planted" and [p.name for p in notes.iterdir()] == [planted.name]


# --- resolving a dead file row -------------------------------------------------------------------


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_a_matching_note_resolves_published_and_the_stale_temp_is_unlinked() -> None:
    gateway, handle = fake_dir()
    gateway.add_file(f"/notes/{RETRO}-{PUB}.md", b"body")
    gateway.add_file(f"/notes/.{PUB}.tmp", b"body")
    found = pt.resolve_file(gateway, handle, RETRO, PUB, sha(b"body"), 4)
    assert found == ("published", None, True)
    assert f"/notes/.{PUB}.tmp" not in gateway.files


def test_no_note_resolves_failed_runner_lost() -> None:
    gateway, handle = fake_dir()
    assert pt.resolve_file(gateway, handle, RETRO, PUB, sha(b"body"), 4) == (
        "failed",
        "runner_lost",
        True,
    )


@pytest.mark.parametrize("content", [b"other", b"bod", b"bodyy"])
def test_a_different_note_resolves_unknown(content: bytes) -> None:
    gateway, handle = fake_dir()
    gateway.add_file(f"/notes/{RETRO}-{PUB}.md", content)
    assert pt.resolve_file(gateway, handle, RETRO, PUB, sha(b"body"), 4)[:2] == (
        "unknown",
        "runner_lost",
    )


def test_a_note_of_another_user_or_a_symlink_resolves_unknown() -> None:
    gateway, handle = fake_dir()
    gateway.add_file(f"/notes/{RETRO}-{PUB}.md", b"body", uid=0)
    assert pt.resolve_file(gateway, handle, RETRO, PUB, sha(b"body"), 4)[0] == "unknown"
    gateway2, handle2 = fake_dir()
    gateway2.add_file("/elsewhere", b"body")
    gateway2.add_symlink(f"/notes/{RETRO}-{PUB}.md", "/elsewhere")
    assert pt.resolve_file(gateway2, handle2, RETRO, PUB, sha(b"body"), 4)[0] == "unknown"


def test_a_failed_unlink_of_the_stale_temp_is_reported() -> None:
    gateway, handle = fake_dir()
    gateway.add_file(f"/notes/.{PUB}.tmp", b"x")
    gateway.unlink_errors = [errno.EACCES]
    assert pt.resolve_file(gateway, handle, RETRO, PUB, sha(b"body"), 4)[2] is False
