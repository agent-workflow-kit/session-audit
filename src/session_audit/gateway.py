"""Gateway for session-audit: the only boundary to the outside world.

Every process the tool starts, every file it opens outside its own store, the clock and the
crontab go through this module, so tests substitute fakes (``tests/fake_gateway.py``) and
``tests/test_boundary.py`` can check that no other module reaches around it.

The API is defined here once; later modules extend it only when they need a new kind of access.

- ``run`` starts a program from an argv list, never through a shell. The child leads its own
  process group. A call past its timeout, or one whose stdout passes the cap, gets SIGTERM to the
  group, ``kill_grace`` seconds (5 by default), then SIGKILL to the group. Such a call is a
  failed call: its result is never read as an exit code, so it can never be mistaken for exit 0
  (success) or exit 10 (not found, for claude-session).
- Untrusted or agent-generated text goes in ``stdin`` or in files, never in argv or env.

- ``run_hook`` runs a configured hook command with ``/bin/sh -c`` (the command text is trusted
  config text, never built from untrusted input), in its own process group, with the caller's
  extra variables added to the inherited environment and the payload on stdin. Unlike ``run``, the
  whole group is ended (SIGTERM, ``kill_grace`` seconds, SIGKILL) when the leader exits normally
  too, so a grandchild the hook left behind never outlives the call, and stdout beyond the cap is
  discarded (the hook keeps running) instead of failing the call. A member that left the group
  with ``setsid`` is out of reach: a documented residual risk.

``run`` takes optional per-call arguments for the retro's long ``exec`` call and the signal
handling (issue #26, #28): ``kill_grace`` (seconds between the SIGTERM and the SIGKILL of the
child's group, instead of the gateway's), ``on_start`` (called with the exact child PID right after
the spawn) and ``cancel`` (an event that ends the call like a timeout when it is set). With
``reap_group`` (issue #42, ``retro publish``) the whole group is ended after the leader exits on
its own, as for ``run_hook``; the result's ``stdin_complete`` says whether every byte of ``stdin``
was written and the pipe closed cleanly, and ``reaped`` counts the group members that were still
alive when the leader exited and were ended. ``umask`` sets the child's umask (in the child only:
the tool's own is untouched).

``spawn`` starts the same kind of child but does not wait: it returns a ``ProcessHandle`` (pid,
``wait`` with a timeout, ``signal``, ``end_group``, ``result``). The handle keeps draining the
child's output (with the caps of ``run``) while it waits, ``signal`` refuses once the child is
reaped (a pid is never signaled after it could have been reused), and ``close`` ends the group of a
child that still runs, so no handle outlives its owner. The retro's adopting ``exec`` runs through
it: the signal handling forwards the received signal once, to the exact child.

Every child, from ``run``, ``run_hook`` or ``spawn``, starts with SIGHUP, SIGINT and SIGTERM at
their default disposition: a handler is reset by ``exec`` anyway, and an ignored signal (the tool
was started with ``nohup`` or from a background job) would otherwise be inherited, so a signal sent
to the child would do nothing. SIGPIPE is reset by ``subprocess`` (``restore_signals``). No child
is started with ``preexec_fn`` (unsafe next to the lease renewal thread): when one of the three is
ignored here the child starts through a small launcher interpreter that resets them and ``exec``s
the argv (``_popen``).
"""

from __future__ import annotations

import contextlib
import enum
import errno
import fcntl
import math
import os
import re
import secrets
import select
import selectors
import signal
import stat as statmod
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, BinaryIO, Protocol
from zoneinfo import ZoneInfo

from .textsafe import write_exact

DEFAULT_STDOUT_LIMIT = 8 * 1024 * 1024
KILL_GRACE_SECONDS = 5.0
HOOK_STDOUT_LIMIT = 64 * 1024 + 1  # a hook's stdout is read to 64 KiB; one byte more marks excess
HOOK_SHELL = "/bin/sh"
CRONTAB_TIMEOUT_SECONDS = 30.0


def _crontab_env() -> dict[str, str]:
    """The inherited environment (``HOME``, ``USER``, ``TZ``... crontab needs them) with the C
    locale forced, so a localized "no crontab" message is still recognised."""
    return {**os.environ, "LC_ALL": "C", "LANGUAGE": "C"}


_POLL_SECONDS = 0.05
_TERMINAL_SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
_READ_CHUNK = 65536
_DRAIN_CHUNKS = 16
_GROUP_POLL_SECONDS = 0.02
_LOCK_POLL_SECONDS = 0.01
_PS_TIMEOUT_SECONDS = 5.0


class CallStatus(enum.Enum):
    EXITED = "exited"  # the program ran to its own exit; only then is ``returncode`` set
    TIMEOUT = "timeout"  # past its timeout: killed by process group
    OUTPUT_LIMIT = "output_limit"  # stdout passed the cap: killed by process group
    SIGNALED = "signaled"  # ended by a signal nobody here sent
    SPAWN_FAILED = "spawn_failed"  # the program could not be started


@dataclass(frozen=True)
class CallResult:
    """What a call produced. ``returncode`` is None unless the status is ``EXITED``, so a failed
    call never compares equal to an exit code."""

    status: CallStatus
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    signal: int | None = None
    detail: str = ""
    # True when the call had no stdin, or every byte of it was written and the pipe was closed
    # cleanly. False after a broken pipe (the child stopped reading or closed its stdin), a call
    # that ended before the last byte was written and a close error. It is what ``retro publish``
    # needs to tell a delivered payload from one the command never read: a kernel pipe buffer
    # that accepted the bytes counts as written, because nothing here can see inside the child.
    # So a payload that fits the pipe buffer (64 KiB) is complete even when the child never read
    # it, and a child that exits before the first write may race into a broken pipe (the safe
    # direction: not complete).
    stdin_complete: bool = True
    # With ``reap_group``: how many processes were still alive in the child's group when its
    # leader had exited on its own (they were ended). 0 otherwise, and 0 where the member list is
    # unavailable (no ``/proc``, as on macOS): the stderr note "N process(es) were ended" is then
    # omitted although the group was ended.
    reaped: int = 0

    @property
    def exited(self) -> bool:
        return self.status is CallStatus.EXITED

    @property
    def ok(self) -> bool:
        """True only for a program that exited with status 0."""
        return self.status is CallStatus.EXITED and self.returncode == 0

    def exit_is(self, *codes: int) -> bool:
        """True only when the program exited on its own with one of ``codes``."""
        return self.status is CallStatus.EXITED and self.returncode in codes


@dataclass(frozen=True)
class FileContent:
    """What ``read_file`` returns: the bytes read (at most ``limit``), the ``fstat`` of the open
    file (the authority on its type, owner and mode: it is the file that was read, not a path
    that may have changed) and ``truncated`` when the file held more than ``limit`` bytes. A file
    that is not a regular file is not read: ``data`` is empty and the caller checks ``stat``."""

    data: bytes
    stat: os.stat_result
    truncated: bool = False


@dataclass(frozen=True)
class TerminalInfo:
    """What ``browse`` needs to know about the terminal before it starts a full-screen program:
    ``term`` is ``$TERM`` (None when unset) and ``encoding`` the encoding of standard error (None
    when it has none)."""

    term: str | None
    encoding: str | None


class RunnableApp(Protocol):
    """A full-screen program the gateway can run (the ``browse`` app): ``run`` returns when it
    ends and ``return_code`` is the exit code it asked for (None for a plain exit)."""

    @property
    def return_code(self) -> int | None: ...

    def run(self) -> object: ...


class DirHandle(Protocol):
    """An open directory descriptor. Every name is a single path component in raw bytes and is
    looked up relative to the descriptor, never through a path, so a component swapped for a
    symlink after it was listed is never followed (``openat`` semantics). After ``close`` every
    operation raises ``OSError(EBADF)``; ``close`` itself may be repeated."""

    @property
    def path(self) -> bytes:
        """The path this handle was opened by (for display and for ``--path`` matching only)."""
        ...

    def entries(self, limit: int) -> tuple[list[bytes], bool]:
        """At most ``limit`` entry names (``.`` and ``..`` never included) and whether more
        existed. Reads no more than ``limit`` + 1 entries, so a huge directory costs ``limit``."""
        ...

    def lstat(self, name: bytes) -> os.stat_result:
        """``fstatat`` without following a symlink."""
        ...

    def open_dir(self, name: bytes) -> DirHandle:
        """``openat(O_RDONLY|O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC)``: ``OSError`` (ELOOP or ENOTDIR)
        for a symlink or a non-directory, ENOENT when it is gone."""
        ...

    def open_file(self, name: bytes) -> BinaryIO:
        """``openat(O_RDONLY|O_NOFOLLOW|O_NONBLOCK|O_CLOEXEC|O_NOCTTY)``: a FIFO opens at once
        and never blocks. Nothing is checked: the caller runs ``Gateway.fstat`` on the result
        and then ``Gateway.set_blocking``."""
        ...

    def stat(self) -> os.stat_result:
        """``fstat`` of the directory itself."""
        ...

    def unlink(self, name: bytes) -> None:
        """``unlinkat(name)`` of a non-directory (a symlink is removed, never followed)."""
        ...

    def rmdir(self, name: bytes) -> None:
        """``unlinkat(name, AT_REMOVEDIR)`` of an empty directory."""
        ...

    def create_exclusive(self, name: bytes, mode: int) -> BinaryIO:
        """Create ``name`` (one path component) with ``openat(O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW|
        O_CLOEXEC)`` and return it unbuffered for writing. ``mode`` is applied with ``fchmod``
        whatever the umask. An existing name, a planted symlink included, is ``FileExistsError``
        and is never followed or replaced. Write with ``handle.write`` (a short write is the
        caller's to loop on), then ``Gateway.fsync_file`` and ``close``."""
        ...

    def link(self, src: bytes, dst: bytes) -> None:
        """``linkat(src, dst)`` inside this directory (both one path component), without following
        a symlink ``src``: a second name for the same file. It never replaces: an existing ``dst``
        is ``FileExistsError``. The OSError of a file system that refuses hard links (EPERM,
        ENOTSUP, ENOSYS, EXDEV) is passed through; there is no fallback to a rename."""
        ...

    def fsync(self) -> None:
        """``fsync`` of the directory, so a created or linked name survives a crash."""
        ...

    def close(self) -> None: ...


class ProcessHandle(Protocol):
    """A child the gateway started and did not wait for (``Gateway.spawn``)."""

    @property
    def pid(self) -> int | None:
        """The child's pid (also its process group id), None when it never started."""
        ...

    def wait(self, timeout: float) -> bool:
        """Serve the child's pipes for at most ``timeout`` real seconds. True once the call is
        over (the child exited and was reaped, or the deadline or the output cap ended it), False
        while it still runs."""
        ...

    def signal(self, signum: int) -> bool:
        """Send ``signum`` to the child process (not its group). False, and nothing sent, once the
        child has exited and been reaped: the pid may belong to someone else by then."""
        ...

    def end_group(self, grace: float | None = None) -> None:
        """SIGTERM the child's process group, wait ``grace`` seconds (the call's ``kill_grace``
        by default) and SIGKILL it. After the child was reaped only a group that still has a live
        member is signaled (its id cannot be reused while a member lives)."""
        ...

    def result(self) -> CallResult:
        """The call's result. Ends the group first when the call is not over yet."""
        ...

    def close(self) -> None:
        """End the group of a child that still runs and close the pipes. Idempotent."""
        ...

    def abandon(self) -> None:
        """Close this side of the pipes and leave the child alone (an exit at once: the child's
        own timeout and the housekeeping of the recorded session finish it)."""
        ...

    def __enter__(self) -> ProcessHandle: ...

    def __exit__(self, *exc: object) -> None:
        """``close``: a ``with`` block never leaves a running child behind."""
        ...


class Gateway(Protocol):
    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        stdout_limit: int = DEFAULT_STDOUT_LIMIT,
        kill_grace: float | None = None,
        on_start: Callable[[int], None] | None = None,
        cancel: threading.Event | None = None,
        reap_group: bool = False,
        umask: int | None = None,
    ) -> CallResult: ...

    def spawn(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        stdout_limit: int = DEFAULT_STDOUT_LIMIT,
        kill_grace: float | None = None,
    ) -> ProcessHandle:
        """Start a program like ``run`` and return at once with a handle (see the module text).
        ``timeout`` is the call's deadline: the handle ends the group (SIGTERM, ``kill_grace``,
        SIGKILL) and reports ``TIMEOUT`` when it passes. A program that cannot be started gives a
        handle that is finished at once with ``SPAWN_FAILED``."""
        ...

    def run_hook(
        self,
        command: str,
        *,
        timeout: float,
        stdin: str,
        env_extra: Mapping[str, str],
        stdout_limit: int = HOOK_STDOUT_LIMIT,
        cancel: threading.Event | None = None,
    ) -> CallResult:
        """Run ``command`` with ``/bin/sh -c`` (see the module text). ``stdout`` holds at most
        ``stdout_limit`` characters, bytes beyond it are dropped, so a result longer than
        ``stdout_limit - 1`` bytes means the hook printed more than the caller reads. When
        ``cancel`` is set while the hook runs, its group is ended as for a timeout (the status is
        ``TIMEOUT``): the caller uses it to end a hook that must not outlive an interrupt."""
        ...

    def now(self) -> datetime:
        """The current time, timezone-aware UTC."""
        ...

    def monotonic(self) -> float: ...

    def token_hex(self, nbytes: int) -> str:
        """``nbytes`` random bytes from the system's secure source as ``2 * nbytes`` lowercase hex
        characters (the digest fence nonce); tests substitute fixed values."""
        ...

    def token_urlsafe(self, nbytes: int) -> str:
        """``nbytes`` random bytes from the system's secure source as URL-safe base64 without
        padding (``A-Za-z0-9_-``): the run token. ``nbytes`` is 12 to 96, so the token has 16 to
        128 characters, the range ``fencing.finish_digest`` accepts. ``ValueError`` outside it."""
        ...

    def sleep(self, seconds: float) -> None:
        """Wait ``seconds`` (a bounded poll between retries)."""
        ...

    def pid(self) -> int:
        """This process's id."""
        ...

    def ask(self, prompt: str, *, limit: int = 64) -> str:
        """Write ``prompt`` to standard error and read one line of standard input (at most
        ``limit`` characters; an end of input is the empty string): the confirmation of a
        destructive command on a terminal. The answer is never printed or stored."""
        ...

    def write_stderr(self, text: str) -> None:
        """Write ``text`` to stderr exactly as given and flush: no sanitizer, no line added. The
        caller has checked every character (``Context.stderr_raw``). ``OSError`` and ``ValueError``
        (a closed stream) pass through."""
        ...

    def terminal(self) -> TerminalInfo:
        """``$TERM`` and the encoding of standard error (``browse``'s terminal check)."""
        ...

    def drop_env_prefix(self, prefix: str) -> list[str]:
        """Remove every variable whose name starts with ``prefix`` from this process's environment
        and return the names removed (never the values). ``browse`` drops ``TEXTUAL*`` before the
        toolkit is imported."""
        ...

    def drop_env_names(self, names: tuple[str, ...]) -> list[str]:
        """Remove the variables called exactly ``names`` from this process's environment and
        return the names removed (never the values). ``browse`` drops ``COLUMNS`` and ``LINES``,
        which would override the real size of the terminal."""
        ...

    def run_app(self, app: RunnableApp) -> int | None:
        """Run a full-screen program on the terminal until it ends and return its exit code
        (``app.return_code``)."""
        ...

    def process_start(self, pid: int) -> str | None:
        """An opaque token for when process ``pid`` started (at most 64 characters, equal for
        the same process at any time, different for a later process that reuses the pid), or
        None when no such process is running (a zombie is not running). Linux reads
        ``/proc/<pid>/stat``; without ``/proc`` (macOS) ``ps`` answers. ``OSError`` when neither
        can."""
        ...

    def open_read(self, path: str | bytes | os.PathLike[str]) -> BinaryIO:
        """Open a file for reading without following a final symlink or blocking on a FIFO.
        The caller checks what it opened (``os.fstat``); nothing is checked here."""
        ...

    def lstat(self, path: str | bytes | os.PathLike[str]) -> os.stat_result: ...

    def path_absent(self, path: str | bytes | os.PathLike[str]) -> bool:
        """True only when ``lstat`` of ``path`` fails with ``ENOENT`` or ``ENOTDIR``: nothing is
        there, or a component above it is not a directory. Any other answer (the entry exists,
        a permission error, ``ELOOP``, ``ENAMETOOLONG``, an I/O error, a path ``lstat`` refuses)
        is False: the rollup gate treats everything but a plain absence as present."""
        ...

    def disk_free(self, path: str | os.PathLike[str]) -> int:
        """Bytes a non-privileged process can still write on the file system that holds ``path``
        (``statvfs``: ``f_bavail`` x ``f_frsize``). ``rollup --vacuum`` checks it before it
        starts. Raises ``OSError`` when the file system cannot be asked."""
        ...

    def list_dir(self, path: str | bytes | os.PathLike[str]) -> list[str]:
        """The entry names of a directory, sorted."""
        ...

    def stat(self, path: str | bytes | os.PathLike[str]) -> os.stat_result:
        """``stat`` that follows symlinks (for a directory the environment names, such as
        ``$HOME``)."""
        ...

    def read_file(self, path: str | bytes | os.PathLike[str], limit: int) -> FileContent:
        """Read at most ``limit`` bytes of a regular file without following a final symlink
        (``OSError``/ELOOP) or blocking on a FIFO. Other failures are the open's ``OSError``."""
        ...

    # --- directory descriptors (transcript discovery and safe open) ----------------------------

    def open_root(self, path: str | bytes) -> DirHandle:
        """Open a transcript root: ``realpath`` of ``path`` (the root itself may be a symlink),
        then ``O_RDONLY|O_DIRECTORY|O_CLOEXEC``. ``OSError`` when it cannot be opened. The caller
        checks the owner and mode with ``DirHandle.stat``."""
        ...

    def fstat(self, handle: BinaryIO) -> os.stat_result:
        """``fstat`` of an open file: the authority on what was opened."""
        ...

    def pread(self, handle: BinaryIO, size: int, offset: int) -> bytes:
        """``pread`` on an open file: up to ``size`` bytes at ``offset``, the file position
        untouched."""
        ...

    def set_blocking(self, handle: BinaryIO) -> None:
        """Clear ``O_NONBLOCK`` on a file ``DirHandle.open_file`` opened, after its type was
        checked."""
        ...

    def fsync_file(self, handle: BinaryIO) -> None:
        """Flush ``handle`` and ``fsync`` it (a file ``DirHandle.create_exclusive`` returned, or
        an append handle): the bytes written so far survive a crash. ``OSError`` on failure."""
        ...

    def realpath(self, path: str | os.PathLike[str]) -> str:
        """``os.path.realpath`` (every symlink resolved, a missing tail kept as written): what a
        path really names, to compare with the path as written (``retro publish`` target checks)."""
        ...

    def uid(self) -> int:
        """The effective user id: whose files count as "owned by the user"."""
        ...

    def machine_time_zone(self, env: Mapping[str, str] | None = None) -> str | None:
        """The IANA name of the machine's zone: ``TZ`` from ``env`` (the process environment when
        None) when it names a zone, else ``/etc/localtime``, else ``/etc/timezone``; None when no
        candidate is a valid zone name (a POSIX ``TZ`` such as ``EST5EDT`` is not one)."""
        ...

    def crontab_read(self) -> CallResult:
        """``crontab -l``. Interpreting a non-zero exit (no crontab yet) is the caller's job."""
        ...

    def crontab_write(self, text: str) -> CallResult:
        """``crontab -`` with ``text`` on stdin."""
        ...

    # --- the state directory (the store's own files) ------------------------------------------
    # sqlite3 opens ``state.db`` itself (the boundary test allows it); everything else the store
    # needs from the file system (directories, ``log.jsonl``, ``log.lock``) goes through these.

    def umask(self, mask: int) -> AbstractContextManager[None]:
        """Set the process umask to ``mask`` for the duration of the block."""
        ...

    def mkdir(self, path: str | os.PathLike[str], mode: int) -> None:
        """Create one directory with exactly ``mode`` whatever the umask (``FileExistsError`` when
        it exists, even as a symlink). A parent that is missing is an error."""
        ...

    def writable(self, path: str | os.PathLike[str]) -> bool:
        """``access(W_OK)`` (the effective user): whether the file can be opened for writing,
        decided without opening a descriptor on it (closing one would drop the SQLite locks of
        the process; see ``store._check_db_file``)."""
        ...

    def open_private(
        self,
        path: str | os.PathLike[str],
        *,
        create: bool,
        append: bool = False,
        mode: int = 0o600,
        read_only: bool = False,
        exclusive: bool = False,
    ) -> BinaryIO:
        """Open a regular file read-write (read-only with ``read_only``, which excludes ``create``
        and ``append``), unbuffered, never following a final symlink and never blocking on a FIFO.
        With ``create`` a missing file is created with exactly ``mode`` whatever the umask; an
        existing one is opened as it is, unless ``exclusive`` (with ``create``), which raises
        ``FileExistsError`` instead of opening it. With ``append`` every write goes to the end. The
        caller checks what it opened (``os.fstat`` on the handle)."""
        ...

    def lock_exclusive(self, handle: BinaryIO, timeout: float) -> bool:
        """Take an exclusive ``flock`` on ``handle``, waiting at most ``timeout`` seconds; False
        when it was not obtained. The lock ends when ``handle`` is closed."""
        ...

    def replace(self, source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
        """Atomically rename ``source`` over ``target`` (``os.replace``) and sync the directory,
        so a crash leaves the old file or the new one, never a mix."""
        ...


class _SystemHandle:
    """``ProcessHandle`` over a ``subprocess.Popen``: the pump of ``SystemGateway._supervise``
    (selector, capped drains, stdin feed) driven by ``wait`` instead of one blocking call."""

    def __init__(
        self,
        gateway: SystemGateway,
        popen: subprocess.Popen[bytes] | None,
        stdin: bytes | None,
        timeout: float,
        stdout_limit: int,
        kill_grace: float | None,
        failed: CallResult | None,
    ) -> None:
        self._gateway = gateway
        self._popen = popen
        self._limit = stdout_limit
        self._grace = kill_grace
        self._timeout = timeout
        self._deadline = time.monotonic() + timeout
        self._out = bytearray()
        self._err = bytearray()
        self._pending = stdin if stdin is not None else b""
        self._broken = False
        self._result: CallResult | None = failed
        self._selector: selectors.BaseSelector | None = None
        self._closed = failed is not None
        if popen is not None:
            self._selector = selectors.DefaultSelector()
            assert popen.stdout is not None and popen.stderr is not None
            for stream, buffer in ((popen.stdout, self._out), (popen.stderr, self._err)):
                os.set_blocking(stream.fileno(), False)
                self._selector.register(stream, selectors.EVENT_READ, (stream, buffer))
            if stdin is not None:
                assert popen.stdin is not None
                os.set_blocking(popen.stdin.fileno(), False)
                if self._pending:
                    self._selector.register(popen.stdin, selectors.EVENT_WRITE)
                else:
                    self._broken = not _close_stdin(popen)

    @property
    def pid(self) -> int | None:
        return None if self._popen is None else self._popen.pid

    def wait(self, timeout: float) -> bool:
        if self._result is not None:
            return True
        popen, selector = self._popen, self._selector
        assert popen is not None and selector is not None
        end = time.monotonic() + max(0.0, timeout)
        while True:
            now = time.monotonic()
            if now >= self._deadline:
                self._finish(CallStatus.TIMEOUT)
                return True
            step = max(0.0, min(_POLL_SECONDS, end - now, self._deadline - now))
            for key, _ in selector.select(step):
                if key.fileobj is popen.stdin:
                    self._pending, bad = SystemGateway._feed(popen, selector, self._pending)
                    self._broken = self._broken or bad
                else:
                    stream, buffer = key.data
                    SystemGateway._drain(stream, selector, buffer, self._limit)
            if len(self._out) > self._limit:
                self._finish(CallStatus.OUTPUT_LIMIT)
                return True
            if popen.poll() is not None:
                # The leader is gone: take what is buffered, then stop reading (a grandchild
                # holding a pipe open cannot keep this call waiting).
                for stream in (popen.stdout, popen.stderr):
                    assert stream is not None
                    SystemGateway._drain(
                        stream,
                        None,
                        self._out if stream is popen.stdout else self._err,
                        self._limit,
                    )
                if len(self._out) > self._limit:
                    self._finish(CallStatus.OUTPUT_LIMIT)
                else:
                    self._finish(None)
                return True
            if time.monotonic() >= end:
                return False

    def signal(self, signum: int) -> bool:
        popen = self._popen
        if popen is None or self._result is not None or popen.poll() is not None:
            return False  # reaped (or never started): the pid is not ours to signal any more
        try:
            os.kill(popen.pid, signum)  # an unreaped child keeps its pid, so this is the child
        except ProcessLookupError:
            return False
        return True

    def end_group(self, grace: float | None = None) -> None:
        popen = self._popen
        if popen is None:
            return
        if popen.returncode is not None and not _group_alive(popen.pid):
            return
        self._gateway._end_group(popen, self._grace if grace is None else grace)

    def result(self) -> CallResult:
        if self._result is None:
            self.end_group()
            self.wait(0)
            if self._result is None:
                self._finish(CallStatus.TIMEOUT)
        assert self._result is not None
        return self._result

    def close(self) -> None:
        if self._result is None:
            popen = self._popen
            if popen is not None and popen.poll() is None:
                self.end_group()
            self._finish(CallStatus.TIMEOUT)
        self._release()

    def abandon(self) -> None:
        self._release()
        if self._result is None:
            self._result = CallResult(CallStatus.TIMEOUT, detail="abandoned")

    # -- internals -----------------------------------------------------------------------------

    def _finish(self, failure: CallStatus | None) -> None:
        popen = self._popen
        assert popen is not None
        complete = not self._pending and not self._broken
        if failure is not None:
            self._gateway._end_group(popen, self._grace)
            self._result = CallResult(
                failure,
                stdout=_text(self._out[: self._limit]),
                stderr=_text(self._err[: self._limit]),
                detail=_detail(failure, self._timeout, self._limit),
                stdin_complete=complete,
            )
        else:
            code = popen.returncode
            text = _text(self._out[: self._limit]), _text(self._err[: self._limit])
            if code < 0:
                self._result = CallResult(
                    CallStatus.SIGNALED,
                    stdout=text[0],
                    stderr=text[1],
                    signal=-code,
                    stdin_complete=complete,
                )
            else:
                self._result = CallResult(
                    CallStatus.EXITED, code, text[0], text[1], stdin_complete=complete
                )
        self._release()

    def _release(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._selector is not None:
            self._selector.close()
        popen = self._popen
        if popen is not None:
            for stream in (popen.stdin, popen.stdout, popen.stderr):
                if stream is not None:
                    stream.close()

    def __enter__(self) -> ProcessHandle:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class SystemGateway:
    """The real thing."""

    def __init__(self, *, kill_grace: float = KILL_GRACE_SECONDS, proc: str = "/proc") -> None:
        self._kill_grace = kill_grace
        self._proc = proc  # tests point it at a missing directory to exercise the ps fallback

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        stdout_limit: int = DEFAULT_STDOUT_LIMIT,
        kill_grace: float | None = None,
        on_start: Callable[[int], None] | None = None,
        cancel: threading.Event | None = None,
        reap_group: bool = False,
        umask: int | None = None,
    ) -> CallResult:
        return self._run(
            argv,
            timeout=timeout,
            stdin=stdin,
            env=env,
            cwd=cwd,
            stdout_limit=stdout_limit,
            kill_grace=kill_grace,
            on_start=on_start,
            cancel=cancel,
            reap_group=reap_group,
            umask=umask,
        )

    def spawn(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        stdout_limit: int = DEFAULT_STDOUT_LIMIT,
        kill_grace: float | None = None,
    ) -> ProcessHandle:
        data = _check_call(argv, timeout, stdin, env, stdout_limit, kill_grace, False)
        try:
            popen = _popen(argv, stdin is not None, env, cwd, None)
        except OSError as exc:
            failed = CallResult(
                CallStatus.SPAWN_FAILED,
                detail=f"{type(exc).__name__}: {exc}",
                stdin_complete=not data,
            )
            return _SystemHandle(self, None, data, timeout, stdout_limit, kill_grace, failed)
        return _SystemHandle(self, popen, data, timeout, stdout_limit, kill_grace, None)

    def run_hook(
        self,
        command: str,
        *,
        timeout: float,
        stdin: str,
        env_extra: Mapping[str, str],
        stdout_limit: int = HOOK_STDOUT_LIMIT,
        cancel: threading.Event | None = None,
    ) -> CallResult:
        return self._run(
            [HOOK_SHELL, "-c", command],
            timeout=timeout,
            stdin=stdin,
            env={**os.environ, **env_extra},
            stdout_limit=stdout_limit,
            reap_group=True,
            discard_excess=True,
            cancel=cancel,
        )

    def _run(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        stdin: str | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        stdout_limit: int = DEFAULT_STDOUT_LIMIT,
        escape: bool = False,
        reap_group: bool = False,
        discard_excess: bool = False,
        cancel: threading.Event | None = None,
        kill_grace: float | None = None,
        on_start: Callable[[int], None] | None = None,
        umask: int | None = None,
    ) -> CallResult:
        """``run``; with ``escape`` the bytes that are not UTF-8 survive a round trip: output is
        decoded and stdin encoded with ``surrogateescape`` (the crontab, which holds the user's
        own lines and must come back byte for byte)."""
        data = _check_call(argv, timeout, stdin, env, stdout_limit, kill_grace, escape)
        if cancel is not None and cancel.is_set():
            # Already cancelled (a signal): nothing is spawned, like a call ended by its timeout.
            return CallResult(
                CallStatus.TIMEOUT,
                detail="cancelled before it started",
                stdin_complete=not data,
            )
        try:
            popen = _popen(argv, stdin is not None, env, cwd, umask)
        except OSError as exc:
            return CallResult(
                CallStatus.SPAWN_FAILED,
                detail=f"{type(exc).__name__}: {exc}",
                stdin_complete=not data,
            )
        if on_start is not None:
            try:
                on_start(popen.pid)
            except BaseException:
                self._end_group(popen, kill_grace)
                for stream in (popen.stdin, popen.stdout, popen.stderr):
                    if stream is not None:
                        stream.close()
                raise
        return self._supervise(
            popen,
            data,
            timeout,
            stdout_limit,
            escape,
            reap_group,
            discard_excess,
            cancel,
            kill_grace,
        )

    def _supervise(
        self,
        popen: subprocess.Popen[bytes],
        stdin: bytes | None,
        timeout: float,
        stdout_limit: int,
        escape: bool = False,
        reap_group: bool = False,
        discard_excess: bool = False,
        cancel: threading.Event | None = None,
        kill_grace: float | None = None,
    ) -> CallResult:
        deadline = time.monotonic() + timeout
        ended = False
        out = bytearray()
        err = bytearray()
        pending = stdin if stdin is not None else b""
        broken = False  # a broken pipe: the child stopped reading before the last byte
        selector = selectors.DefaultSelector()
        try:
            assert popen.stdout is not None and popen.stderr is not None
            for stream, buffer in ((popen.stdout, out), (popen.stderr, err)):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, selectors.EVENT_READ, (stream, buffer))
            if stdin is not None:
                assert popen.stdin is not None
                os.set_blocking(popen.stdin.fileno(), False)
                if pending:
                    selector.register(popen.stdin, selectors.EVENT_WRITE)
                else:
                    broken = not _close_stdin(popen)
            failure: CallStatus | None = None
            while True:
                if time.monotonic() >= deadline or (cancel is not None and cancel.is_set()):
                    failure = CallStatus.TIMEOUT
                    break
                for key, _ in selector.select(_POLL_SECONDS):
                    if key.fileobj is popen.stdin:
                        pending, bad = self._feed(popen, selector, pending)
                        broken = broken or bad
                    else:
                        stream, buffer = key.data
                        self._drain(stream, selector, buffer, stdout_limit)
                if len(out) > stdout_limit and not discard_excess:
                    failure = CallStatus.OUTPUT_LIMIT
                    break
                if popen.poll() is not None:
                    # The leader is gone: take what is already buffered, then stop reading, so a
                    # grandchild holding a pipe open cannot keep this call waiting.
                    for stream in (popen.stdout, popen.stderr):
                        self._drain(
                            stream, None, out if stream is popen.stdout else err, stdout_limit
                        )
                    break
            if failure is not None:
                ended = True
                self._end_group(popen, kill_grace)
                return CallResult(
                    failure,
                    stdout=_text(out[:stdout_limit], escape),
                    stderr=_text(err[:stdout_limit]),
                    detail=_detail(failure, timeout, stdout_limit),
                    stdin_complete=not pending and not broken,
                )
            complete = not pending and not broken
            left = 0
            if reap_group:
                # The leader exited on its own: whatever it left in its group is ended now.
                ended = True
                members = _group_member_states(popen.pid, self._proc) or []
                left = sum(1 for state in members if state not in ("Z", "X"))
                self._end_group(popen, kill_grace)
            code = popen.returncode
            text = _text(out[:stdout_limit], escape), _text(err[:stdout_limit])
            if len(out) > stdout_limit and not discard_excess:
                return CallResult(
                    CallStatus.OUTPUT_LIMIT,
                    stdout=text[0],
                    stderr=text[1],
                    detail=_detail(CallStatus.OUTPUT_LIMIT, timeout, stdout_limit),
                    stdin_complete=complete,
                    reaped=left,
                )
            if code < 0:
                return CallResult(
                    CallStatus.SIGNALED,
                    stdout=text[0],
                    stderr=text[1],
                    signal=-code,
                    stdin_complete=complete,
                    reaped=left,
                )
            return CallResult(
                CallStatus.EXITED, code, text[0], text[1], stdin_complete=complete, reaped=left
            )
        finally:
            selector.close()
            for stream in (popen.stdin, popen.stdout, popen.stderr):
                if stream is not None:
                    stream.close()
            if not ended and (reap_group or popen.poll() is None):
                # Never leave a child (or, for a hook, a group the leader left) behind on an
                # unexpected error or an interrupt.
                self._end_group(popen, kill_grace)

    @staticmethod
    def _feed(
        popen: subprocess.Popen[bytes], selector: selectors.BaseSelector, pending: bytes
    ) -> tuple[bytes, bool]:
        """Write one chunk. Returns what is left and whether stdin broke (a broken pipe, or a
        close error): the child stopped reading, its exit status tells the rest, and the caller
        reports ``stdin_complete`` false."""
        stream = popen.stdin
        assert stream is not None
        broken = False
        try:
            written = os.write(stream.fileno(), pending[:_READ_CHUNK])
        except BlockingIOError:
            return pending, False
        except BrokenPipeError:
            written = len(pending)  # the child stopped reading
            broken = True
        pending = pending[written:]
        if not pending:
            selector.unregister(stream)
            if not _close_stdin(popen):
                broken = True
        return pending, broken

    @staticmethod
    def _drain(
        stream: IO[bytes],
        selector: selectors.BaseSelector | None,
        buffer: bytearray,
        limit: int,
    ) -> None:
        """Read what is available; keep at most ``limit`` + 1 bytes (one over marks a breach).

        At most ``_DRAIN_CHUNKS`` reads per call, so a program that writes without pause cannot
        keep the caller here and starve its timeout and output-cap checks."""
        fileno = stream.fileno()
        for _ in range(_DRAIN_CHUNKS):
            try:
                chunk = os.read(fileno, _READ_CHUNK)
            except BlockingIOError:
                return
            except OSError:
                chunk = b""
            if not chunk:
                if selector is not None:
                    selector.unregister(stream)
                return
            room = limit + 1 - len(buffer)
            if room > 0:
                buffer.extend(chunk[:room])

    def _end_group(self, popen: subprocess.Popen[bytes], grace: float | None = None) -> None:
        """SIGTERM the child's process group, wait ``grace`` (default: the gateway's
        ``kill_grace``) for the leader, SIGKILL the
        group (the SIGKILL runs even when the SIGTERM or the wait is interrupted). The group id
        is the leader's pid. Once the leader is reaped the id is no longer held for us: it could
        be reused only by a new group leader after a pid wrap within milliseconds, an accepted
        window (the group cannot be told apart from a reused one by any check that does not
        use the same id)."""
        pgid = popen.pid
        wait = self._kill_grace if grace is None else grace
        try:
            deadline = time.monotonic() + wait
            _signal_group(pgid, signal.SIGTERM)
            try:
                popen.wait(timeout=wait)
            except subprocess.TimeoutExpired:
                pass
            # The leader may exit on TERM at once while other members still clean up: they get
            # what is left of the grace too. No member left (the common case) means no sleep at
            # all. A group id cannot be reused while a member lives, so polling it is safe.
            while _group_alive(pgid) and time.monotonic() < deadline:
                time.sleep(_GROUP_POLL_SECONDS)
        finally:
            _signal_group(pgid, signal.SIGKILL)
            popen.wait()

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()

    def token_hex(self, nbytes: int) -> str:
        return secrets.token_hex(nbytes)

    def token_urlsafe(self, nbytes: int) -> str:
        if isinstance(nbytes, bool) or not isinstance(nbytes, int) or not 12 <= nbytes <= 96:
            raise ValueError("a run token is 12 to 96 random bytes (16 to 128 characters)")
        return secrets.token_urlsafe(nbytes)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def pid(self) -> int:
        return os.getpid()

    def ask(self, prompt: str, *, limit: int = 64) -> str:
        try:
            sys.stderr.write(prompt)
            sys.stderr.flush()
            return sys.stdin.readline(limit)
        except (OSError, ValueError, UnicodeError):
            return ""

    def write_stderr(self, text: str) -> None:
        write_exact(sys.stderr, text)
        sys.stderr.flush()

    def terminal(self) -> TerminalInfo:
        encoding = getattr(sys.stderr, "encoding", None)
        return TerminalInfo(os.environ.get("TERM"), encoding if isinstance(encoding, str) else None)

    def drop_env_prefix(self, prefix: str) -> list[str]:
        names = sorted(name for name in os.environ if name.startswith(prefix))
        for name in names:
            del os.environ[name]
        return names

    def drop_env_names(self, names: tuple[str, ...]) -> list[str]:
        found = sorted(name for name in set(names) if name in os.environ)
        for name in found:
            del os.environ[name]
        return found

    def run_app(self, app: RunnableApp) -> int | None:
        app.run()
        return app.return_code

    def process_start(self, pid: int) -> str | None:
        if pid <= 0:
            return None
        found = _proc_start(self._proc, pid)
        if found is not _NO_PROC:
            return found
        return self._ps_start(pid)

    def _ps_start(self, pid: int) -> str | None:
        result = self.run(
            ["ps", "-o", "stat=", "-o", "lstart=", "-p", str(pid)],
            timeout=_PS_TIMEOUT_SECONDS,
            env={"LC_ALL": "C", "PATH": os.environ.get("PATH", os.defpath)},
        )
        if result.exit_is(1) and not result.stdout.strip() and not result.stderr.strip():
            return None  # ps: no such process (exit 1 and nothing said)
        if not result.ok:
            raise OSError(f"cannot read the start time of process {pid} ({result.status.value})")
        return _parse_ps_start(result.stdout)

    def open_read(self, path: str | bytes | os.PathLike[str]) -> BinaryIO:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        return os.fdopen(os.open(path, flags), "rb")

    def lstat(self, path: str | bytes | os.PathLike[str]) -> os.stat_result:
        return os.lstat(path)

    def path_absent(self, path: str | bytes | os.PathLike[str]) -> bool:
        try:
            self.lstat(path)
        except OSError as exc:
            return exc.errno in (errno.ENOENT, errno.ENOTDIR)
        except ValueError:  # an embedded NUL: not a plain absence
            return False
        return False

    def disk_free(self, path: str | os.PathLike[str]) -> int:
        info = os.statvfs(path)
        return int(info.f_bavail) * int(info.f_frsize)

    def list_dir(self, path: str | bytes | os.PathLike[str]) -> list[str]:
        return sorted(os.listdir(Path(os.fsdecode(path))))

    def stat(self, path: str | bytes | os.PathLike[str]) -> os.stat_result:
        return os.stat(path)

    def read_file(self, path: str | bytes | os.PathLike[str], limit: int) -> FileContent:
        if limit < 0:
            raise ValueError("limit must not be negative")
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if not statmod.S_ISREG(info.st_mode):
                return FileContent(b"", info)
            chunks: list[bytes] = []
            total = 0
            while total <= limit:
                chunk = os.read(fd, min(_READ_CHUNK, limit + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            data = b"".join(chunks)
            return FileContent(data[:limit], info, truncated=len(data) > limit)
        finally:
            os.close(fd)

    def open_root(self, path: str | bytes) -> DirHandle:
        real = os.path.realpath(path)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
        return _SystemDir(os.open(real, flags), os.fsencode(real))

    def fstat(self, handle: BinaryIO) -> os.stat_result:
        return os.fstat(handle.fileno())

    def pread(self, handle: BinaryIO, size: int, offset: int) -> bytes:
        return os.pread(handle.fileno(), size, offset)

    def set_blocking(self, handle: BinaryIO) -> None:
        os.set_blocking(handle.fileno(), True)

    def fsync_file(self, handle: BinaryIO) -> None:
        handle.flush()
        os.fsync(handle.fileno())

    def realpath(self, path: str | os.PathLike[str]) -> str:
        return os.path.realpath(path)

    def uid(self) -> int:
        return os.geteuid()

    LOCALTIME = "/etc/localtime"
    TIMEZONE_FILE = "/etc/timezone"

    def machine_time_zone(self, env: Mapping[str, str] | None = None) -> str | None:
        source = os.environ if env is None else env
        candidates = [source.get("TZ", "").lstrip(":")]
        try:
            target = os.readlink(self.LOCALTIME)
        except OSError:
            target = ""
        marker = "zoneinfo/"
        if marker in target:
            candidates.append(target.split(marker, 1)[1])
        try:
            with open(self.TIMEZONE_FILE, encoding="utf-8", errors="replace") as handle:
                candidates.append(handle.readline().strip())
        except OSError:
            pass
        for name in candidates:
            if name and _is_zone(name):
                return name
        return None

    def crontab_read(self) -> CallResult:
        return self._run(
            ["crontab", "-l"], timeout=CRONTAB_TIMEOUT_SECONDS, escape=True, env=_crontab_env()
        )

    def crontab_write(self, text: str) -> CallResult:
        return self._run(
            ["crontab", "-"],
            timeout=CRONTAB_TIMEOUT_SECONDS,
            stdin=text,
            escape=True,
            env=_crontab_env(),
        )

    @contextlib.contextmanager
    def umask(self, mask: int) -> Iterator[None]:
        # The umask is process-wide: one thread at a time may change and restore it, or a second
        # thread would save the first one's temporary value and restore that.
        with _UMASK_LOCK:
            previous = os.umask(mask)
            try:
                yield
            finally:
                os.umask(previous)

    def mkdir(self, path: str | os.PathLike[str], mode: int) -> None:
        # umask 0 for the call: a umask such as 0777 would create the directory with no permission
        # bits, and it could then not be opened to be fixed. The mode is then set exactly below.
        with _UMASK_LOCK:
            previous = os.umask(0)
            try:
                os.mkdir(path, mode)
            finally:
                os.umask(previous)
        # The mode asked for, not the mode the umask left: set through a descriptor that does not
        # follow a symlink, so a path swapped after the mkdir is never changed.
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            os.fchmod(fd, mode)
        finally:
            os.close(fd)

    def writable(self, path: str | os.PathLike[str]) -> bool:
        return os.access(path, os.W_OK, effective_ids=True)

    def open_private(
        self,
        path: str | os.PathLike[str],
        *,
        create: bool,
        append: bool = False,
        mode: int = 0o600,
        read_only: bool = False,
        exclusive: bool = False,
    ) -> BinaryIO:
        if read_only and (create or append):
            raise ValueError("a read-only open cannot create or append")
        flags = (os.O_RDONLY if read_only else os.O_RDWR) | os.O_NOFOLLOW
        flags |= os.O_NONBLOCK | os.O_CLOEXEC
        if append:
            flags |= os.O_APPEND
        fd = -1
        created = False
        if create:
            try:
                fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, mode)
                created = True
            except FileExistsError:
                if exclusive:
                    raise
        try:
            if fd < 0:
                fd = os.open(path, flags)
            if created:
                os.fchmod(fd, mode)
            return os.fdopen(fd, "rb" if read_only else "r+b", buffering=0)
        except BaseException:
            if fd >= 0:
                os.close(fd)
            raise

    def lock_exclusive(self, handle: BinaryIO, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(_LOCK_POLL_SECONDS)

    def replace(self, source: str | os.PathLike[str], target: str | os.PathLike[str]) -> None:
        os.replace(source, target)
        fd = os.open(os.path.dirname(os.fspath(target)) or ".", os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class _SystemDir:
    """A directory descriptor of the real file system (see ``DirHandle``)."""

    def __init__(self, fd: int, path: bytes) -> None:
        self._fd = fd
        self._path = path

    @property
    def path(self) -> bytes:
        return self._path

    def _live(self) -> int:
        """The descriptor; ``OSError(EBADF)`` after ``close``, the same for every operation."""
        if self._fd < 0:
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))
        return self._fd

    def entries(self, limit: int) -> tuple[list[bytes], bool]:
        dirfd = self._live()
        names: list[bytes] = []
        with os.scandir(dirfd) as found:  # a dup of the descriptor, rewound
            for entry in found:
                if len(names) >= limit:
                    return names, True
                names.append(os.fsencode(entry.name))
        return names, False

    def lstat(self, name: bytes) -> os.stat_result:
        dirfd = self._live()
        return os.stat(name, dir_fd=dirfd, follow_symlinks=False)

    def open_dir(self, name: bytes) -> DirHandle:
        dirfd = self._live()
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        return _SystemDir(os.open(name, flags, dir_fd=dirfd), self._path + b"/" + name)

    def open_file(self, name: bytes) -> BinaryIO:
        dirfd = self._live()
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC | os.O_NOCTTY
        fd = os.open(name, flags, dir_fd=dirfd)
        try:
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise

    def stat(self) -> os.stat_result:
        dirfd = self._live()
        return os.fstat(dirfd)

    def unlink(self, name: bytes) -> None:
        dirfd = self._live()
        os.unlink(name, dir_fd=dirfd)

    def rmdir(self, name: bytes) -> None:
        dirfd = self._live()
        os.rmdir(name, dir_fd=dirfd)

    def create_exclusive(self, name: bytes, mode: int) -> BinaryIO:
        dirfd = self._live()
        _one_component(name)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NOCTTY
        fd = os.open(name, flags, mode, dir_fd=dirfd)
        try:
            os.fchmod(fd, mode)  # the umask took bits off at creation
            return os.fdopen(fd, "wb", buffering=0)
        except BaseException:
            os.close(fd)
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=dirfd)  # the name this call just created
            raise

    def link(self, src: bytes, dst: bytes) -> None:
        dirfd = self._live()
        _one_component(src)
        _one_component(dst)
        os.link(src, dst, src_dir_fd=dirfd, dst_dir_fd=dirfd, follow_symlinks=False)

    def fsync(self) -> None:
        dirfd = self._live()
        os.fsync(dirfd)

    def close(self) -> None:
        if self._fd >= 0:
            fd, self._fd = self._fd, -1
            os.close(fd)


_UMASK_LOCK = threading.RLock()
_SIGNED_INT = re.compile(r"-?[0-9]{1,19}")
_ASCII_TICKS = re.compile(r"[0-9]{1,19}")


def _one_component(name: bytes) -> None:
    """A name for ``DirHandle.create_exclusive`` and ``link``: one path component."""
    if not name or b"/" in name or b"\0" in name or name in (b".", b".."):
        raise ValueError("a name is one path component")


def _close_stdin(popen: subprocess.Popen[bytes]) -> bool:
    """Close the child's stdin pipe; False when the close failed (the payload then counts as not
    cleanly delivered)."""
    stream = popen.stdin
    assert stream is not None
    try:
        stream.close()
    except OSError:
        return False
    return True


def _is_zone(name: str) -> bool:
    try:
        ZoneInfo(name)
    except Exception:  # not found, a malformed key, an unreadable file: not a usable name
        return False
    return True


def _check_call(
    argv: Sequence[str],
    timeout: float,
    stdin: str | None,
    env: Mapping[str, str] | None,
    stdout_limit: int,
    kill_grace: float | None,
    escape: bool,
) -> bytes | None:
    """The argument checks of every call (``ValueError``, before anything is started); returns
    the encoded stdin."""
    if not argv or any(not isinstance(a, str) or "\0" in a for a in argv):
        raise ValueError("argv must be a non-empty list of strings without NUL")
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a finite positive number")
    if stdout_limit <= 0:
        raise ValueError("stdout_limit must be positive")
    if kill_grace is not None and (
        isinstance(kill_grace, bool)
        or not isinstance(kill_grace, (int, float))
        or not math.isfinite(kill_grace)
        or kill_grace <= 0
    ):
        raise ValueError("kill_grace must be a finite positive number")
    if env is not None:
        for name, value in env.items():
            if (
                not isinstance(name, str)
                or not isinstance(value, str)
                or not name
                or "=" in name
                or "\0" in name
                or "\0" in value
            ):
                raise ValueError(
                    "env must map non-empty names (no '=' or NUL) to strings without NUL"
                )
    # Strict: a lone surrogate is a bug in the caller, refused before anything is started.
    data = (
        stdin.encode("utf-8", "surrogateescape" if escape else "strict")
        if stdin is not None
        else None
    )
    return data


def _detail(failure: CallStatus, timeout: float, stdout_limit: int) -> str:
    if failure is CallStatus.OUTPUT_LIMIT:
        return f"stdout cap exceeded (cap {stdout_limit} bytes)"
    return f"{failure.value} after {timeout:g}s"


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    members = _group_member_states(pgid)
    # killpg(pgid, 0) succeeds for a group of unreaped zombies (a container without an init);
    # nothing is left to wait for then. Without /proc, or on any failure, the group is alive.
    return not members or any(state != "Z" for state in members)


def _parse_proc_stat(text: str) -> tuple[str, int] | None:
    """``(state, pgrp)`` from the text of ``/proc/<pid>/stat``, or None when it does not parse.
    The command name is in parentheses and may itself hold spaces and parentheses, so the
    fields are counted from the last ``)``."""
    rest = text[text.rfind(")") + 1 :].split()
    if len(rest) < 3 or not _SIGNED_INT.fullmatch(rest[2]):
        return None
    return rest[0], int(rest[2])


def _group_member_states(pgid: int, proc: str = "/proc") -> list[str] | None:
    """The states of the processes in group ``pgid`` from ``proc``, or None when ``proc`` cannot
    be read as expected."""
    try:
        names = [n for n in os.listdir(proc) if n.isdigit()]
    except OSError:
        return None
    states: list[str] = []
    for name in names:
        try:
            with open(f"{proc}/{name}/stat", encoding="utf-8", errors="replace") as handle:
                parsed = _parse_proc_stat(handle.read())
        except OSError:
            continue  # it exited meanwhile
        if parsed is None:
            return None
        if parsed[1] == pgid:
            states.append(parsed[0])
    return states


_NO_PROC: Any = object()  # sentinel: /proc cannot answer, ask ps


def _parse_proc_start(text: str) -> tuple[str, str] | None:
    """``(state, starttime)`` from the text of ``/proc/<pid>/stat`` (field 22, clock ticks since
    boot), or None when it does not parse. Fields are counted from the last ``)``."""
    rest = text[text.rfind(")") + 1 :].split()
    if len(rest) < 20 or not _ASCII_TICKS.fullmatch(rest[19]):
        return None
    return rest[0], rest[19]


def _proc_start(proc: str, pid: int) -> str | None:
    """The start-time token of a running process read from ``proc``, None when it is not running
    (missing or a zombie), ``_NO_PROC`` when ``proc`` cannot answer. The token carries the boot id
    when readable, so a pid and tick count repeated after a reboot do not match."""
    try:
        with open(f"{proc}/{pid}/stat", encoding="utf-8", errors="replace") as handle:
            parsed = _parse_proc_start(handle.read())
    except (FileNotFoundError, ProcessLookupError):
        # A missing entry means no such process only when /proc itself is there.
        return None if os.path.isdir(proc) and os.path.exists(f"{proc}/self") else _NO_PROC
    except OSError:
        return _NO_PROC
    if parsed is None:
        return _NO_PROC
    state, ticks = parsed
    if state in ("Z", "X"):
        return None
    try:
        with open(f"{proc}/sys/kernel/random/boot_id", encoding="ascii") as handle:
            boot = handle.read().strip().replace("-", "")[:8]
    except (OSError, ValueError) as exc:
        # Never a token of another shape: a holder that recorded "<boot>-<ticks>" would look dead.
        raise OSError(f"cannot read the boot id to identify process {pid}") from exc
    if not boot:
        raise OSError(f"the boot id is empty, cannot identify process {pid}")
    return f"{boot}-{ticks}"


def _parse_ps_start(text: str) -> str | None:
    """The start time from ``ps -o stat= -o lstart=`` output (``Ss   Tue Nov 25 10:00:00 2026``);
    None for a zombie. Output that holds no state and start time raises ``OSError``: ps failing
    with output is an error, not proof that the process is dead."""
    parts = text.strip().split(None, 1)
    if len(parts) != 2:
        raise OSError(f"cannot parse the ps output {text.strip()[:80]!r}")
    if parts[0][:1] in ("Z", "X"):
        return None
    return " ".join(parts[1].split())


# The program of the launcher a child goes through when SIGHUP, SIGINT or SIGTERM is ignored in
# this process (``nohup``, a background job): it resets the three to their default and then
# ``exec``s the real argv, so the child keeps its pid and its process group. A constant: no
# untrusted text is ever put into it, the argv travels only as separate arguments. Its arguments
# are the write end of a pipe (``argv[1]``, made close-on-exec by the launcher), ``1`` or ``0``
# (``argv[2]``: whether ``LC_CTYPE`` is in the child's environment), the value of ``LC_CTYPE``
# (``argv[3]``, empty when absent) and then the child's argv. The launcher interpreter coerces the
# C locale (PEP 538) and may rewrite ``LC_CTYPE`` (also a value the locale cannot use), so just
# before the ``exec`` it restores exactly the original: absent is removed, present is set again.
# Protocol, read by the parent to EOF: the launcher writes ``R`` just before the ``exec`` (a
# successful ``exec`` then closes the pipe); when anything fails it writes ``F`` and the errno, the
# message and the file name (one per line, errno 0 for an exception that is not an ``OSError``) and
# exits 127. The launcher is started with ``-I`` (which also ignores the ``PYTHON*`` variables of
# the launcher itself, as intended) and ``-S`` (the standard library only, no ``site``).
_LAUNCHER = (
    "import os, signal, sys\n"
    "fd = int(sys.argv[1])\n"
    "has_ctype = sys.argv[2] == '1'\n"
    "ctype = sys.argv[3]\n"
    "argv = sys.argv[4:]\n"
    "try:\n"
    "    os.set_inheritable(fd, False)\n"
    "    for name in ('SIGHUP', 'SIGINT', 'SIGTERM', 'SIGPIPE', 'SIGXFSZ'):\n"
    "        if hasattr(signal, name):  # the interpreter ignores SIGPIPE and SIGXFSZ itself\n"
    "            signal.signal(getattr(signal, name), signal.SIG_DFL)\n"
    "    if has_ctype:  # undo the locale coercion of the launcher interpreter (PEP 538)\n"
    "        os.environ['LC_CTYPE'] = ctype\n"
    "    else:\n"
    "        os.environ.pop('LC_CTYPE', None)\n"
    "    os.write(fd, b'R')\n"
    "    os.execvp(argv[0], argv)\n"
    "except BaseException as exc:\n"
    "    code = getattr(exc, 'errno', None) if isinstance(exc, OSError) else None\n"
    "    message = getattr(exc, 'strerror', None) if isinstance(exc, OSError) else None\n"
    "    text = '\\n'.join((str(code or 0), (message or str(exc)).replace('\\n', ' '), argv[0]))\n"
    "    try:\n"
    "        os.write(fd, b'F' + text.encode('utf-8', 'replace'))\n"
    "    finally:\n"
    "        os._exit(127)\n"
)

# How long the parent waits for the launcher to answer (seconds); read at call time.
_LAUNCHER_TIMEOUT = 60.0


def _terminal_signal_ignored() -> bool:
    return any(signal.getsignal(sig) is signal.SIG_IGN for sig in _TERMINAL_SIGNALS)


def _popen(
    argv: Sequence[str],
    has_stdin: bool,
    env: Mapping[str, str] | None,
    cwd: str | None,
    umask: int | None,
) -> subprocess.Popen[Any]:
    """Start a child in its own process group with the terminal signals at their default.

    No ``preexec_fn``: Python documents it as unsafe in a process with other threads, and the
    lease renewal runs in one. An ignored signal survives ``exec``, so when one of the three is
    ignored here (the ``nohup`` case) the child starts through ``_LAUNCHER``, a fresh interpreter
    that resets them and ``exec``s the argv (protocol in the comment of ``_LAUNCHER``); a handler
    needs no reset, ``exec`` does it. The parent waits for the launcher's answer at most
    ``_LAUNCHER_TIMEOUT`` seconds (then the launcher's group is killed and the call fails with
    ``ETIMEDOUT``). A launcher that fails, dies early or answers nonsense raises an ``OSError``
    naming ``argv[0]``, never a live handle. ``umask`` is set in the child only
    (``Popen(umask=)``, thread-safe). Raises ``OSError`` like ``Popen`` when the program cannot be
    started."""
    kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE if has_stdin else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": None if env is None else dict(env),
        "cwd": cwd,
        "process_group": 0,  # the child leads its own process group (pgid == pid)
        "close_fds": True,
        "umask": -1 if umask is None else umask,
    }
    if not _terminal_signal_ignored():
        return subprocess.Popen(list(argv), **kwargs)  # noqa: S603 - an argv, never a shell
    if not sys.executable:
        raise OSError("no interpreter to start the child with its signals reset")
    read_fd, write_fd = os.pipe()
    try:
        # Descriptors 0-2 may be closed in this process: keep both ends clear of them, or Popen
        # would dup2 a standard stream over the pass-through descriptor.
        read_fd = _move_above_stdio(read_fd)
    except BaseException:
        os.close(write_fd)
        raise
    try:
        write_fd = _move_above_stdio(write_fd)
    except BaseException:
        os.close(read_fd)
        raise
    try:
        ctype = (os.environ if env is None else env).get("LC_CTYPE")
        launcher = [
            sys.executable,
            "-I",
            "-S",
            "-c",
            _LAUNCHER,
            str(write_fd),
            "0" if ctype is None else "1",
            "" if ctype is None else ctype,
            *argv,
        ]
        try:
            popen = subprocess.Popen(launcher, pass_fds=(write_fd,), **kwargs)  # noqa: S603
        except OSError as exc:
            if exc.filename == sys.executable and argv:
                exc.filename = argv[0]
            raise
        finally:
            os.close(write_fd)
        try:
            answer = _read_launcher(read_fd, popen)
        except BaseException:
            _discard_launcher(popen)
            raise
    finally:
        os.close(read_fd)
    if answer == b"R":
        return popen
    name = argv[0] if argv else None
    popen.wait()
    for stream in (popen.stdin, popen.stdout, popen.stderr):
        if stream is not None:
            stream.close()
    if answer is None:
        raise OSError(errno.ETIMEDOUT, "the launcher did not start the child in time", name)
    if answer.startswith(b"RF"):  # the launcher said R, then the exec failed
        answer = answer[1:]
    if answer.startswith(b"F"):
        try:
            code, message, _ = answer[1:].decode("utf-8", "replace").split("\n", 2)
            failure = OSError(int(code), message, name)
        except ValueError:
            failure = OSError(0, "child launcher failed", name)
        raise failure
    raise OSError(0, "the launcher interpreter could not start the child", name)


def _discard_launcher(popen: subprocess.Popen[Any]) -> None:
    """Kill the launcher's process group, reap the launcher and close its pipes."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(popen.pid, signal.SIGKILL)
    popen.wait()
    for stream in (popen.stdin, popen.stdout, popen.stderr):
        if stream is not None:
            stream.close()


def _move_above_stdio(fd: int) -> int:
    """``fd`` itself when it is 3 or more, else a close-on-exec duplicate at 3 or more (``fd`` is
    closed)."""
    if fd >= 3:
        return fd
    try:
        return fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
    finally:
        os.close(fd)


def _read_launcher(read_fd: int, popen: subprocess.Popen[Any]) -> bytes | None:
    """Everything the launcher wrote, read to EOF; None when ``_LAUNCHER_TIMEOUT`` ran out (the
    launcher's group is then killed)."""
    deadline = time.monotonic() + _LAUNCHER_TIMEOUT
    chunks: list[bytes] = []
    # poll, not select: select() raises ValueError for a descriptor of FD_SETSIZE (1024) or more.
    poller = select.poll()
    poller.register(read_fd, select.POLLIN | select.POLLHUP | select.POLLERR)
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not poller.poll(math.ceil(remaining * 1000)):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(popen.pid, signal.SIGKILL)
            return None
        data = os.read(read_fd, 4096)
        if not data:
            return b"".join(chunks)
        chunks.append(data)


def _signal_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except ProcessLookupError:
        pass


def _text(data: bytes | bytearray, escape: bool = False) -> str:
    return bytes(data).decode("utf-8", "surrogateescape" if escape else "replace")


def discard_stream(stream: IO[str] | None) -> None:
    """Point a standard stream of the process at ``/dev/null`` after a failed write to it, so the
    bytes still buffered in ``stream`` cannot fail again when the interpreter flushes at exit
    (that would turn the exit status into 120 and print a traceback). Does nothing unless
    ``stream`` is the interpreter's own ``sys.__stdout__`` or ``sys.__stderr__`` (a test's capture
    object is left alone). Safe after any write failure: a descriptor that is open and failing is
    only being replaced for a process that is ending, and one that is closed is simply reopened."""
    if stream is None or stream not in (sys.__stdout__, sys.__stderr__):
        return
    try:
        fd = stream.fileno()
        null = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(null, fd)
        finally:
            os.close(null)
    except (OSError, ValueError):
        pass
