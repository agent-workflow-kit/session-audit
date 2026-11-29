"""The retro's files under the state directory (Order of checks steps 14 and 15; issues #26, #44).

``digests/<retro_id>/digest.md``, ``manifest.json`` and ``context.json`` (step 14, before the
``pre-retro`` hook: the stored run files a resume reads), ``prompts/<retro_id>/prompt.md`` (step
15), and the path of ``outcomes/<retro_id>.json`` (written by claude-session, never by the tool).
Every directory is created 0700 and every file 0600 through the gateway, never through a symlink:

* an existing parent (``digests``, ``prompts``, ``outcomes``) must be a real directory of this
  user with mode exactly 0700; the retro's own directory must not exist yet (a random id never
  collides, so a pre-existing path is hostile or stale: refused, never followed, never changed);
* a file is written to a temporary name in the retro's directory (``O_EXCL`` by name; a file that
  already exists is refused), flushed and ``fsync``-ed, then atomically replaced onto its final
  name (``Gateway.replace`` also syncs the directory), so a reader never sees a partial file;
* a failure (a full disk, a refused path) removes what THIS call created and raises
  ``FilesError``; ``delete_local`` is the idempotent removal by retro id that the cleanup and
  the recovery of #27 use (it never follows a symlink and leaves what it cannot prove its own).

The prompt holds the retro id, the run token, the digest hash and the input paths relative to the
session directory: no transcript text.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat as statmod
from dataclasses import dataclass
from typing import BinaryIO

from .errors import CliError
from .fencing import FencedDigest
from .gateway import DirHandle, Gateway
from .removal import remove_tree
from .retrocontext import CONTEXT_NAME
from .store import DIR_MODE, FILE_MODE

__all__ = [
    "DIGESTS",
    "OUTCOMES",
    "PROMPTS",
    "DigestFiles",
    "FilesError",
    "RunFiles",
    "delete_local",
    "outcome_path",
    "read_digest",
    "prompt_text",
    "write_digest_files",
    "write_prompt_file",
]

DIGESTS = "digests"
PROMPTS = "prompts"
OUTCOMES = "outcomes"
RETRO_ID = re.compile(r"ra-[a-z2-7]{8}", re.ASCII)


class FilesError(Exception):
    """A step 15 file could not be written. ``retryable`` is true for a full disk or a read-only
    file system (the user can fix that), false for a refused path."""

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class DigestFiles:
    digest: str
    manifest: str
    context: str


@dataclass(frozen=True)
class RunFiles:
    prompt: str
    digest: str
    manifest: str
    outcome: str


def outcome_path(state: str, retro_id: str) -> str:
    return os.path.join(state, OUTCOMES, f"{retro_id}.json")


def prompt_text(retro_id: str, run_token: str, digest_sha256: str) -> str:
    """The prompt file: ids, a token, a hash and relative paths only."""
    return (
        f"retro_id: {retro_id}\n"
        f"run_token: {run_token}\n"
        f"digest_sha256: {digest_sha256}\n"
        "inputs:\n"
        "- inputs/1/digest.md\n"
        "- inputs/1/manifest.json\n"
    )


def _check_private(gateway: Gateway, path: str) -> None:
    try:
        info = gateway.lstat(path)
    except OSError as exc:
        raise FilesError("a directory of the state directory cannot be read") from exc
    if (
        not statmod.S_ISDIR(info.st_mode)
        or info.st_uid != gateway.uid()
        or statmod.S_IMODE(info.st_mode) != DIR_MODE
    ):
        raise FilesError("a directory of the state directory is not a private directory")


def _ensure_parent(gateway: Gateway, path: str) -> bool:
    """``path`` exists as a private directory: created 0700 when absent, checked when present.
    True when this call created it."""
    created = False
    try:
        gateway.lstat(path)
    except FileNotFoundError:
        try:
            gateway.mkdir(path, DIR_MODE)
            created = True
        except FileExistsError:
            pass  # a concurrent run made it: checked below like any existing one
        except OSError as exc:
            raise _disk(exc) from exc
    except OSError as exc:
        raise FilesError("a directory of the state directory cannot be read") from exc
    _check_private(gateway, path)
    return created


def _disk(exc: OSError) -> FilesError:
    full = exc.errno in (28, 122, 30)  # ENOSPC, EDQUOT, EROFS
    return FilesError("a file of the retro cannot be written", retryable=full)


def _write_file(gateway: Gateway, directory: str, name: str, data: bytes) -> None:
    """Write ``data`` to ``directory/name`` (0600): a temporary file, then an atomic replace."""
    final = os.path.join(directory, name)
    temporary = os.path.join(directory, f".{name}.tmp-{gateway.token_hex(8)}")
    handle: BinaryIO | None = None
    created = False
    try:
        try:
            gateway.lstat(temporary)
        except FileNotFoundError:
            pass
        else:
            raise FilesError("a temporary file of the retro already exists")
        handle = gateway.open_private(temporary, create=True, mode=FILE_MODE)
        created = True
        info = gateway.fstat(handle)
        if not statmod.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != 0:
            raise FilesError("a temporary file of the retro is not a fresh regular file")
        view = memoryview(data)
        while view:
            view = view[handle.write(view) :]
        os.fsync(handle.fileno())
        handle.close()
        handle = None
        gateway.replace(temporary, final)
        created = False
    except FilesError:
        raise
    except OSError as exc:
        raise _disk(exc) from exc
    finally:
        if handle is not None:
            handle.close()
        if created:
            _unlink(gateway, directory, os.path.basename(temporary))


def _unlink(gateway: Gateway, directory: str, name: str) -> None:
    try:
        handle = gateway.open_root(directory)
    except OSError:
        return
    try:
        handle.unlink(name.encode())
    except OSError:
        pass
    finally:
        handle.close()


def _sync_directory(gateway: Gateway, path: str) -> None:
    """``fsync`` of the directory ``path`` (its entries: created and replaced names)."""
    try:
        handle = gateway.open_root(path)
        try:
            handle.fsync()
        finally:
            handle.close()
    except OSError as exc:
        raise _disk(exc) from exc


def _make_directory(gateway: Gateway, parent: str, name: str, made: list[str]) -> str:
    path = os.path.join(parent, name)
    try:
        gateway.mkdir(path, DIR_MODE)
    except FileExistsError:
        raise FilesError("a directory of the retro already exists") from None
    except OSError as exc:
        raise _disk(exc) from exc
    made.append(path)
    return path


def _remove_made(gateway: Gateway, made: list[str]) -> None:
    for path in reversed(made):
        parent, name = os.path.dirname(path), os.path.basename(path)
        try:
            handle = gateway.open_root(parent)
        except OSError:
            continue
        try:
            remove_tree(gateway, handle, name.encode())
        except OSError:
            pass
        finally:
            handle.close()


def check_digest_hash(fenced: FencedDigest) -> None:
    """``digest_sha256`` and the manifest's equal the SHA-256 of the digest bytes (``CliError``
    ``internal`` otherwise); checked before the retro is marked running."""
    sha = hashlib.sha256(fenced.digest_bytes).hexdigest()
    if sha != fenced.digest_sha256 or fenced.manifest.get("digest_sha256") != sha:
        raise CliError("internal", "the digest hash does not match its manifest")


def write_digest_files(
    gateway: Gateway, state: str, retro_id: str, fenced: FencedDigest, context: bytes
) -> DigestFiles:
    """Step 14's files: ``digests/<retro_id>/`` with ``digest.md``, ``manifest.json`` and
    ``context.json``, written before the ``pre-retro`` hook. ``digest_sha256`` of the manifest
    equals the SHA-256 of the written digest bytes (checked here, an internal error otherwise).
    Raises ``FilesError`` after removing what this call created."""
    check_digest_hash(fenced)
    made: list[str] = []
    try:
        created_digests = _ensure_parent(gateway, os.path.join(state, DIGESTS))
        digest_dir = _make_directory(gateway, os.path.join(state, DIGESTS), retro_id, made)
        _write_file(gateway, digest_dir, "digest.md", fenced.digest_bytes)
        _write_file(gateway, digest_dir, "manifest.json", fenced.manifest_bytes)
        _write_file(gateway, digest_dir, CONTEXT_NAME, context)
        # the names themselves must survive a crash before the row anchors the directory
        _sync_directory(gateway, digest_dir)
        _sync_directory(gateway, os.path.dirname(digest_dir))
        if created_digests:  # the new ``digests`` entry itself must be durable too
            _sync_directory(gateway, state)
    except BaseException:
        _remove_made(gateway, made)
        raise
    return DigestFiles(
        os.path.join(digest_dir, "digest.md"),
        os.path.join(digest_dir, "manifest.json"),
        os.path.join(digest_dir, CONTEXT_NAME),
    )


def write_prompt_file(gateway: Gateway, state: str, retro_id: str, text: str) -> str:
    """Step 15's file: ``prompts/<retro_id>/prompt.md`` (``prompt_text``); the ``outcomes`` parent
    is checked or created so claude-session can write there. Raises ``FilesError`` after removing
    what this call created (the digest directory is not this call's). Returns the prompt path."""
    made: list[str] = []
    try:
        for parent in (PROMPTS, OUTCOMES):
            _ensure_parent(gateway, os.path.join(state, parent))
        prompt_dir = _make_directory(gateway, os.path.join(state, PROMPTS), retro_id, made)
        _write_file(gateway, prompt_dir, "prompt.md", text.encode("ascii"))
    except BaseException:
        _remove_made(gateway, made)
        raise
    return os.path.join(prompt_dir, "prompt.md")


def _open_parent(gateway: Gateway, state: str, parent: str) -> DirHandle | None:
    """``<state>/<parent>`` opened through the state directory with ``O_NOFOLLOW`` (a symlinked
    parent is never entered). None when it does not exist; ``OSError`` for a symlink or a
    non-directory."""
    try:
        root = gateway.open_root(state)
    except FileNotFoundError:
        return None
    try:
        return root.open_dir(parent.encode())
    except FileNotFoundError:
        return None
    finally:
        root.close()


def delete_local(gateway: Gateway, state: str, retro_id: str, *, apply: bool = True) -> bool:
    """Remove ``prompts/<retro_id>/`` and ``outcomes/<retro_id>.json``; True when both are gone
    (Collect and cleanup, ``delete_local``). Idempotent; never follows a symlink, a symlinked
    ``prompts`` or ``outcomes`` included (that is "not clean", nothing is deleted through it). The
    digest directory stays until its retention expires. An id that is not a retro id removes
    nothing (False). With ``apply=False`` nothing is removed and the answer is the one a real
    removal would give (the planning form)."""
    if not RETRO_ID.fullmatch(retro_id):
        return False
    clean = True
    for parent, name in ((PROMPTS, retro_id), (OUTCOMES, f"{retro_id}.json")):
        try:
            handle = _open_parent(gateway, state, parent)
        except OSError:
            clean = False
            continue
        if handle is None:
            continue
        try:
            clean &= remove_tree(gateway, handle, name.encode(), apply=apply)
        except OSError:
            clean = False
        finally:
            handle.close()
    return clean


def remove_digest(gateway: Gateway, state: str, retro_id: str, *, apply: bool = True) -> bool:
    """Remove ``digests/<retro_id>/`` (a retro that never ran has no use for its digest); a
    symlinked ``digests`` is not entered (False). An id that is not a retro id removes nothing
    (False). ``apply=False`` is the planning form (see ``delete_local``)."""
    if not RETRO_ID.fullmatch(retro_id):
        return False
    try:
        handle = _open_parent(gateway, state, DIGESTS)
    except OSError:
        return False
    if handle is None:
        return True
    try:
        return remove_tree(gateway, handle, retro_id.encode(), apply=apply)
    except OSError:
        return False
    finally:
        handle.close()


DIGEST_READ_MAX = 1024 * 1024  # the ``digest`` string of ``retro show --json`` holds at most this


def read_digest(gateway: Gateway, state: str, retro_id: str) -> bytes | None:
    """The bytes of ``digests/<retro_id>/digest.md`` (at most ``DIGEST_READ_MAX``), or None when it
    is not there (pruned) or cannot be read as a plain file of this user: no symlink is followed
    on the way, and an id that is not a retro id reads nothing."""
    if not RETRO_ID.fullmatch(retro_id):
        return None
    try:
        parent = _open_parent(gateway, state, DIGESTS)
    except OSError:
        return None
    if parent is None:
        return None
    try:
        directory = parent.open_dir(retro_id.encode())
        try:
            handle = directory.open_file(b"digest.md")
            try:
                info = gateway.fstat(handle)
                if not statmod.S_ISREG(info.st_mode) or info.st_uid != gateway.uid():
                    return None
                gateway.set_blocking(handle)
                return handle.read(DIGEST_READ_MAX)
            finally:
                handle.close()
        finally:
            directory.close()
    except OSError:
        return None
    finally:
        parent.close()
