"""``retro resume``: the checks and the transition of a new attempt (interface, Retro resume; issue
#44, PR 2).

* ``read_snapshot`` is R5 and R6 (and, inside the transaction, the re-check of R12): the retro is
  loaded through ``retroview.load_retro`` (a row that does not fit is exit 10, as ``retro show``),
  then the eligibility refusals run in the order of the interface (``not_resumable``, ``in_use``,
  ``resume_limit``, the sandbox rule, ``cleanup_pending``, ``already_running``, ``key_answered``).
* ``check_run_files`` is R9 and R13: ``digests/<id>/`` is opened through descriptors from the state
  directory (``O_NOFOLLOW`` at every component), each of the three files must be a regular file of
  this user with one link and mode 0600, and the hashes chain: the row anchors ``context.json``,
  the context anchors ``digest.md`` and ``manifest.json``. Every failure is one of four reasons
  (``RUN_FILES_REASONS``); an I/O error is ``FilesError`` (exit 12 ``store_unwritable``).
* ``begin_attempt`` is R12: one ``BEGIN IMMEDIATE`` transaction re-reads the row, repeats the
  refusals, checks the daily limit, archives the current attempt into ``retro_attempts`` and
  updates the row to the new attempt with this process's lease. Archive and update commit
  together, so a crash leaves either the old row (and no archive row) or the new row (and the
  archive of the old attempt): ``retro show`` never sees a gap.

Nothing here reads a transcript, digests again or touches claude-session: the new attempt runs over
exactly the stored bytes.
"""

from __future__ import annotations

import errno
import hashlib
import json
import re
import sqlite3
import stat as statmod
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, BinaryIO

from . import errors, lease, redact, retro, retrostate
from .command import Context
from .digest import ITEM_KINDS
from .fencing import FINDING_CATEGORIES, LIMITS, TARGET_CLASSES, SectionHash
from .gateway import DirHandle, Gateway
from .grammar import is_csession_id
from .harness import Invalid, strict_loads
from .retrocontext import CONTEXT_NAME, CONTEXT_VERSION, KEYS, marker_hash
from .retrofiles import DIGESTS, FilesError
from .retrokey import retro_key
from .retrooutcome import RUN_FILES_REASONS
from .retrostate import Retro
from .retroview import load_retro, valid_coverage, valid_metrics, valid_skipped

__all__ = [
    "CONTEXT_LIMIT",
    "ELIGIBLE_STATES",
    "MANIFEST_LIMIT",
    "ResumePrepared",
    "RowFacts",
    "RunFilesError",
    "Snapshot",
    "StoredRun",
    "begin_attempt",
    "check_run_files",
    "read_snapshot",
]

ELIGIBLE_STATES = ("failed", "escalated")
CONTEXT_LIMIT = 8 * 1024 * 1024  # ``context.json`` is at most this large
MANIFEST_LIMIT = 16 * 1024 * 1024  # a stored manifest above this is never read
_CHUNK = 1024 * 1024
_SHA = re.compile(r"[0-9a-f]{64}", re.ASCII)
_RUN_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,128}", re.ASCII)
_RETRO_ID = re.compile(r"ra-[a-z2-7]{8}", re.ASCII)
_REF = re.compile(r"s([1-9][0-9]{0,1}|[1-4][0-9]{2}|500)", re.ASCII)
_ITEM_REF = re.compile(r"s([1-9][0-9]{0,1}|[1-4][0-9]{2}|500)\.i[0-9]{3,6}", re.ASCII)
_SESSION_ID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.ASCII)
_MAX_DEPTH = 8


class RunFilesError(Exception):
    """The stored run files fail the check: ``reason`` is one of ``RUN_FILES_REASONS``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        if reason not in RUN_FILES_REASONS:  # pragma: no cover - a programming error
            raise ValueError(reason)
        self.reason = reason


_AGAIN_HINT = "retro run --again"


def _refused(
    reason: str, message: str, retro_id: str, *, hint: str | None = None, **extra: Any
) -> errors.CliError:
    return errors.CliError(
        "refused",
        message,
        details={"reason": reason, "retro_id": retro_id, **extra},
        hint=hint,
    )


def not_found(retro_id: str, message: str = "the stored retro does not fit the documented layout"):
    return errors.CliError("not_found", message, details={"id": retro_id})


# --- the row: what R6 reads and R9 anchors ------------------------------------------------------


@dataclass(frozen=True)
class RowFacts:
    """The columns of the retro row the run files check anchors on, and the fields of the key."""

    id: str
    key: str
    skill: str
    model: str | None
    mode: str
    run_token: str | None
    digest_sha256: str | None
    context_sha256: str | None


@dataclass(frozen=True)
class Snapshot:
    """R5 and R6: the Retro object and the row facts of a retro that may be resumed."""

    retro: dict[str, Any]
    facts: RowFacts

    @property
    def id(self) -> str:
        return str(self.retro["id"])

    @property
    def attempt(self) -> int:
        return int(self.retro["attempt"])

    @property
    def position(self) -> tuple[str, str | None, int]:
        """What R12 compares with what R6 read: state, reason and attempt."""
        return self.retro["state"], self.retro["reason"], self.attempt


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(row[1] == column for row in conn.execute(f"PRAGMA table_info({table})"))  # noqa: S608


def _facts(conn: sqlite3.Connection, found: Mapping[str, Any]) -> tuple[RowFacts, Any]:
    """The anchor columns and the raw lease. A store that never took migration 4400 (a dry run
    reads without migrating) has no ``context_sha256``: no retro of it is resumable."""
    has_context = _has_column(conn, "retros", "context_sha256")
    row = conn.execute(
        "SELECT run_token, digest_sha256, "
        + ("context_sha256" if has_context else "NULL")
        + ", lease_pid, lease_start, lease_expires_at FROM retros WHERE id = ?",
        (found["id"],),
    ).fetchone()
    run_token, digest_sha256, context_sha256 = row[0], row[1], row[2]
    facts = RowFacts(
        found["id"],
        found["key"],
        found["skill"],
        found["model"],
        found["mode"],
        run_token if isinstance(run_token, str) and _RUN_TOKEN.fullmatch(run_token) else None,
        digest_sha256 if isinstance(digest_sha256, str) and _SHA.fullmatch(digest_sha256) else None,
        context_sha256
        if isinstance(context_sha256, str) and _SHA.fullmatch(context_sha256)
        else None,
    )
    return facts, tuple(row[3:6])


# The outcomes claude-session records for a run that ended in its launch phase: the model never
# ran, so such an end proves nothing about the sandbox (the run stores the token, ``retrolaunch``
# ``_collected_columns``, though no status was collected and ``sandbox`` stays null).
LAUNCH_OUTCOMES = ("not-started", "vetoed", "escalated")

# A failed attempt that left neither ``sandbox`` nor ``outcome`` is proven to have stopped before
# the model only by its reason or by the lack of a recorded session id: ``session_not_started`` (a
# launch-phase end, or the R16 staged-input mismatch, both before ``exec``), or any reason with no
# session id (``exec`` needs it; a ``start`` that failed is ``claude_session_error``). With a
# recorded session id, ``claude_session_error`` is any result outside the outcome table, so ``exec``
# may have run and its state been lost (a timeout, an output that does not parse, a ``status`` that
# failed), and ``runner_lost`` is a crash that may have been mid-run: both fail closed.


def _ran_unsandboxed(
    sandbox_active: object, outcome: object, state: object, reason: object, csession_id: object
) -> bool:
    """The sandbox rule (Retro resume, Eligibility): ``sandbox`` false, or null while the session
    ran (``outcome`` set to a session-phase outcome), or null with no outcome on a failed attempt
    whose run state was lost (``claude_session_error`` or ``runner_lost``, with a recorded
    session id), is not resumable. A launch-phase end (null ``sandbox`` and no outcome with another
    reason, or one of ``LAUNCH_OUTCOMES``) is."""
    if sandbox_active is False:
        return True
    if sandbox_active is not None:
        return False
    if outcome is not None:
        return outcome not in LAUNCH_OUTCOMES
    if state != "failed":
        return False
    # ``exec`` needs a recorded session id, so a failed attempt with none never ran the model
    # (a ``start`` that failed reports ``claude_session_error`` too): it stays resumable.
    return reason in ("claude_session_error", "runner_lost") and csession_id is not None


def read_snapshot(ctx: Context, conn: sqlite3.Connection, retro_id: str) -> Snapshot:
    """R5 (the row) and R6 (the refusals, in the order of the interface) on ``conn``. Raises
    ``not_found`` (exit 10) for a missing row or one that does not fit, and ``refused`` (exit 20)
    for every eligibility refusal; each carries ``details.retro_id``."""
    found = load_retro(conn, retro_id)
    if found is None:
        exists = conn.execute("SELECT 1 FROM retros WHERE id = ?", (retro_id,)).fetchone()
        raise not_found(retro_id) if exists else not_found(retro_id, "no such retro")
    facts, raw_lease = _facts(conn, found)
    if found["state"] not in ELIGIBLE_STATES:
        raise _refused(
            "not_resumable",
            "the retro is not failed or escalated, so it cannot be resumed",
            retro_id,
        )
    state = retro._lease_of(raw_lease)
    if state is not None and lease.is_live(ctx.gateway, state):
        raise _refused("in_use", "the retro's run is live", retro_id)
    limit = ctx.settings.retro.max_attempts
    if found["attempt"] >= limit:
        raise _refused(
            "resume_limit", "the retro has reached retro.max_attempts", retro_id, limit=limit
        )
    ran_bare = any(
        _ran_unsandboxed(
            a["sandbox_active"], a["outcome"], a["state"], a["reason"], a["csession_id"]
        )
        for a in (found, *found["attempts"])
    )
    if ran_bare:
        raise _refused(
            "not_resumable",
            "an attempt of the retro ran without a confirmed sandbox; run it again with --again",
            retro_id,
            hint=_AGAIN_HINT,
        )
    if conn.execute(
        "SELECT 1 FROM retro_artifacts WHERE retro_id = ?", (retro_id,)
    ).fetchone():  # a failed retro never stored an artifact: a damaged row, never resumed
        raise _refused("not_resumable", "the retro holds a stored artifact", retro_id)
    if conn.execute(
        "SELECT 1 FROM retro_sessions WHERE retro_id = ? AND forgotten_at IS NULL "
        "AND cleanup_state <> 'skipped' LIMIT 1",
        (retro_id,),
    ).fetchone():
        raise _refused(
            "cleanup_pending", "an earlier session of the retro is not forgotten yet", retro_id
        )
    # TODO(#44): PR 3 also refuses a pending ``retro_agents`` row of the retro (interactive resume).
    key_state = retro.lookup_key(ctx, conn, found["key"])
    if key_state.running is not None:
        raise _refused("already_running", "a retro with the same key is running", key_state.running)
    if key_state.reused is not None:
        raise _refused(
            "key_answered",
            "a done retro with the same key answers it",
            key_state.reused["id"],
            hint=_AGAIN_HINT,
        )
    return Snapshot(found, facts)


# --- R9 and R13: the stored run files ----------------------------------------------------------


@dataclass(frozen=True)
class StoredRun:
    """The stored run files after the check: the values the new attempt runs with."""

    run_token: str
    digest_sha256: str
    digest_bytes: int
    manifest_sha256: str
    manifest_bytes: int
    digest_path: str
    manifest_path: str
    manifest: dict[str, Any] = field(repr=False)
    metrics: dict[str, int | float] = field(repr=False)
    skipped: list[dict[str, str]] = field(repr=False)
    sections: tuple[SectionHash, ...] = field(repr=False)


def _io_error() -> FilesError:
    return FilesError("a stored run file cannot be read")


def _classify(exc: OSError) -> RunFilesError:
    """An ``OSError`` of an open: a path that is gone is ``digest_missing``, a symlink, a
    non-directory, a directory where a file belongs, or a path this user may not open or that is
    not a regular file (``EACCES``, ``EPERM``, ``ENXIO``, ``ENODEV``) is ``digest_mismatch``;
    every other error is an I/O error."""
    if exc.errno == errno.ENOENT:
        return RunFilesError("digest_missing")
    if exc.errno in (
        errno.ELOOP,
        errno.ENOTDIR,
        errno.EISDIR,
        errno.EACCES,
        errno.EPERM,
        errno.ENXIO,
        errno.ENODEV,
    ):
        return RunFilesError("digest_mismatch")
    raise _io_error() from exc


def _private_dir(gateway: Gateway, handle: DirHandle) -> None:
    info = handle.stat()
    if (
        not statmod.S_ISDIR(info.st_mode)
        or info.st_uid != gateway.uid()
        or statmod.S_IMODE(info.st_mode) != 0o700
    ):
        raise RunFilesError("digest_mismatch")


def _open_directory(gateway: Gateway, state: str, retro_id: str) -> DirHandle:
    """``<state>/digests/<retro_id>/`` through descriptors, no symlink followed."""
    try:
        root = gateway.open_root(state)
    except OSError as exc:
        raise _io_error() from exc
    try:
        try:
            parent = root.open_dir(DIGESTS.encode())
        except OSError as exc:
            raise _classify(exc) from exc
    finally:
        root.close()
    try:
        _private_dir(gateway, parent)
        try:
            directory = parent.open_dir(retro_id.encode())
        except OSError as exc:
            raise _classify(exc) from exc
    finally:
        parent.close()
    try:
        _private_dir(gateway, directory)
    except BaseException:
        directory.close()
        raise
    return directory


def _open_file(gateway: Gateway, directory: DirHandle, name: str) -> tuple[BinaryIO, int]:
    """One of the three files: a regular file of this user, one link, mode 0600. Returns the open
    handle and its size."""
    try:
        handle = directory.open_file(name.encode())
    except OSError as exc:
        raise _classify(exc) from exc
    try:
        info = gateway.fstat(handle)
        if (
            not statmod.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != gateway.uid()
            or statmod.S_IMODE(info.st_mode) != 0o600
        ):
            raise RunFilesError("digest_mismatch")
        gateway.set_blocking(handle)
    except BaseException:
        handle.close()
        raise
    return handle, info.st_size


def _read_exact(handle: BinaryIO, size: int, limit: int) -> bytes | None:
    """The whole file when it holds exactly ``size`` bytes (``size`` at most ``limit``), else None;
    never reads more than ``size`` + 1 bytes."""
    if size > limit:
        return None
    chunks: list[bytes] = []
    total = 0
    while total <= size:
        chunk = handle.read(min(_CHUNK, size + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks) if total == size else None


def _hash_exact(handle: BinaryIO, size: int) -> str | None:
    """The SHA-256 of a file that holds exactly ``size`` bytes, read in chunks (a digest can be
    large), else None."""
    digest = hashlib.sha256()
    total = 0
    while total <= size:
        chunk = handle.read(min(_CHUNK, size + 1 - total))
        if not chunk:
            break
        digest.update(chunk)
        total += len(chunk)
    return digest.hexdigest() if total == size else None


def _depth_ok(data: bytes) -> bool:
    depth = 0
    in_string = escaped = False
    for byte in data:
        if in_string:
            if escaped:
                escaped = False
            elif byte == 0x5C:
                escaped = True
            elif byte == 0x22:
                in_string = False
        elif byte == 0x22:
            in_string = True
        elif byte in (0x5B, 0x7B):
            depth += 1
            if depth > _MAX_DEPTH:
                return False
        elif byte in (0x5D, 0x7D):
            depth -= 1
    return True


def _strict(data: bytes) -> dict[str, Any]:
    """Strict JSON (no duplicate key, no ``NaN``, bounded depth) as an object, else
    ``digest_mismatch``."""
    try:
        if not _depth_ok(data):
            raise RunFilesError("digest_mismatch")
        found = strict_loads(data.decode("utf-8"))
    except (Invalid, UnicodeDecodeError):
        raise RunFilesError("digest_mismatch") from None
    if not isinstance(found, dict):
        raise RunFilesError("digest_mismatch")
    return found


def _count(value: object, high: int = 2**40) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= high:
        raise RunFilesError("digest_mismatch")
    return value


def _sha(value: object) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise RunFilesError("digest_mismatch")
    return value


def _context(data: bytes, facts: RowFacts) -> dict[str, Any]:
    """``context.json``: the closed shape of ``retrocontext``, anchored to the row."""
    document = _strict(data)
    if set(document) != set(KEYS):
        raise RunFilesError("digest_mismatch")
    version = document["v"]
    if isinstance(version, bool) or version != CONTEXT_VERSION:
        raise RunFilesError("digest_mismatch")
    if document["retro_id"] != facts.id or document["digest_sha256"] != facts.digest_sha256:
        raise RunFilesError("digest_mismatch")
    try:
        document["sections"] = _sections(document["sections"])
        document["skipped"] = valid_skipped(document["skipped"])
        document["metrics"] = valid_metrics(document["metrics"])
    except ValueError:
        raise RunFilesError("digest_mismatch") from None
    _count(document["digest_format"], 1000)
    _count(document["digest_bytes"])
    _count(document["manifest_bytes"])
    _sha(document["manifest_sha256"])
    if document["marker_sha256"] is not None:
        _sha(document["marker_sha256"])
    return document


def _sections(value: object) -> tuple[SectionHash, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= 500:
        raise ValueError("sections")
    found = []
    for row in value:
        if (
            not isinstance(row, dict)
            or set(row) != {"ref", "session_id", "sha256"}
            or not isinstance(row["ref"], str)
            or not _REF.fullmatch(row["ref"])
            or not isinstance(row["session_id"], str)
            or not _SESSION_ID.fullmatch(row["session_id"])
            or not isinstance(row["sha256"], str)
            or not _SHA.fullmatch(row["sha256"])
        ):
            raise ValueError("section")
        found.append(SectionHash(row["ref"], row["session_id"], row["sha256"]))
    if len({s.ref for s in found}) != len(found):
        raise ValueError("duplicate ref")
    return tuple(found)


_MANIFEST_REQUIRED = {
    "retro_id",
    "run_token",
    "digest_sha256",
    "sessions",
    "coverage",
    "limits",
    "finding_categories",
    "target_classes",
}
_MANIFEST_OPTIONAL = {"digest_format", "item_kinds"}


def _manifest_sessions(value: object, sections: tuple[SectionHash, ...]) -> None:
    """The shape of ``schemas/slot/manifest.json`` ``sessions``, matched to the context's refs in
    order."""
    if not isinstance(value, list) or len(value) != len(sections):
        raise RunFilesError("digest_mismatch")
    for row, section in zip(value, sections, strict=True):
        if (
            not isinstance(row, dict)
            or set(row) != {"ref", "csession_id", "items"}
            or row["ref"] != section.ref
        ):
            raise RunFilesError("digest_mismatch")
        csession = row["csession_id"]
        if csession is not None and (not isinstance(csession, str) or not is_csession_id(csession)):
            raise RunFilesError("digest_mismatch")
        items = row["items"]
        if (
            not isinstance(items, list)
            or len(items) > 20000
            or len(set(items)) != len(items)
            or any(
                not isinstance(i, str)
                or not _ITEM_REF.fullmatch(i)
                or not i.startswith(section.ref + ".")
                for i in items
            )
        ):
            raise RunFilesError("digest_mismatch")


def _manifest(
    data: bytes, facts: RowFacts, context: Mapping[str, Any], sections: tuple[SectionHash, ...]
) -> dict[str, Any]:
    manifest = _strict(data)
    keys = set(manifest)
    if not _MANIFEST_REQUIRED <= keys or not keys <= _MANIFEST_REQUIRED | _MANIFEST_OPTIONAL:
        raise RunFilesError("digest_mismatch")
    if (
        manifest["retro_id"] != facts.id
        or manifest["run_token"] != facts.run_token
        or manifest["digest_sha256"] != facts.digest_sha256
    ):
        raise RunFilesError("digest_mismatch")
    _manifest_sessions(manifest["sessions"], sections)
    try:
        valid_coverage(manifest["coverage"])
    except ValueError:
        raise RunFilesError("digest_mismatch") from None
    if "digest_format" not in manifest:
        raise RunFilesError("digest_mismatch")
    fmt = manifest["digest_format"]
    if isinstance(fmt, bool) or fmt != context["digest_format"]:
        raise RunFilesError("digest_mismatch")
    if (
        manifest["limits"] != LIMITS
        or manifest["finding_categories"] != list(FINDING_CATEGORIES)
        or manifest["target_classes"] != list(TARGET_CLASSES)
        or manifest.get("item_kinds") != list(ITEM_KINDS)
    ):
        raise RunFilesError("format_changed")
    return manifest


def check_run_files(
    gateway: Gateway, state: str, facts: RowFacts, *, marker: str | None
) -> StoredRun:
    """The run files check of the interface (R9 and R13), in the order written there. ``marker`` is
    the marker the artifact check would expect now (``retroartifact.expected_marker``). Raises
    ``RunFilesError`` for a refusal and ``FilesError`` for an I/O error."""
    if facts.context_sha256 is None or facts.run_token is None or facts.digest_sha256 is None:
        raise RunFilesError("digest_missing")
    directory = _open_directory(gateway, state, facts.id)
    handles: list[BinaryIO] = []
    try:
        for name in (
            CONTEXT_NAME,
            "digest.md",
            "manifest.json",
        ):  # absent: before any content check
            try:
                directory.lstat(name.encode())
            except OSError as exc:
                raise _classify(exc) from exc
        context_file, context_size = _open_file(gateway, directory, CONTEXT_NAME)
        handles.append(context_file)
        digest_file, digest_size = _open_file(gateway, directory, "digest.md")
        handles.append(digest_file)
        manifest_file, manifest_size = _open_file(gateway, directory, "manifest.json")
        handles.append(manifest_file)
        try:
            raw = _read_exact(context_file, context_size, CONTEXT_LIMIT)
        except OSError as exc:
            raise _io_error() from exc
        if raw is None or hashlib.sha256(raw).hexdigest() != facts.context_sha256:
            raise RunFilesError("digest_mismatch")
        context = _context(raw, facts)
        if context["digest_format"] != redact.DIGEST_FORMAT:
            raise RunFilesError("format_changed")
        try:
            digest_hash = _hash_exact(digest_file, context["digest_bytes"])
            manifest_raw = _read_exact(manifest_file, context["manifest_bytes"], MANIFEST_LIMIT)
        except OSError as exc:
            raise _io_error() from exc
        if digest_size != context["digest_bytes"] or digest_hash != context["digest_sha256"]:
            raise RunFilesError("digest_mismatch")
        if (
            manifest_raw is None
            or manifest_size != context["manifest_bytes"]
            or hashlib.sha256(manifest_raw).hexdigest() != context["manifest_sha256"]
        ):
            raise RunFilesError("digest_mismatch")
        sections: tuple[SectionHash, ...] = context["sections"]
        manifest = _manifest(manifest_raw, facts, context, sections)
        if retro_key(sections, facts.skill, facts.model, facts.mode) != facts.key:
            raise RunFilesError("digest_mismatch")
        if marker_hash(marker) != context["marker_sha256"]:
            raise RunFilesError("skill_changed")
    finally:
        for handle in handles:
            handle.close()
        directory.close()
    base = f"{state}/{DIGESTS}/{facts.id}"
    return StoredRun(
        facts.run_token,
        facts.digest_sha256,
        context["digest_bytes"],
        context["manifest_sha256"],
        context["manifest_bytes"],
        f"{base}/digest.md",
        f"{base}/manifest.json",
        manifest,
        context["metrics"],
        context["skipped"],
        sections,
    )


# --- what the launcher runs with ---------------------------------------------------------------


@dataclass(frozen=True)
class ResumePrepared:
    """The part of ``retro.Prepared`` a resumed attempt needs, from the stored retro and the skill
    preflight: no digest, no scope resolution, no session list."""

    key: str
    skill: str
    model: str | None
    mode: str
    scope: dict[str, Any]  # the stored Retro object's ``scope``
    kept: int  # the stored ``counts.sessions``
    items: int  # the stored ``counts.items``
    digest_bytes: int
    facts: RowFacts
    plugin_dirs: tuple[str, ...] = ()
    bundled_plugin: str | None = None
    masks: tuple[str, ...] = field(default=(), repr=False, compare=False)


# --- R12 ---------------------------------------------------------------------------------------


def begin_attempt(ctx: Context, store: Any, expected: Snapshot) -> Retro:
    """R12: the refusals again, the daily limit, the archive of the current attempt and the row of
    the new one, all in one ``BEGIN IMMEDIATE`` transaction that also takes the lease. Returns the
    held ``Retro`` (attempt = the new number) after the ``retro_state`` log entry."""
    gateway = ctx.gateway
    holder = lease.identity(gateway)
    now = int(gateway.now().timestamp() * 1000)
    expires = now + int(lease.LEASE_SECONDS * 1000)
    retro_id = expected.id
    keep_transcripts = ctx.settings.retro.remove_run_transcripts
    with store.transaction() as conn:
        found = read_snapshot(ctx, conn, retro_id)
        if found.position != expected.position or found.facts != expected.facts:
            # a resume (or another writer) got in between: the retro is no longer the one R6 read
            raise _refused("not_resumable", "the retro changed since it was checked", retro_id)
        retrostate.check_daily_limit(ctx, conn)
        row = conn.execute(
            "SELECT state, reason, csession_id, agent_id, outcome, cost_usd, turns, sandbox, "
            "started_at, finished_at, warnings, again_of FROM retros WHERE id = ?",
            (retro_id,),
        ).fetchone()
        attempt = found.attempt
        conn.execute(
            "INSERT INTO retro_attempts (retro_id, attempt, state, reason, csession_id, agent_id, "
            "outcome, cost_usd, turns, sandbox, started_at, finished_at, archived_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (retro_id, attempt, *row[:10], now),
        )
        stored_warnings = json.loads(row[10]) if isinstance(row[10], str) else []
        warnings = [w for w in ("ingest_busy",) if w in stored_warnings]
        if not keep_transcripts:
            warnings.append("transcripts_kept")
        cursor = conn.execute(
            "UPDATE retros SET attempt = ?, state = 'digesting', reason = NULL, "
            "csession_id = NULL, "
            "agent_id = NULL, cost_usd = NULL, turns = NULL, outcome = NULL, sandbox = NULL, "
            "started_at = NULL, finished_at = NULL, dropped = ?, redacted = 0, "
            "counts = json_set(counts, '$.findings', 0, '$.candidates', 0), warnings = ?, "
            "lease_pid = ?, lease_start = ?, lease_expires_at = ? "
            "WHERE id = ? AND attempt = ? AND state = ?",
            (
                attempt + 1,
                json.dumps({"findings": 0, "candidates": 0}, separators=(",", ":")),
                json.dumps(warnings, separators=(",", ":")),
                holder.pid,
                holder.start,
                expires,
                retro_id,
                attempt,
                row[0],
            ),
        )
        if cursor.rowcount != 1:  # cannot happen inside the transaction: refuse, never half-write
            raise errors.CliError("internal", "the retro row changed during the resume")
        again_of = row[11]
    held = lease.Lease(
        store,
        lease.RetroTarget(retro_id),
        holder,
        expires,
        lease.LEASE_SECONDS,
        lease.RENEW_SECONDS,
    )
    new = Retro(
        ctx,
        store,
        held,
        retro_id,
        found.facts.key,
        again_of,
        found.facts.mode,
        attempt + 1,
    )
    new.digest_sha256 = found.facts.digest_sha256
    try:
        new.log()
    except BaseException:
        new.release()  # the row is not stranded behind a lease nobody renews
        raise
    return new
