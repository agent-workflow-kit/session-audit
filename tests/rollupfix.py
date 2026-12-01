"""A store written directly for the rollup pass tests (#45, PR 3): sessions, files and events by SQL
with exact control over keys, refs, files and copies, the gate's marks set by hand, and a Python
oracle that totals what the queries would print (events plus buckets) so a pass can be checked
against what the events alone gave.

``Fixture`` holds an ``eventhelp.Env`` (a store and the ingest lease on the real file system and a
scripted clock). The transcript root is ``env.root``; it holds one project directory, so a stored
path below it that does not exist on disk is truly absent."""

from __future__ import annotations

import contextlib
import os
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from session_audit.rollup import Counts, run_pass

from .eventhelp import Env, make_env

DAY = timedelta(days=1)
SLOT_MS = 900_000
T0 = 1_600_000_000_000  # 2020-09-13: far before the scripted clock (2026-01-01)
A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
ZERO_TOKENS = (0, 0, 0, 0, 0)


class Crash(Exception):
    """A simulated process crash."""


@dataclass
class Fixture:
    env: Env
    files: dict[int, Path] = field(default_factory=dict)
    next_key: int = 1

    @property
    def conn(self) -> sqlite3.Connection:
        return self.env.conn

    @property
    def root(self) -> Path:
        return self.env.root

    @contextlib.contextmanager
    def bulk(self) -> Iterator[None]:
        """Seed in one transaction (each autocommitted insert is a disk sync)."""
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def has(self, table: str, column: str) -> bool:
        return column in {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}

    def file(self, fid: int, session: str, *, agent: str | None = None, main: bool = True) -> Path:
        """A files row (and its sessions/agents row) at ``<root>/proj/<fid>.jsonl``, not on disk."""
        path = self.root / "proj" / f"{fid}.jsonl"
        self.files[fid] = path
        self.conn.execute(
            "INSERT INTO files (id, path, dev, inode, size, rules_version) "
            "VALUES (?, ?, 1, ?, 1, 1)",
            (fid, bytes(path), fid),
        )
        self.conn.execute(
            "INSERT OR IGNORE INTO sessions (session_id, project_dir, main_file_id, "
            "first_ingest_at, last_ingest_at) VALUES (?, 'proj', NULL, 1, 2)",
            (session,),
        )
        if agent is None:
            self.conn.execute(
                "UPDATE sessions SET main_file_id = ? WHERE session_id = ?", (fid, session)
            )
        else:
            self.conn.execute(
                "INSERT INTO agents (session_id, agent_id, file_id) VALUES (?, ?, ?)",
                (session, agent, fid),
            )
        return path

    def key(self) -> str:
        self.next_key += 1
        return f"{self.next_key:016x}"

    def event(
        self,
        session: str,
        fid: int,
        kind: str = "message",
        *,
        key: str | None = None,
        ref: str | None = None,
        ts: int | None = T0,
        slot: int | None | str = "auto",
        agent: str | None = None,
        model: str | None = "model-a",
        tool: str | None = None,
        tokens: tuple[Any, ...] = ZERO_TOKENS,
        seconds: float | None = None,
        counted: int = 1,
    ) -> str:
        key = key or self.key()
        if slot == "auto":
            slot = None if ts is None else ts // SLOT_MS
        self.conn.execute(
            "INSERT INTO events (key, ref, file_id, file_path, line_offset, kind, ts, slot, "
            "session_id, agent_id, model, tool, input_tokens, output_tokens, cache_read_tokens, "
            "cache_write_5m_tokens, cache_write_1h_tokens, seconds, native, counted) "
            "VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
            (
                key,
                ref,
                fid,
                self.next_key,
                kind,
                ts,
                slot,
                session,
                agent,
                model,
                tool,
                *tokens,
                seconds,
                counted,
            ),
        )
        return key

    def gone(self, seq: int = 1, clean: int = 2) -> None:
        """Every file marked gone at ``seq`` and the clean ingest counter at ``clean``."""
        if self.has("files", "gone_seq"):
            self.conn.execute("UPDATE files SET gone_seq = ?", (seq,))
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES ('clean_ingest_seq', ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (clean,),
        )

    def run(self, **options: Any) -> Counts:
        options.setdefault("after", DAY)
        options.setdefault("budget", timedelta(seconds=60))
        return run_pass(
            self.env.store, self.env.lease, self.env.gateway, [str(self.root)], **options
        )

    def ids(self, session: str | None = None) -> set[int]:
        sql = "SELECT id FROM events" + ("" if session is None else " WHERE session_id = ?")
        return {r[0] for r in self.conn.execute(sql, () if session is None else (session,))}

    def rollup_rows(self) -> list[tuple[Any, ...]]:
        return [
            tuple(r)
            for r in self.conn.execute(
                "SELECT file_id, session_id, agent_id, slot, kind, model, tool, timed, events, "
                "input_tokens, output_tokens, cache_read_tokens, cache_write_5m_tokens, "
                "cache_write_1h_tokens, seconds_ms, min_ts, max_ts FROM rollups ORDER BY id"
            )
        ]

    def totals(self) -> dict[tuple[Any, ...], list[Any]]:
        return totals(self.conn)

    def close(self) -> None:
        self.env.lease.release()
        self.env.close()


def make(tmp_path: Path) -> Fixture:
    env = make_env(tmp_path)
    (env.root / "proj").mkdir(parents=True, exist_ok=True)
    env.root.chmod(0o700)  # a key row is judged by a walk of the root, which doubts a loose one
    env.gateway.clock.advance(1)  # the clock is not at the very start of its life
    return Fixture(env)


def far_future(fx: Fixture) -> None:
    """Move the clock a year ahead (for stores whose events are in 2026)."""
    fx.env.gateway.clock.advance(400 * 86400)


# --- the oracle ---------------------------------------------------------------------------------

_RESOLVED = (
    "COALESCE(e.model, (SELECT c.model FROM events c WHERE c.key = e.ref "
    "ORDER BY c.counted DESC, c.id LIMIT 1)), "
    "COALESCE(e.tool, (SELECT c.tool FROM events c WHERE c.key = e.ref "
    "ORDER BY c.counted DESC, c.id LIMIT 1))"
)


def totals(conn: sqlite3.Connection) -> dict[tuple[Any, ...], list[Any]]:
    """What every query sums, per (session, agent, slot, kind, resolved model, resolved tool):
    the event count, the five token sums (Python integers: no 64-bit limit), the sum of turn
    milliseconds (None when there is none), the first and last ``ts`` and the events with no
    ``ts``. Counted events and buckets add."""
    out: dict[tuple[Any, ...], list[Any]] = defaultdict(
        lambda: [0, 0, 0, 0, 0, 0, None, None, None, 0]
    )

    def add(
        key: tuple[Any, ...],
        n: int,
        tokens: tuple[int, ...],
        seconds: int | None,
        low: int | None,
        high: int | None,
        untimed: int,
    ) -> None:
        acc = out[key]
        acc[0] += n
        for i, v in enumerate(tokens):
            acc[1 + i] += v
        if seconds is not None:
            acc[6] = seconds if acc[6] is None else acc[6] + seconds
        if low is not None and high is not None:
            acc[7] = low if acc[7] is None else min(acc[7], low)
            acc[8] = high if acc[8] is None else max(acc[8], high)
        acc[9] += untimed

    for r in conn.execute(
        f"SELECT e.session_id, e.agent_id, e.slot, e.kind, {_RESOLVED}, e.ts, e.input_tokens, "
        "e.output_tokens, e.cache_read_tokens, e.cache_write_5m_tokens, e.cache_write_1h_tokens, "
        "CAST(ROUND(e.seconds * 1000) AS INTEGER) FROM events e WHERE e.counted = 1"
    ):
        add(tuple(r[:6]), 1, tuple(r[7:12]), r[12], r[6], r[6], int(r[6] is None))
    for r in conn.execute(
        "SELECT session_id, agent_id, slot, kind, model, tool, events, input_tokens, "
        "output_tokens, cache_read_tokens, cache_write_5m_tokens, cache_write_1h_tokens, "
        "seconds_ms, min_ts, max_ts, timed FROM rollups"
    ):
        add(tuple(r[:6]), r[6], tuple(r[7:12]), r[12], r[13], r[14], r[6] if r[15] == 0 else 0)
    return {k: v for k, v in out.items()}


@contextlib.contextmanager
def crash_at(
    fx: Fixture, where: tuple[int, str] | None, log: list[str] | None = None
) -> Iterator[list[int]]:
    """Wrap ``store.transaction``: count the transactions and, at transaction ``n``, raise
    ``Crash`` before it begins, inside it (so it rolls back) or after it committed."""
    store = fx.env.store
    real = store.transaction
    count = [0]

    @contextlib.contextmanager
    def wrapped() -> Iterator[sqlite3.Connection]:
        count[0] += 1
        n = count[0]
        if where == (n, "before"):
            raise Crash(f"before {n}")
        with real() as conn:
            yield conn
            if where == (n, "inside"):
                raise Crash(f"inside {n}")
        if where == (n, "after"):
            raise Crash(f"after {n}")

    store.transaction = wrapped  # type: ignore[method-assign]
    try:
        yield count
    finally:
        store.transaction = real  # type: ignore[method-assign]


def touch(path: Path) -> None:
    """Make the stored file exist on disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"{}\n")


def drop(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
