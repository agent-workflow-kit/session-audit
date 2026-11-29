"""Record enrichment: the collection of agent-spawn's agent records (interface, Record enrichment;
design, Record enrichment, D27).

``ingest`` calls ``collect`` after the claude-session capture when ``harness.records`` lists a
source. For ``agent-spawn`` it reads ``list --no-liveness`` once, then ``show --no-liveness`` for
every listed agent whose ``updated`` moved (at most ``CAP_PER_RUN`` a run, newest first, resuming
after a rotation cursor), and keeps ids, token states, epoch-millisecond times, counts and per-run
costs in ``agent_records`` and ``agent_record_runs`` (migration 4300). Nothing else of the sibling
document is stored: no name, label, working directory, window, worktree or message.

Everything agent-spawn prints is untrusted. Documents are parsed strictly
(``harness.strict_loads``),
every kept value is checked against its grammar (length first, then ``fullmatch``; a ``bool`` is
never an integer or a number) and an entry that breaks it is dropped whole and counted. Two values
are optional evidence and are stored as NULL instead (a ``claude_session_id`` that is not a
lowercase UUID, a ``cost_usd`` that is not a finite number from 0 to 1e6). An agent id reaches argv
only after it matched ``^ag-[a-z2-7]{8}$``. Nothing the sibling printed reaches stdout, stderr, a
warning or the log. No record state is an error: a missing, old, failing or slow agent-spawn is a
state in the report and in ``meta``, never an exit code, and never touches ``complete``,
``last_complete_ingest_at`` or ``clean_ingest_seq``. A store that cannot be written raises its
``CliError``, as for the claude-session capture.

The ``review-run`` source belongs to a later change (TODO(#43): review-run collection, PR 3); the
collection reports it as ``not_run`` until then.
"""

from __future__ import annotations

import enum
import json
import math
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from . import asversion
from .csversion import Presence, VersionCheck
from .gateway import CallResult, CallStatus, Gateway
from .harness import (
    FUTURE_SLACK,
    LIST_OUTPUT_LIMIT,
    LIST_TIMEOUT,
    MIN_CALL_SECONDS,
    Invalid,
    parse_instant,
    strict_loads,
    window_days,
)
from .store import Store

if TYPE_CHECKING:
    from .config import Settings

AGENT_SPAWN = "agent-spawn"
REVIEW_RUN = "review-run"
SOURCES = (AGENT_SPAWN, REVIEW_RUN)

# Per run: at most this many ``show`` calls (the failure cache does not shorten the slice).
CAP_PER_RUN = 500
SHOW_TIMEOUT = 30.0
# A show that ends with this much of the run budget left (or less) was ended by the deadline.
DEADLINE_EPSILON = 0.05
SHOW_OUTPUT_LIMIT = 1024 * 1024
# Hard row caps (code, not CHECKs); ``agent_record_runs`` holds at most MAX_RUNS rows per agent.
ROW_CAP = 100_000
MAX_RUNS = 64
# The failure cache: a ``show`` that failed is not retried while its ``updated`` is unchanged and
# the entry is younger than FAILED_TTL (an optimization; the rotation cursor is the guarantee).
FAILED_CACHE = 64
FAILED_TTL = timedelta(hours=6)
STATUSES = ("launching", "live", "parked", "tearing_down", "torn_down")
COST_MAX = 1_000_000.0

META_STATE = "records.agent-spawn"
META_FAILED = "records.agent-spawn.failed"
META_CURSOR = "records.agent-spawn.cursor"

# The states of ``ingest --json`` ``records``; ``off`` and ``not_run`` are decided by the caller.
OFF = "off"
NOT_RUN = "not_run"
SKIPPED = "skipped"
ABSENT = "absent"
TOO_OLD = "too_old"
FAILED = "failed"
PARTIAL = "partial"
OK = "ok"

_ASCII = re.ASCII
_AGENT_ID = re.compile(r"ag-[a-z2-7]{8}", _ASCII)
_CSESSION_ID = re.compile(r"cs-[a-z2-7]{8}", _ASCII)
_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    _ASCII,
)
_TOKEN = re.compile(r"[a-z][a-z0-9_-]{0,63}", _ASCII)  # state, mode, outcome ... of a sibling
_KIND = re.compile(
    r"[a-z0-9][a-z0-9_-]{0,63}", _ASCII
)  # agent-spawn's kind token: a digit may lead
_REASON = re.compile(r"[a-z][a-z0-9_-]{0,127}", _ASCII)  # last_end_reason and end_reason
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MS = timedelta(milliseconds=1)
_MAX_ID = 11
_RUN_MAX = 1_000_000


# --- counts -----------------------------------------------------------------------------------


@dataclass
class SourceCounts:
    """One source of ``ingest --json`` ``records``: ``state``, the valid entries of the list
    document (``listed``), the rows written (``captured``) and the dropped entries, the failed
    ``show`` calls and the nulled values (``errors``)."""

    state: str = OFF
    listed: int = 0
    captured: int = 0
    errors: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "listed": self.listed,
            "captured": self.captured,
            "errors": self.errors,
        }


@dataclass
class RecordCounts:
    agent_spawn: SourceCounts = field(default_factory=SourceCounts)
    review_run: SourceCounts = field(default_factory=SourceCounts)
    warnings: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "agent_spawn": self.agent_spawn.to_json(),
            "review_run": self.review_run.to_json(),
        }

    @classmethod
    def not_run(cls, listed: tuple[str, ...]) -> RecordCounts:
        """The report of an ingest with no harness step (``--dry-run``, ``--no-harness``,
        ``--session``, ``harness.enabled: off``, ``already_running``): a listed source is
        ``not_run``, any other ``off``."""
        counts = cls()
        if AGENT_SPAWN in listed:
            counts.agent_spawn.state = NOT_RUN
        if REVIEW_RUN in listed:
            counts.review_run.state = NOT_RUN
        return counts


# --- documents --------------------------------------------------------------------------------


@dataclass(frozen=True)
class ListEntry:
    agent_id: str
    updated_ms: int
    canonical: str  # the entry as canonical JSON: two entries of one id must be identical


@dataclass(frozen=True)
class RunRow:
    run: int
    csession_id: str
    claude_session_id: str | None
    run_kind: str | None
    outcome: str | None
    mode: str
    end_reason: str | None
    promoted: bool
    auto_resumed: bool
    exit_code: int | None
    cost_usd: float | None
    adopted_at: int | None
    ended_at: int | None


@dataclass(frozen=True)
class AgentRecord:
    agent_id: str
    csession_id: str | None
    status: str
    kind: str | None
    run_kind: str | None
    placement: str | None
    park_reason: str | None
    needs_attention: str | None
    last_outcome: str | None
    mode: str
    last_end_reason: str | None
    run: int | None
    forked_from: str | None
    ephemeral: bool
    created_at: int
    updated_at: int
    torn_down_at: int | None
    runs: tuple[RunRow, ...]
    nulled: int  # values stored as NULL instead of the sibling's (counted once each)


def to_ms(moment: datetime) -> int:
    """Epoch milliseconds (floor), computed in integers so no float rounding enters a row."""
    return (moment - _EPOCH) // _MS


def _instant(value: object, future_ms: int, *, nullable: bool = False) -> int | None:
    """An ISO 8601 instant as epoch milliseconds, not before 1970 and at most one day after the
    run's clock (a far-future value would pin a row)."""
    if value is None and nullable:
        return None
    moment = parse_instant(value)
    if moment is None:
        raise Invalid("not an instant")
    millis = to_ms(moment)
    if millis < 0 or millis > future_ms:
        raise Invalid("an instant out of range")
    return millis


def _text(value: object, pattern: re.Pattern[str], maximum: int, *, nullable: bool = False) -> Any:
    if value is None and nullable:
        return None
    if not isinstance(value, str) or len(value) > maximum or not pattern.fullmatch(value):
        raise Invalid("a value out of grammar")
    return value


def _flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise Invalid("not a boolean")
    return value


def _integer(value: object, low: int, high: int, *, nullable: bool = False) -> int | None:
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise Invalid("not an integer in range")
    return value


def _member(obj: dict[str, Any], key: str) -> Any:
    """A kept member; a missing one is an error (an unknown member is ignored)."""
    if key not in obj:
        raise Invalid("a missing member")
    return obj[key]


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise Invalid("not an object")
    return value


def _cost(value: object) -> float | None:
    """The cost of a run, or None for anything that is not a finite number from 0 to 1e6."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if not math.isfinite(number) or number < 0 or number > COST_MAX:
        return None
    return number


def _canonical(item: object) -> str:
    return json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def parse_list(text: str, *, now_ms: int, cutoff_ms: int) -> tuple[list[ListEntry], int]:
    """The valid entries of a ``list --no-liveness`` document and the number of entries dropped as
    errors. A document that is not one strict JSON object with an ``agents`` array is ``Invalid``.

    An entry is dropped whole, one error each, when its ``agent_id`` is out of grammar or any of
    ``created``, ``updated`` and ``torn_down_at`` is not an instant of the allowed range; an entry
    whose ``updated`` is older than ``cutoff_ms`` is dropped without an error (``prune`` would
    delete
    its row at once). An id listed twice with identical entries keeps one; entries of one id that
    differ in any member (``updated`` included) are all dropped, one error per distinct form, so a
    forged duplicate can neither replace nor shadow the real entry."""
    doc = strict_loads(text)
    if not isinstance(doc, dict) or not isinstance(doc.get("agents"), list):
        raise Invalid("not a list document")
    future_ms = now_ms + FUTURE_SLACK // _MS
    errors = 0
    by_id: dict[str, dict[str, ListEntry]] = {}
    for item in doc["agents"]:
        try:
            obj = _object(item)
            agent_id = _text(_member(obj, "agent_id"), _AGENT_ID, _MAX_ID)
            updated = _instant(_member(obj, "updated"), future_ms)
            _instant(_member(obj, "created"), future_ms)
            _instant(_member(obj, "torn_down_at"), future_ms, nullable=True)
            assert updated is not None
            entry = ListEntry(agent_id, updated, _canonical(obj))
        except Invalid:
            errors += 1
            continue
        if entry.updated_ms < cutoff_ms:
            continue
        by_id.setdefault(agent_id, {})[entry.canonical] = entry
    kept: list[ListEntry] = []
    for forms in by_id.values():
        if len(forms) == 1:
            kept.extend(forms.values())
        else:
            errors += len(forms)
    return kept, errors


def parse_show(text: str, expected: ListEntry, *, now_ms: int) -> AgentRecord:
    """A ``show --no-liveness`` document as an ``AgentRecord``. ``Invalid`` when it is not one
    strict JSON object, is about another agent, its ``agent.updated`` differs from the listed one
    as an instant or any kept value breaks its grammar (see ``parse_list`` for the instants).
    Runs beyond the 64 highest run numbers are dropped; two runs with one number make the
    document ``Invalid``."""
    doc = strict_loads(text)
    root = _object(doc)
    agent = _object(_member(root, "agent"))
    future_ms = now_ms + FUTURE_SLACK // _MS
    agent_id = _text(_member(agent, "agent_id"), _AGENT_ID, _MAX_ID)
    if agent_id != expected.agent_id:
        raise Invalid("not the requested agent")
    updated = _instant(_member(agent, "updated"), future_ms)
    if updated != expected.updated_ms:
        raise Invalid("updated differs from the list")
    raw_runs = _member(root, "runs")
    if not isinstance(raw_runs, list):
        raise Invalid("runs is not an array")
    runs: dict[int, RunRow] = {}
    nulled = 0
    for raw in raw_runs:
        row, bad = _parse_run(_object(raw), future_ms)
        if row.run in runs:
            raise Invalid("a run listed twice")
        runs[row.run] = row
        nulled += bad
    kept = tuple(runs[number] for number in sorted(runs)[-MAX_RUNS:])
    assert updated is not None
    created = _instant(_member(agent, "created"), future_ms)
    assert created is not None
    return AgentRecord(
        agent_id=agent_id,
        csession_id=_text(_member(agent, "csession_id"), _CSESSION_ID, _MAX_ID, nullable=True),
        status=_text(_member(agent, "status"), _TOKEN, 64),
        kind=_text(_member(agent, "kind"), _KIND, 64, nullable=True),
        run_kind=_text(_member(agent, "run_kind"), _KIND, 64, nullable=True),
        placement=_text(_member(agent, "placement"), _TOKEN, 64, nullable=True),
        park_reason=_text(_member(agent, "park_reason"), _TOKEN, 64, nullable=True),
        needs_attention=_text(_member(agent, "needs_attention"), _TOKEN, 64, nullable=True),
        last_outcome=_text(_member(agent, "last_outcome"), _TOKEN, 64, nullable=True),
        mode=_text(_member(agent, "mode"), _TOKEN, 64),
        last_end_reason=_text(_member(agent, "last_end_reason"), _REASON, 128, nullable=True),
        run=_integer(_member(agent, "run"), 1, _RUN_MAX, nullable=True),
        forked_from=_text(_member(agent, "forked_from"), _AGENT_ID, _MAX_ID, nullable=True),
        ephemeral=_flag(_member(agent, "ephemeral")),
        created_at=created,
        updated_at=updated,
        torn_down_at=_instant(_member(agent, "torn_down_at"), future_ms, nullable=True),
        runs=kept,
        nulled=nulled,
    )


def _parse_run(obj: dict[str, Any], future_ms: int) -> tuple[RunRow, int]:
    """One item of ``runs`` and how many of its values were stored as NULL."""
    outcome = _member(obj, "outcome")
    nulled = 0
    claude_session_id: str | None = None
    result: str | None = None
    reason: str | None = None
    exit_code: int | None = None
    cost: float | None = None
    if outcome is not None:
        done = _object(outcome)
        result = _text(_member(done, "outcome"), _TOKEN, 64)
        reason = _text(_member(done, "end_reason"), _REASON, 128, nullable=True)
        exit_code = _integer(_member(done, "exit_code"), 0, 255)
        claude_value = _member(done, "claude_session_id")
        if claude_value is not None:
            if (
                isinstance(claude_value, str)
                and len(claude_value) == 36
                and _UUID.fullmatch(claude_value)
            ):
                claude_session_id = claude_value
            else:
                nulled += 1
        cost_value = _member(done, "cost_usd")
        if cost_value is not None:
            cost = _cost(cost_value)
            if cost is None:
                nulled += 1
    row = RunRow(
        run=_integer(_member(obj, "run"), 1, _RUN_MAX) or 0,
        csession_id=_text(_member(obj, "csession_id"), _CSESSION_ID, _MAX_ID),
        claude_session_id=claude_session_id,
        run_kind=_text(_member(obj, "run_kind"), _KIND, 64, nullable=True),
        outcome=result,
        mode=_text(_member(obj, "mode"), _TOKEN, 64),
        end_reason=reason,
        promoted=_flag(_member(obj, "promoted")),
        auto_resumed=_flag(_member(obj, "auto_resumed")),
        exit_code=exit_code,
        cost_usd=cost,
        adopted_at=_instant(_member(obj, "adopted_at"), future_ms, nullable=True),
        ended_at=_instant(_member(obj, "ended_at"), future_ms, nullable=True),
    )
    return row, nulled


# --- the store --------------------------------------------------------------------------------


class Upsert(enum.Enum):
    INSERTED = "inserted"
    UPDATED = "updated"
    UNCHANGED = "unchanged"  # the stored row is as new or newer
    CAPPED = "capped"  # a new id while the table holds ROW_CAP rows


def upsert_agent_record(
    conn: sqlite3.Connection, record: AgentRecord, *, allow_new: bool
) -> Upsert:
    """Write ``record`` and its runs inside the caller's write transaction: the row is replaced
    only by a strictly newer ``updated_at``, and its runs are deleted and inserted with it, so a
    reader never sees a row with another version's runs. ``allow_new`` is false at the row cap."""
    current = conn.execute(
        "SELECT updated_at FROM agent_records WHERE agent_id = ?", (record.agent_id,)
    ).fetchone()
    if current is None and not allow_new:
        return Upsert.CAPPED
    if current is not None and record.updated_at <= current[0]:
        return Upsert.UNCHANGED
    conn.execute(
        "INSERT INTO agent_records (agent_id, csession_id, status, kind, run_kind, placement, "
        "park_reason, needs_attention, last_outcome, mode, last_end_reason, run, forked_from, "
        "ephemeral, created_at, updated_at, torn_down_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (agent_id) DO UPDATE SET csession_id = excluded.csession_id, "
        "status = excluded.status, kind = excluded.kind, run_kind = excluded.run_kind, "
        "placement = excluded.placement, park_reason = excluded.park_reason, "
        "needs_attention = excluded.needs_attention, last_outcome = excluded.last_outcome, "
        "mode = excluded.mode, last_end_reason = excluded.last_end_reason, run = excluded.run, "
        "forked_from = excluded.forked_from, ephemeral = excluded.ephemeral, "
        "created_at = excluded.created_at, updated_at = excluded.updated_at, "
        "torn_down_at = excluded.torn_down_at",
        (
            record.agent_id,
            record.csession_id,
            record.status,
            record.kind,
            record.run_kind,
            record.placement,
            record.park_reason,
            record.needs_attention,
            record.last_outcome,
            record.mode,
            record.last_end_reason,
            record.run,
            record.forked_from,
            1 if record.ephemeral else 0,
            record.created_at,
            record.updated_at,
            record.torn_down_at,
        ),
    )
    conn.execute("DELETE FROM agent_record_runs WHERE agent_id = ?", (record.agent_id,))
    conn.executemany(
        "INSERT INTO agent_record_runs (agent_id, run, csession_id, claude_session_id, run_kind, "
        "outcome, mode, end_reason, promoted, auto_resumed, exit_code, cost_usd, adopted_at, "
        "ended_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                record.agent_id,
                r.run,
                r.csession_id,
                r.claude_session_id,
                r.run_kind,
                r.outcome,
                r.mode,
                r.end_reason,
                1 if r.promoted else 0,
                1 if r.auto_resumed else 0,
                r.exit_code,
                r.cost_usd,
                r.adopted_at,
                r.ended_at,
            )
            for r in record.runs
        ],
    )
    return Upsert.INSERTED if current is None else Upsert.UPDATED


def _meta_text(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row is not None and isinstance(row[0], str) else None


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _compact(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))


def _loads(text: str | None) -> Any:
    if text is None:
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _is_ms(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 1 << 50


# --- the failure cache and the rotation cursor ------------------------------------------------

Key = tuple[int, str]  # the ordering key of a todo entry: (updated, agent_id)


def _load_failed(conn: sqlite3.Connection, now_ms: int) -> dict[str, tuple[int, int]]:
    """``agent_id`` to ``(updated_ms, at_ms)`` of the cached failures that are still valid; a
    value that is not what ``_dump_failed`` writes is an empty cache (only an optimization)."""
    found = _loads(_meta_text(conn, META_FAILED))
    cache: dict[str, tuple[int, int]] = {}
    if not isinstance(found, list):
        return cache
    ttl = FAILED_TTL // _MS
    for item in found[:FAILED_CACHE]:
        if (
            isinstance(item, list)
            and len(item) == 3
            and isinstance(item[0], str)
            and _AGENT_ID.fullmatch(item[0])
            and _is_ms(item[1])
            and _is_ms(item[2])
            and 0 <= now_ms - item[2] < ttl
        ):
            cache[item[0]] = (item[1], item[2])
    return cache


def _dump_failed(cache: dict[str, tuple[int, int]]) -> str:
    """At most FAILED_CACHE entries, the oldest failures evicted first (about 3,100 characters at
    most, under the 4,096 of a ``meta`` value)."""
    newest = sorted(cache.items(), key=lambda kv: (kv[1][1], kv[0]))[-FAILED_CACHE:]
    return _compact([[agent_id, updated, at] for agent_id, (updated, at) in newest])


def _load_cursor(conn: sqlite3.Connection) -> Key | None:
    found = _loads(_meta_text(conn, META_CURSOR))
    if (
        isinstance(found, list)
        and len(found) == 2
        and _is_ms(found[0])
        and isinstance(found[1], str)
        and _AGENT_ID.fullmatch(found[1])
    ):
        return (found[0], found[1])
    return None


# --- the collection ---------------------------------------------------------------------------


def _version_text(version: tuple[int, int, int] | None) -> str | None:
    return None if version is None else ".".join(str(part) for part in version)


class _Collection:
    """The state of one agent-spawn collection."""

    def __init__(
        self,
        gateway: Gateway,
        store: Store,
        command: str,
        days: int,
        retention: timedelta,
        deadline: float,
    ) -> None:
        self.gateway = gateway
        self.store = store
        self.command = command
        self.days = days
        self.deadline = deadline
        self.now = gateway.now()
        self.now_ms = to_ms(self.now)
        self.cutoff_ms = self.now_ms - retention // _MS
        self.counts = SourceCounts()
        self.warnings: list[str] = []
        self.version: tuple[int, int, int] | None = None
        self.capped = False
        self.nulled = False
        self.cache: dict[str, tuple[int, int]] = {}
        self.cursor: Key | None = None
        self.cursor_changed = False
        self.cache_loaded = False  # META_FAILED is written only after this run loaded it
        self.show_cut_short = False  # a show ended by the run budget, not by its own limit

    # -- helpers ------------------------------------------------------------------------------

    def remaining(self) -> float:
        return self.deadline - self.gateway.monotonic()

    def finish(self, state: str) -> None:
        """The state of this run, written to ``meta`` with the failure cache and the cursor in one
        short transaction (every path ends here, ``skipped`` and ``failed`` included)."""
        self.counts.state = state
        if state in (ABSENT, TOO_OLD, FAILED):
            self.warnings.append(f"records_unusable: {AGENT_SPAWN}: {state}")
        elif state == SKIPPED:
            self.warnings.append(f"records_capture_skipped: {AGENT_SPAWN}")
        elif state == PARTIAL:
            self.warnings.append(f"records_capture_partial: {AGENT_SPAWN}")
        if self.capped:
            self.warnings.append(f"records_capped: {AGENT_SPAWN}")
        if self.nulled:
            self.warnings.append(f"records_values_nulled: {AGENT_SPAWN}")
        with self.store.transaction() as conn:
            stored = _loads(_meta_text(conn, META_STATE))
            last_ok = stored.get("last_ok_at") if isinstance(stored, dict) else None
            if not (last_ok is None or _is_ms(last_ok)):
                last_ok = None
            _set_meta(
                conn,
                META_STATE,
                _compact(
                    {
                        "state": state,
                        "checked_at": self.now_ms,
                        "last_ok_at": self.now_ms if state == OK else last_ok,
                        "version": _version_text(self.version),
                    }
                ),
            )
            if self.cache_loaded and (
                self.cache
                or conn.execute("SELECT 1 FROM meta WHERE key = ?", (META_FAILED,)).fetchone()
            ):
                _set_meta(conn, META_FAILED, _dump_failed(self.cache))
            if self.cursor_changed:
                if self.cursor is None:
                    conn.execute("DELETE FROM meta WHERE key = ?", (META_CURSOR,))
                else:
                    _set_meta(conn, META_CURSOR, _compact([self.cursor[0], self.cursor[1]]))

    def run_call(self, argv: list[str], timeout: float, limit: int) -> CallResult:
        return self.gateway.run(argv, timeout=min(timeout, self.remaining()), stdout_limit=limit)

    # -- the steps ----------------------------------------------------------------------------

    def run(self) -> None:
        if self.remaining() < MIN_CALL_SECONDS:
            self.finish(SKIPPED)
            return
        check: VersionCheck = asversion.check_version(
            self.gateway,
            self.command,
            asversion.MIN_AS_RECORDS,
            timeout=min(asversion.VERSION_TIMEOUT, self.remaining()),
        )
        self.version = check.version
        if check.presence is Presence.MISSING:
            self.finish(ABSENT)
        elif check.presence is Presence.FAILED:
            self.finish(FAILED)
        elif check.presence is not Presence.OK:
            self.finish(TOO_OLD)
        else:
            self.collect_agents()

    def collect_agents(self) -> None:
        if self.remaining() < MIN_CALL_SECONDS:
            self.finish(SKIPPED)
            return
        argv = [self.command, "list", "--no-liveness"]
        for status in STATUSES:
            argv += ["--status", status]
        listed = self.run_call(
            [*argv, "--since", f"{self.days}d", "--json"], LIST_TIMEOUT, LIST_OUTPUT_LIMIT
        )
        if not listed.ok:
            self.finish(FAILED)
            return
        try:
            entries, dropped = parse_list(
                listed.stdout, now_ms=self.now_ms, cutoff_ms=self.cutoff_ms
            )
        except Invalid:
            self.finish(FAILED)
            return
        self.counts.errors += dropped
        self.counts.listed = len(entries)
        conn = self.store.conn
        stored = dict(conn.execute("SELECT agent_id, updated_at FROM agent_records"))
        rows = len(stored)
        self.cache = _load_failed(conn, self.now_ms)
        self.cache_loaded = True
        self.cursor = _load_cursor(conn)
        # A failure is remembered only for the same ``updated``; one that moved gets another try.
        listed_updated = {e.agent_id: e.updated_ms for e in entries}
        self.cache = {
            agent_id: kept
            for agent_id, kept in self.cache.items()
            if listed_updated.get(agent_id) == kept[0]
        }
        todo = [
            e
            for e in entries
            if (e.agent_id not in stored or e.updated_ms > stored[e.agent_id])
            and e.agent_id not in self.cache
        ]
        order = sorted(todo, key=self.key, reverse=True)
        start = 0
        if self.cursor is not None:
            start = next((i for i, e in enumerate(order) if self.key(e) < self.cursor), len(order))
            if start >= len(order):  # the cursor is past the last entry: wrap to the top
                start = 0
                self.set_cursor(None)
        budget_ended = False
        for position in range(start, min(len(order), start + CAP_PER_RUN)):
            entry = order[position]
            if self.remaining() < MIN_CALL_SECONDS:
                budget_ended = True
                break
            if rows >= ROW_CAP and entry.agent_id not in stored:
                # todo(#43): a capped table recovers only as rows age out; PR 5 owns the
                # remediation (prune by source and age). No show: its upsert would be refused.
                self.capped = True
            else:
                rows += self.fetch(entry, allow_new=rows < ROW_CAP)
                if self.show_cut_short:  # the budget ended inside the show: retry it next run
                    budget_ended = True
                    break
            self.set_cursor(self.key(entry) if position + 1 < len(order) else None)
        if budget_ended or self.capped:
            self.finish(PARTIAL)
        else:
            self.finish(OK)

    def key(self, entry: ListEntry) -> Key:
        """Newest first by ``(updated, agent_id)``: independent of the clock, so the cursor means
        the same thing in every run (``updated`` is validated at most a day past the clock)."""
        return (entry.updated_ms, entry.agent_id)

    def set_cursor(self, key: Key | None) -> None:
        if key != self.cursor:
            self.cursor = key
            self.cursor_changed = True

    def fail(self, entry: ListEntry) -> None:
        self.counts.errors += 1
        self.cache[entry.agent_id] = (entry.updated_ms, self.now_ms)

    def fetch(self, entry: ListEntry, *, allow_new: bool) -> int:
        """``show`` one agent and store it. Returns 1 when a new row was added, else 0."""
        limit = min(SHOW_TIMEOUT, self.remaining())
        shown = self.run_call(
            [self.command, "show", entry.agent_id, "--no-liveness", "--json"],
            limit,
            SHOW_OUTPUT_LIMIT,
        )
        if shown.status is CallStatus.TIMEOUT and (
            limit < SHOW_TIMEOUT or self.remaining() <= DEADLINE_EPSILON
        ):
            self.show_cut_short = True  # the run budget ended it: not the agent's failure
            return 0
        if shown.exit_is(10):
            return 0  # deleted since the list
        if not shown.ok:
            self.fail(entry)
            return 0
        try:
            record = parse_show(shown.stdout, entry, now_ms=self.now_ms)
            with self.store.transaction() as conn:
                outcome = upsert_agent_record(conn, record, allow_new=allow_new)
        except Invalid:
            self.fail(entry)
            return 0
        except sqlite3.IntegrityError:  # the table's own checks refused it: never stored
            self.fail(entry)
            return 0
        if record.nulled:
            self.counts.errors += record.nulled
            self.nulled = True
        self.cache.pop(entry.agent_id, None)
        if outcome is Upsert.CAPPED:
            self.capped = True
            return 0
        if outcome in (Upsert.INSERTED, Upsert.UPDATED):
            self.counts.captured += 1
        return 1 if outcome is Upsert.INSERTED else 0


def collect(gateway: Gateway, store: Store, settings: Settings, deadline: float) -> RecordCounts:
    """The record collection of one real ingest, for the sources ``harness.records`` lists, after
    the claude-session capture and under the same lease and budget. Never raises for anything a
    sibling does; a store that cannot be written raises its ``CliError``."""
    counts = RecordCounts()
    listed = settings.harness.records
    if AGENT_SPAWN in listed:
        run = _Collection(
            gateway,
            store,
            settings.harness.agent_spawn_cmd,
            window_days(settings.retention.sessions),
            settings.retention.sessions,
            deadline,
        )
        run.run()
        counts.agent_spawn = run.counts
        counts.warnings.extend(run.warnings)
    if REVIEW_RUN in listed:
        counts.review_run.state = NOT_RUN  # TODO(#43): review-run collection (PR 3)
    return counts


__all__ = [
    "AGENT_SPAWN",
    "CAP_PER_RUN",
    "FAILED_CACHE",
    "ROW_CAP",
    "AgentRecord",
    "ListEntry",
    "RecordCounts",
    "RunRow",
    "SourceCounts",
    "collect",
    "parse_list",
    "parse_show",
    "upsert_agent_record",
]
