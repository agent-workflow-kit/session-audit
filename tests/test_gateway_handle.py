"""``Gateway.spawn`` and its handle, and the signal dispositions of every child (issue #28)."""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from session_audit.gateway import CallStatus, SystemGateway

from .procs import gone, wait_until_gone

TERMINAL = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
STATUS = "/proc/self/status"
DISPOSITIONS = (
    "import re\n"
    f"text = open({STATUS!r}).read()\n"
    "ignored = int(re.search(r'SigIgn:\\s*([0-9a-f]+)', text).group(1), 16)\n"
    "print(ignored)\n"
)


def gateway() -> SystemGateway:
    return SystemGateway(kill_grace=1.0)


def python(code: str) -> list[str]:
    return [sys.executable, "-c", code]


@pytest.fixture
def ignoring() -> Iterator[None]:
    """The three terminal signals and SIGPIPE ignored in this process, as under ``nohup``."""
    saved = {s: signal.signal(s, signal.SIG_IGN) for s in (*TERMINAL, signal.SIGPIPE)}
    try:
        yield
    finally:
        for sig, old in saved.items():
            signal.signal(sig, old)


# --- the handle -----------------------------------------------------------------------------------


def test_a_finished_child_has_its_exit_and_output() -> None:
    with gateway().spawn(
        python("import sys; print('out'); sys.stderr.write('err'); sys.exit(3)"), timeout=30
    ) as h:
        assert h.pid is not None
        assert h.wait(30) is True
        result = h.result()
    assert (result.status, result.returncode) == (CallStatus.EXITED, 3)
    assert (result.stdout, result.stderr) == ("out\n", "err")


def test_wait_returns_false_while_the_child_runs_and_true_after_a_signal(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    code = f"import time; open({str(ready)!r}, 'w').close(); time.sleep(60)"
    with gateway().spawn(python(code), timeout=60) as h:
        assert h.wait(0.2) is False
        pid = h.pid
        assert pid is not None
        end = time.monotonic() + 30
        while not ready.exists() and time.monotonic() < end:
            time.sleep(0.01)  # the interpreter is up: SIGTERM then ends it by default action
        assert h.signal(signal.SIGTERM) is True
        assert h.wait(30) is True
        result = h.result()
    assert (result.status, result.signal) == (CallStatus.SIGNALED, signal.SIGTERM)
    assert wait_until_gone(pid)


def test_signal_refuses_once_the_child_is_reaped() -> None:
    with gateway().spawn(python("pass"), timeout=30) as h:
        assert h.wait(30) is True
        assert h.signal(signal.SIGTERM) is False  # reaped: the pid is not ours any more
        assert h.signal(0) is False
        assert h.result().ok


def test_signal_goes_to_the_child_alone_not_its_group(tmp_path: Path) -> None:
    grandchild = tmp_path / "grandchild.pid"
    code = (
        "import os, subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        # write-then-rename: the pid file never exists half written
        f"open({str(grandchild)!r} + '.tmp', 'w').write(str(p.pid))\n"
        f"os.replace({str(grandchild)!r} + '.tmp', {str(grandchild)!r})\n"
        "time.sleep(60)\n"
    )
    with gateway().spawn(python(code), timeout=60) as h:
        end = time.monotonic() + 30
        while not grandchild.exists() and time.monotonic() < end:
            h.wait(0.05)
        assert grandchild.exists(), "the child never published the grandchild pid"
        member = int(grandchild.read_text())
        time.sleep(0.2)  # the leader is in its sleep: SIGTERM ends it
        assert h.signal(signal.SIGTERM) is True
        assert h.wait(30) is True
        assert not gone(member)  # the group member was not signaled
        h.end_group(1.0)  # the leader is reaped, a member lives: its group is ended
        assert wait_until_gone(member)


def test_end_group_after_everything_is_gone_signals_nothing() -> None:
    with gateway().spawn(python("pass"), timeout=30) as h:
        assert h.wait(30) is True
        h.end_group(0.5)  # no member left: returns without touching the (reusable) group id


def test_the_deadline_ends_the_group_and_reports_timeout() -> None:
    started = time.monotonic()
    with gateway().spawn(python("import time; time.sleep(60)"), timeout=0.3) as h:
        pid = h.pid
        assert h.wait(30) is True
        result = h.result()
    assert result.status is CallStatus.TIMEOUT
    assert time.monotonic() - started < 20
    assert pid is not None and wait_until_gone(pid)


def test_output_past_the_cap_ends_the_call() -> None:
    with gateway().spawn(
        python("import sys\nwhile True:\n    sys.stdout.write('x' * 65536)"),
        timeout=60,
        stdout_limit=1000,
    ) as h:
        pid = h.pid
        assert h.wait(30) is True
        assert h.result().status is CallStatus.OUTPUT_LIMIT
    assert pid is not None and wait_until_gone(pid)


def test_the_pipes_are_served_while_waiting_so_a_chatty_child_finishes() -> None:
    code = "import sys; sys.stdout.write('y' * 400000); sys.stderr.write('z' * 300000)"
    with gateway().spawn(python(code), timeout=60, stdout_limit=1024 * 1024) as h:
        assert h.wait(30) is True
        result = h.result()
    assert result.ok and len(result.stdout) == 400000 and len(result.stderr) == 300000


def test_stdin_reaches_the_child() -> None:
    with gateway().spawn(
        python("import sys; print(sys.stdin.read().upper())"), timeout=30, stdin="abc" * 100000
    ) as h:
        assert h.wait(30) is True
        assert h.result().stdout.strip() == "ABC" * 100000


def test_close_ends_a_running_child_and_its_group(tmp_path: Path) -> None:
    h = gateway().spawn(python("import time; time.sleep(60)"), timeout=60)
    pid = h.pid
    assert pid is not None and h.wait(0.1) is False
    h.close()
    assert wait_until_gone(pid)
    h.close()  # idempotent
    assert h.result().status is CallStatus.TIMEOUT


def test_abandon_leaves_the_child_alone() -> None:
    h = gateway().spawn(python("import time; time.sleep(60)"), timeout=60)
    pid = h.pid
    assert pid is not None
    try:
        h.abandon()
        assert not gone(pid)  # still ours to end: the test does it by the recorded pid
    finally:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)


def test_a_program_that_cannot_start_is_a_finished_handle() -> None:
    h = gateway().spawn(["/nonexistent/program-for-tests"], timeout=5)
    assert h.pid is None and h.wait(0) is True and h.signal(signal.SIGTERM) is False
    assert h.result().status is CallStatus.SPAWN_FAILED
    h.close()


def test_run_accepts_a_cancel_event() -> None:
    cancel = threading.Event()
    timer = threading.Timer(0.3, cancel.set)
    timer.start()
    try:
        result = gateway().run(python("import time; time.sleep(60)"), timeout=60, cancel=cancel)
    finally:
        timer.cancel()
    assert result.status is CallStatus.TIMEOUT


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
def test_spawn_checks_its_arguments_like_run(bad: float) -> None:
    with pytest.raises(ValueError):
        gateway().spawn(["true"], timeout=30, kill_grace=bad)
    with pytest.raises(ValueError):
        gateway().spawn(["true"], timeout=bad)
    with pytest.raises(ValueError):
        gateway().spawn(["true\0"], timeout=30)


# --- dispositions ---------------------------------------------------------------------------------


def bits(*signals: signal.Signals) -> int:
    mask = 0
    for sig in signals:
        mask |= 1 << (int(sig) - 1)
    return mask


@pytest.mark.usefixtures("ignoring")
def test_a_child_does_not_inherit_ignored_terminal_signals_from_run() -> None:
    result = gateway().run(python(DISPOSITIONS), timeout=30)
    assert result.ok, result.stderr
    assert int(result.stdout) & bits(*TERMINAL) == 0


@pytest.mark.usefixtures("ignoring")
def test_a_child_gets_sigpipe_back_too() -> None:
    """The interpreter of a Python child ignores SIGPIPE itself, so a shell reads the mask."""
    result = gateway().run(["/bin/sh", "-c", f"grep SigIgn {STATUS}"], timeout=30)
    mask = int(result.stdout.split()[1], 16)
    assert mask & bits(*TERMINAL, signal.SIGPIPE) == 0


@pytest.mark.usefixtures("ignoring")
def test_a_child_does_not_inherit_ignored_terminal_signals_from_spawn() -> None:
    with gateway().spawn(python(DISPOSITIONS), timeout=30) as h:
        assert h.wait(30)
        result = h.result()
    assert result.ok, result.stderr
    assert int(result.stdout) & bits(*TERMINAL) == 0


@pytest.mark.usefixtures("ignoring")
def test_a_hook_does_not_inherit_ignored_terminal_signals(tmp_path: Path) -> None:
    script = tmp_path / "dispositions.py"
    script.write_text(DISPOSITIONS, encoding="utf-8")
    result = gateway().run_hook(f"{sys.executable} {script}", timeout=30, stdin="", env_extra={})
    assert result.ok, result.stderr
    assert int(result.stdout) & bits(*TERMINAL) == 0


@pytest.mark.usefixtures("ignoring")
def test_the_control_a_plain_popen_would_inherit_them() -> None:
    import subprocess

    out = subprocess.run(  # noqa: S603 - the test's own interpreter
        python(DISPOSITIONS), capture_output=True, text=True, check=True
    ).stdout
    assert int(out) & bits(*TERMINAL) == bits(*TERMINAL)  # the test can fail


def _capture_popen(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    import subprocess

    calls: list[dict[str, object]] = []
    real = subprocess.Popen

    def spy(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        calls.append({"args": args, **kwargs})
        return real(*args, **kwargs)  # type: ignore[call-overload, no-any-return]

    monkeypatch.setattr(subprocess, "Popen", spy)
    return calls


@pytest.mark.parametrize("ignored", [False, True])
def test_no_child_is_started_with_a_preexec_function(
    monkeypatch: pytest.MonkeyPatch, ignored: bool
) -> None:
    """No ``preexec_fn`` (unsafe next to the lease renewal thread), ignored signals or not."""
    calls = _capture_popen(monkeypatch)
    saved = {s: signal.signal(s, signal.SIG_IGN if ignored else signal.SIG_DFL) for s in TERMINAL}
    try:
        assert gateway().run(python("print(1)"), timeout=30).ok
        with gateway().spawn(python("print(2)"), timeout=30) as h:
            assert h.wait(30)
    finally:
        for sig, old in saved.items():
            signal.signal(sig, old)
    assert len(calls) == 2
    assert all(call.get("preexec_fn") is None for call in calls)


@pytest.mark.usefixtures("ignoring")
def test_a_missing_program_is_a_spawn_failure_through_the_launcher() -> None:
    result = gateway().run(["/nonexistent/session-audit-probe"], timeout=30, stdin="x")
    assert result.status is CallStatus.SPAWN_FAILED
    assert "FileNotFoundError" in (result.detail or "")
    assert "/nonexistent/session-audit-probe" in (result.detail or "")


@pytest.mark.usefixtures("ignoring")
def test_the_launcher_keeps_the_pid_group_stdin_and_umask(tmp_path: Path) -> None:
    code = "import os, sys; print(os.getpid() == os.getpgrp(), oct(os.umask(0)), sys.stdin.read())"
    result = gateway().run(python(code), timeout=30, stdin="in", umask=0o077)
    assert result.ok, result.stderr
    assert result.stdout == "True 0o77 in\n"


def test_an_output_over_the_cap_that_arrives_with_the_exit_is_an_output_limit() -> None:
    with gateway().spawn(python("print('x' * 200)"), timeout=30, stdout_limit=50) as h:
        popen = h._popen  # type: ignore[attr-defined]
        assert popen is not None
        popen.wait(30)  # the child is gone with its output still unread
        selector = h._selector  # type: ignore[attr-defined]
        selector.select = lambda step: []  # the loop never drains: only the final drain reads
        assert h.wait(30) is True
        result = h.result()
    assert result.status is CallStatus.OUTPUT_LIMIT


# --- the launcher's protocol ----------------------------------------------------------------------


def _plain_env(env: dict[str, str] | None) -> dict[str, str]:
    import subprocess

    out = subprocess.run(  # noqa: S603 - fixed program
        ["/usr/bin/env"], env=env, capture_output=True, text=True, check=True
    ).stdout
    return dict(line.split("=", 1) for line in out.splitlines())


@pytest.mark.usefixtures("ignoring")
def test_an_empty_program_name_is_a_spawn_failure_not_a_traceback() -> None:
    result = gateway().run([""], timeout=30)
    assert result.status is CallStatus.SPAWN_FAILED


@pytest.mark.usefixtures("ignoring")
@pytest.mark.parametrize("interpreter", ["/bin/true", "/bin/false"])
def test_a_launcher_that_dies_before_the_exec_is_a_spawn_failure(
    monkeypatch: pytest.MonkeyPatch, interpreter: str
) -> None:
    monkeypatch.setattr(sys, "executable", interpreter)
    result = gateway().run(["sh", "-c", "exit 0"], timeout=30)
    assert result.status is CallStatus.SPAWN_FAILED
    assert "launcher" in (result.detail or "")


@pytest.mark.usefixtures("ignoring")
def test_a_missing_bare_name_is_reported_as_given_not_as_a_path_candidate() -> None:
    result = gateway().run(["session-audit-no-such-program"], timeout=30)
    assert result.status is CallStatus.SPAWN_FAILED
    assert "'session-audit-no-such-program'" in (result.detail or "")


@pytest.mark.usefixtures("ignoring")
def test_a_bare_name_is_found_on_the_parent_path() -> None:
    assert gateway().run(["sh", "-c", "exit 0"], timeout=30).ok


@pytest.mark.usefixtures("ignoring")
def test_a_bare_name_is_searched_on_the_path_of_the_given_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "sa-probe"
    script.write_text("#!/bin/sh\necho found\n", encoding="utf-8")
    script.chmod(0o755)
    result = gateway().run(["sa-probe"], timeout=30, env={"PATH": _guarded_path(tmp_path)})
    assert result.ok, result.detail
    assert result.stdout == "found\n"
    monkeypatch.setenv("PATH", _guarded_path(tmp_path, os.environ["PATH"]))
    missing = gateway().run(["sa-probe"], timeout=30, env={"PATH": _guarded_path()})
    assert missing.status is CallStatus.SPAWN_FAILED  # like a plain Popen: the env's PATH wins


def _guarded_path(*more: Path | str) -> str:
    """A ``PATH`` that starts with the test tripwire directory, which the process guard of the
    test suite demands of any env given to an interpreter (the launcher is one)."""
    tripwire = os.environ["PATH"].split(os.pathsep)[0]
    return os.pathsep.join([tripwire, *map(str, more)])


@pytest.mark.usefixtures("ignoring")
@pytest.mark.parametrize(
    "extra",
    [
        {},
        {"LANG": "C"},
        {"LC_CTYPE": "C.UTF-8"},
        {"LANG": "C", "LC_CTYPE": "C.UTF-8"},
        {"LC_ALL": "C"},
    ],
)
def test_the_launcher_does_not_change_the_environment_of_the_child(extra: dict[str, str]) -> None:
    env = {"PATH": _guarded_path(), **extra}
    result = gateway().run(["/usr/bin/env"], timeout=30, env=env)
    assert result.ok, result.detail
    seen = dict(line.split("=", 1) for line in result.stdout.splitlines())
    assert seen == _plain_env(env)


@pytest.mark.usefixtures("ignoring")
@pytest.mark.parametrize("ctype", ["xx_XX.UTF-8", "C.UTF-8", "-x"])
def test_the_launcher_hands_the_child_the_original_lc_ctype(ctype: str) -> None:
    """A value the locale cannot use is rewritten by the coercion of the launcher interpreter
    (PEP 538); the child must still see exactly what was given."""
    env = {"PATH": _guarded_path(), "LC_CTYPE": ctype}
    result = gateway().run(["/usr/bin/env"], timeout=30, env=env)
    assert result.ok, result.detail
    seen = dict(line.split("=", 1) for line in result.stdout.splitlines())
    assert seen == _plain_env(env)
    assert seen["LC_CTYPE"] == ctype


@pytest.mark.usefixtures("ignoring")
def test_the_inherited_environment_is_unchanged_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LC_CTYPE", raising=False)
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.setenv("LANG", "C")
    result = gateway().run(["/usr/bin/env"], timeout=30)
    assert result.ok, result.detail
    seen = dict(line.split("=", 1) for line in result.stdout.splitlines())
    assert seen == _plain_env(None)
    assert "LC_CTYPE" not in seen


@pytest.mark.usefixtures("ignoring")
def test_the_child_keeps_no_descriptor_of_the_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    """A leaked error pipe would keep the parent waiting: a short deadline makes it an error."""
    from session_audit import gateway as module

    monkeypatch.setattr(module, "_LAUNCHER_TIMEOUT", 20.0)
    code = (
        "import os\n"
        "def target(n):\n"
        "    try:\n"
        "        return os.readlink(f'/proc/self/fd/{n}')\n"
        "    except OSError:\n"
        "        return None\n"
        "print([(n, target(n)) for n in sorted(int(n) for n in os.listdir('/proc/self/fd'))])\n"
    )
    result = gateway().run(python(code), timeout=30)
    assert result.ok, result.detail
    fds = eval(result.stdout)  # noqa: S307 - a list of pairs printed by the child above
    assert [n for n, _ in fds[:3]] == [0, 1, 2]
    # Some interpreter builds keep a startup descriptor on the hugepage setting; it is not
    # the launcher's pipe. The listing's own descriptor has no target (None).
    leaked = [
        (n, t)
        for n, t in fds[3:]
        if t is not None and not t.startswith("/sys/kernel/mm/transparent_hugepage/")
    ]
    assert leaked == []


def test_the_parent_gives_up_on_a_launcher_that_never_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import errno

    from session_audit import gateway as module

    monkeypatch.setattr(module, "_LAUNCHER_TIMEOUT", 0.5)
    monkeypatch.setattr(module, "_LAUNCHER", "import time\ntime.sleep(60)\n")
    saved = {s: signal.signal(s, signal.SIG_IGN) for s in TERMINAL}
    try:
        with pytest.raises(OSError, match="in time") as info:
            module._popen(["sh", "-c", "exit 0"], False, None, None, None)
    finally:
        for sig, old in saved.items():
            signal.signal(sig, old)
    assert info.value.errno == errno.ETIMEDOUT
    assert info.value.filename == "sh"


def test_a_failed_launcher_start_names_the_program_not_the_interpreter() -> None:
    from session_audit import gateway as module

    saved = {s: signal.signal(s, signal.SIG_IGN) for s in TERMINAL}
    try:
        with pytest.raises(OSError) as info:
            module._popen(["prog", "x" * 400_000], False, None, None, None)  # E2BIG
    finally:
        for sig, old in saved.items():
            signal.signal(sig, old)
    assert info.value.filename == "prog"


STDIO_CLOSED = """
import json, os, signal, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
from session_audit.gateway import SystemGateway
out = sys.argv[1]
for fd in (0, 1, 2):
    os.close(fd)
gw = SystemGateway(kill_grace=1.0)
missing = gw.run(["/nonexistent/session-audit-probe"], timeout=30)
good = gw.run(["sh", "-c", "echo hi; echo err >&2"], timeout=30)
data = json.dumps(
    [missing.status.name, missing.detail, good.status.name, good.stdout, good.stderr]
)
fd = os.open(out, os.O_WRONLY | os.O_CREAT)
os.write(fd, data.encode())
"""


def test_a_launcher_pipe_never_lands_on_a_closed_standard_descriptor(tmp_path: Path) -> None:
    import json
    import subprocess

    out = tmp_path / "result.json"
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    done = subprocess.run(  # noqa: S603 - the test's own interpreter
        [sys.executable, "-c", STDIO_CLOSED, str(out)],
        env=env,
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    status, detail, good, stdout, stderr = json.loads(out.read_text(encoding="utf-8"))
    assert status == "SPAWN_FAILED"
    assert "FileNotFoundError" in detail
    assert (good, stdout, stderr) == ("EXITED", "hi\n", "err\n")


@pytest.mark.usefixtures("ignoring")
def test_the_launcher_report_is_read_with_descriptors_above_the_select_limit() -> None:
    """``select()`` rejects descriptors of 1024 and up; the launcher's pipe can be that high."""
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = 1400
    if hard != resource.RLIM_INFINITY and hard < wanted:
        pytest.skip(f"hard RLIMIT_NOFILE {hard} is below the {wanted} the test needs")
    if soft != resource.RLIM_INFINITY and soft < wanted:
        resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
    opened: list[int] = []
    try:
        while len(opened) < 1100:
            opened.append(os.open(os.devnull, os.O_RDONLY))
        result = gateway().run(["sh", "-c", "exit 0"], timeout=30)
    finally:
        for fd in opened:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert result.ok, result.detail


def test_an_unexpected_error_reading_the_report_kills_and_reaps_the_launcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    from session_audit import gateway as module

    pids: list[int] = []
    real = subprocess.Popen

    def spy(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        popen = real(*args, **kwargs)  # type: ignore[call-overload]
        pids.append(popen.pid)
        return popen  # type: ignore[no-any-return]

    def broken(read_fd: int, popen: object) -> bytes:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(subprocess, "Popen", spy)
    monkeypatch.setattr(module, "_LAUNCHER", "import time\ntime.sleep(60)\n")
    monkeypatch.setattr(module, "_read_launcher", broken)
    before = len(os.listdir("/dev/fd"))
    saved = {s: signal.signal(s, signal.SIG_IGN) for s in TERMINAL}
    try:
        with pytest.raises(RuntimeError, match="unexpected"):
            module._popen(["sh", "-c", "exit 0"], True, None, None, None)
    finally:
        for sig, old in saved.items():
            signal.signal(sig, old)
    assert len(pids) == 1
    with pytest.raises(ChildProcessError):  # already waited for: no zombie left
        os.waitpid(pids[0], os.WNOHANG)
    assert len(os.listdir("/dev/fd")) == before
