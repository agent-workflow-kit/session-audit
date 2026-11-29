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

import errno
import os
import stat as statmod
from collections.abc import Mapping, Sequence

from .gateway import DirHandle, Gateway

__all__ = [
    "TARGET_UNSAFE",
    "check_command",
    "check_directory",
    "open_directory",
    "probe_directory",
    "refused_directories",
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
