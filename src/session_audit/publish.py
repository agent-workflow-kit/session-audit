"""The publication rows of ``retro publish`` (interface, Retro publish: Idempotency and
concurrency, Store; design.md D28, issue #42). This step reads them: ``pair_state`` is the
read-only form that the dry run and P11 use (the claim, the lease and the final write come with the
sending step).

A row is never trusted: a stored publication that does not fit the layout (a bad id, a state or
reason outside the closed sets, a hash that is not 64 hex characters, a payload size outside the
CHECK) is the store error ``store_unwritable``, because skipping it could allow a duplicate send.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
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
from .store import BUSY_TIMEOUT_MS, Store, unwritable

__all__ = [
    "CLAIM_BUSY_MS",
    "DECISIONS",
    "AlreadyPublished",
    "Basis",
    "Claimed",
    "Resolution",
    "Decision",
    "Pair",
    "Publication",
    "claim",
    "dead_rows",
    "decide",
    "finish",
    "new_id",
    "recovery_inputs",
    "renew_for_send",
    "start_send",
    "target_sha256",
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
    "lease_pid, lease_start, lease_expires_at, send_started_at, retro_key, digest_sha256, "
    "target_sha256"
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
    retro_key: str
    digest_sha256: str
    target_sha256: str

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
        retro_key, digest, target_hash,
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
        retro_key=_text(_HEX64, retro_key),
        digest_sha256=_text(_HEX64, digest),
        target_sha256=_text(_HEX64, target_hash),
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


# --- the claim (P14), the lease and the final write (interface, Idempotency) -------------------

CLAIM_BUSY_MS = 5000  # the claim waits this long for the write lock, else store_unwritable


def new_id(gateway: Gateway) -> str:
    """``pb-`` and eight lowercase base32 characters from 40 random bits of the gateway."""
    raw = bytes.fromhex(gateway.token_hex(5))
    return "pb-" + base64.b32encode(raw).decode("ascii").lower()


def _canonical(document: object) -> bytes:
    return json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def target_sha256(target: Any) -> str:
    """The SHA-256 of the canonical JSON of the target's validated config (interface, Audit): for a
    command ``type``, ``include``, ``max_bytes``, ``timeout`` in milliseconds, ``env_allowlist``,
    ``argv[0]`` and the argument count only (``argv[1:]`` can hold an address); for a file
    ``type``, ``include``, ``max_bytes`` and ``directory``."""
    document: dict[str, Any] = {
        "type": target.type,
        "include": list(target.include),
        "max_bytes": target.max_bytes,
    }
    if target.type == "command":
        document.update(
            timeout=round(target.timeout.total_seconds() * 1000),
            env_allowlist=list(target.env_allowlist),
            argv0=target.argv[0],
            argc=len(target.argv),
        )
    else:
        document["directory"] = target.directory
    return hashlib.sha256(_canonical(document)).hexdigest()


@dataclass(frozen=True)
class Basis:
    """What the claim transaction rebuilt from the stored retro: the ids and hashes the row keeps
    and the exact payload bytes that are sent when (and only when) the caller's rebuild found
    their hash equal to the confirmed one."""

    retro_id: str
    retro_key: str
    digest_sha256: str
    payload: bytes
    payload_sha256: str
    include: tuple[str, ...]


@dataclass(frozen=True)
class Resolution:
    """What P11 decided for a dead ``sending`` row (inspected outside the write lock): the state
    and reason the claim moves it to, valid only while the row still has the observed lease and
    ``send_started_at``."""

    row: Publication
    state: str
    reason: str | None

    def audit_outcome(self) -> tuple[str, str | None]:
        """The result and reason of the ``auto:recover`` outcome record."""
        if self.state == "published":
            return "ok", None
        if self.state == "unknown":
            return "unknown", self.reason
        return "failed", self.reason


def dead_rows(gateway: Gateway, pair: Pair) -> list[Publication]:
    """The ``sending`` rows of the pair whose lease is not live (to be resolved)."""
    return [r for r in pair.rows if r.state == "sending" and not lease.is_live(gateway, r.lease)]


def settle(pair: Pair, resolutions: Mapping[str, Resolution], finished_ms: int) -> Pair:
    """The pair as it is once every resolution is applied (only the rows, not the store)."""
    rows = []
    for row in pair.rows:
        found = resolutions.get(row.id)
        if found is None or row.state != "sending":
            rows.append(row)
        else:
            rows.append(
                replace(
                    row,
                    state=found.state,
                    reason=found.reason,
                    finished_at=finished_ms,
                    lease=lease.LeaseState(),
                )
            )
    return Pair(tuple(rows), pair.sent_today, pair.unstarted)


def _now_ms(gateway: Gateway) -> int:
    return int(gateway.now().timestamp() * 1000)


@contextlib.contextmanager
def _busy(conn: sqlite3.Connection, milliseconds: int) -> Iterator[None]:
    conn.execute(f"PRAGMA busy_timeout={int(milliseconds)}")
    try:
        yield
    finally:
        conn.execute(f"PRAGMA busy_timeout={int(BUSY_TIMEOUT_MS)}")


def _already_running(row: Publication, retro_id: str) -> CliError:
    return CliError(
        "refused",
        "another publication of this retro to this target is in progress",
        details={"reason": "already_running", "publication_id": row.id, "retro_id": retro_id},
    )


class AlreadyPublished(Exception):
    """The claim found the pair published (exit 0 ``already``); no row was inserted. The dead
    ``sending`` rows it resolved on the way are committed (``resolved``: the caller appends their
    ``auto:recover`` records)."""

    def __init__(self, row: Publication, resolved: tuple[Resolution, ...] = ()) -> None:
        super().__init__(row.id)
        self.row = row
        self.resolved = resolved


class ClaimRefused(Exception):
    """The claim refused for ``previous_unknown`` or ``publish_limit`` (``error``); no row was
    inserted. The dead ``sending`` rows it resolved on the way are committed (``resolved``)."""

    def __init__(self, error: CliError, resolved: tuple[Resolution, ...]) -> None:
        super().__init__(str(error))
        self.error = error
        self.resolved = resolved


# What the decision ends without a claim although the dead rows were looked at: their resolutions
# are facts about those rows and are committed (interface, Idempotency).
PERSISTING = ("already", "previous_unknown", "publish_limit")


def _pid(held: lease.Lease) -> str:
    target = held.target
    if not isinstance(target, lease.PublicationTarget):
        raise TypeError("a publication lease is needed")
    return target.publication_id


@dataclass(frozen=True)
class Claimed:
    """A row this process claimed: its id, the exact payload to send, the held lease, what the
    claim resolved (dead rows, for their ``auto:recover`` records) and the decision's
    ``again_of``."""

    id: str
    basis: Basis
    lease: lease.Lease
    created_at: int
    again_of: str | None
    resolved: tuple[Resolution, ...]


def _resolve_rows(
    conn: sqlite3.Connection,
    gateway: Gateway,
    pair: Pair,
    resolutions: Mapping[str, Resolution],
    now: int,
    retro_id: str,
) -> list[Resolution]:
    """Move every dead ``sending`` row of ``pair`` by compare-and-set to the state decided outside
    the lock (inside the caller's transaction). A row with no resolution, or one that changed since
    it was inspected, is ``already_running`` (the caller's transaction rolls back)."""
    applied: list[Resolution] = []
    for row in dead_rows(gateway, pair):
        found = resolutions.get(row.id)
        if (
            found is None
            or found.row.lease != row.lease
            or (found.row.send_started_at != row.send_started_at)
        ):
            raise _already_running(row, retro_id)
        moved = conn.execute(
            "UPDATE retro_publications SET state = ?, reason = ?, finished_at = ?, "
            "lease_pid = NULL, lease_start = NULL, lease_expires_at = NULL "
            "WHERE id = ? AND state = 'sending' AND lease_pid IS ? AND lease_start IS ? "
            "AND lease_expires_at IS ? AND send_started_at IS ?",
            (found.state, found.reason, now, row.id, row.lease.pid, row.lease.start,
             row.lease.expires_ms, row.send_started_at),
        )  # fmt: skip
        if moved.rowcount != 1:
            raise _already_running(row, retro_id)
        applied.append(found)
    return applied


def persist_resolutions(
    store: Store,
    *,
    retro_id: str,
    name: str,
    day: str,
    resolutions: Mapping[str, Resolution],
) -> tuple[Resolution, ...]:
    """Commit the resolutions of the dead ``sending`` rows of a pair when the run ends without a
    claim (``already``, ``previous_unknown`` or ``publish_limit``): one ``BEGIN IMMEDIATE``
    transaction, compare-and-set per row; a row that changed since it was inspected is
    ``already_running`` and nothing is stored. Returns what was moved."""
    gateway = store.gateway
    with _busy(store.conn, CLAIM_BUSY_MS), store.transaction() as conn:
        pair = pair_state(conn, retro_id, name, day)
        return tuple(_resolve_rows(conn, gateway, pair, resolutions, _now_ms(gateway), retro_id))


def claim(
    store: Store,
    *,
    rebuild: Callable[[sqlite3.Connection], Basis],
    refuse: Callable[[Decision, str], CliError],
    name: str,
    target_type: str,
    target_hash: str,
    actor: str,
    confirmed: str,
    again: bool,
    per_day: int,
    day: str,
    resolutions: Mapping[str, Resolution],
    ttl: float,
    renew_every: float,
    renew_until: float,
) -> Claimed:
    """P14: one ``BEGIN IMMEDIATE`` transaction (the write lock waited for at most 5 s, else the
    error ``store_unwritable`` with nothing stored). ``rebuild`` reads the retro again and builds
    the payload (its errors leave nothing stored); the pair is read again; every dead ``sending``
    row is moved by compare-and-set to the state P11 decided (a row P11 did not see, or one that
    changed since, is ``already_running`` and everything rolls back). When the decision is
    ``already``, ``previous_unknown`` or ``publish_limit`` no row is claimed but the resolutions
    are committed (``AlreadyPublished`` and ``ClaimRefused`` carry them); ``already_running``
    rolls back; else the row is inserted with a lease. Nothing is sent here."""
    gateway = store.gateway
    holder = lease.identity(gateway)
    ended: Decision | None = None
    applied: list[Resolution] = []
    pid, expires = "", 0  # set when a row is inserted
    with _busy(store.conn, CLAIM_BUSY_MS), store.transaction() as conn:
        basis = rebuild(conn)
        now = _now_ms(gateway)
        pair = pair_state(conn, basis.retro_id, name, day)
        applied = _resolve_rows(conn, gateway, pair, resolutions, now, basis.retro_id)
        pair = settle(pair, {r.row.id: r for r in applied}, now)
        decision = decide(gateway, pair, again=again, per_day=per_day)
        if decision.kind in PERSISTING:
            ended = decision  # leaving the block commits the resolutions
        elif decision.kind is not None:
            raise refuse(decision, basis.retro_id)  # already_running: rolls everything back
        else:
            pid = new_id(gateway)
            expires = now + int(ttl * 1000)
            try:
                conn.execute(
                    "INSERT INTO retro_publications (id, retro_id, retro_key, digest_sha256, "
                    "target, target_type, state, reason, payload_sha256, payload_bytes, "
                    "payload_format, target_sha256, include, actor, confirmed, again_of, ref, "
                    "day, lease_pid, lease_start, lease_expires_at, send_started_at, created_at, "
                    "finished_at) VALUES (?, ?, ?, ?, ?, ?, 'sending', NULL, ?, ?, ?, ?, ?, ?, ?, "
                    "?, NULL, ?, ?, ?, ?, NULL, ?, NULL)",
                    (pid, basis.retro_id, basis.retro_key, basis.digest_sha256, name, target_type,
                     basis.payload_sha256, len(basis.payload), PAYLOAD_FORMAT_NUMBER, target_hash,
                     json.dumps(list(basis.include), separators=(",", ":")), actor, confirmed,
                     decision.again_of, day, holder.pid, holder.start, expires, now),
                )  # fmt: skip
            except sqlite3.IntegrityError:
                # The unique partial index (the second wall) or a colliding id: never a second send.
                raise CliError(
                    "refused",
                    "another publication of this retro to this target is in progress",
                    details={"reason": "already_running", "retro_id": basis.retro_id},
                ) from None
    if ended is not None:
        if ended.kind == "already" and ended.row is not None:
            raise AlreadyPublished(ended.row, tuple(applied))
        raise ClaimRefused(refuse(ended, basis.retro_id), tuple(applied))
    held = lease.Lease(
        store,
        lease.PublicationTarget(pid),
        holder,
        expires,
        ttl,
        renew_every,
        renew_until=renew_until,
    )
    return Claimed(pid, basis, held, now, decision.again_of, tuple(applied))


def renew_for_send(held: lease.Lease, need_seconds: float) -> bool:
    """P16: renew the lease by compare-and-set on ``(holder pid, start)``; False (``lease_lost``)
    when nothing was renewed or less than ``need_seconds`` of lease is left."""
    if not held.renew():
        return False
    left = held.expires_ms - _now_ms(held.store.gateway)
    return left >= need_seconds * 1000


def start_send(held: lease.Lease) -> bool:
    """P17: set ``send_started_at`` by compare-and-set on the lease; False (``lease_lost``) when
    the row is no longer this holder's or the send already started."""
    with held.store.transaction() as conn:
        cursor = conn.execute(
            "UPDATE retro_publications SET send_started_at = ? "
            "WHERE id = ? AND state = 'sending' AND lease_pid = ? AND lease_start = ? "
            "AND send_started_at IS NULL",
            (_now_ms(held.store.gateway), _pid(held), held.holder.pid, held.holder.start),
        )
        return cursor.rowcount == 1


def finish(held: lease.Lease, state: str, reason: str | None, ref: str | None) -> bool:
    """P18: the final write, one compare-and-set on the lease (state, reason, ``ref``,
    ``finished_at``; the lease columns are cleared). False when the row is no longer this
    holder's."""
    if state not in ("published", "failed", "unknown", "canceled"):
        raise ValueError("a final state is published, failed, unknown or canceled")
    with held.store.transaction() as conn:
        cursor = conn.execute(
            "UPDATE retro_publications SET state = ?, reason = ?, ref = ?, finished_at = ?, "
            "lease_pid = NULL, lease_start = NULL, lease_expires_at = NULL "
            "WHERE id = ? AND state = 'sending' AND lease_pid = ? AND lease_start = ?",
            (state, reason, ref, _now_ms(held.store.gateway), _pid(held), held.holder.pid,
             held.holder.start),
        )  # fmt: skip
        return cursor.rowcount == 1


def recovery_inputs(row: Publication) -> dict[str, Any]:
    """The audit ``inputs`` of an ``auto:recover`` record: only what the row stores (the caller's
    ``expect_payload`` and ``pipeline`` are null)."""
    return {
        "retro_id": row.retro_id,
        "key": row.retro_key,
        "digest_sha256": row.digest_sha256,
        "payload_sha256": row.payload_sha256,
        "payload_bytes": row.payload_bytes,
        "payload_format": PAYLOAD_FORMAT_NUMBER,
        "include": list(row.include),
        "confirmed": row.confirmed,
        "expect_payload": None,
        "again_of": row.again_of,
        "target_sha256": row.target_sha256,
        "pipeline": None,
    }
