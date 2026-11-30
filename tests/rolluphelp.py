"""Helpers for the rollup query tests (#45, PR 1): a synthetic store written directly, and a test
oracle that rolls events up the way the design's groups and buckets say (``docs/design.md``,
Rollup). Nothing in the product produces rollups yet, so tests insert the rows themselves.

The roller here is deliberately plain Python over the same tables; it is not the pass (PR 3) and
shares no code with it.
"""

from __future__ import annotations

import random
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from session_audit.migrations import MIGRATIONS, Migration
from session_audit.store import open_store

from .ingesthelp import state_dir_of
from .storehelp import ClockedGateway

SLOT_MS = 900_000
BASE_SLOT = int(datetime(2026, 11, 14, tzinfo=UTC).timestamp()) // 900
SLOT_SPAN = 96 * 30  # thirty days: crosses ISO weeks and a month boundary
SESSIONS = (
    "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
    "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
    "dddddddd-dddd-4ddd-8ddd-dddddddddddd",
)
TOKEN_COLUMNS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_5m_tokens",
    "cache_write_1h_tokens",
)


@dataclass
class Corpus:
    """Ids of what ``build_store`` wrote."""

    sessions: tuple[str, ...] = SESSIONS
    files: dict[str, list[int]] = field(default_factory=dict)  # session -> file ids


def _key(n: int) -> str:
    return f"{n:016x}"


def build_store(
    home: Path,
    seed: int,
    *,
    events_per_session: int = 300,
    migrations: Sequence[Migration] | None = None,
) -> Corpus:
    """A migrated store under ``home`` holding four sessions with subagents, compactions, errors
    and denials with and without refs (one to a call in another session), null timestamps, a copy
    of two events of one session in another's file (counted 0) and tokens in every column."""
    rng = random.Random(seed)
    directory = state_dir_of(home)
    directory.parent.mkdir(parents=True, exist_ok=True)
    store = open_store(
        ClockedGateway(),
        str(directory),
        migrations=MIGRATIONS if migrations is None else migrations,
    )
    conn = store.conn
    corpus = Corpus()
    counter = 0
    calls: dict[str, list[tuple[str, int, str | None, str]]] = {}  # session -> keys, files
    errors: dict[str, list[tuple[str, int, str | None]]] = {sid: [] for sid in SESSIONS}
    file_id = 0
    for number, sid in enumerate(SESSIONS):
        main_file = file_id = file_id + 1
        agent_files = []
        for _ in range(2):
            file_id += 1
            agent_files.append(file_id)
        corpus.files[sid] = [main_file, *agent_files]
        for fid in corpus.files[sid]:
            conn.execute(
                "INSERT INTO files (id, path, dev, inode, size, min_ts, max_ts, first_cwd, "
                "first_entrypoint, rules_version, cost_state_usd, last_read) "
                "VALUES (?, ?, 1, ?, 1, ?, ?, ?, ?, 1, ?, 1)",
                (
                    fid,
                    f"/t/{sid}/{fid}".encode(),
                    fid,
                    BASE_SLOT * SLOT_MS,
                    (BASE_SLOT + SLOT_SPAN) * SLOT_MS,
                    f"/work/p{number % 2}",
                    "cli" if number % 2 else "sdk-cli",
                    None if fid != main_file or number == 2 else 1.25 * (number + 1),
                ),
            )
        conn.execute(
            "INSERT INTO sessions (session_id, project_dir, main_file_id, first_ingest_at, "
            "last_ingest_at) VALUES (?, ?, ?, 1, 2)",
            (sid, f"p{number}", main_file),
        )
        for a, fid in enumerate(agent_files):
            conn.execute(
                "INSERT INTO agents (session_id, agent_id, agent_type, file_id) "
                "VALUES (?, ?, 'general', ?)",
                (sid, f"agent-{number}-{a}", fid),
            )
        calls[sid] = []
    insert = (
        "INSERT INTO events (key, ref, file_id, file_path, line_offset, kind, ts, slot, "
        "session_id, agent_id, model, tool, input_tokens, output_tokens, cache_read_tokens, "
        "cache_write_5m_tokens, cache_write_1h_tokens, seconds, native, counted) "
        "VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)"
    )
    models = ("model-a", "model-b", None)
    tools = ("Bash", "Read", "Edit")
    for sid in SESSIONS:
        fids = corpus.files[sid]
        for _event in range(events_per_session):
            counter += 1
            slot: int | None = BASE_SLOT + rng.randrange(SLOT_SPAN if rng.random() < 0.4 else 4)
            ts: int | None = slot * SLOT_MS + rng.randrange(SLOT_MS) if slot is not None else None
            if rng.random() < 0.05:
                slot, ts = None, None
            which = rng.randrange(3)
            fid = fids[which]
            agent = None if which == 0 else f"agent-{SESSIONS.index(sid)}-{which - 1}"
            roll = rng.random()
            tokens = [0, 0, 0, 0, 0]
            model: str | None = None
            tool: str | None = None
            ref: str | None = None
            seconds: float | None = None
            if roll < 0.40:
                kind = "message"
                model = rng.choice(models)
                tokens = [rng.randrange(0, 5000) for _ in range(5)]
            elif roll < 0.60:
                kind = "tool_call"
                model = rng.choice(models[:2])
                tool = rng.choice(tools)
                calls[sid].append((_key(counter), fid, agent, str(slot)))
            elif roll < 0.72 and calls[sid]:
                kind = rng.choice(("tool_error", "denial"))
                if rng.random() < 0.85:
                    ref = rng.choice(calls[sid])[0]
                    fid = next(c[1] for c in calls[sid] if c[0] == ref)  # same file as its call
                    agent = next(c[2] for c in calls[sid] if c[0] == ref)
                if ref is not None and errors[sid] and rng.random() < 0.15:
                    # a chain: refers to an earlier error or denial (its own file and agent)
                    ref, fid, agent = rng.choice(errors[sid])
                    model = rng.choice(models)  # an own model, as a hostile line may carry
                if ref is None and rng.random() < 0.5:
                    other = calls[SESSIONS[(SESSIONS.index(sid) + 1) % 4]]
                    if other:
                        ref = other[0][0]
            elif roll < 0.80:
                kind = "interruption"
            elif roll < 0.92:
                kind = "turn"
                seconds = rng.randrange(1, 90_000) / 1000
            else:
                kind = "compaction"
            if kind in ("tool_error", "denial"):
                errors[sid].append((_key(counter), fid, agent))
            conn.execute(
                insert,
                (
                    _key(counter),
                    ref,
                    fid,
                    counter,
                    kind,
                    ts,
                    slot,
                    sid,
                    agent,
                    model,
                    tool,
                    *tokens,
                    seconds,
                    1,
                ),
            )
    # a copy (counted 0) of two counted events of the first session in the second one's main file
    for number, row in enumerate(
        conn.execute(
            "SELECT key, kind, ts, slot, model, tool FROM events WHERE session_id = ? "
            "AND counted = 1 AND ref IS NULL AND kind IN ('message', 'tool_call') "
            "ORDER BY id LIMIT 2",
            (SESSIONS[0],),
        ).fetchall()
    ):
        conn.execute(
            insert,
            (
                row[0],
                None,
                corpus.files[SESSIONS[1]][0],
                10_000 + number,
                row[1],
                row[2],
                row[3],
                SESSIONS[1],
                None,
                row[4],
                row[5],
                *([7] * 5 if row[1] == "message" else [0] * 5),
                None,
                0,
            ),
        )
    store.close()
    return corpus


def rolled_ids(conn: sqlite3.Connection, session_id: str, *, skip_every: int = 0) -> list[int]:
    """The ids of the counted events of a session that the design's groups allow to roll up. A
    call rolls with its referring events when all of them are in its file, its session, counted
    and have one stored copy; an error with a ref rolls only with that call; ``skip_every`` keeps
    every n-th ungrouped event as an event (to mix events and buckets in one session)."""

    def copies(key: str) -> int:
        return int(conn.execute("SELECT COUNT(*) FROM events WHERE key = ?", (key,)).fetchone()[0])

    rows = conn.execute(
        "SELECT id, key, ref, file_id, kind FROM events WHERE session_id = ? AND counted = 1 "
        "ORDER BY id",
        (session_id,),
    ).fetchall()
    by_key = {r[1]: r for r in rows}
    refs: dict[str, list[tuple[object, ...]]] = {}
    for r in conn.execute(
        "SELECT id, key, ref, file_id, session_id, counted FROM events WHERE ref IS NOT NULL"
    ):
        refs.setdefault(r[2], []).append(r)
    chosen: list[int] = []
    for n, (eid, key, ref, fid, kind) in enumerate(rows):
        if copies(key) != 1:
            continue
        if kind in ("tool_error", "denial") and ref is not None:
            call = by_key.get(ref)
            if call is None or call[3] != fid or call[4] != "tool_call" or copies(ref) != 1:
                continue
            members = refs.get(ref, [])
            if not _group_ok(call, members, session_id, copies):
                continue
        elif kind == "tool_call":
            members = refs.get(key, [])
            if len(members) > 8 or not _group_ok(by_key[key], members, session_id, copies):
                continue
        elif skip_every and n % skip_every == 0:
            continue
        chosen.append(eid)
    return chosen


def _group_ok(
    call: tuple[object, ...], members: list[tuple[object, ...]], sid: str, copies
) -> bool:  # noqa: ANN001
    return all(
        m[3] == call[3] and m[4] == sid and m[5] == 1 and copies(str(m[1])) == 1 for m in members
    )


def roll_session(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    batch: int = 10_000,
    skip_every: int = 0,
    mark_session: bool = True,
) -> int:
    """Replace the rollable counted events of one session with buckets, ``batch`` events at a
    time (a bucket key is split at a batch boundary: two rows with one key are valid). The caller
    owns the transaction. Returns the number of rows inserted."""
    inserted = 0
    ids = rolled_ids(conn, session_id, skip_every=skip_every)
    # resolve every model and tool first: a call deleted by an earlier batch must still give its
    # errors their frozen values (the pass keeps a group in one transaction)
    frozen = _frozen(conn, ids)
    for start in range(0, len(ids), batch):
        part = ids[start : start + batch]
        inserted += _roll_batch(conn, session_id, [frozen[i] for i in part])
        conn.execute(f"DELETE FROM events WHERE id IN ({','.join('?' * len(part))})", part)
    if mark_session and ids:
        conn.execute("UPDATE sessions SET rolled_at = 3 WHERE session_id = ?", (session_id,))
    return inserted


def roll_up(home: Path, session_ids: Iterable[str], **options: Any) -> int:
    """``roll_session`` for each session of the store under ``home``, one transaction each."""
    conn = sqlite3.connect(state_dir_of(home) / "state.db", isolation_level=None)
    inserted = 0
    try:
        for sid in session_ids:
            conn.execute("BEGIN")
            inserted += roll_session(conn, sid, **options)
            conn.execute("COMMIT")
    finally:
        conn.close()
    return inserted


def _frozen(conn: sqlite3.Connection, ids: list[int]) -> dict[int, tuple[Any, ...]]:
    """``{id: (file, agent, slot, kind, model, tool, ts, 5 token sums, seconds_ms)}`` with the
    model and tool resolved as the query would (a tool error or denial takes its call's)."""
    out: dict[int, tuple[Any, ...]] = {}
    for start in range(0, len(ids), 500):
        part = ids[start : start + 500]
        marks = ",".join("?" * len(part))
        for row in conn.execute(
            "SELECT e.id, e.file_id, e.agent_id, e.slot, e.kind, "
            "COALESCE(e.model, (SELECT c.model FROM events c WHERE c.key = e.ref "
            "ORDER BY c.counted DESC, c.id LIMIT 1)), "
            "COALESCE(e.tool, (SELECT c.tool FROM events c WHERE c.key = e.ref "
            "ORDER BY c.counted DESC, c.id LIMIT 1)), "
            "e.ts, e.input_tokens, e.output_tokens, e.cache_read_tokens, "
            "e.cache_write_5m_tokens, e.cache_write_1h_tokens, "
            "CAST(ROUND(e.seconds * 1000) AS INTEGER) "
            f"FROM events e WHERE e.id IN ({marks})",
            part,
        ):
            out[row[0]] = tuple(row[1:])
    return out


def _roll_batch(conn: sqlite3.Connection, sid: str, rows: list[tuple[Any, ...]]) -> int:
    buckets: dict[tuple[object, ...], list[int | None]] = {}
    for fid, agent, slot, kind, model, tool, ts, *rest in rows:
        timed = 0 if ts is None else 1
        key = (fid, agent, slot, kind, model, tool, timed)
        acc = buckets.setdefault(key, [0, 0, 0, 0, 0, 0, None, None, None])
        acc[0] = (acc[0] or 0) + 1
        for i in range(5):
            acc[1 + i] = (acc[1 + i] or 0) + rest[i]
        if rest[5] is not None:
            acc[6] = (acc[6] or 0) + rest[5]
        if ts is not None:
            acc[7] = ts if acc[7] is None else min(acc[7], ts)
            acc[8] = ts if acc[8] is None else max(acc[8], ts)
    for (fid, agent, slot, kind, model, tool, timed), acc in buckets.items():
        conn.execute(
            "INSERT INTO rollups (file_id, session_id, agent_id, slot, kind, model, tool, timed, "
            "events, input_tokens, output_tokens, cache_read_tokens, cache_write_5m_tokens, "
            "cache_write_1h_tokens, seconds_ms, min_ts, max_ts, rolled_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 3)",
            (fid, sid, agent, slot, kind, model, tool, timed, *acc),
        )
    return len(buckets)
