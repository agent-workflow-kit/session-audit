"""Helpers for the path key tests (D30, #127 PR 2): nothing in the product writes a key row yet
(compaction is a later change), so tests turn a stored ``files`` row into one by hand, in the form
the design gives it (the path replaced by its key, the progress columns cleared, ``gone_seq``
set)."""

from __future__ import annotations

import sqlite3

from session_audit.pathkey import key
from session_audit.reader import Candidate

SESSION = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


def candidate(path: bytes, session: str = SESSION, *, agent: str | None = None) -> Candidate:
    """A listed file as discovery would give it (the size and ids are only hints)."""
    return Candidate(
        root_index=0,
        rel=(b"proj", path.rsplit(b"/", 1)[-1]),
        path=path,
        kind="main" if agent is None else "subagent",
        session_id=session,
        agent_id=agent,
        workflow=None,
        project=b"proj",
        size=0,
        mtime_ns=0,
        dev=0,
        ino=0,
    )


def add_file(
    conn: sqlite3.Connection,
    path: bytes,
    *,
    session: str | None = None,
    agent: str | None = None,
    gone: int | None = None,
    rules: int = 1,
) -> int:
    """A ``files`` row (with progress, as a read file has) and, with ``session``, the row of
    ``sessions`` (main file) or ``agents`` that names it."""
    cursor = conn.execute(
        "INSERT INTO files (path, dev, inode, size, offset, head_len, head_sha, tail_sha, "
        "rules_version, last_read, min_ts, max_ts) "
        "VALUES (?, 1, 7, 100, 100, 3, 'h', 't', ?, 5, 1000, 2000)",
        (path, rules),
    )
    file_id = cursor.lastrowid
    assert file_id is not None
    if gone is not None:
        conn.execute("UPDATE files SET gone_seq = ? WHERE id = ?", (gone, file_id))
    if session is not None:
        conn.execute(
            "INSERT OR IGNORE INTO sessions (session_id, project_dir, main_file_id, "
            "first_ingest_at, last_ingest_at) VALUES (?, 'proj', NULL, 1, 2)",
            (session,),
        )
        if agent is None:
            conn.execute(
                "UPDATE sessions SET main_file_id = ? WHERE session_id = ?", (file_id, session)
            )
        else:
            conn.execute(
                "INSERT INTO agents (session_id, agent_id, file_id) VALUES (?, ?, ?)",
                (session, agent, file_id),
            )
    return file_id


def add_bucket(conn: sqlite3.Connection, file_id: int, session: str, events: int = 3) -> None:
    """One rollup row of a file (the file's events as 15-minute totals)."""
    conn.execute(
        "INSERT INTO rollups (file_id, session_id, agent_id, slot, kind, model, tool, timed, "
        "events, input_tokens, output_tokens, cache_read_tokens, cache_write_5m_tokens, "
        "cache_write_1h_tokens, seconds_ms, min_ts, max_ts, rolled_at) "
        "VALUES (?, ?, NULL, 5, 'message', 'm', NULL, 1, ?, 10, 20, 0, 0, 0, NULL, 5, 6, 3)",
        (file_id, session, events),
    )


def to_key_row(conn: sqlite3.Connection, file_id: int, *, gone: int = 1) -> bytes:
    """Compact the row by hand (the B2 form of the design): the key replaces the path and the
    progress columns are cleared. Returns the key."""
    path = bytes(conn.execute("SELECT path FROM files WHERE id = ?", (file_id,)).fetchone()[0])
    stored = key(path)
    conn.execute(
        "UPDATE files SET path = ?, dev = 0, inode = 0, size = 0, offset = 0, head_len = 0, "
        "head_sha = NULL, tail_sha = NULL, last_read = NULL, skip_to_lf = 0, gone_seq = ? "
        "WHERE id = ?",
        (stored, gone, file_id),
    )
    return stored


def paths(conn: sqlite3.Connection) -> dict[int, bytes]:
    return {int(i): bytes(p) for i, p in conn.execute("SELECT id, path FROM files")}


def record_roots(conn: sqlite3.Connection, *roots: str) -> None:
    """The root fence of compaction (``meta.path_key_roots``) as a compaction under ``roots`` would
    have left it; a test that makes a key row by hand calls it so the gate trusts the key."""
    import json

    from session_audit.pathcompact import META_ROOTS, root_digest

    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        (META_ROOTS, json.dumps(sorted(root_digest(r) for r in roots))),
    )
