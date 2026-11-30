"""What ``retro publish`` needs from the gateway (issue #42): ``run(reap_group=...)`` and the
``stdin_complete`` flag of its result, the new ``DirHandle`` methods (``create_exclusive``,
``link``, ``fsync``) and ``Gateway.fsync_file``; both implementations (real and fake)."""

from __future__ import annotations

import errno
import os
import signal
import stat
import sys
from pathlib import Path

import pytest

from session_audit.gateway import CallResult, CallStatus, DirHandle, SystemGateway

from .fake_gateway import FakeGateway
from .procs import gone, wait_until_gone

PY = sys.executable


def real() -> SystemGateway:
    return SystemGateway(kill_grace=1.0)


def python(code: str) -> list[str]:
    return [PY, "-c", code]


# --- run(reap_group=...) --------------------------------------------------------------------------

GRANDCHILD = "import subprocess,sys;p=subprocess.Popen(['sleep','60']);print(p.pid, flush=True)"


def test_a_group_member_left_behind_is_ended_with_reap_group(tmp_path: Path) -> None:
    result = real().run(python(GRANDCHILD), timeout=20, reap_group=True)
    grandchild = int(result.stdout.split()[0])
    try:
        assert result.ok
        assert wait_until_gone(grandchild), "the member outlived the call"
    finally:
        if not gone(grandchild):
            os.kill(grandchild, signal.SIGKILL)


def test_a_group_member_is_left_alone_without_reap_group() -> None:
    result = real().run(python(GRANDCHILD), timeout=20)
    grandchild = int(result.stdout.split()[0])
    try:
        assert result.ok
        assert not gone(grandchild)  # the default of run is unchanged
    finally:
        os.kill(grandchild, signal.SIGKILL)


def test_reap_group_keeps_the_exit_status_and_output() -> None:
    result = real().run(python("print('x'); raise SystemExit(75)"), timeout=20, reap_group=True)
    assert result.exit_is(75) and result.stdout == "x\n"


def test_reap_group_still_fails_an_output_flood_as_a_failed_call() -> None:
    code = "import sys; sys.stdout.write('y' * 300000)"
    result = real().run(python(code), timeout=20, reap_group=True, stdout_limit=1000)
    assert result.status is CallStatus.OUTPUT_LIMIT and not result.exited


# --- stdin_complete -------------------------------------------------------------------------------


def test_a_command_that_reads_all_of_stdin_completes_it() -> None:
    code = "import sys; sys.stdin.read()"
    assert real().run(python(code), timeout=20, stdin="x" * 300_000).stdin_complete is True


def test_a_call_without_stdin_is_complete() -> None:
    assert real().run(python("pass"), timeout=20).stdin_complete is True


def test_an_empty_stdin_is_complete() -> None:
    assert real().run(python("pass"), timeout=20, stdin="").stdin_complete is True


def test_a_command_that_closes_stdin_early_leaves_it_incomplete() -> None:
    code = "import os; os.close(0); import time; time.sleep(0.5)"
    result = real().run(python(code), timeout=20, stdin="x" * 1_000_000)
    assert result.ok and result.stdin_complete is False  # a broken pipe is not "all written"


def test_a_command_that_exits_before_reading_a_large_stdin_leaves_it_incomplete() -> None:
    result = real().run(python("pass"), timeout=20, stdin="x" * 1_000_000)
    assert result.ok and result.stdin_complete is False


def test_a_small_stdin_that_fits_the_pipe_is_complete_even_when_unread() -> None:
    # The tool cannot see inside the command: what the kernel accepted counts as written.
    assert real().run(python("pass"), timeout=20, stdin="hello").stdin_complete is True


def test_the_failure_statuses_report_what_was_written() -> None:
    code = "import time; time.sleep(30)"
    result = real().run(python(code), timeout=1, stdin="x" * 1_000_000)
    assert result.status is CallStatus.TIMEOUT and result.stdin_complete is False


def test_the_default_of_a_scripted_result_is_complete() -> None:
    assert CallResult(CallStatus.EXITED, 0).stdin_complete is True


def test_a_spawned_handle_reports_stdin_too() -> None:
    with real().spawn(python("pass"), timeout=20, stdin="x" * 1_000_000) as handle:
        assert handle.wait(20)
        assert handle.result().stdin_complete is False


# --- the fake -------------------------------------------------------------------------------------


def test_the_fake_records_env_cancel_and_reap_group_and_can_script_incomplete_stdin() -> None:
    gw = FakeGateway()
    gw.on(["cmd"], CallResult(CallStatus.EXITED, 0, stdin_complete=False))
    result = gw.run(["cmd", "a"], timeout=5, stdin="p", env={"A": "1"}, reap_group=True)
    assert result.stdin_complete is False
    call = gw.calls[0]
    assert call["env"] == {"A": "1"} and call["reap_group"] is True and call["cancel"] is None
    gw.on(["other"], CallResult(CallStatus.EXITED, 0))
    gw.run(["other"], timeout=5)
    assert gw.calls[1]["reap_group"] is False and gw.calls[1]["env"] is None


# --- DirHandle: create_exclusive, link, fsync ---------------------------------------------------


@pytest.fixture(params=["real", "fake"])
def rig(request: pytest.FixtureRequest, tmp_path: Path):  # type: ignore[no-untyped-def]
    """A directory handle, a way to list names and a way to read a file's bytes and mode."""
    if request.param == "real":
        directory = tmp_path / "notes"
        directory.mkdir()
        handle = real().open_root(str(directory))

        def names() -> set[str]:
            return set(os.listdir(directory))

        def read(name: str) -> tuple[bytes, int, int]:
            info = os.lstat(directory / name)
            return (directory / name).read_bytes(), stat.S_IMODE(info.st_mode), info.st_nlink

        def plant_symlink(name: str, target: str) -> None:
            os.symlink(target, directory / name)

        yield handle, names, read, plant_symlink, real()
    else:
        gw = FakeGateway()
        gw.add_dir("/notes")
        handle = gw.open_root("/notes")

        def names() -> set[str]:
            return {os.path.basename(p) for p in gw.files if os.path.dirname(p) == "/notes"}

        def read(name: str) -> tuple[bytes, int, int]:
            entry = gw.files[f"/notes/{name}"]
            return entry.data, entry.mode, entry.nlink

        def plant_symlink(name: str, target: str) -> None:
            gw.add_symlink(f"/notes/{name}", target)

        yield handle, names, read, plant_symlink, gw


def write(gateway: object, handle: DirHandle, name: bytes, data: bytes, mode: int = 0o600) -> None:
    file = handle.create_exclusive(name, mode)
    try:
        file.write(data)
        gateway.fsync_file(file)  # type: ignore[attr-defined]
    finally:
        file.close()


def test_create_exclusive_writes_a_file_with_the_mode_whatever_the_umask(rig) -> None:  # type: ignore[no-untyped-def]
    handle, names, read, _, gateway = rig
    old = os.umask(0o077)
    try:
        write(gateway, handle, b".pb-aaaaaaaa.tmp", b"payload", 0o640)
    finally:
        os.umask(old)
    assert names() == {".pb-aaaaaaaa.tmp"}
    assert read(".pb-aaaaaaaa.tmp") == (b"payload", 0o640, 1)
    old = os.umask(0)
    try:
        write(gateway, handle, b"other", b"x", 0o600)
    finally:
        os.umask(old)
    assert read("other")[1] == 0o600


def test_create_exclusive_never_replaces_an_existing_name(rig) -> None:  # type: ignore[no-untyped-def]
    handle, _, read, _, gateway = rig
    write(gateway, handle, b"note", b"first")
    with pytest.raises(FileExistsError):
        handle.create_exclusive(b"note", 0o600)
    assert read("note")[0] == b"first"


def test_create_exclusive_refuses_a_planted_symlink(rig, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    handle, names, _, plant_symlink, _ = rig
    secret = tmp_path / "secret"
    secret.write_text("keep")
    plant_symlink("note", str(secret))
    with pytest.raises(FileExistsError):  # O_EXCL: a symlink is an existing name, never followed
        handle.create_exclusive(b"note", 0o600)
    assert secret.read_text() == "keep"


@pytest.mark.parametrize("name", [b"", b"a/b", b".", b".."])
def test_create_exclusive_takes_one_path_component(rig, name: bytes) -> None:  # type: ignore[no-untyped-def]
    handle = rig[0]
    with pytest.raises((ValueError, OSError)):
        handle.create_exclusive(name, 0o600)


def test_link_adds_a_second_name_and_never_replaces(rig) -> None:  # type: ignore[no-untyped-def]
    handle, names, read, _, gateway = rig
    write(gateway, handle, b".tmp", b"body")
    handle.link(b".tmp", b"final.md")
    assert names() == {".tmp", "final.md"}
    assert read("final.md") == (b"body", 0o600, 2)
    handle.unlink(b".tmp")
    assert read("final.md")[2] == 1
    write(gateway, handle, b".tmp", b"other")
    with pytest.raises(FileExistsError):
        handle.link(b".tmp", b"final.md")
    assert read("final.md")[0] == b"body"


def test_link_of_a_missing_source_is_not_found(rig) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(FileNotFoundError):
        rig[0].link(b"missing", b"final.md")


def test_link_never_follows_a_symlink_source(rig, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    handle, _, _, plant_symlink, _ = rig
    target = tmp_path / "elsewhere"
    target.write_text("x")
    plant_symlink("src", str(target))
    handle.link(b"src", b"final.md")  # a second name for the symlink itself, not for its target
    assert target.stat().st_nlink == 1


@pytest.mark.parametrize("name", [b"", b"a/b", b".", b".."])
def test_link_takes_one_path_component_for_both_names(rig, name: bytes) -> None:  # type: ignore[no-untyped-def]
    handle, _, _, _, gateway = rig
    write(gateway, handle, b"src", b"x")
    with pytest.raises((ValueError, OSError)):
        handle.link(b"src", name)
    with pytest.raises((ValueError, OSError)):
        handle.link(name, b"dst")


def test_fsync_of_the_directory_succeeds(rig) -> None:  # type: ignore[no-untyped-def]
    rig[0].fsync()


def test_create_exclusive_refuses_a_nul_name(rig) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError):
        rig[0].create_exclusive(b"a\0b", 0o600)
    assert rig[1]() == set()


def test_create_exclusive_refuses_a_name_over_255_bytes(rig) -> None:  # type: ignore[no-untyped-def]
    handle, names, _, _, _ = rig
    with pytest.raises(OSError) as raised:
        handle.create_exclusive(b"n" * 256, 0o600)
    assert raised.value.errno == errno.ENAMETOOLONG
    assert names() == set()
    handle.create_exclusive(b"n" * 255, 0o600).close()  # 255 is the limit


def test_link_refuses_a_directory_source(rig) -> None:  # type: ignore[no-untyped-def]
    handle, names, _, _, _ = rig
    # a sub-directory made through the real or the fake tree
    if isinstance(rig[4], FakeGateway):
        rig[4].add_dir("/notes/sub")
    else:
        os.mkdir(os.fsdecode(handle.path) + "/sub")
    with pytest.raises(OSError) as raised:
        handle.link(b"sub", b"alias")
    assert raised.value.errno == errno.EPERM
    assert "alias" not in names()


CLOSED_OPERATIONS = {
    "entries": lambda h: h.entries(10),
    "lstat": lambda h: h.lstat(b"x"),
    "open_dir": lambda h: h.open_dir(b"x"),
    "open_file": lambda h: h.open_file(b"x"),
    "stat": lambda h: h.stat(),
    "unlink": lambda h: h.unlink(b"x"),
    "rmdir": lambda h: h.rmdir(b"x"),
    "create_exclusive": lambda h: h.create_exclusive(b"x", 0o600),
    "link": lambda h: h.link(b"x", b"y"),
    "fsync": lambda h: h.fsync(),
}


@pytest.mark.parametrize("operation", sorted(CLOSED_OPERATIONS))
def test_every_operation_on_a_closed_handle_is_ebadf(rig, operation: str) -> None:  # type: ignore[no-untyped-def]
    handle, names, _, _, _ = rig
    handle.close()
    with pytest.raises(OSError) as raised:
        CLOSED_OPERATIONS[operation](handle)
    assert raised.value.errno == errno.EBADF
    assert names() == set()


def test_close_twice_is_harmless(rig) -> None:  # type: ignore[no-untyped-def]
    rig[0].close()
    rig[0].close()


def test_the_handle_works_through_a_descriptor_walk_from_root(tmp_path: Path) -> None:
    gateway = real()
    root = gateway.open_root("/")
    handle = root
    try:
        for part in str(tmp_path).strip("/").encode().split(b"/"):
            handle = handle.open_dir(part)
        write(gateway, handle, b"note.md", b"walked")
        assert (tmp_path / "note.md").read_bytes() == b"walked"
    finally:
        handle.close()


# --- umask and reaped (the sending step) ----------------------------------------------------------


def test_the_child_gets_the_umask_asked_for_and_the_parent_keeps_its_own() -> None:
    before = os.umask(0o022)
    try:
        code = "import os; m = os.umask(0); print(oct(m))"
        result = real().run(python(code), timeout=20, umask=0o077)
        assert result.stdout.strip() == "0o77"
        assert os.umask(0o022) == 0o022
    finally:
        os.umask(before)


def test_reaped_counts_the_members_left_behind() -> None:
    result = real().run(python(GRANDCHILD), timeout=20, reap_group=True)
    grandchild = int(result.stdout.split()[0])
    try:
        assert result.reaped == 1
    finally:
        if not gone(grandchild):
            os.kill(grandchild, signal.SIGKILL)


def test_reaped_is_zero_for_a_clean_exit_and_without_reap_group() -> None:
    assert real().run(python("pass"), timeout=20, reap_group=True).reaped == 0
    assert real().run(python("pass"), timeout=20).reaped == 0


def test_a_call_with_a_cancel_event_already_set_never_spawns_the_command(tmp_path: Path) -> None:
    import threading

    sentinel = tmp_path / "sentinel"
    script = tmp_path / "touch.sh"
    script.write_text(f"#!/bin/sh\n: > '{sentinel}'\ncat > /dev/null\n", encoding="ascii")
    script.chmod(0o700)
    cancel = threading.Event()
    cancel.set()
    result = real().run([str(script)], timeout=20, stdin="payload", cancel=cancel)
    assert not sentinel.exists()
    assert result.status is CallStatus.TIMEOUT
