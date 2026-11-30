"""``browse`` on a real pseudo-terminal (#41, PR 3): the frame is drawn, ``q`` exits 0, SIGTERM
exits 143, SIGHUP exits 129, and a closed master (a hangup) leaves the exit at 129; each time the
terminal's attributes are what they were and the alternate screen is left. Each test is bounded at
15 s. The child runs in a fresh interpreter (``python -I -m session_audit browse``) with a private
HOME and ``TEXTUAL*`` variables set, so it also shows that the toolkit never saw them (no file is
written). The child's pid is recorded at launch and only that process group is ever killed."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import re
import select
import signal
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

try:
    import pty
    import termios
except ImportError:  # pragma: no cover - not on this platform
    pytest.skip("needs pty and termios", allow_module_level=True)

LIMIT = 15.0
ROWS, COLUMNS = 24, 80
CHILD = Path(__file__).resolve().parent / "browse_pty_child.py"
ALTERNATE_OFF = b"\x1b[?1049l"
CURSOR_ON = b"\x1b[?25h"
ESCAPES = re.compile(rb"\x1b\[[0-9;?<>=:$ ]*[A-Za-z~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[=>]")


class Child:
    """One ``browse`` process on its own pty, bounded by one deadline."""

    def __init__(
        self,
        tmp_path: Path,
        extra: dict[str, str] | None = None,
        command: list[str] | None = None,
    ) -> None:
        self.deadline = time.monotonic() + LIMIT
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
        self.attrs = termios.tcgetattr(self.master)
        env = {k: v for k, v in os.environ.items() if not k.startswith("TEXTUAL")}
        env.update({"TERM": "xterm-256color", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"})
        env.update(extra or {})
        self.output = b""
        self.proc: subprocess.Popen[bytes] | None = subprocess.Popen(  # noqa: S603
            command or [sys.executable, "-I", "-m", "session_audit", "browse"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env=env,
            cwd=tmp_path,
            start_new_session=True,
            preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),  # noqa: PLW1509
        )
        self.pid = self.proc.pid  # recorded at launch: the only process this test ever signals
        os.close(slave)
        self.master_open = True

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def read_until(self, needle: bytes) -> None:
        while needle not in self.output:
            if self.remaining() == 0:
                raise AssertionError(f"timed out waiting for {needle!r}: {self.output[-300:]!r}")
            if not self.pump(0.1):
                break
        assert needle in self.output, self.output[-300:]

    def pump(self, wait: float) -> bool:
        """Read what is there; False at the end of the output (the child closed the terminal)."""
        ready, _, _ = select.select([self.master], [], [], wait)
        if not ready:
            return True
        try:
            data = os.read(self.master, 65536)
        except OSError as error:
            if error.errno == errno.EIO:
                return False
            raise
        self.output += data
        return bool(data)

    def finish(self) -> int:
        """Wait for the exit (draining the output so the child never blocks) and return its code."""
        assert self.proc is not None
        while self.proc.poll() is None:
            if self.remaining() == 0:
                raise AssertionError("the process did not end in time")
            self.pump(0.05)
        while self.master_open and self.pump(0.05):
            pass
        return self.proc.returncode

    def close_master(self) -> None:
        if self.master_open:
            os.close(self.master)
            self.master_open = False

    def cleanup(self) -> None:
        """A child still running is ended by its exact process group (it is our own unreaped
        child, so its group id cannot have been reused)."""
        if self.proc is not None and self.proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.pid, signal.SIGKILL)
            self.proc.wait(timeout=5)
        self.close_master()

    def restored(self, after: bytes = b"") -> None:
        """The terminal's attributes are what they were and the alternate screen was left; nothing
        but ``after`` (and escape sequences) is written once it was."""
        if self.master_open:
            assert termios.tcgetattr(self.master) == self.attrs
        assert ALTERNATE_OFF in self.output and CURSOR_ON in self.output
        last = max(self.output.rfind(ALTERNATE_OFF), self.output.rfind(CURSOR_ON))
        tail = ESCAPES.sub(b"", self.output[last:]).strip()
        assert tail == after, tail


@pytest.fixture
def child(tmp_path: Path, _private_environment: Path) -> Iterator[Callable[..., Child]]:
    made: list[Child] = []

    def launch(extra: dict[str, str] | None = None, command: list[str] | None = None) -> Child:
        session = Child(tmp_path, extra, command)
        made.append(session)
        return session

    try:
        yield launch
    finally:
        for each in made:
            each.cleanup()


def drawn(session: Child) -> None:
    session.read_until(b"session-audit")
    session.read_until(b"no store yet")  # the empty state: the private HOME holds no store


def wait_for(session: Child, path: Path) -> None:
    while not path.exists():
        assert session.remaining() > 0, f"{path.name} did not appear"
        if not session.pump(0.05) and not path.exists():  # the terminal closed: the child is gone
            assert session.proc is not None
            try:  # the child may not be reaped yet; poll() would then lose its exit code
                code = session.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                code = session.proc.poll()
            raise AssertionError(
                f"{path.name} did not appear: the child closed the terminal "
                f"(exit code {code}), output tail {session.output[-300:]!r}"
            )


def test_q_exits_zero_after_a_frame_and_restores_the_terminal(
    child: Callable[..., Child], tmp_path: Path, _private_environment: Path
) -> None:
    probe = tmp_path / "textual.log"
    session = child(
        {
            "TEXTUAL_LOG": str(probe),
            "TEXTUAL_SCREENSHOT": "1",
            "TEXTUAL_SCREENSHOT_LOCATION": str(tmp_path),
            "TEXTUAL": "debug,devtools",
        }
    )
    drawn(session)
    os.write(session.master, b"q")
    assert session.finish() == 0, session.output[-300:]
    session.restored()
    assert not probe.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == []  # no log, no screenshot, no file
    assert not list(_private_environment.rglob("*.svg")) and not list(
        _private_environment.rglob("*.log")
    )


def test_sigterm_exits_143_and_restores_the_terminal(child: Callable[..., Child]) -> None:
    session = child()
    drawn(session)
    os.kill(session.pid, signal.SIGTERM)
    assert session.finish() == 143, session.output[-300:]
    session.restored()


def test_sighup_exits_129_and_restores_the_terminal(child: Callable[..., Child]) -> None:
    session = child()
    drawn(session)
    os.kill(session.pid, signal.SIGHUP)
    assert session.finish() == 129, session.output[-300:]
    session.restored()


def test_exported_columns_and_lines_do_not_override_the_real_terminal_size(
    child: Callable[..., Child],
) -> None:
    session = child({"COLUMNS": "20", "LINES": "5"})
    drawn(session)  # the normal frame (not "terminal too small") on the 80x24 pty
    assert b"terminal too small" not in session.output
    os.write(session.master, b"q")
    assert session.finish() == 0, session.output[-300:]
    session.restored()


def test_a_second_signal_while_the_first_is_handled_is_ignored_and_keeps_the_first_exit_code(
    child: Callable[..., Child], tmp_path: Path
) -> None:
    """The child (``hold``) does not let the app look at the signals until its handler has run
    twice, and reports each call through a marker file. The test sends SIGHUP, waits until the
    handler has run for it, then sends SIGTERM: the second signal arrives exactly while the first
    is being handled, in this order, however loaded the machine is. (Sending both back to back
    was racy: the kernel hands a process signal to any thread, so SIGHUP could still be unflagged
    while the main thread had already flagged and handled SIGTERM, and the exit was 143. Python
    runs handlers that are already flagged in numeric order, HUP before TERM, not in arrival
    order, so only a signal flagged late is handled late.)
    The second must neither hang the event loop nor print a traceback, and the exit stays 129."""
    marker = tmp_path / "handled"
    session = child(command=[sys.executable, "-I", str(CHILD), "hold", str(marker)])
    drawn(session)
    first, second = Path(f"{marker}.1"), Path(f"{marker}.2")
    os.kill(session.pid, signal.SIGHUP)
    wait_for(session, first)
    assert not second.exists()
    os.kill(session.pid, signal.SIGTERM)
    wait_for(session, second)
    assert session.finish() == 129, session.output[-300:]
    assert b"Traceback" not in session.output
    session.restored()


def test_a_signal_during_a_read_exits_promptly_with_128_plus_it_and_restores_the_terminal(
    child: Callable[..., Child], tmp_path: Path
) -> None:
    marker = tmp_path / "read-started"
    session = child(command=[sys.executable, "-I", str(CHILD), "slow", str(marker)])
    drawn(session)
    os.write(session.master, b"r")
    while not marker.exists():
        assert session.remaining() > 0, "the read did not start"
        session.pump(0.05)
    os.kill(session.pid, signal.SIGTERM)
    assert session.finish() == 143, session.output[-300:]
    session.restored()


def test_an_internal_error_in_the_real_driver_exits_1_with_one_line_and_a_restored_terminal(
    child: Callable[..., Child], tmp_path: Path
) -> None:
    session = child(command=[sys.executable, "-I", str(CHILD), "crash", str(tmp_path / "unused")])
    drawn(session)
    os.write(session.master, b"r")
    assert session.finish() == 1, session.output[-300:]
    session.restored(b"internal error (RuntimeError)")
    assert b"Traceback" not in session.output and b"s3cret-token" not in session.output


def test_a_closed_terminal_ends_the_run_with_129(child: Callable[..., Child]) -> None:
    session = child()
    drawn(session)
    session.close_master()  # a hangup: the kernel sends SIGHUP to the session leader
    assert session.proc is not None
    session.proc.wait(timeout=session.remaining())
    assert session.proc.returncode == 129
