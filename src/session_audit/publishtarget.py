"""The checks of a ``retro publish`` target (interface, Retro publish, Targets: Command checks and
Directory checks; design.md D28, issue #42). Nothing is sent here: a ``command`` target's program
is looked at, never run, and a ``file`` target's directory is walked by descriptors, never written
(``probe_directory``, for ``validate``, is the one function that creates and removes two names).

Every check returns the closed reason ``target_unsafe`` (or None when the target passes); a probe
may also return ``link_unsupported``. The checks are hygiene against other users, not a defense
against a same-user process (interface, Residual risks of publishing): everything goes through the
gateway, ``lstat`` and descriptor walks only, never a path that is followed blindly.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import stat as statmod
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .gateway import CallStatus, DirHandle, Gateway
from .grammar import is_publication_id

__all__ = [
    "COMMAND_STDOUT_LIMIT",
    "TARGET_UNSAFE",
    "SendResult",
    "check_command",
    "check_directory",
    "open_directory",
    "probe_directory",
    "refused_directories",
    "resolve_file",
    "send_command",
    "send_file",
]

TARGET_UNSAFE = "target_unsafe"
LINK_UNSUPPORTED = "link_unsupported"
_MAX_SHEBANG = 256
# A file system that refuses hard links answers one of these (interface, File target).
_LINK_REFUSED = (errno.EPERM, errno.ENOTSUP, errno.ENOSYS, errno.EXDEV)
_ROOT = 0
_WRITABLE_BY_OTHERS = 0o022


class _Unsafe(Exception):
    """A check failed; the reason is always ``target_unsafe`` (nothing else is learned from it)."""


def _components(path: str) -> list[str]:
    """The paths from ``/`` down to ``path``: ``/``, ``/a``, ``/a/b``. A relative path is unsafe."""
    if not path.startswith("/") or "\x00" in path:
        raise _Unsafe
    parts = [p for p in path.split("/") if p]
    return ["/", *("/" + "/".join(parts[: i + 1]) for i in range(len(parts)))]


def _trusted_owner(owner: int, uid: int) -> bool:
    return owner in (uid, _ROOT)


def _check_walk(gateway: Gateway, path: str, *, executable: bool, final: bool) -> None:
    """Every component of ``path`` (as given, from ``/``) by ``lstat``: a directory owned by the
    user or root and neither group nor other writable (a sticky bit does not excuse it); a symlink
    owned by the user or root; with ``final`` the last entry is a regular file owned by the user or
    root and not writable by group or others, and with ``executable`` also executable."""
    uid = gateway.uid()
    steps = _components(path)
    for index, step in enumerate(steps):
        info = gateway.lstat(step)
        last = index == len(steps) - 1
        if not _trusted_owner(info.st_uid, uid):
            raise _Unsafe
        if statmod.S_ISLNK(info.st_mode):
            continue  # owned by the user or root; the realpath's own components are checked next
        if last and final:
            if not statmod.S_ISREG(info.st_mode) or info.st_mode & _WRITABLE_BY_OTHERS:
                raise _Unsafe
            if executable:
                needed = 0o100 if info.st_uid == uid else 0o011
                if not info.st_mode & needed:
                    raise _Unsafe
        elif not statmod.S_ISDIR(info.st_mode) or info.st_mode & _WRITABLE_BY_OTHERS:
            raise _Unsafe


def _check_file(gateway: Gateway, path: str, *, executable: bool) -> str:
    """``path`` as written and its realpath both pass ``_check_walk``; returns the realpath."""
    _check_walk(gateway, path, executable=executable, final=True)
    real = gateway.realpath(path)
    if real != path:
        _check_walk(gateway, real, executable=executable, final=True)
    return real


def _shebang(gateway: Gateway, real: str) -> str | None:
    """The interpreter path of a script (``#!`` and the first word), None for anything else. A
    relative interpreter is unsafe (it would resolve against the working directory)."""
    content = gateway.read_file(real, _MAX_SHEBANG)
    if not content.data.startswith(b"#!"):
        return None
    line = content.data[2:].split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
    words = line.split()
    if not words or not words[0].startswith("/"):
        raise _Unsafe
    return words[0]


def _expand(argument: str, home: str) -> str | None:
    """The path an ``argv`` entry names: it begins with ``/`` or exactly ``~/`` (expanded), else
    None (not a path: nothing is checked)."""
    if argument.startswith("/"):
        return argument
    if argument.startswith("~/"):
        return home.rstrip("/") + argument[1:]
    return None


def check_command(gateway: Gateway, argv: Sequence[str], home: str) -> str | None:
    """The command checks: ``argv[0]`` (as written and by its realpath), ``argv[1]`` when it
    begins with ``/`` or ``~/``, and the ``#!`` interpreter of a script ``argv[0]``. None when all
    pass, else ``target_unsafe``. Nothing is run."""
    try:
        real = _check_file(gateway, argv[0], executable=True)
        interpreter = _shebang(gateway, real)
        if interpreter is not None:
            _check_file(gateway, interpreter, executable=True)
        if len(argv) > 1:
            second = _expand(argv[1], home)
            if second is not None:
                _check_file(gateway, second, executable=False)
    except (_Unsafe, OSError, ValueError):
        return TARGET_UNSAFE
    return None


def refused_directories(
    env: Mapping[str, str],
    home: str,
    *,
    state_directory: str,
    config_directory: str,
    transcript_roots: Sequence[str],
) -> list[str]:
    """The directories a note may never be written in or under (identity is decided later, by
    ``(st_dev, st_ino)``): the state directory, the config directory, the transcript roots,
    ``~/.claude``, ``$CLAUDE_CONFIG_DIR`` when set, ``~/.ssh`` and ``~/.gnupg``. ``/`` and ``$HOME``
    are refused only as the target itself and are handled by the caller of the walk."""
    found = [
        state_directory,
        config_directory,
        *transcript_roots,
        f"{home}/.claude",
        f"{home}/.ssh",
        f"{home}/.gnupg",
    ]
    custom = env.get("CLAUDE_CONFIG_DIR", "")
    if custom.startswith("/") and "\x00" not in custom:
        found.append(custom)
    return list(dict.fromkeys(found))


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _identity_of(gateway: Gateway, path: str) -> tuple[int, int] | None:
    """The ``(st_dev, st_ino)`` of the directory ``path`` names, None when there is none (a
    missing refused location refuses nothing). Any other failure is unsafe."""
    try:
        handle = gateway.open_root(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return None
        raise _Unsafe from None
    try:
        return _identity(handle.stat())
    finally:
        handle.close()


def open_directory(
    gateway: Gateway, path: str, refused: Sequence[str], home: str
) -> tuple[DirHandle | None, str | None]:
    """Walk ``path`` from ``/`` by descriptors (every component opened ``O_NOFOLLOW`` relative to
    the previous one, so a swapped symlink is never followed) and check the directory rules of
    Retro publish, Targets. Returns the open handle of the directory and None, or None and
    ``target_unsafe``. The caller closes the handle."""
    handles: list[DirHandle] = []
    try:
        if not path.startswith("/") or "\x00" in path:
            raise _Unsafe
        parts = [p for p in path.split("/") if p]
        if not parts or any(p in (".", "..") for p in parts):
            raise _Unsafe
        if any(p.casefold() == ".claude" for p in parts):
            raise _Unsafe
        if gateway.realpath(path) != "/" + "/".join(parts):
            raise _Unsafe  # a symlink component, or a path that is not in its plain form
        uid = gateway.uid()
        handles.append(gateway.open_root("/"))
        walked = [_identity(handles[0].stat())]
        _ancestor(handles[0].stat(), uid)
        for index, part in enumerate(parts):
            handle = handles[-1].open_dir(os.fsencode(part))
            handles.append(handle)
            info = handle.stat()
            walked.append(_identity(info))
            if index == len(parts) - 1:
                if info.st_uid != uid or info.st_mode & _WRITABLE_BY_OTHERS:
                    raise _Unsafe
            else:
                _ancestor(info, uid)
        target = walked[-1]
        # "/" and $HOME are refused as the target only (everything lives below them).
        for plain in ("/", home):
            if _identity_of(gateway, plain) == target:
                raise _Unsafe
        for location in refused:
            identity = _identity_of(gateway, location)
            if identity is not None and identity in walked:
                raise _Unsafe
        result = handles.pop()
        return result, None
    except (_Unsafe, OSError, ValueError):
        return None, TARGET_UNSAFE
    finally:
        for handle in handles:
            handle.close()


def _ancestor(info: os.stat_result, uid: int) -> None:
    if (
        not statmod.S_ISDIR(info.st_mode)
        or not _trusted_owner(info.st_uid, uid)
        or info.st_mode & _WRITABLE_BY_OTHERS
    ):
        raise _Unsafe


def check_directory(gateway: Gateway, path: str, refused: Sequence[str], home: str) -> str | None:
    """The directory checks (``open_directory`` and close). None when the directory passes."""
    handle, reason = open_directory(gateway, path, refused, home)
    if handle is not None:
        handle.close()
    return reason


def probe_directory(gateway: Gateway, path: str, refused: Sequence[str], home: str) -> str | None:
    """``check_directory``, then the one write ``validate`` makes: a temporary file is created, a
    second name is linked to it, and both names are removed. ``link_unsupported`` when the link is
    refused (EPERM, ENOTSUP, ENOSYS, EXDEV), ``target_unsafe`` for any other failure, a failed
    removal of either name included (it leaves a stray file, whatever came before)."""
    handle, reason = open_directory(gateway, path, refused, home)
    if handle is None:
        return reason
    token = gateway.token_hex(6)
    first = f".session-audit-validate-{token}.tmp".encode()
    second = f".session-audit-validate-{token}.lnk".encode()
    created: list[bytes] = []
    outcome: str | None = None
    try:
        writer = handle.create_exclusive(first, 0o600)
        created.append(first)
        writer.close()
        try:
            handle.link(first, second)
            created.append(second)
        except OSError as exc:
            outcome = LINK_UNSUPPORTED if exc.errno in _LINK_REFUSED else TARGET_UNSAFE
    except OSError:
        outcome = TARGET_UNSAFE
    finally:
        for name in created:
            try:
                handle.unlink(name)
            except OSError:
                outcome = TARGET_UNSAFE  # a stray probe file is a hazard, whatever came before
        handle.close()
    return outcome


# --- sending (P17; interface, Retro publish, Targets) -------------------------------------------

COMMAND_STDOUT_LIMIT = 64 * 1024  # the command's stdout and stderr are read to this many bytes
STDERR_SHOWN = 4096
_REF = re.compile(r"[A-Za-z0-9._~:/?#@!$&'()*+,;=%\[\]-]{1,512}", re.ASCII)
_RETRO_ID = re.compile(r"ra-[a-z2-7]{8}", re.ASCII)
_MAX_JSON_DEPTH = 4
_EX_TEMPFAIL = 75
_WRITE_CHUNK = 1 << 16


@dataclass(frozen=True)
class SendResult:
    """What a send decided: the final ``state`` (``published``, ``failed`` or ``unknown``), its
    ``reason`` token (None for published), the command's ``ref`` (grammar-checked, or None), the
    closed ``warnings`` (``publish_ref_ignored``), stderr ``notes`` (tool text) and the command's
    stderr (untrusted: shown sanitized and only with ``--verbose``)."""

    state: str
    reason: str | None = None
    ref: str | None = None
    warnings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    stderr: str = ""


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise ValueError("duplicate key")
        found[key] = value
    return found


def _refuse_constant(_name: str) -> Any:
    raise ValueError("NaN and infinity are not JSON")


def _depth(value: object) -> int:
    if isinstance(value, dict):
        return 1 + max((_depth(v) for v in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((_depth(v) for v in value), default=0)
    return 0


def parse_ref(stdout: str) -> tuple[str | None, bool]:
    """``(ref, ignored)`` from a command's stdout: empty is ``(None, False)``; one strict JSON
    object (no duplicate keys, no NaN, depth at most 4) with an optional ``ref`` string of the ref
    grammar gives it; anything else is ``(None, True)`` (the publication stays published)."""
    if not stdout.strip():
        return None, False
    try:
        document = json.loads(
            stdout, object_pairs_hook=_no_duplicates, parse_constant=_refuse_constant
        )
    except (ValueError, RecursionError):
        return None, True
    if not isinstance(document, dict) or _depth(document) > _MAX_JSON_DEPTH:
        return None, True
    if "ref" not in document:
        return None, False
    ref = document["ref"]
    if not isinstance(ref, str) or not _REF.fullmatch(ref):
        return None, True
    return ref, False


def send_command(
    gateway: Gateway,
    argv: Sequence[str],
    *,
    timeout: float,
    payload: bytes,
    env: Mapping[str, str],
    cancel: threading.Event | None = None,
) -> SendResult:
    """Run the configured command: ``argv`` exactly as configured (never a shell), the payload on
    stdin, ``env`` as the whole environment, ``cwd`` ``/``, umask 077, its own process group ended
    at the timeout, on the output cap and after the leader exits. Maps the outcome to the states
    of Idempotency: exit 0 with every payload byte written and stdin closed cleanly is published;
    exit 0 otherwise is ``unknown/stdin_incomplete``; exit 75 is ``failed/not_sent``; a program
    that never ran is ``failed/spawn_failed``; any other exit, a timeout, a signal and the stdout
    cap are unknown."""
    result = gateway.run(
        list(argv),
        timeout=timeout,
        stdin=payload.decode("ascii"),
        env=dict(env),
        cwd="/",
        stdout_limit=COMMAND_STDOUT_LIMIT,
        cancel=cancel,
        reap_group=True,
        umask=0o077,
    )
    shown = result.stderr[:STDERR_SHOWN]
    notes: tuple[str, ...] = ()
    if result.reaped:
        notes = (f"{result.reaped} process(es) the command left in its group were ended",)
    if result.status is CallStatus.SPAWN_FAILED:
        return SendResult("failed", "spawn_failed", notes=notes)
    if result.status is CallStatus.TIMEOUT:
        interrupted = cancel is not None and cancel.is_set()
        return SendResult(
            "unknown",
            "interrupted" if interrupted else "command_timeout",
            notes=notes,
            stderr=shown,
        )
    if result.status is CallStatus.OUTPUT_LIMIT:
        return SendResult("unknown", "output_limit", notes=notes, stderr=shown)
    if result.status is CallStatus.SIGNALED:
        return SendResult("unknown", "command_signaled", notes=notes, stderr=shown)
    if result.returncode == _EX_TEMPFAIL:
        return SendResult("failed", "not_sent", notes=notes, stderr=shown)
    if result.returncode != 0:
        return SendResult("unknown", "command_failed", notes=notes, stderr=shown)
    if not result.stdin_complete:
        return SendResult("unknown", "stdin_incomplete", notes=notes, stderr=shown)
    ref, ignored = parse_ref(result.stdout)
    return SendResult(
        "published",
        ref=ref,
        warnings=("publish_ref_ignored",) if ignored else (),
        notes=notes,
        stderr=shown,
    )


def note_names(retro_id: str, publication_id: str) -> tuple[bytes, bytes]:
    """``(temporary, final)`` names of a note, after both ids are checked against their grammars
    (a path is never built from anything else)."""
    if not _RETRO_ID.fullmatch(retro_id) or not is_publication_id(publication_id):
        raise ValueError("a note name is built from a retro id and a publication id only")
    return f".{publication_id}.tmp".encode("ascii"), f"{retro_id}-{publication_id}.md".encode(
        "ascii"
    )


def _matches(gateway: Gateway, handle: DirHandle, name: bytes, payload: bytes) -> bool:
    """Whether ``name`` is a regular file of the user whose size and SHA-256 equal ``payload``."""
    try:
        info = handle.lstat(name)
        if not statmod.S_ISREG(info.st_mode) or info.st_uid != gateway.uid():
            return False
        if info.st_size != len(payload):
            return False
        reader = handle.open_file(name)
    except OSError:
        return False
    try:
        gateway.set_blocking(reader)
        data = reader.read(len(payload) + 1)
    except OSError:
        return False
    finally:
        reader.close()
    return data == payload


def _write_all(writer: Any, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = writer.write(view[:_WRITE_CHUNK])
        if not written:
            raise OSError(errno.EIO, "short write")
        view = view[written:]


def _unlink(handle: DirHandle, name: bytes) -> bool:
    try:
        handle.unlink(name)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def send_file(
    gateway: Gateway, handle: DirHandle, retro_id: str, publication_id: str, payload: bytes
) -> SendResult:
    """Write the note through the directory descriptor: a temporary name created exclusively
    (``O_EXCL | O_NOFOLLOW``, mode 0600), the payload written in full and synced, then a hard link
    to the final name, which never replaces (``EEXIST`` is ``failed/target_exists``; a refusal of
    hard links is ``failed/link_unsupported``, never a rename). After the link the publication is
    published; a failed unlink or sync is only a note."""
    temporary, final = note_names(retro_id, publication_id)
    try:
        writer = handle.create_exclusive(temporary, 0o600)
    except OSError:
        return SendResult("failed", "write_failed")  # not ours: nothing to remove
    try:
        return _write_note(gateway, handle, writer, temporary, final, payload)
    except BaseException:
        # A signal (or anything else) mid-send: the temporary name this call created holds the
        # payload and is removed, never left behind. A note already linked stays (the caller ends
        # the row ``unknown``, the safe direction).
        with contextlib.suppress(Exception):
            writer.close()
        with contextlib.suppress(Exception):
            _unlink(handle, temporary)
        raise


def _write_note(
    gateway: Gateway,
    handle: DirHandle,
    writer: Any,
    temporary: bytes,
    final: bytes,
    payload: bytes,
) -> SendResult:
    try:
        _write_all(writer, payload)
        gateway.fsync_file(writer)
    except (OSError, ValueError):
        writer.close()
        _unlink(handle, temporary)
        return SendResult("failed", "write_failed")
    try:
        writer.close()
    except OSError:
        _unlink(handle, temporary)
        return SendResult("failed", "write_failed")
    try:
        handle.link(temporary, final)
    except OSError as exc:
        if exc.errno == errno.EEXIST:
            _unlink(handle, temporary)
            return SendResult("failed", "target_exists")
        if exc.errno in _LINK_REFUSED:
            _unlink(handle, temporary)
            return SendResult("failed", "link_unsupported")
        landed = _matches(gateway, handle, final, payload)
        _unlink(handle, temporary)
        if landed:
            return SendResult("published")
        return SendResult("failed", "write_failed")
    notes: list[str] = []
    if not _unlink(handle, temporary):
        notes.append("the temporary note name could not be removed")
    try:
        handle.fsync()
    except OSError:
        notes.append("the note directory could not be synced")
    return SendResult("published", notes=tuple(notes))


def resolve_file(
    gateway: Gateway,
    handle: DirHandle,
    retro_id: str,
    publication_id: str,
    payload_sha256: str,
    payload_bytes: int,
) -> tuple[str, str | None, bool]:
    """Look at the note of a dead ``sending`` file row, outside the write lock: ``(state, reason,
    unlinked)``. ``published`` when ``<retro_id>-<id>.md`` is a regular file of the user whose size
    and SHA-256 equal the row's, ``failed/runner_lost`` when no entry has that name, else
    ``unknown/runner_lost``. The row's stale temporary name is unlinked (``unlinked`` is False when
    that failed: the caller prints a warning)."""
    temporary, final = note_names(retro_id, publication_id)
    state: tuple[str, str | None]
    try:
        info = handle.lstat(final)
    except FileNotFoundError:
        state = ("failed", "runner_lost")
    except OSError:
        state = ("unknown", "runner_lost")
    else:
        same = (
            statmod.S_ISREG(info.st_mode)
            and info.st_uid == gateway.uid()
            and info.st_size == payload_bytes
            and _digest(gateway, handle, final, payload_bytes) == payload_sha256
        )
        state = ("published", None) if same else ("unknown", "runner_lost")
    return state[0], state[1], _unlink(handle, temporary)


def _digest(gateway: Gateway, handle: DirHandle, name: bytes, size: int) -> str | None:
    try:
        reader = handle.open_file(name)
    except OSError:
        return None
    try:
        gateway.set_blocking(reader)
        data = reader.read(size + 1)
    except OSError:
        return None
    finally:
        reader.close()
    return hashlib.sha256(data).hexdigest()
