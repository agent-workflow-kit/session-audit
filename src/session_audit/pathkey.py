"""The path key of a rolled-up file's row and the step that gives a listed file its path back
(``docs/design.md``, D30, "The path key, its restore and the gate"; issue #127).

A ``files`` row of a rolled-up file that no event names may keep a 17-byte key in ``path`` instead
of the transcript path: the byte ``x'00'`` and the first 16 bytes of the SHA-256 of
``session-audit files.path 1``, a NUL byte and the path. No real path holds a NUL byte, so a key
never equals a path (and ``lstat`` of one raises, so nothing may stat a key). This module only
recognises keys and restores them; nothing here writes one (compaction is a later change), so a key
row exists only where a test or a later release put it.

``restore_listed`` is the one step that matches every listed file to its row in both forms. It runs
after ``ingest.plan``'s listing and before anything looks a row up by path, so every later lookup
finds the row and a returning file never gets a second one. It is a write: callers hold the ingest
lease (or work on a private copy) and each chunk is one short transaction.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from .store import has_rollups

if TYPE_CHECKING:
    from .reader import Candidate

KEY_LENGTH = 17
_DOMAIN = b"session-audit files.path 1"
# The SQL form of ``is_key``. ``path < x'01'`` (served by the path index) is only a candidate
# filter: it also matches an empty blob and every TEXT value, so a statement that looks for key
# rows applies both.
KEY_CANDIDATE_SQL = "path < x'01'"
IS_KEY_SQL = "(typeof(path) = 'blob' AND length(path) = 17 AND substr(path, 1, 1) = x'00')"
KEY_ROWS_SQL = f"({KEY_CANDIDATE_SQL} AND {IS_KEY_SQL})"
CHUNK = 500


def key(path: bytes) -> bytes:
    """The 17-byte key of a transcript path."""
    return b"\x00" + hashlib.sha256(_DOMAIN + b"\x00" + path).digest()[:16]


def is_key(stored: object) -> bool:
    """Whether a stored ``files.path`` value is a key: a 17-byte blob that starts with a NUL byte
    (an empty blob, a TEXT value or any real path is not)."""
    return isinstance(stored, bytes) and len(stored) == KEY_LENGTH and stored[0] == 0


def lookup_paths(path: bytes) -> tuple[bytes, bytes]:
    """The two values a row of ``path`` can be stored under, the path first."""
    return path, key(path)


def key_row_exists(conn: sqlite3.Connection, path: bytes) -> bool:
    """Whether the store holds a row under the key of ``path`` (and so the file is known only in
    its compacted form)."""
    row = conn.execute("SELECT 1 FROM files WHERE path = ?", (key(path),)).fetchone()
    return row is not None


class KeyRowNotRestored(Exception):
    """A file has no row at its path but one at its key: ``eventstore.read_file`` refuses to read
    it (it would insert events beside the stored buckets). A per-file error: the caller counts the
    file, goes on with the others and the next run retries."""


# --- the session of a file --------------------------------------------------------------------


def session_of_file(conn: sqlite3.Connection, file_id: int) -> str | None:
    """The session a file row belongs to, found through ``rollups.file_id``, ``agents.file_id`` and
    ``sessions.main_file_id`` (the first of the three that names it), or None when none does.
    ``rollups`` has no index on ``file_id`` alone: use ``file_in_session`` where the session is
    known."""
    if has_rollups(conn):
        row = conn.execute(
            "SELECT session_id FROM rollups WHERE file_id = ? LIMIT 1", (file_id,)
        ).fetchone()
        if row is not None:
            return str(row[0])
    row = conn.execute(
        "SELECT session_id FROM agents WHERE file_id = ? LIMIT 1", (file_id,)
    ).fetchone()
    if row is not None:
        return str(row[0])
    row = conn.execute(
        "SELECT session_id FROM sessions WHERE main_file_id = ? LIMIT 1", (file_id,)
    ).fetchone()
    return None if row is None else str(row[0])


def file_in_session(conn: sqlite3.Connection, file_id: int, session_id: str) -> bool:
    """Whether one of the three links names ``file_id`` for ``session_id`` (every lookup uses an
    index that starts with the session)."""
    if has_rollups(conn) and (
        conn.execute(
            "SELECT 1 FROM rollups WHERE session_id = ? AND file_id = ? LIMIT 1",
            (session_id, file_id),
        ).fetchone()
        is not None
    ):
        return True
    if (
        conn.execute(
            "SELECT 1 FROM agents WHERE session_id = ? AND file_id = ? LIMIT 1",
            (session_id, file_id),
        ).fetchone()
        is not None
    ):
        return True
    return (
        conn.execute(
            "SELECT 1 FROM sessions WHERE session_id = ? AND main_file_id = ?",
            (session_id, file_id),
        ).fetchone()
        is not None
    )


def _session_allows(conn: sqlite3.Connection, file_id: int, session_id: str) -> bool:
    """The restore guard: a file with no session may be restored (nothing refers to it, so nothing
    can be counted twice); otherwise its session must be the listed candidate's, or a false hash
    match would hand one session's row to another session's file."""
    return file_in_session(conn, file_id, session_id) or session_of_file(conn, file_id) is None


def _referenced(conn: sqlite3.Connection, file_id: int) -> bool:
    """Whether any table still refers to the row (events, buckets, agents or a main file)."""
    queries = [
        "SELECT 1 FROM events WHERE file_id = ? LIMIT 1",
        "SELECT 1 FROM agents WHERE file_id = ? LIMIT 1",
        "SELECT 1 FROM sessions WHERE main_file_id = ? LIMIT 1",
    ]
    if has_rollups(conn):
        queries.append("SELECT 1 FROM rollups WHERE file_id = ? LIMIT 1")
    return any(conn.execute(sql, (file_id,)).fetchone() is not None for sql in queries)


# --- the restore ------------------------------------------------------------------------------


@dataclass
class Restored:
    """What one ``restore_listed`` did. ``unmatched`` key rows were left (a session mismatch: the
    listed file stays unmatched and the run reports it); ``conflicts`` were skipped because a row
    already held the real path and the key row is still referenced; ``dropped`` key rows were
    deleted for the same reason when nothing referred to them."""

    restored: int = 0
    cleared: int = 0
    unmatched: int = 0
    conflicts: int = 0
    dropped: int = 0
    warnings: list[str] = field(default_factory=list)


class _Transacting(Protocol):
    @property
    def conn(self) -> sqlite3.Connection: ...

    def transaction(self) -> AbstractContextManager[sqlite3.Connection]: ...


class _Guard(Protocol):
    def check_still_holder(self, conn: sqlite3.Connection) -> None: ...


def _has_gone_seq(conn: sqlite3.Connection) -> bool:
    return any(r[1] == "gone_seq" for r in conn.execute("PRAGMA table_info(files)"))


def _find(
    conn: sqlite3.Connection, listed: Sequence[Candidate], clear_marks: bool, has_gone: bool
) -> tuple[list[int], list[tuple[int, bytes, Candidate]]]:
    """The rows to give back a path (``(id, key, candidate)``) and the ids of the pathed rows a
    listed file is present for (``clear_marks``: the old ``clear_gone_marks``). Reads only."""
    sql = f"SELECT id, path FROM files WHERE {KEY_ROWS_SQL}"
    if clear_marks and has_gone:
        sql += " OR gone_seq IS NOT NULL"
    rows = conn.execute(sql).fetchall()
    keyed = [(int(r[0]), bytes(r[1])) for r in rows if is_key(r[1])]
    by_key: dict[bytes, Candidate] = {}
    if keyed:  # the hashes are computed only for a store that holds a key row
        by_key = {key(c.path): c for c in listed}
    present = {c.path for c in listed} if clear_marks else set()
    clear = [
        int(r[0]) for r in rows if isinstance(r[1], bytes) and not is_key(r[1]) and r[1] in present
    ]
    return clear, [(i, k, by_key[k]) for i, k in keyed if k in by_key]


def _restore_one(
    conn: sqlite3.Connection, row_id: int, stored: bytes, candidate: Candidate, has_gone: bool
) -> str:
    """Give one key row its path back; returns what happened. Never raises on the ``UNIQUE``
    index: the update runs only while no row holds the path."""
    if not _session_allows(conn, row_id, candidate.session_id):
        return "unmatched"
    gone = ", gone_seq = NULL" if has_gone else ""
    done = conn.execute(
        f"UPDATE files SET path = ?{gone} WHERE id = ? AND path = ? "
        "AND NOT EXISTS (SELECT 1 FROM files WHERE path = ?)",
        (candidate.path, row_id, stored, candidate.path),
    ).rowcount
    if done:
        return "restored"
    held = conn.execute("SELECT 1 FROM files WHERE path = ?", (candidate.path,)).fetchone()
    if held is None:
        return "unmatched"  # the key row changed under us (not possible under the lease)
    if _referenced(conn, row_id):
        return "conflict"
    conn.execute("DELETE FROM files WHERE id = ? AND path = ?", (row_id, stored))
    return "dropped"


def _apply(
    conn: sqlite3.Connection,
    clear: Sequence[int],
    keyed: Sequence[tuple[int, bytes, Candidate]],
    has_gone: bool,
    result: Restored,
) -> None:
    if clear:
        conn.executemany("UPDATE files SET gone_seq = NULL WHERE id = ?", [(i,) for i in clear])
        result.cleared += len(clear)
    for row_id, stored, candidate in keyed:
        what = _restore_one(conn, row_id, stored, candidate, has_gone)
        if what == "restored":
            result.restored += 1
        elif what == "dropped":
            result.dropped += 1
        elif what == "conflict":
            result.conflicts += 1
        else:
            result.unmatched += 1


def _finish(result: Restored) -> Restored:
    if result.conflicts:
        result.warnings.append("path_key_conflict")
    return result


def restore_listed(
    store: _Transacting,
    lease: _Guard,
    listed: Sequence[Candidate],
    *,
    clear_marks: bool = True,
    chunk: int = CHUNK,
) -> Restored:
    """Match every listed file to its ``files`` row in both forms (the path, or its key) and give a
    key row its path back, in short transactions of at most ``chunk`` rows with the lease checked
    in each. ``clear_marks`` also clears ``gone_seq`` of every pathed row a listed file is present
    for (every live ingest does: a file that came back and is deleted again is marked again with a
    newer counter). Call it after ``plan``'s listing and before ``scan``."""
    result = Restored()
    if not listed:
        return result
    has_gone = _has_gone_seq(store.conn)
    clear, keyed = _find(store.conn, listed, clear_marks, has_gone)
    steps = max(len(clear), len(keyed))
    for start in range(0, steps, chunk):
        with store.transaction() as tx:
            lease.check_still_holder(tx)
            _apply(tx, clear[start : start + chunk], keyed[start : start + chunk], has_gone, result)
    return _finish(result)


def restore_snapshot(conn: sqlite3.Connection, listed: Sequence[Candidate]) -> Restored:
    """``restore_listed`` for a private in-memory copy that is not a ``Store`` (the ``--dry-run``
    snapshot): key rows only, no gone marks, nothing shared to lock."""
    result = Restored()
    if not listed:
        return result
    has_gone = _has_gone_seq(conn)
    _, keyed = _find(conn, listed, False, has_gone)
    if keyed:
        conn.execute("BEGIN")
        try:
            _apply(conn, [], keyed, has_gone, result)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    return _finish(result)


def key_aware(stale: set[bytes]) -> Callable[[bytes], bool]:
    """``path -> whether it (or its key) is in ``stale```: the lookup of ``stale_first`` and the
    other readers that run before the restore. The key is hashed only when ``stale`` holds one."""
    keys = {s for s in stale if is_key(s)}
    if not keys:
        return stale.__contains__
    return lambda path: path in stale or key(path) in keys


__all__ = [
    "IS_KEY_SQL",
    "KEY_CANDIDATE_SQL",
    "KEY_LENGTH",
    "KEY_ROWS_SQL",
    "KeyRowNotRestored",
    "Restored",
    "file_in_session",
    "is_key",
    "key",
    "key_aware",
    "key_row_exists",
    "lookup_paths",
    "restore_listed",
    "restore_snapshot",
    "session_of_file",
]
