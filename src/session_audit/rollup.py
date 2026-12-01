"""The rollup pass (issue #45, D25; ``docs/design.md``, Rollup; Counting rules 9 of
``docs/interface.md``).

It replaces the per-event rows of an old session whose every transcript is gone from disk with
15-minute totals (``rollups``). Deleting detail cannot be undone, so every deletion is gated three
times, and each gate is checked again before every batch:

1. the session is older than ``rollup.after`` (its retention age) and is not being pruned,
2. every file the session owns is absent from disk now (``Gateway.path_absent``; a file under a
   transcript root that lists no project directory counts as present, so an unmounted root never
   marks anything gone) and none is being reread,
3. every file was marked gone (``files.gone_seq``) by an earlier pass at a counter value that is
   strictly below ``meta.clean_ingest_seq`` now: a clean full ingest finished after the mark.

The ingest lease serializes this pass with every ingest, so the counter read, the marks and the
deletions all happen under the lease the caller holds (the proof of the gate depends on it).

A batch is one transaction: the buckets of its events are inserted (or merged into the previous
batch's row) and exactly those events are deleted, so every committed state counts each event once.
A group (a call with its errors and denials) is never split, and a group is rolled only when every
member is counted, in this session, in one file, with exactly one stored copy of its key; anything
else is kept as events. A crash or a budget stop leaves committed batches rolled and the session
open (``rolled_at`` null): the next pass takes it again and decides the kept events again.

``--dry-run`` runs the same gate and the same batches over a read-only view, writes nothing, and
makes every file-system call before its read transaction opens.
"""

from __future__ import annotations

import os
import sqlite3
import stat as statmod
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from . import errors, pathcompact, pathkey
from .eventstore import DELETE_BATCH, WriteGuard, ensure_margin
from .gateway import Gateway
from .reader import SCAN_CAP, open_discovery
from .retention import MARKER, epoch_ms, expired_sessions, ms, parse_marker
from .store import ReadConnection, Store, has_rollups, read_consistent

BATCH = DELETE_BATCH  # events (members of groups) examined or rolled by one transaction
GROUP_MAX = 9  # a call and at most eight events that refer to it
INT_MAX = 2**63 - 1
ENTRY_LIMIT = 10_000  # directory entries looked at to find one project directory
FIRST_ENTRIES = 256  # looked at first; the rest only when none of them is a directory
WAITING = ("present", "first_seen_gone", "no_clean_ingest", "rereading")
KINDS = ("message", "tool_call", "tool_error", "denial", "interruption", "turn", "compaction")
_CHUNK = 500
_NAME_MAX = 128
_META_MAX = 2**62

# One event, with the integer milliseconds of its turn time computed as the queries compute them.
_COLUMNS = (
    "e.id, e.key, e.ref, e.file_id, e.kind, e.ts, e.slot, e.session_id, e.agent_id, e.model, "
    "e.tool, e.input_tokens, e.output_tokens, e.cache_read_tokens, e.cache_write_5m_tokens, "
    "e.cache_write_1h_tokens, CAST(ROUND(e.seconds * 1000) AS INTEGER), e.counted"
)
_INSERT = (
    "INSERT INTO rollups (file_id, session_id, agent_id, slot, kind, model, tool, timed, events, "
    "input_tokens, output_tokens, cache_read_tokens, cache_write_5m_tokens, cache_write_1h_tokens, "
    "seconds_ms, min_ts, max_ts, rolled_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
    "?, ?, ?)"
)
_MERGE = (
    "UPDATE rollups SET events = ?, input_tokens = ?, output_tokens = ?, cache_read_tokens = ?, "
    "cache_write_5m_tokens = ?, cache_write_1h_tokens = ?, seconds_ms = ?, min_ts = ?, "
    "max_ts = ? WHERE id = ?"
)


class Ev(NamedTuple):
    id: int
    key: str
    ref: str | None
    file_id: int
    kind: str
    ts: int | None
    slot: int | None
    session_id: str | None
    agent_id: str | None
    model: str | None
    tool: str | None
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_5m_tokens: int
    cache_write_1h_tokens: int
    seconds_ms: int | None
    counted: int

    def tokens(self) -> tuple[int, int, int, int, int]:
        return (
            self.input_tokens,
            self.output_tokens,
            self.cache_read_tokens,
            self.cache_write_5m_tokens,
            self.cache_write_1h_tokens,
        )


# --- the counts ----------------------------------------------------------------------------------


@dataclass
class Counts:
    """What a pass did (or, in a dry run, would do): ``defs.json#/$defs/rollup_counts``."""

    rolled: int = 0  # sessions finished
    remaining: int = 0  # candidates the budget left for later
    waiting: dict[str, int] = field(default_factory=lambda: dict.fromkeys(WAITING, 0))
    events_rolled: int = 0
    events_kept: int = 0
    rows: int = 0

    @property
    def complete(self) -> bool:
        return self.remaining == 0

    def document(self) -> dict[str, Any]:
        return {
            "complete": self.complete,
            "sessions": {"rolled": self.rolled, "remaining": self.remaining},
            "waiting": dict(self.waiting),
            "events": {"rolled": self.events_rolled, "kept": self.events_kept},
            "rows": self.rows,
        }


# --- the files on disk ---------------------------------------------------------------------------


class Presence:
    """Is a stored transcript path gone from disk? Only ``Gateway.path_absent`` says yes, and only
    for a path below a transcript root that lists at least one project directory: a root that does
    not open, is empty or holds no directory (an unmounted mount point is an empty directory) makes
    every file below it present, and so does a path below no configured root. The roots are looked
    at again by ``refresh`` before every gate decision, outside any transaction."""

    def __init__(
        self,
        gateway: Gateway,
        roots: Sequence[str],
        scan_cap: int = SCAN_CAP,
        after_walk: Callable[[], None] | None = None,
    ) -> None:
        self._gateway = gateway
        self._after_walk = after_walk  # called after every whole-root walk (the lease check)
        self._roots = tuple(roots)
        self._scan_cap = scan_cap
        self._key_memo: dict[bytes, bool] = {}
        self._bases: list[tuple[bytes, bool]] = []  # (root path with a trailing slash, populated)
        self._owners: list[tuple[bytes, str]] = []  # (configured spelling, trimmed; the root)
        self._memo: dict[bytes, bool] | None = None  # set by ``freeze``: a dry run's answers
        self._walk_done = False
        self._walk_keys: frozenset[bytes] | None = None

    def refresh(self) -> None:
        if self._memo is not None:
            return
        bases: list[tuple[bytes, bool]] = []
        owners: list[tuple[bytes, str]] = []
        for root in self._roots:
            names = {_trim(os.fsencode(root))}
            populated = False
            try:
                handle = self._gateway.open_root(root)
            except OSError:
                handle = None
            if handle is not None:
                try:
                    names.add(_trim(handle.path))
                    populated = _has_project(handle)
                finally:
                    handle.close()
            bases.extend((name, populated) for name in names if name)
            owner = _trim(os.fsencode(root))  # the configured spelling only, never the resolved one
            if owner:
                owners.append((owner, root))
        self._bases = bases
        self._owners = owners

    def roots_of(self, path: bytes) -> list[str]:
        """Every configured root whose configured spelling (trailing slashes trimmed) is a path
        prefix of a stored path, never the resolved spelling: only a file under at least one may
        be compacted to a key (pathcompact, the root fence), and all of them are recorded, so a
        root that lists the file differently from a nested one is not forgotten. Needs
        ``refresh``."""
        return [root for base, root in self._owners if path.startswith(base + b"/")]

    def root_digests(self) -> frozenset[str]:
        return pathcompact.root_digests(self._roots)

    def absent(self, path: bytes) -> bool:
        if pathkey.is_key(path):
            return False  # a key is never looked up (lstat of a NUL path raises): see key_absent
        if self._memo is not None:
            return self._memo.get(path, False)
        return self._lookup(path)

    def key_absent(self, stored: bytes) -> bool:
        """Whether the file a key row stands for is gone from disk. The key has no path to
        ``lstat``, so every project directory of every configured root is listed with the
        reader's own discovery (the same caps and safety as ``ingest``) and ``key(candidate.path)``
        of every listed file is compared. The hash of the full path identifies the file, so no
        session or project filter applies. The cached listing only ever answers present: an
        absent answer is confirmed by one fresh walk (a file may have come back since the cache was
        built), which replaces the cache. Only a clean walk of every configured root that finds no
        match says absent; every doubt is present. Under the frozen memo (dry run) the memo is
        final and nothing is walked."""
        if self._memo is not None:
            return self._key_memo.get(stored, False)
        return self._walk_absent(stored)

    def _walk_absent(self, stored: bytes) -> bool:
        if self._walk_done:
            cached = self._walk_keys
            if cached is None or stored in cached:
                return False
        found = self._walk_now()
        return found is not None and stored not in found

    def _walk_now(self) -> frozenset[bytes] | None:
        """Walk every root now and replace the cache; then let the lease check run, so a slow walk
        cannot silently outlive the lease."""
        self._walk_done = True
        self._walk_keys = self._walk()
        if self._after_walk is not None:
            self._after_walk()
        return self._walk_keys

    def _walk(self) -> frozenset[bytes] | None:
        # Every configured root must be usable and populated (an unmounted root lists nothing),
        # and a key belongs to no root, so there is no "under no configured root" case.
        if not self._roots or not self._bases or not all(pop for _, pop in self._bases):
            return None
        try:
            discovery = open_discovery(
                self._gateway,
                self._roots,
                excluded=lambda _name: False,
                pruned_at=lambda _id: None,
                scan_cap=self._scan_cap,
            )
        except (errors.CliError, OSError, ValueError, UnicodeError):
            return None  # a root that does not open, or a symlinked or escaping component
        try:
            with discovery:
                keys = frozenset(pathkey.key(c.path) for c in discovery.candidates())
                stats = discovery.stats
                clean = (
                    not discovery.warnings
                    and not discovery.unusable_roots
                    and stats.unsafe == 0
                    and stats.vanished == 0
                    and stats.unreadable_dirs == 0
                    and not stats.capped_roots
                )
        except Exception:  # noqa: BLE001 - any failure while listing is a doubt: present
            return None
        return keys if clean else None

    def _lookup(self, path: bytes) -> bool:
        best: tuple[int, bool] | None = None
        for base, populated in self._bases:
            if path.startswith(base + b"/") and (best is None or len(base) > best[0]):
                best = (len(base), populated)
        if best is None or not best[1]:
            return False
        return self._gateway.path_absent(path)

    def freeze(self, paths: Sequence[bytes], keys: Sequence[bytes] = ()) -> None:
        """Look every path (and walk once for the key rows) now and answer from these results from
        then on (``refresh`` does nothing): the dry run makes all its file-system calls before its
        read transaction."""
        self.refresh()
        answers = {path: self._lookup(path) for path in paths if not pathkey.is_key(path)}
        found = self._walk_now() if keys else None  # one walk for all the key rows
        self._key_memo = {k: found is not None and k not in found for k in keys}
        self._memo = answers


def _trim(path: bytes) -> bytes:
    return path.rstrip(b"/")


def _has_project(handle: Any) -> bool:
    """Does the root list a directory? The first ``FIRST_ENTRIES`` entries are looked at first and
    the listing is widened to ``ENTRY_LIMIT`` only when none of them is a directory (a populated
    root answers at the first directory it meets)."""
    seen = 0
    for limit in (min(FIRST_ENTRIES, ENTRY_LIMIT), ENTRY_LIMIT):
        try:
            names, more = handle.entries(limit)
        except OSError:
            return False
        for name in names[seen:]:
            try:
                info = handle.lstat(name)
            except (OSError, ValueError):
                continue
            if statmod.S_ISDIR(info.st_mode):
                return True
        seen = len(names)
        if not more or limit >= ENTRY_LIMIT:
            return False
    return False


# --- the facts of the store ----------------------------------------------------------------------


class FileRow(NamedTuple):
    id: int
    path: bytes
    rereading: int
    gone_seq: int | None


def clean_seq(conn: sqlite3.Connection) -> int:
    """``meta.clean_ingest_seq``; absent, not a whole number or out of range counts as 0 (which
    can never be above a mark, so nothing rolls on a tampered value)."""
    row = conn.execute("SELECT value FROM meta WHERE key = 'clean_ingest_seq'").fetchone()
    if row is None or row[0] is None:
        return 0
    try:
        value = int(row[0])
    except (TypeError, ValueError, OverflowError):
        return 0
    return value if 0 <= value <= _META_MAX else 0


def session_file_ids(conn: sqlite3.Connection, session_id: str, modern: bool) -> set[int]:
    """Every file id the session names: its main file, its agents' files, and the file of any
    event or bucket of it."""
    sql = (
        "SELECT main_file_id FROM sessions WHERE session_id = ? AND main_file_id IS NOT NULL "
        "UNION SELECT file_id FROM agents WHERE session_id = ? AND file_id IS NOT NULL "
        "UNION SELECT DISTINCT file_id FROM events WHERE session_id = ?"
    )
    params = [session_id] * 3
    if modern:
        sql += " UNION SELECT DISTINCT file_id FROM rollups WHERE session_id = ?"
        params.append(session_id)
    return {r[0] for r in conn.execute(sql, params)}


def file_rows(conn: sqlite3.Connection, ids: Sequence[int], modern: bool) -> list[FileRow]:
    gone = "gone_seq" if modern else "NULL"
    rows: list[FileRow] = []
    for start in range(0, len(ids), _CHUNK):
        part = ids[start : start + _CHUNK]
        marks = ",".join("?" * len(part))
        for r in conn.execute(
            f"SELECT id, path, rereading, {gone} FROM files WHERE id IN ({marks})", part
        ):
            gone_seq = r[3] if type(r[3]) is int else None
            rows.append(FileRow(r[0], bytes(r[1]), r[2], gone_seq))
    return rows


def row_reason(rows: Sequence[FileRow], wanted: int, clean: int) -> str | None:
    """The first reason the rows of a session do not allow a rollup (the disk is not looked at):
    a file row missing counts as present (nothing can be proved about it)."""
    if len(rows) != wanted or not rows:
        return "present"
    if any(r.rereading for r in rows):
        return "rereading"
    if any(r.gone_seq is None for r in rows):
        return "first_seen_gone"
    if not all(clean > (r.gone_seq or 0) for r in rows):
        return "no_clean_ingest"
    return None


def candidate_paths(
    conn: sqlite3.Connection, cutoff_ms: int, not_before_ms: int | None = None
) -> tuple[list[bytes], list[bytes]]:
    """Every stored path of every candidate session and every key row to walk for (the dry run
    looks them up first)."""
    modern = has_rollups(conn)
    paths: set[bytes] = set()
    keys: set[bytes] = set()
    for session_id in _candidates(conn, cutoff_ms, not_before_ms):
        ids = sorted(session_file_ids(conn, session_id, modern))
        for r in file_rows(conn, ids, modern):
            if pathkey.is_key(r.path):
                keys.add(r.path)
            else:
                paths.add(r.path)
    return sorted(paths), sorted(keys)


def _candidates(
    conn: sqlite3.Connection, cutoff_ms: int, not_before_ms: int | None = None
) -> Iterator[str]:
    marker = conn.execute("SELECT value FROM meta WHERE key = ?", (MARKER,)).fetchone()
    pruning = parse_marker(marker[0])[0] if marker is not None else None
    for session_id in expired_sessions(
        conn, cutoff_ms, unrolled_only=True, not_before_ms=not_before_ms
    ):
        if session_id != pruning:
            yield session_id


# --- buckets -------------------------------------------------------------------------------------


class Acc:
    """The totals of one bucket row. ``fits`` keeps every sum inside SQLite's integer range: a
    sum that would leave it starts another row (rows with one key are valid and additive)."""

    __slots__ = ("events", "max_ts", "min_ts", "seconds", "tokens")

    def __init__(self) -> None:
        self.events = 0
        self.tokens = [0, 0, 0, 0, 0]
        self.seconds: int | None = None
        self.min_ts: int | None = None
        self.max_ts: int | None = None

    def fits(self, events: int, tokens: Sequence[int], seconds: int | None) -> bool:
        if self.events + events > INT_MAX:
            return False
        if any(a + b > INT_MAX for a, b in zip(self.tokens, tokens, strict=True)):
            return False
        return seconds is None or self.seconds is None or self.seconds + seconds <= INT_MAX

    def add(
        self,
        events: int,
        tokens: Sequence[int],
        seconds: int | None,
        min_ts: int | None,
        max_ts: int | None,
    ) -> None:
        self.events += events
        for i, value in enumerate(tokens):
            self.tokens[i] += value
        if seconds is not None:
            self.seconds = seconds if self.seconds is None else self.seconds + seconds
        if min_ts is not None and max_ts is not None:
            self.min_ts = min_ts if self.min_ts is None else min(self.min_ts, min_ts)
            self.max_ts = max_ts if self.max_ts is None else max(self.max_ts, max_ts)

    def fits_acc(self, other: Acc) -> bool:
        return self.fits(other.events, other.tokens, other.seconds)

    def merge(self, other: Acc) -> None:
        self.add(other.events, other.tokens, other.seconds, other.min_ts, other.max_ts)


Key = tuple[int, str | None, int | None, str, str | None, str | None, int]


@dataclass
class Written:
    """A bucket row of the previous batch that the next batch may add to (None id: a dry run)."""

    row_id: int | None
    acc: Acc


@dataclass
class Batch:
    accs: dict[Key, list[Acc]] = field(default_factory=dict)
    delete_ids: list[int] = field(default_factory=list)
    kept_ids: list[int] = field(default_factory=list)
    last_slot: dict[int, int | None] = field(default_factory=dict)
    cursor: int = 0
    done: bool = False


@dataclass
class SessionState:
    cursor: int = 0
    boundary: dict[Key, Written] = field(default_factory=dict)
    rolled_ids: set[int] = field(default_factory=set)  # a dry run deletes nothing: remembered
    kept: set[int] = field(default_factory=set)  # counted once, when the session is finished


# --- groups --------------------------------------------------------------------------------------


def _events(conn: sqlite3.Connection, where: str, params: Sequence[object], limit: int) -> list[Ev]:
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM events e WHERE {where} LIMIT ?", (*params, limit)
    ).fetchall()
    return [Ev(*r) for r in rows]


def _copies(conn: sqlite3.Connection, key: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM (SELECT 1 FROM events WHERE key = ? LIMIT 2)", (key,)
    ).fetchone()
    return int(row[0])


def _text(value: object) -> bool:
    return value is None or (isinstance(value, str) and len(value) <= _NAME_MAX)


def _plain(e: Ev) -> bool:
    """Values the bucket row can hold exactly: whole non-negative counts, whole times, names within
    their column limits and a known kind. Anything else keeps its event (a hostile store never
    makes the pass fail on a constraint or round a value)."""
    if type(e.id) is not int or type(e.file_id) is not int or e.kind not in KINDS:
        return False
    for value in e.tokens():
        if type(value) is not int or value < 0:
            return False
    for value in (e.ts, e.slot):
        if value is not None and type(value) is not int:
            return False
    if e.seconds_ms is not None and (type(e.seconds_ms) is not int or e.seconds_ms < 0):
        return False
    return (
        isinstance(e.session_id, str)
        and len(e.session_id) <= _NAME_MAX
        and _text(e.agent_id)
        and _text(e.model)
        and _text(e.tool)
    )


def group_of(conn: sqlite3.Connection, session_id: str, e: Ev) -> tuple[list[Ev], bool]:
    """The group of a counted event of the session and whether it may be rolled up (design.md,
    Rollup, Which events are rolled up): a call is the head of its group with every event that
    refers to it; an error or denial belongs to its call's group when that call is stored once,
    counted, in this session and in the error's file; every other event is a group of one. The
    first member is the head. A group that may not roll is returned as far as it was read."""
    if e.ref is not None:
        if e.kind not in ("tool_error", "denial"):
            return [e], False
        calls = _events(conn, "e.key = ?", (e.ref,), 2)
        if len(calls) != 1:
            return [e], False
        call = calls[0]
        if (
            call.kind != "tool_call"
            or call.counted != 1
            or call.session_id != session_id
            or call.file_id != e.file_id
        ):
            return [e], False
    elif e.kind == "tool_call":
        call = e
    else:
        return [e], _single_ok(conn, session_id, e)
    refs = _events(conn, "e.ref = ?", (call.key,), GROUP_MAX)
    members = [call, *refs]
    if len(members) > GROUP_MAX:
        return members, False
    ok = all(r.kind in ("tool_error", "denial") for r in refs)
    ok = ok and call.ref is None
    ok = ok and all(_member_ok(conn, session_id, call.file_id, m) for m in members)
    # a stored ref to an error or denial would resolve through it once it is gone (any session)
    ok = ok and not any(_referred_to(conn, m.key) for m in refs)
    return members, ok


def _single_ok(conn: sqlite3.Connection, session_id: str, e: Ev) -> bool:
    """An event that is not a call: nothing may refer to its key (a call's key is the only one
    that is referred to; a stored ref to anything else would resolve through this event)."""
    return _member_ok(conn, session_id, e.file_id, e) and not _referred_to(conn, e.key)


def _referred_to(conn: sqlite3.Connection, key: str) -> bool:
    return bool(_events(conn, "e.ref = ?", (key,), 1))


def _member_ok(conn: sqlite3.Connection, session_id: str, file_id: int, m: Ev) -> bool:
    return (
        m.counted == 1
        and m.session_id == session_id
        and m.file_id == file_id
        and _plain(m)
        and _copies(conn, m.key) == 1
    )


def _resolved(call: Ev, m: Ev) -> tuple[str | None, str | None]:
    """The model and tool the queries resolve for ``m``: its own, else its call's (Counting
    rules 6)."""
    if m is call:
        return m.model, m.tool
    return (m.model if m.model is not None else call.model), (
        m.tool if m.tool is not None else call.tool
    )


def _fresh(conn: sqlite3.Connection, session_id: str, state: SessionState, limit: int) -> list[Ev]:
    """The next ``limit`` counted events after the cursor that a real pass would still find. A real
    pass deleted what it rolled; a dry run did not, so it skips ``state.rolled_ids`` and reads on
    until ``limit`` events are found or the session ends (so both make the same batches)."""
    found: list[Ev] = []
    after = state.cursor
    while True:
        page = _events(
            conn,
            "e.session_id = ? AND e.counted = 1 AND e.id > ? ORDER BY e.id",
            (session_id, after),
            limit,
        )
        found.extend(e for e in page if e.id not in state.rolled_ids)
        if len(page) < limit:
            return found[:limit]
        if len(found) >= limit:
            return found[:limit]
        after = page[-1].id


def plan_batch(
    conn: sqlite3.Connection, session_id: str, state: SessionState, limit: int = BATCH
) -> Batch:
    """The next batch of a session: up to ``limit`` events examined or rolled, from the counted
    events after the cursor in id order. Reads only."""
    base = _fresh(conn, session_id, state, limit)
    batch = Batch(cursor=state.cursor)
    seen: set[int] = set()
    used = 0
    examined_all = True
    for e in base:
        if used >= limit:
            examined_all = False
            break
        batch.cursor = e.id
        if e.id in seen:
            continue
        members, ok = group_of(conn, session_id, e)
        seen.update(m.id for m in members)
        used += len(members)
        if not ok:
            kept = {m.id for m in members if m.counted == 1 and m.session_id == session_id}
            batch.kept_ids.extend(sorted(kept | {e.id}))
            continue
        call = members[0]
        for m in members:
            model, tool = _resolved(call, m)
            _add(batch, m, model, tool)
    batch.done = examined_all and len(base) < limit
    return batch


def _add(batch: Batch, m: Ev, model: str | None, tool: str | None) -> None:
    timed = 0 if m.ts is None else 1
    key: Key = (m.file_id, m.agent_id, m.slot, m.kind, model, tool, timed)
    accs = batch.accs.setdefault(key, [])
    tokens = m.tokens()
    if not accs or not accs[-1].fits(1, tokens, m.seconds_ms):
        accs.append(Acc())
    accs[-1].add(1, tokens, m.seconds_ms, m.ts, m.ts)
    batch.delete_ids.append(m.id)
    batch.last_slot[m.file_id] = m.slot


# --- the pass ------------------------------------------------------------------------------------


class Pass:
    """One pass over the candidates. ``store`` and ``lease`` are given for a real pass (it writes,
    under that lease); both None for a dry run over a read connection (it writes nothing)."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        gateway: Gateway,
        presence: Presence,
        *,
        cutoff_ms: int,
        deadline: float,
        store: Store | None = None,
        lease: WriteGuard | None = None,
        batch: int = BATCH,
        counts: Counts | None = None,
        not_before_ms: int | None = None,
    ) -> None:
        self.not_before_ms = not_before_ms
        self.conn = conn
        self.gateway = gateway
        self.presence = presence
        self.cutoff_ms = cutoff_ms
        self.deadline = deadline
        self.store = store
        self.lease = lease
        self.batch = batch
        self.counts = Counts() if counts is None else counts
        self._modern = has_rollups(conn)
        self._stopped = False

    @property
    def applying(self) -> bool:
        return self.store is not None

    def _now_ms(self) -> int:
        return epoch_ms(self.gateway.now())

    def late(self) -> bool:
        return self._late()

    def _late(self) -> bool:
        return self._stopped or self.gateway.monotonic() >= self.deadline

    def run(self) -> Counts:
        for session_id in _candidates(self.conn, self.cutoff_ms, self.not_before_ms):
            if self._late():
                self._stopped = True
                self.counts.remaining += 1
                continue
            self._session(session_id)
        return self.counts

    def catch_up(self) -> None:
        """Compact the file rows of sessions rolled up earlier (bounded, resumable; a real pass
        only). The pass's own budget and lease apply."""
        if self.store is None or self.lease is None:
            return
        self.presence.refresh()
        modern = self._modern
        pathcompact.catch_up(
            self.store,
            self.lease,
            self.presence.roots_of,
            self.presence.absent,
            self.presence.root_digests(),
            lambda conn, sid: session_file_ids(conn, sid, modern),
            late=self._late,
        )

    # -- the gate ---------------------------------------------------------------------------

    def _gate(self, session_id: str, ids: list[int]) -> str | None:
        """The first reason the session cannot be rolled up now, else None. The disk is looked at
        with no transaction open; the marks are written in short transactions of their own (a
        dry run writes none)."""
        self.presence.refresh()
        rows = file_rows(self.conn, ids, self._modern)
        clean = clean_seq(self.conn)
        if len(rows) != len(ids) or not rows:
            return "present"
        if any(r.rereading for r in rows):
            return "rereading"
        present = []
        for r in rows:
            if pathkey.is_key(r.path):
                if not self._keys_trusted() or not self.presence.key_absent(r.path):
                    present.append(r)
            elif not self.presence.absent(r.path):
                present.append(r)
        if present:
            self._write_marks([r.id for r in present if r.gone_seq is not None], None)
            return "present"
        unmarked = [r.id for r in rows if r.gone_seq is None]
        if unmarked:
            self._write_marks(unmarked, clean)
            return "first_seen_gone"
        return row_reason(rows, len(ids), clean)

    def _keys_trusted(self) -> bool:
        """Whether a key row may be judged absent: false (every key is present) while a root a
        compacted file lay under is no longer configured (pathcompact, the root fence)."""
        return pathcompact.keys_trusted(self.conn, self.presence.root_digests())

    def _write_marks(self, ids: list[int], value: int | None) -> None:
        """Clear (``None``) or stamp ``gone_seq`` of the files, in one short transaction. A stamp
        is the counter as read inside the transaction, under the lease."""
        if not ids or self.store is None or self.lease is None or not self._modern:
            return
        ensure_margin(self.store, self.lease)
        with self.store.transaction() as conn:
            self.lease.check_still_holder(conn)
            stamp = None if value is None else clean_seq(conn)
            for start in range(0, len(ids), _CHUNK):
                part = ids[start : start + _CHUNK]
                marks = ",".join("?" * len(part))
                if stamp is None:
                    conn.execute(
                        f"UPDATE files SET gone_seq = NULL WHERE id IN ({marks}) "
                        "AND gone_seq IS NOT NULL",
                        part,
                    )
                else:
                    conn.execute(
                        f"UPDATE files SET gone_seq = ? WHERE id IN ({marks}) AND gone_seq IS NULL",
                        [stamp, *part],
                    )

    # -- one session ------------------------------------------------------------------------

    def _margin(self) -> None:
        """Renew the lease when little is left. It comes before the gate of every batch, so the
        last ``lstat`` of the session's files is the last step before the batch transaction."""
        if self.store is not None and self.lease is not None:
            ensure_margin(self.store, self.lease)

    def _session(self, session_id: str) -> None:
        ids = sorted(session_file_ids(self.conn, session_id, self._modern))
        state = SessionState()
        first = True
        while True:
            if not first and self._late():
                self._stopped = True
                self.counts.remaining += 1
                return
            first = False
            self._margin()
            reason = self._gate(session_id, ids)  # a file may have come back since the last batch
            if reason is not None:
                self.counts.waiting[reason] += 1
                return
            outcome = self._apply_batch(session_id, ids, state)
            if outcome == "done":
                self.counts.rolled += 1
                self.counts.events_kept += len(state.kept)
                return
            if outcome == "closed":  # not a candidate any more: nothing to count
                return
            if outcome != "more":
                self.counts.waiting[outcome] += 1
                return

    def _apply_batch(self, session_id: str, ids: list[int], state: SessionState) -> str:
        """One batch. Returns ``more``, ``done``, ``closed`` (the session row is missing or already
        rolled: nothing is counted) or the waiting reason that stopped the session (found again
        inside the transaction)."""
        if self.store is None or self.lease is None:
            batch = plan_batch(self.conn, session_id, state, self.batch)
            written = self._simulate(batch, state)
            self._finish(batch, state, written)
            return "done" if batch.done else "more"
        with self.store.transaction() as conn:
            self.lease.check_still_holder(conn)
            why = row_reason(file_rows(conn, ids, self._modern), len(ids), clean_seq(conn))
            if why is not None:
                return why
            if not self._open(conn, session_id):
                return "closed"
            batch = plan_batch(conn, session_id, state, self.batch)
            written = self._write(conn, session_id, batch, state)
            if batch.done:
                conn.execute(
                    "UPDATE sessions SET rolled_at = ? WHERE session_id = ?",
                    (self._now_ms(), session_id),
                )
                # Its events are gone in this transaction: a file no event names keeps only a key.
                pathcompact.compact_files(
                    conn, ids, self.presence.roots_of, self.presence.root_digests()
                )
        self._finish(batch, state, written)
        return "done" if batch.done else "more"

    @staticmethod
    def _open(conn: sqlite3.Connection, session_id: str) -> bool:
        row = conn.execute(
            "SELECT rolled_at FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return row is not None and row[0] is None

    def _finish(
        self, batch: Batch, state: SessionState, written: tuple[int, dict[Key, Written]]
    ) -> None:
        rows, boundary = written
        self.counts.rows += rows
        self.counts.events_rolled += len(batch.delete_ids)
        state.kept.update(batch.kept_ids)
        if not self.applying:
            state.rolled_ids.update(batch.delete_ids)
        state.cursor = batch.cursor
        state.boundary = boundary

    def _simulate(self, batch: Batch, state: SessionState) -> tuple[int, dict[Key, Written]]:
        return self._place(batch, state, None, "")

    def _write(
        self, conn: sqlite3.Connection, session_id: str, batch: Batch, state: SessionState
    ) -> tuple[int, dict[Key, Written]]:
        written = self._place(batch, state, conn, session_id)
        conn.executemany("DELETE FROM events WHERE id = ?", [(i,) for i in batch.delete_ids])
        return written

    def _place(
        self,
        batch: Batch,
        state: SessionState,
        conn: sqlite3.Connection | None,
        session_id: str,
    ) -> tuple[int, dict[Key, Written]]:
        """Insert the batch's buckets, or add them to the previous batch's row of the same key
        when the sums still fit (``conn`` None: only count what would be written). Returns the
        rows inserted and the rows the next batch may extend (those of the last slot of each
        file)."""
        inserted = 0
        latest: dict[Key, Written] = {}
        rolled_at = self._now_ms() if conn is not None else 0
        for key, accs in batch.accs.items():
            for acc in accs:
                prev = state.boundary.get(key)
                if prev is not None and prev.acc.fits_acc(acc):
                    prev.acc.merge(acc)
                    if conn is not None:
                        _update(conn, prev)
                    latest[key] = prev
                    continue
                row_id = None
                if conn is not None:
                    row_id = _insert(conn, session_id, key, acc, rolled_at)
                inserted += 1
                written = Written(row_id, acc)
                state.boundary.pop(key, None)  # a row that did not take it is not extended again
                latest[key] = written
        boundary = {
            key: w for key, w in latest.items() if key[2] == batch.last_slot.get(key[0], object())
        }
        return inserted, boundary


def _insert(conn: sqlite3.Connection, session_id: str, key: Key, acc: Acc, rolled_at: int) -> int:
    file_id, agent_id, slot, kind, model, tool, timed = key
    cursor = conn.execute(
        _INSERT,
        (
            file_id,
            session_id,
            agent_id,
            slot,
            kind,
            model,
            tool,
            timed,
            acc.events,
            *acc.tokens,
            acc.seconds,
            acc.min_ts,
            acc.max_ts,
            rolled_at,
        ),
    )
    assert cursor.lastrowid is not None
    return int(cursor.lastrowid)


def _update(conn: sqlite3.Connection, written: Written) -> None:
    acc = written.acc
    conn.execute(
        _MERGE, (acc.events, *acc.tokens, acc.seconds, acc.min_ts, acc.max_ts, written.row_id)
    )


# --- entry points --------------------------------------------------------------------------------

RENEW_SLACK_SECONDS = 600.0  # the lease is renewed this long after the budget, then left to expire


def bound_lease(lease: Any, gateway: Gateway, budget: timedelta) -> None:
    """Renew the lease only until the budget plus ``RENEW_SLACK_SECONDS`` from now: a pass wedged
    in a file-system call loses the lease and fails closed at its next write. Both callers (the
    ``rollup`` command and ``prune``) set it just before the pass."""
    lease.renew_until = gateway.monotonic() + budget.total_seconds() + RENEW_SLACK_SECONDS


def log_pass(
    store: Store, actor: str, counts: Counts, *, complete: bool, vacuumed: bool = False
) -> None:
    """Append the ``rollup`` log entry of a pass that rolled anything or vacuumed (``prune``
    never vacuums)."""
    if counts.events_rolled or counts.rolled or vacuumed:
        store.log.append(
            actor,
            "rollup",
            complete=complete,
            sessions=counts.rolled,
            events=counts.events_rolled,
            rows=counts.rows,
            vacuumed=vacuumed,
        )


def run_pass(
    store: Store,
    lease: WriteGuard,
    gateway: Gateway,
    roots: Sequence[str],
    *,
    after: timedelta,
    budget: timedelta,
    batch: int = BATCH,
    now: datetime | None = None,
    counts: Counts | None = None,
    not_before_ms: int | None = None,
) -> Counts:
    """The real pass, holding the ingest ``lease`` the caller took. Returns its counts; the caller
    logs and checkpoints. A caller that passes ``counts`` finds in it what the pass did even when
    it raised (batches already committed stay rolled, so they must still be logged).
    ``not_before_ms`` (``prune``: its retention cutoff) leaves out sessions retention deletes."""
    now = gateway.now() if now is None else now
    presence = Presence(gateway, roots, after_walk=lambda: ensure_margin(store, lease))
    work = Pass(
        store.conn,
        gateway,
        presence,
        cutoff_ms=epoch_ms(now) - ms(after),
        deadline=gateway.monotonic() + budget.total_seconds(),
        store=store,
        lease=lease,
        batch=batch,
        counts=counts,
        not_before_ms=not_before_ms,
    )
    counts = work.run()
    if not work.late():
        work.catch_up()
    return counts


def plan_pass(
    gateway: Gateway,
    directory: str,
    roots: Sequence[str],
    *,
    after: timedelta,
    budget: timedelta,
    batch: int = BATCH,
    now: datetime | None = None,
    not_before_ms: int | None = None,
) -> Counts:
    """The dry run: what a pass would do now. Nothing is written (not even a gone mark), no lease
    is taken, and every ``lstat`` and root listing happens before the read transaction that
    classifies (a first read finds the paths to look at)."""
    cutoff_ms = epoch_ms(gateway.now() if now is None else now) - ms(after)
    paths, keys = read_consistent(
        gateway,
        directory,
        lambda conn: ([], []) if conn is None else candidate_paths(conn, cutoff_ms, not_before_ms),
    )
    presence = Presence(gateway, roots)
    presence.freeze(paths, keys)
    deadline = gateway.monotonic() + budget.total_seconds()

    def classify(conn: ReadConnection | None) -> Counts:
        if conn is None:
            return Counts()
        return Pass(
            conn,
            gateway,
            presence,
            cutoff_ms=cutoff_ms,
            deadline=deadline,
            batch=batch,
            not_before_ms=not_before_ms,
        ).run()

    return read_consistent(gateway, directory, classify)


__all__ = [
    "BATCH",
    "RENEW_SLACK_SECONDS",
    "Counts",
    "Presence",
    "bound_lease",
    "log_pass",
    "plan_pass",
    "run_pass",
]
