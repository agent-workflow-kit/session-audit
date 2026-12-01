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
the sessions rolled earlier, 500 files per transaction, resumable through ``meta.path_key_cursor``.

The root fence (a coordinator decision of PR 3). A key has no root: the gate finds the file of a
key by listing every configured root, so a key whose file lives under a root that was removed or
respelled in the config would be judged absent and its session rolled for good, while a pathed
row under an unconfigured root stays present. Therefore:

1. only a file whose path lies under a currently configured root is compacted;
2. ``meta.path_key_roots`` records, as a JSON list of digests, every configured root a compacted
   file lay under (``root_digest``: a hash, never the root text);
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

RootOf = Callable[[bytes], str | None]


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
    conn: sqlite3.Connection, ids: Sequence[int], root_of: RootOf
) -> list[tuple[int, bytes, str]]:
    """``(id, path, root)`` of the rows of ``ids`` that may be compacted now: a real path (not a
    key) under a configured root, last seen absent, not being reread, named by no event."""
    found: list[tuple[int, bytes, str]] = []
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
            root = root_of(bytes(path))
            if root is not None:
                found.append((int(file_id), bytes(path), root))
    found.sort()
    return found


def _compact(
    conn: sqlite3.Connection,
    rows: Sequence[tuple[int, bytes, str]],
    base: frozenset[str],
) -> int:
    """Compact ``rows`` and extend the record with their roots, in the caller's transaction.
    The record is written in the same transaction as the first key it covers."""
    used = {root_digest(root) for _, _, root in rows}
    record = sorted(base | used)
    text = json.dumps(record)
    if len(text) > _RECORD_MAX:
        return 0  # more roots than the record can hold: compact nothing (fail closed)
    done = 0
    for file_id, path, _ in rows:
        done += conn.execute(
            _COMPACT, {"key": pathkey.key(path), "id": file_id, "path": path}
        ).rowcount
    if done:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (META_ROOTS, text))
    return done


def compact_files(
    conn: sqlite3.Connection, ids: Sequence[int], root_of: RootOf, current: frozenset[str]
) -> int:
    """Compact the eligible rows among ``ids`` (the files of a session that is rolled up) inside
    the caller's open write transaction (the one that sets ``sessions.rolled_at``, after its
    events were deleted). Returns the rows compacted."""
    base = _allowed(conn, current)
    if base is None:
        return 0
    rows = _eligible(conn, ids, root_of)
    return _compact(conn, rows, base) if rows else 0


# --- the catch-up -------------------------------------------------------------------------------


def _cursor(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (META_CURSOR,)).fetchone()
    return row[0] if row is not None and isinstance(row[0], str) else ""


def _write_cursor(conn: sqlite3.Connection, session_id: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (META_CURSOR, session_id)
    )


def _step(
    conn: sqlite3.Connection,
    root_of: RootOf,
    current: frozenset[str],
    file_ids_of: Callable[[sqlite3.Connection, str], Iterable[int]],
    chunk: int,
) -> tuple[int, bool] | None:
    """One transaction of the catch-up: at most ``chunk`` files of the rolled sessions after the
    cursor. Returns ``(compacted, finished)`` (finished: the walk reached the end and the cursor
    was reset), or None when the fence forbids compacting (nothing was written)."""
    base = _allowed(conn, current)
    if base is None:
        return None
    cursor = _cursor(conn)
    sessions = [
        str(r[0])
        for r in conn.execute(
            "SELECT session_id FROM sessions WHERE rolled_at IS NOT NULL AND session_id > ? "
            "ORDER BY session_id LIMIT ?",
            (cursor, SESSIONS),
        )
    ]
    room = chunk
    compacted = 0
    last = cursor
    reached_end = len(sessions) < SESSIONS
    for session_id in sessions:
        eligible = _eligible(conn, sorted(set(file_ids_of(conn, session_id))), root_of)
        take = eligible[:room]
        if take:
            done = _compact(conn, take, base)
            if not done:
                return None  # a refused row (a key collision, a record that is full): stop here
            compacted += done
            base = base | {root_digest(r) for _, _, r in take}
        room -= len(take)
        if len(take) < len(eligible):
            reached_end = False
            break  # the session has more to do: the cursor stays before it
        last = session_id
        if room <= 0:
            reached_end = False
            break
    if reached_end:  # the walk reached the end of the sessions: the next cycle starts over
        _write_cursor(conn, "")
        return compacted, True
    if last != cursor:
        _write_cursor(conn, last)
    return compacted, False


def catch_up(
    store: Store,
    lease: WriteGuard,
    root_of: RootOf,
    current: frozenset[str],
    file_ids_of: Callable[[sqlite3.Connection, str], Iterable[int]],
    *,
    late: Callable[[], bool],
    chunk: int = CHUNK,
    transactions: int = TRANSACTIONS,
) -> int:
    """Compact the file rows of sessions rolled up earlier: at most ``chunk`` files per
    transaction and ``transactions`` transactions per pass, the lease checked in each and
    ``late()`` (the pass budget) looked at before each. The walk is by session (every lookup is
    indexed: a file has no session column), resumes from ``meta.path_key_cursor`` and starts over
    at the end, so a row that cannot be compacted (a file an event still names, a path under no
    configured root) is looked at once per cycle, not on every pass. Returns the files compacted;
    a crash between transactions leaves a consistent store and the next pass continues."""
    total = 0
    if (
        store.conn.execute("SELECT 1 FROM sessions WHERE rolled_at IS NOT NULL LIMIT 1").fetchone()
        is None
    ):
        return 0  # nothing was rolled up: no transaction (read under the lease the caller holds)
    for _ in range(transactions):
        if late():
            break
        ensure_margin(store, lease)
        with store.transaction() as conn:
            lease.check_still_holder(conn)
            step = _step(conn, root_of, current, file_ids_of, chunk)
        if step is None:
            break
        compacted, finished = step
        total += compacted
        if finished:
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
