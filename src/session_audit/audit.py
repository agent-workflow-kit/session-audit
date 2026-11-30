"""The ``audit.jsonl`` writer of ``retro publish`` (interface, Audit; ``schemas/audit.json``;
design.md D28, issue #42).

One ``attempted`` record before the send (appended and ``fsync``ed; a failure raises
``AuditFailed`` and nothing may be sent) and one outcome record after it (a failure is returned,
never raised: the run warns ``audit_incomplete``). Records are validated against models that
mirror ``schemas/audit.json`` (``tests/test_audit.py`` pins the two together), so a field that
could hold text (payload, argv, a path, ``ref``) cannot be written; a record that does not
validate is never written: ``render`` raises ``ValueError``, which, like any other exception of
an append, is converted to ``AuditFailed`` (a publish run must not crash after a send).

The files are opened through ``Gateway.open_private`` (never following a final symlink, mode 0600
on creation, ``O_APPEND``) and checked with ``fstat``: a regular file of this user with
``st_nlink == 1``, else ``AuditFailed``. (``open_private`` opens read-write, which the writer needs
to read the last record's ``seq``: the design says ``O_RDWR | O_APPEND``.) An append takes
``audit.lock``
(an exclusive ``flock``, at most ``LOCK_TIMEOUT`` seconds), ends a torn last line, writes the whole
line, and the first creation of ``audit.jsonl`` also syncs the state directory. ``seq`` is one more
than the last record's, read under the lock from the last 64 KiB; when no valid record is there, the
maximum of a scan of at most 64 MiB; a longer file without a record is ``AuditFailed``.
"""

from __future__ import annotations

import json
import stat as statmod
from collections.abc import Mapping
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .gateway import Gateway
from .log import timestamp_ms
from .publishdefs import REASONS_BY_STATE
from .textsafe import dumps_json

AUDIT_NAME = "audit.jsonl"
LOCK_NAME = "audit.lock"
LOCK_TIMEOUT = 5.0
TAIL_BYTES = 64 * 1024
SCAN_LIMIT = 64 * 1024 * 1024
_CHUNK = 1 << 20

_Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_Actor = Annotated[str, Field(pattern=r"^(human|auto):[A-Za-z0-9._@/-]{1,64}$", max_length=70)]
_RetroId = Annotated[str, Field(pattern=r"^ra-[a-z2-7]{8}$")]
_PublicationId = Annotated[str, Field(pattern=r"^pb-[a-z2-7]{8}$")]
_TargetName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")]
_DecisionId = Annotated[str, Field(pattern=r"^[A-Za-z0-9._:/@-]{1,128}$")]
_Count = Annotated[int, Field(strict=True, ge=0)]
_Timestamp = Annotated[
    str, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$")
]

FAILED_REASONS = (*REASONS_BY_STATE["failed"], *REASONS_BY_STATE["canceled"])
UNKNOWN_REASONS = REASONS_BY_STATE["unknown"]


class AuditFailed(Exception):
    """``audit.jsonl`` cannot be opened, checked, written or synced."""


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Pipeline(_Closed):
    redacted: _Count
    mentions: _Count
    html: _Count
    images: _Count
    links: _Count
    slash_lines: _Count
    markers: _Count


class Inputs(_Closed):
    retro_id: _RetroId
    key: _Sha256
    digest_sha256: _Sha256
    payload_sha256: _Sha256
    payload_bytes: Annotated[int, Field(strict=True, ge=1, le=1048576)]
    payload_format: Literal[1]
    include: Annotated[list[Literal["summary", "findings", "candidates"]], Field(min_length=1)]
    confirmed: Literal["prompt", "yes"]
    expect_payload: bool | None
    again_of: _PublicationId | None
    target_sha256: _Sha256
    pipeline: Pipeline | None


class AuditTarget(_Closed):
    name: _TargetName
    type: Literal["command", "file"]


class Record(_Closed):
    v: Literal[1]
    seq: Annotated[int, Field(strict=True, ge=1)]
    ts: _Timestamp
    attempt_id: _PublicationId
    actor: _Actor
    actor_source: Literal["flag", "tty", "default"] | None
    stdin_tty: bool | None
    decision_id: Annotated[list[_DecisionId], Field(max_length=32)]
    target: AuditTarget
    action: Literal["retro_publish"]
    inputs: Inputs
    result: Literal["attempted", "ok", "failed", "unknown"]
    changed: bool | None
    reason: str | None

    @model_validator(mode="after")
    def _coupled(self) -> Self:
        expected = {"attempted": None, "ok": True, "failed": False, "unknown": None}
        if self.changed is not expected[self.result]:
            raise ValueError("changed does not fit result")
        allowed: tuple[str, ...] | None = {
            "attempted": None,
            "ok": None,
            "failed": FAILED_REASONS,
            "unknown": UNKNOWN_REASONS,
        }[self.result]
        if allowed is None:
            if self.reason is not None:
                raise ValueError("reason does not fit result")
        elif self.reason not in allowed:
            raise ValueError("reason does not fit result")
        recovery = self.actor == "auto:recover"
        if not recovery and (
            self.actor_source is None
            or self.stdin_tty is None
            or self.inputs.expect_payload is None
            or self.inputs.pipeline is None
        ):
            raise ValueError("only a recovery record has null caller inputs")
        if recovery and self.decision_id:
            raise ValueError("a recovery record has no decision ids")
        return self


def render(record: Mapping[str, Any]) -> str:
    """The validated record as one ASCII JSON line (no newline); ``ValueError`` when it does not
    fit the closed shape (field names and error kinds only, never values)."""
    try:
        model = Record.model_validate(dict(record))
    except ValidationError as exc:
        kinds = sorted({".".join(str(p) for p in e["loc"]) + ":" + e["type"] for e in exc.errors()})
        raise ValueError(f"audit record rejected ({'; '.join(kinds)})") from None
    return dumps_json(model.model_dump(mode="json"))


class AuditWriter:
    """Appends records to ``<directory>/audit.jsonl``; the directory was checked by the store."""

    def __init__(self, gateway: Gateway, directory: str) -> None:
        self._gateway = gateway
        self._directory = directory
        self._once = False
        self._outcome_written = False

    def attempted(self, fields: Mapping[str, Any]) -> None:
        """Append the ``attempted`` record and sync it. Raises ``AuditFailed``."""
        self._append({**fields, "result": "attempted", "changed": None, "reason": None}, sync=True)

    def outcome(
        self, fields: Mapping[str, Any], result: str, reason: str | None, *, once: bool = False
    ) -> AuditFailed | None:
        """Append an outcome record (``ok``, ``failed`` or ``unknown``). A failure is returned, not
        raised: the publication already happened. With ``once`` a retry after a signal that landed
        once the record was appended is a no-op."""
        if once and self._outcome_written:
            return None
        self._once = once
        changed = {"ok": True, "failed": False}.get(result)
        try:
            self._append({**fields, "result": result, "changed": changed, "reason": reason})
        except AuditFailed as exc:
            return exc
        return None

    # --- the write -------------------------------------------------------------------------

    def _append(self, fields: Mapping[str, Any], *, sync: bool = False) -> None:
        path = f"{self._directory}/{AUDIT_NAME}"
        try:
            try:
                self._gateway.lstat(path)
                created = False
            except FileNotFoundError:
                created = True
            lock = self._open(LOCK_NAME, append=False)
            try:
                if not self._gateway.lock_exclusive(lock, LOCK_TIMEOUT):
                    raise AuditFailed("audit.lock is held by another process")
                log = self._open(AUDIT_NAME, append=True)
                try:
                    self._write(log, fields, sync)
                    if self._once and fields.get("result") != "attempted":
                        self._outcome_written = True  # set at once: a signal may land after it
                finally:
                    log.close()
            finally:
                lock.close()
            if created:
                self._sync_directory()
        except AuditFailed:
            raise
        except Exception as exc:  # noqa: BLE001 - nothing but AuditFailed may leave the writer
            raise AuditFailed(f"audit.jsonl cannot be written ({type(exc).__name__})") from None

    def _sync_directory(self) -> None:
        handle = self._gateway.open_root(self._directory)
        try:
            handle.fsync()
        finally:
            handle.close()

    def _open(self, name: str, *, append: bool) -> Any:
        with self._gateway.umask(0o077):  # held for the open only, never across the lock wait
            handle = self._gateway.open_private(
                f"{self._directory}/{name}", create=True, append=append
            )
        try:
            info = self._gateway.fstat(handle)
            if (
                not statmod.S_ISREG(info.st_mode)
                or info.st_uid != self._gateway.uid()
                or info.st_nlink != 1
            ):
                raise AuditFailed(f"{name} is not a plain regular file of this user")
        except BaseException:
            handle.close()
            raise
        return handle

    def _write(self, log: Any, fields: Mapping[str, Any], sync: bool) -> None:
        seq = self._next_seq(log)
        record = {
            "v": 1,
            "seq": seq,
            "ts": timestamp_ms(self._gateway.now()),
            **fields,
        }
        data = (render(record) + "\n").encode("ascii")
        size = self._gateway.fstat(log).st_size
        if size and self._gateway.pread(log, 1, size - 1) != b"\n":
            data = b"\n" + data  # a torn last line stays on its own line
        view = memoryview(data)
        while view:
            written = log.write(view)
            if not written:
                raise AuditFailed("short write")
            view = view[written:]
        if sync:
            self._gateway.fsync_file(log)

    # --- seq -------------------------------------------------------------------------------

    def _next_seq(self, log: Any) -> int:
        size = self._gateway.fstat(log).st_size
        if size == 0:
            return 1
        start = max(0, size - TAIL_BYTES)
        last = _last_seq(self._gateway.pread(log, size - start, start), whole=start == 0)
        if last is not None:
            return last + 1
        if size > SCAN_LIMIT:
            raise AuditFailed("audit.jsonl holds no readable record in its tail and is too long")
        best = 0
        offset = 0
        carry = b""
        while offset < size:
            chunk = self._gateway.pread(log, min(_CHUNK, size - offset), offset)
            if not chunk:
                break
            offset += len(chunk)
            lines = (carry + chunk).split(b"\n")
            carry = lines.pop()
            for line in lines:
                best = max(best, _seq_of(line) or 0)
        best = max(best, _seq_of(carry) or 0)
        return best + 1


def _seq_of(line: bytes) -> int | None:
    try:
        doc = json.loads(line)
    except (ValueError, RecursionError):
        return None
    seq = doc.get("seq") if isinstance(doc, dict) else None
    if isinstance(seq, int) and not isinstance(seq, bool) and seq >= 1:
        return seq
    return None


def _last_seq(tail: bytes, *, whole: bool) -> int | None:
    """The ``seq`` of the last valid record in ``tail`` (a cut first line is skipped unless the
    tail is the whole file)."""
    lines = tail.split(b"\n")
    if not whole:
        lines = lines[1:]
    for line in reversed(lines):
        if line.strip():
            found = _seq_of(line)
            if found is not None:
                return found
    return None


__all__ = ["AuditFailed", "AuditWriter", "render"]
