"""The compaction of a rolled-up file's ``files`` row to a path key (``docs/design.md``, D30,
"The path key, its restore and the gate"; issue #127, PR 3).

A file row that no ``events`` row names, of a session that was rolled up, whose file was last seen
absent (``gone_seq`` set), loses its transcript path to the 17-byte key of ``pathkey`` and its
progress columns (``dev``, ``inode``, ``size``, ``offset``, ``head_len``, ``skip_to_lf`` to 0,
``head_sha``, ``tail_sha``, ``last_read`` to NULL). Every column a query reads stays, and so does
``gone_seq``, so every output is unchanged. The compaction is irreversible: the path comes back
only if the file does (``pathkey.restore_listed``).

Two writers, both under the ingest lease and both idempotent (one guarded ``UPDATE`` per row):
``compact_files`` runs in the transaction that finishes a session's rollup, and ``catch_up`` walks
the sessions rolled earlier whose files are still absent from the disk, 500 files per transaction,
resumable through ``meta.path_key_cursor``; a step reads first and writes only when it has
something to compact or the cursor moves.

The root fence (a coordinator decision of PR 3). A key has no root: the gate finds the file of a
key by listing every configured root, so a key whose file lives under a root that was removed or
respelled in the config would be judged absent and its session rolled for good, while a pathed
row under an unconfigured root stays present. Therefore:

1. only a file whose stored path lies under a currently configured root, by the configured
   spelling (never the resolved one), is compacted;
2. ``meta.path_key_roots`` records, as a JSON list of digests, every configured root whose
   configured spelling is a prefix of a compacted file's path, nested roots included
   (``root_digest``: a hash, never the root text);
3. ``keys_trusted``: while a key row exists, the gate treats every key row as present unless the
   recorded roots are all still configured (the same spelling) now. An added root is harmless (a
   superset is walked); a removed or respelled one, a missing, empty or unreadable record is not;
4. nothing new is compacted while the record is not trusted (a store with no key row has no
   fence: the next compaction records afresh).

The record is never loosened by a command. It grows with a compaction under a new root, restarts
when no key row is left (every key was restored, or its session was pruned), and a key whose
file lives under a removed root stays present until the root is configured again, the file comes
back (the restore) or retention prunes the session.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable, Sequence

from . import pathkey
from .eventstore import WriteGuard, ensure_margin
from .store import Store

META_ROOTS = "path_key_roots"
META_CURSOR = "path_key_cursor"
CHUNK = 500  # files compacted by one transaction
TRANSACTIONS = 20  # the catch-up's transactions in one pass
SESSIONS = 100  # sessions looked at to fill one transaction
_DOMAIN = b"session-audit path_key_roots 1"
_RECORD_MAX = 4000  # ``meta`` holds at most 4096 characters of text
_PROGRESS = (
    "dev = 0, inode = 0, size = 0, offset = 0, head_len = 0, head_sha = NULL, tail_sha = NULL, "
    "last_read = NULL, skip_to_lf = 0"
)
_COMPACT = (
    f"UPDATE files SET path = :key, {_PROGRESS} WHERE id = :id AND path = :path "
    "AND gone_seq IS NOT NULL AND rereading = 0 "
    "AND NOT EXISTS (SELECT 1 FROM events WHERE file_id = :id) "
    "AND NOT EXISTS (SELECT 1 FROM files WHERE path = :key)"
)

RootsOf = Callable[[bytes], list[str]]


def root_digest(root: str) -> str:
    """The recorded form of a configured root: 32 hex characters of a domain-separated SHA-256 of
    the root with trailing slashes trimmed (so ``/r`` and ``/r/`` are one root, ``/r`` and a
    symlink to it are two)."""
    trimmed = root.encode("utf-8", "surrogateescape").rstrip(b"/")
    return hashlib.sha256(_DOMAIN + b"\x00" + trimmed).hexdigest()[:32]


def root_digests(roots: Iterable[str]) -> frozenset[str]:
    return frozenset(root_digest(r) for r in roots)


# --- the fence ----------------------------------------------------------------------------------


def _key_rows_exist(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(f"SELECT 1 FROM files WHERE {pathkey.KEY_ROWS_SQL} LIMIT 1").fetchone()
        is not None
    )


def recorded_roots(conn: sqlite3.Connection) -> frozenset[str] | None:
    """``meta.path_key_roots``: the digests, an empty set when nothing was recorded, None when the
    value is not a JSON list of digests (tampered or truncated: not trusted)."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (META_ROOTS,)).fetchone()
    if row is None:
        return frozenset()
    value = row[0]
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
    except ValueError:
        return None
    if not isinstance(parsed, list) or not all(
        isinstance(d, str) and len(d) == 32 and d.isalnum() for d in parsed
    ):
        return None
    return frozenset(parsed)


def keys_trusted(conn: sqlite3.Connection, current: frozenset[str]) -> bool:
    """Whether the gate may judge a key row absent: no key row exists, or the record is valid,
    not empty and every recorded root is configured now. Doubt is False (every key is present)."""
    if not _key_rows_exist(conn):
        return True
    recorded = recorded_roots(conn)
    return bool(recorded) and recorded is not None and recorded <= current


def _allowed(conn: sqlite3.Connection, current: frozenset[str]) -> frozenset[str] | None:
    """The record to extend (empty when no key row exists), or None when nothing new may be
    compacted."""
    if not _key_rows_exist(conn):
        return frozenset()
    recorded = recorded_roots(conn)
    if not recorded or not recorded <= current:
        return None
    return recorded


# --- compaction ---------------------------------------------------------------------------------


def _eligible(
    conn: sqlite3.Connection,
    ids: Sequence[int],
    roots_of: RootsOf,
    absent: Callable[[bytes], bool] | None = None,
) -> list[tuple[int, bytes, list[str]]]:
    """``(id, path, roots)`` of the rows of ``ids`` that may be compacted now: a real path (not a
    key) under at least one configured root, last seen absent, not being reread, named by no
    event, and (when ``absent`` is given) still absent from the disk now."""
    found: list[tuple[int, bytes, list[str]]] = []
    for start in range(0, len(ids), CHUNK):
        part = list(ids[start : start + CHUNK])
        marks = ",".join("?" * len(part))
        rows = conn.execute(
            f"SELECT id, path FROM files WHERE id IN ({marks}) AND gone_seq IS NOT NULL "
            "AND rereading = 0 AND typeof(path) = 'blob' AND path >= x'01' "
            "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.file_id = files.id)",
            part,
        ).fetchall()
        for file_id, path in rows:
            roots = roots_of(bytes(path))
            if roots and (absent is None or absent(bytes(path))):
                found.append((int(file_id), bytes(path), roots))
    found.sort()
    return found


def _compact(
    conn: sqlite3.Connection,
    rows: Sequence[tuple[int, bytes, list[str]]],
    base: frozenset[str],
) -> int | None:
    """Compact ``rows`` and extend the record with every root each lay under, in the caller's
    transaction; returns the rows compacted (fewer than ``len(rows)`` when a key collides with
    another row), or None when the record would not fit in ``meta`` (nothing is compacted).
    The record is written in the same transaction as the first key it covers."""
    used = {root_digest(root) for _, _, roots in rows for root in roots}
    record = sorted(base | used)
    text = json.dumps(record)
    if len(text) > _RECORD_MAX:
        return None  # more roots than the record can hold: compact nothing (fail closed)
    done = 0
    for file_id, path, _ in rows:
        done += conn.execute(
            _COMPACT, {"key": pathkey.key(path), "id": file_id, "path": path}
        ).rowcount
    if done:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (META_ROOTS, text))
    return done


def compact_files(
    conn: sqlite3.Connection, ids: Sequence[int], roots_of: RootsOf, current: frozenset[str]
) -> int:
    """Compact the eligible rows among ``ids`` (the files of a session that is rolled up) inside
    the caller's open write transaction (the one that sets ``sessions.rolled_at``, after its
    events were deleted; the gate has just found the files absent). Returns the rows compacted."""
    base = _allowed(conn, current)
    if base is None:
        return 0
    rows = _eligible(conn, ids, roots_of)
    return (_compact(conn, rows, base) or 0) if rows else 0


# --- the catch-up -------------------------------------------------------------------------------


def _cursor(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (META_CURSOR,)).fetchone()
    return row[0] if row is not None and isinstance(row[0], str) else ""


def _write_cursor(conn: sqlite3.Connection, session_id: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (META_CURSOR, session_id)
    )


class _Plan:
    """What one step found, read without a write transaction."""

    def __init__(self, cursor: str) -> None:
        self.cursor = cursor
        self.takes: list[tuple[str, list[tuple[int, bytes, list[str]]]]] = []
        self.next_cursor = cursor  # where the walk goes next ("" at the end of the sessions)
        self.finished = False


def _plan(
    conn: sqlite3.Connection,
    roots_of: RootsOf,
    absent: Callable[[bytes], bool],
    file_ids_of: Callable[[sqlite3.Connection, str], Iterable[int]],
    chunk: int,
) -> _Plan:
    """The files of the rolled sessions after the cursor that can be compacted now, at most
    ``chunk`` in all. Reads only (the disk is looked at here, with no write transaction open)."""
    plan = _Plan(_cursor(conn))
    sessions = [
        str(r[0])
        for r in conn.execute(
            "SELECT session_id FROM sessions WHERE rolled_at IS NOT NULL AND session_id > ? "
            "ORDER BY session_id LIMIT ?",
            (plan.cursor, SESSIONS),
        )
    ]
    room = chunk
    last = plan.cursor
    reached_end = len(sessions) < SESSIONS
    for session_id in sessions:
        eligible = _eligible(conn, sorted(set(file_ids_of(conn, session_id))), roots_of, absent)
        take = eligible[:room]
        if take:
            plan.takes.append((session_id, take))
        room -= len(take)
        if len(take) < len(eligible):
            reached_end = False
            break  # the session has more to do: the cursor stays before it
        last = session_id
        if room <= 0:
            reached_end = False
            break
    plan.finished = reached_end  # the end of the sessions: the next cycle starts over
    plan.next_cursor = "" if reached_end else last
    return plan


def _apply(conn: sqlite3.Connection, plan: _Plan, base: frozenset[str]) -> tuple[int, bool, bool]:
    """Carry out ``plan`` in the caller's transaction and write the cursor when it moves. Returns
    ``(compacted, finished, stop)``. A session with a refused row (a key collision) keeps that row
    pathed and the walk passes it; a record too large for ``meta`` stops the pass."""
    compacted = 0
    cursor = plan.cursor
    next_cursor = plan.next_cursor
    stop = False
    for session_id, take in plan.takes:
        done = _compact(conn, take, base)
        if done is None:
            next_cursor, stop = cursor, True
            break
        compacted += done
        base = base | {root_digest(r) for _, _, roots in take for r in roots}
        cursor = session_id
        if done < len(take) and not plan.finished and session_id > next_cursor:
            next_cursor = session_id  # a collision: skip the session instead of starving the rest
    finished = plan.finished and not stop
    if next_cursor != plan.cursor:
        _write_cursor(conn, next_cursor)
    return compacted, finished, stop


def catch_up(
    store: Store,
    lease: WriteGuard,
    roots_of: RootsOf,
    absent: Callable[[bytes], bool],
    current: frozenset[str],
    file_ids_of: Callable[[sqlite3.Connection, str], Iterable[int]],
    *,
    late: Callable[[], bool],
    chunk: int | None = None,
    transactions: int | None = None,
) -> int:
    """Compact the file rows of sessions rolled up earlier whose file is still absent from the disk
    (``absent``: a file that came back but was not ingested yet is left alone): at most ``chunk``
    files per transaction and ``transactions`` transactions per pass (the module's ``CHUNK`` and
    ``TRANSACTIONS`` when not given), the lease checked in each and ``late()`` (the pass budget)
    looked at before each. The walk is by session (every lookup is indexed: a file has no session
    column), resumes from ``meta.path_key_cursor`` and starts over at the end, so a row that
    cannot be compacted (a file an event still names, a path under no configured root) is looked at
    once per cycle, not on every pass. Each step reads first and opens a write transaction only
    when it has files to compact or the cursor must change. Returns the files compacted; a crash
    between transactions leaves a consistent store and the next pass continues."""
    chunk = CHUNK if chunk is None else chunk
    transactions = TRANSACTIONS if transactions is None else transactions
    total = 0
    if (
        store.conn.execute("SELECT 1 FROM sessions WHERE rolled_at IS NOT NULL LIMIT 1").fetchone()
        is None
    ):
        return 0  # nothing was rolled up: no transaction (read under the lease the caller holds)
    for _ in range(transactions):
        if late():
            break
        if _allowed(store.conn, current) is None:
            break  # the fence forbids compacting
        plan = _plan(store.conn, roots_of, absent, file_ids_of, chunk)
        if not plan.takes and plan.next_cursor == plan.cursor:
            break  # nothing to compact and the cursor stays: no write transaction
        ensure_margin(store, lease)
        with store.transaction() as conn:
            lease.check_still_holder(conn)
            base = _allowed(conn, current)
            if base is None:
                break
            compacted, finished, stop = _apply(conn, plan, base)
        total += compacted
        if finished or stop:
            break
    return total


__all__ = [
    "CHUNK",
    "META_CURSOR",
    "META_ROOTS",
    "catch_up",
    "compact_files",
    "keys_trusted",
    "recorded_roots",
    "root_digest",
    "root_digests",
]
