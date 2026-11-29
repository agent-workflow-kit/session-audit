"""The publication rows of ``retro publish`` (interface, Retro publish: Idempotency and
concurrency, Store; design.md D28, issue #42). This step reads them: ``pair_state`` is the
read-only form that the dry run and P11 use (the claim, the lease and the final write come with the
sending step).

A row is never trusted: a stored publication that does not fit the layout (a bad id, a state or
reason outside the closed sets, a hash that is not 64 hex characters, a payload size outside the
CHECK) is the store error ``store_unwritable``, because skipping it could allow a duplicate send.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from . import derive, lease
from .errors import CliError
from .gateway import Gateway
from .grammar import is_publication_id
from .publishdefs import (
    INCLUDE_PARTS,
    PAYLOAD_FORMAT_NUMBER,
    REASONS_BY_STATE,
    STATES,
    TARGET_TYPES,
)
from .store import unwritable

__all__ = [
    "DECISIONS",
    "Decision",
    "Pair",
    "Publication",
    "decide",
    "pair_state",
    "publication_document",
]

# The kinds a ``Decision`` can have besides "nothing in the way" (None).
DECISIONS = ("already", "already_running", "previous_unknown", "publish_limit")
_HEX64 = re.compile(r"[0-9a-f]{64}", re.ASCII)
_RETRO_ID = re.compile(r"ra-[a-z2-7]{8}", re.ASCII)
_TARGET = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}", re.ASCII)
_ACTOR = re.compile(r"(human|auto):[A-Za-z0-9._@/-]{1,64}", re.ASCII)
_REF = re.compile(r"[A-Za-z0-9._~:/?#@!$&'()*+,;=%\[\]-]{1,512}", re.ASCII)
_COLUMNS = (
    "id, retro_id, target, target_type, state, reason, payload_sha256, payload_bytes, "
    "payload_format, include, actor, confirmed, again_of, ref, created_at, finished_at, "
    "lease_pid, lease_start, lease_expires_at, send_started_at"
)


def _unfit() -> CliError:
    return unwritable("a stored publication does not fit the documented layout")


@dataclass(frozen=True)
class Publication:
    """One checked ``retro_publications`` row (the columns the output and the checks use)."""

    id: str
    retro_id: str
    target: str
    target_type: str
    state: str
    reason: str | None
    payload_sha256: str
    payload_bytes: int
    include: tuple[str, ...]
    actor: str
    confirmed: str
    again_of: str | None
    ref: str | None
    created_at: int
    finished_at: int | None
    lease: lease.LeaseState
    send_started_at: int | None

    @property
    def live(self) -> bool:
        return self.state == "sending"


def _int(value: object, low: int = 0, high: int = 1 << 62) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise _unfit()
    return value


def _optional_int(value: object) -> int | None:
    return None if value is None else _int(value)


def _text(pattern: re.Pattern[str], value: object) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise _unfit()
    return value


def _lease(pid: object, start: object, expires: object) -> lease.LeaseState:
    if isinstance(pid, int) and isinstance(start, str) and isinstance(expires, int):
        return lease.LeaseState(pid, start, expires)
    return lease.LeaseState()


def _row(raw: tuple[Any, ...]) -> Publication:
    (
        pid, retro_id, target, target_type, state, reason, sha, size, fmt, include, actor,
        confirmed, again_of, ref, created, finished, lease_pid, lease_start, lease_expires, sent,
    ) = raw  # fmt: skip
    if not is_publication_id(pid) or target_type not in TARGET_TYPES or state not in STATES:
        raise _unfit()
    if reason is not None and (
        state == "published" or reason not in REASONS_BY_STATE.get(state, ())
    ):
        raise _unfit()
    if state == "sending" and reason is not None:
        raise _unfit()
    if again_of is not None and not is_publication_id(again_of):
        raise _unfit()
    if confirmed not in ("prompt", "yes") or _int(fmt) != PAYLOAD_FORMAT_NUMBER:
        raise _unfit()
    try:
        parts = json.loads(include)
    except (TypeError, ValueError):
        raise _unfit() from None
    if (
        not isinstance(parts, list)
        or not parts
        or any(p not in INCLUDE_PARTS for p in parts)
        or len(set(parts)) != len(parts)
    ):
        raise _unfit()
    held = _lease(lease_pid, lease_start, lease_expires)
    return Publication(
        id=pid,
        retro_id=_text(_RETRO_ID, retro_id),
        target=_text(_TARGET, target),
        target_type=target_type,
        state=state,
        reason=reason,
        payload_sha256=_text(_HEX64, sha),
        payload_bytes=_int(size, 1, 1 << 20),
        include=tuple(parts),
        actor=_text(_ACTOR, actor),
        confirmed=confirmed,
        again_of=again_of,
        ref=None if ref is None else _text(_REF, ref),
        created_at=_int(created),
        finished_at=_optional_int(finished),
        lease=held,
        send_started_at=_optional_int(sent),
    )


def _has_table(conn: sqlite3.Connection) -> bool:
    found = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'retro_publications'"
    ).fetchone()
    return found is not None


@dataclass(frozen=True)
class Pair:
    """What the store says about one (retro, target) pair and the day: the checked rows of the
    pair, oldest first, and the number of publications that count against today's limit."""

    rows: tuple[Publication, ...]
    sent_today: int
    # The leases of today's ``sending`` rows without ``send_started_at``: such a row counts only
    # while its lease is live (a dead one is resolved to ``canceled`` and never counts).
    unstarted: tuple[lease.LeaseState, ...] = ()


def pair_state(conn: sqlite3.Connection | None, retro_id: str, target: str, day: str) -> Pair:
    """Read-only: the rows of the pair (a store without migration 4200 has none) and the daily
    count (rows of ``day`` with ``send_started_at`` set, any state, over all targets, plus the
    leases of today's ``sending`` rows without it, which ``decide`` counts when live)."""
    if conn is None or not _has_table(conn):
        return Pair((), 0)
    found = conn.execute(
        f"SELECT {_COLUMNS} FROM retro_publications WHERE retro_id = ? AND target = ? "
        "ORDER BY created_at, id",
        (retro_id, target),
    ).fetchall()
    sent = conn.execute(
        "SELECT COUNT(*) FROM retro_publications WHERE day = ? AND send_started_at IS NOT NULL",
        (day,),
    ).fetchone()[0]
    unstarted = conn.execute(
        "SELECT lease_pid, lease_start, lease_expires_at FROM retro_publications "
        "WHERE day = ? AND state = 'sending' AND send_started_at IS NULL",
        (day,),
    ).fetchall()
    return Pair(
        tuple(_row(tuple(r)) for r in found),
        _int(sent),
        tuple(_lease(*tuple(r)) for r in unstarted),
    )


@dataclass(frozen=True)
class Decision:
    """The outcome of P11: ``kind`` is None (nothing in the way), ``already`` (a published row and
    no ``--again`` and no unknown row newer than it: ``row`` is the newest published one),
    ``already_running`` (a live ``sending`` row), ``previous_unknown`` (an unknown row newer than
    every published one, checked before ``already``, by ``(created_at, id)`` as ``validate``) or
    ``publish_limit``; ``row`` is the row it is about, ``again_of`` the id a new publication would
    record (``--again`` only)."""

    kind: str | None
    row: Publication | None
    again_of: str | None
    remaining: int


def _newest(rows: list[Publication]) -> Publication | None:
    return max(rows, key=lambda r: (r.created_at, r.id), default=None)


def decide(gateway: Gateway, pair: Pair, *, again: bool, per_day: int) -> Decision:
    """Idempotency (interface): a ``sending`` row whose lease is live is ``already_running``; a
    dead one is resolved by the claim of a real run (a dead row without ``send_started_at`` ends
    ``canceled``, a dead command row with it ``unknown``; a dead file row is resolved by looking at
    the note, which only a real run does, so it is ignored here). Without ``--again``, an unknown
    row newer than every published row is ``previous_unknown`` (checked first), else a published
    row is ``already``; failed and canceled rows never block. The daily limit comes last."""
    published = _newest([r for r in pair.rows if r.state == "published"])
    unknown = [r for r in pair.rows if r.state == "unknown"]
    unknown += [
        r
        for r in pair.rows
        if r.state == "sending"
        and r.target_type == "command"
        and r.send_started_at is not None
        and not lease.is_live(gateway, r.lease)
    ]
    newest_unknown = _newest(unknown)
    sent_today = pair.sent_today + sum(1 for held in pair.unstarted if lease.is_live(gateway, held))
    remaining = max(0, per_day - sent_today)
    again_of = None
    if again:
        previous = _newest([r for r in (published, newest_unknown) if r is not None])
        again_of = None if previous is None else previous.id
    for row in pair.rows:
        if row.state == "sending" and lease.is_live(gateway, row.lease):
            return Decision("already_running", row, again_of, remaining)
    if not again:
        if newest_unknown is not None and (
            published is None
            or (newest_unknown.created_at, newest_unknown.id) > (published.created_at, published.id)
        ):
            return Decision("previous_unknown", newest_unknown, None, remaining)
        if published is not None:
            return Decision("already", published, None, remaining)
    if sent_today >= per_day:
        return Decision("publish_limit", None, again_of, remaining)
    return Decision(None, None, again_of, remaining)


def publication_document(
    row: Publication | None,
    *,
    retro_id: str,
    target: str,
    target_type: str,
    include: tuple[str, ...],
    payload_sha256: str,
    payload_bytes: int,
    actor: str | None,
    confirmed: str,
    again_of: str | None,
) -> dict[str, Any]:
    """The ``publication`` object of the output: the stored row when there is one (``already``),
    else what a run would record (a dry run: ``id``, ``state``, ``created_at`` and ``finished_at``
    are null)."""
    if row is not None:
        return {
            "id": row.id,
            "retro_id": row.retro_id,
            "target": row.target,
            "target_type": row.target_type,
            "state": row.state,
            "reason": row.reason,
            "payload_sha256": row.payload_sha256,
            "payload_bytes": row.payload_bytes,
            "payload_format": PAYLOAD_FORMAT_NUMBER,
            "include": list(row.include),
            "again_of": row.again_of,
            "actor": row.actor,
            "confirmed": row.confirmed,
            "ref": row.ref,
            "created_at": derive.format_ms(row.created_at),
            "finished_at": derive.format_ms(row.finished_at),
        }
    return {
        "id": None,
        "retro_id": retro_id,
        "target": target,
        "target_type": target_type,
        "state": None,
        "reason": None,
        "payload_sha256": payload_sha256,
        "payload_bytes": payload_bytes,
        "payload_format": PAYLOAD_FORMAT_NUMBER,
        "include": list(include),
        "again_of": again_of,
        "actor": actor,
        "confirmed": confirmed,
        "ref": None,
        "created_at": None,
        "finished_at": None,
    }
