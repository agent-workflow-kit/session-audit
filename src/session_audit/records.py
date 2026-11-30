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

The ``review-run`` source is one ``list --limit 2000`` call (review-run has no ``show`` and no
update time), parsed with the same strictness, whose runs are compared with their stored rows and
written in batches of ``REVIEW_BATCH`` only when a column differs. Its identity columns never change
once stored, except that an ``agent_id`` or ``csession_id`` that was NULL (review-run records them
when it launches the agent, after the run exists) may be set once; a finished run keeps its final
columns. A violation is one error and leaves the stored row as it was.
"""

from __future__ import annotations

import collections
import contextlib
import enum
import functools
import itertools
import json
import math
import re
import sqlite3
import sys
from collections.abc import Callable, Container, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from . import asversion, rrversion
from .csversion import Presence, VersionCheck
from .derive import format_ms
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

# review-run: one ``list`` call of at most this many runs (the newest of the window), written in
# transactions of at most REVIEW_BATCH rows.
REVIEW_LIMIT = 2000
REVIEW_BATCH = 500
COUNT_MAX = 2**31
MAX_WARNINGS = 16
SEVERITIES = ("blocker", "major", "minor", "nit", "info", "unspecified")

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
_REVIEW_ID = re.compile(r"rr-[a-z2-7]{8}", _ASCII)
# review-run's own grammars (``schemas/defs.json`` ``skill``, ``repo_id`` and ``pr`` of the pinned
# release; ``tests/test_records_review.py`` pins these expressions to the files).
_SKILL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", _ASCII)
_HOST = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*(?::[0-9]{1,5})?"
_REPO = re.compile(_HOST + r"(?:/(?!\.\.?(?:/|$))[A-Za-z0-9._-]+)+", _ASCII)
_PR = re.compile(_HOST + r"(?:/(?!\.\.?(?:/|#))[A-Za-z0-9._-]+)+#[1-9][0-9]{0,9}", _ASCII)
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


# --- the review-run document ------------------------------------------------------------------


@dataclass(frozen=True)
class ReviewRecord:
    """One run of ``review-run list``, the kept members only (``review_records`` columns)."""

    run_id: str
    agent_id: str | None
    csession_id: str | None
    previous_run: str | None
    state: str
    mode: str
    phase: str | None
    reason: str | None
    verdict: str | None
    risk: str | None
    coverage_status: str | None
    teardown: str | None
    exit_code: int | None
    skill: str
    repo: str
    pr: str
    severity_counts: str | None  # compact JSON of the six counts, or None while summary is null
    warnings: str  # compact JSON array of closed codes
    created_at: int
    escalated_at: int | None
    finished_at: int | None
    canonical: str = field(default="", compare=False, repr=False)  # the whole entry, for duplicates

    def values(self) -> tuple[Any, ...]:
        return tuple(getattr(self, name) for name in REVIEW_COLUMNS)

    def age_ms(self) -> int:
        """The instant retention measures: ``coalesce(finished_at, escalated_at, created_at)``."""
        for value in (self.finished_at, self.escalated_at):
            if value is not None:
                return value
        return self.created_at


REVIEW_COLUMNS = (
    "run_id",
    "agent_id",
    "csession_id",
    "previous_run",
    "state",
    "mode",
    "phase",
    "reason",
    "verdict",
    "risk",
    "coverage_status",
    "teardown",
    "exit_code",
    "skill",
    "repo",
    "pr",
    "severity_counts",
    "warnings",
    "created_at",
    "escalated_at",
    "finished_at",
)
# Never change once stored (review-run sets them when it creates the run).
_REVIEW_IDENTITY = ("skill", "repo", "pr", "mode", "previous_run", "created_at")
# NULL until review-run launches the agent, then fixed: a value may be set once, never changed.
_REVIEW_SET_ONCE = ("agent_id", "csession_id")
# Final once the run is finished (``finished_at`` stored); ``teardown``, ``warnings`` still change.
# review-run sets the agent only on a running or escalated run and ends a run (state, reason, exit
# code, ``finished_at``) in one transaction after which the run is immutable, so a finished run
# gains no agent or session and keeps its reason.
_REVIEW_FINAL = (
    "agent_id",
    "csession_id",
    "state",
    "reason",
    "exit_code",
    "finished_at",
    "verdict",
    "risk",
    "severity_counts",
    "coverage_status",
)


def _severity_counts(value: object) -> str:
    """The six counts as compact JSON in a fixed key order; any other shape is ``Invalid``."""
    obj = _object(value)
    if set(obj) != set(SEVERITIES):
        raise Invalid("severity_counts is not the six counts")
    counts = {key: _integer(obj[key], 0, COUNT_MAX) for key in SEVERITIES}
    return _compact(counts)


def _warning_codes(value: object) -> str:
    if not isinstance(value, list) or len(value) > MAX_WARNINGS:
        raise Invalid("warnings is not a short array")
    return _compact([_text(item, _TOKEN, 64) for item in value])


def _review_record(obj: dict[str, Any], future_ms: int) -> ReviewRecord:
    summary = _member(obj, "summary")
    verdict = risk = coverage = counts = None
    if summary is not None:
        done = _object(summary)
        verdict = _text(_member(done, "verdict"), _TOKEN, 64)
        risk = _text(_member(done, "risk"), _TOKEN, 64)
        coverage = _text(_member(done, "coverage_status"), _TOKEN, 64)
        counts = _severity_counts(_member(done, "severity_counts"))
    created = _instant(_member(obj, "created_at"), future_ms)
    assert created is not None
    return ReviewRecord(
        run_id=_text(_member(obj, "run_id"), _REVIEW_ID, _MAX_ID),
        agent_id=_text(_member(obj, "agent_id"), _AGENT_ID, _MAX_ID, nullable=True),
        csession_id=_text(_member(obj, "csession_id"), _CSESSION_ID, _MAX_ID, nullable=True),
        previous_run=_text(_member(obj, "previous_run"), _REVIEW_ID, _MAX_ID, nullable=True),
        state=_text(_member(obj, "state"), _TOKEN, 64),
        mode=_text(_member(obj, "mode"), _TOKEN, 64),
        phase=_text(_member(obj, "phase"), _TOKEN, 64, nullable=True),
        reason=_text(_member(obj, "reason"), _TOKEN, 64, nullable=True),
        verdict=verdict,
        risk=risk,
        coverage_status=coverage,
        teardown=_text(_member(obj, "teardown"), _TOKEN, 64, nullable=True),
        exit_code=_integer(_member(obj, "exit_code"), 0, 255, nullable=True),
        skill=_text(_member(obj, "skill"), _SKILL, 128),
        repo=_text(_member(obj, "repo"), _REPO, 255),
        pr=_text(_member(obj, "pr"), _PR, 266),
        severity_counts=counts,
        warnings=_warning_codes(_member(obj, "warnings")),
        created_at=created,
        escalated_at=_instant(_member(obj, "escalated_at"), future_ms, nullable=True),
        finished_at=_instant(_member(obj, "finished_at"), future_ms, nullable=True),
        canonical=_canonical(obj),
    )


def parse_review_list(
    text: str, *, now_ms: int, cutoff_ms: int
) -> tuple[list[ReviewRecord], int, bool]:
    """The valid runs of a ``review-run list`` document, the number of entries dropped as errors
    and the document's ``truncated``. A document that is not one strict JSON object with a
    ``runs`` array and a boolean ``truncated`` is ``Invalid``.

    An entry is dropped whole, one error each, when any kept member is missing or out of grammar
    or an instant is outside 1970 to one day past the clock; an entry whose
    ``coalesce(finished_at, escalated_at, created_at)`` is older than ``cutoff_ms`` is dropped
    without an error (``prune`` would delete its row at once). A ``run_id`` listed twice with
    identical entries keeps one; entries of one id that differ in any member are all dropped, one
    error per distinct form, so a forged duplicate can neither replace nor shadow the real run."""
    doc = strict_loads(text)
    if (
        not isinstance(doc, dict)
        or not isinstance(doc.get("runs"), list)
        or not isinstance(doc.get("truncated"), bool)
    ):
        raise Invalid("not a review-run list document")
    future_ms = now_ms + FUTURE_SLACK // _MS
    errors = 0
    by_id: dict[str, dict[str, ReviewRecord]] = {}
    for item in doc["runs"]:
        try:
            record = _review_record(_object(item), future_ms)
        except Invalid:
            errors += 1
            continue
        if record.age_ms() < cutoff_ms:
            continue
        by_id.setdefault(record.run_id, {})[record.canonical] = record
    kept: list[ReviewRecord] = []
    for forms in by_id.values():
        if len(forms) == 1:
            kept.extend(forms.values())
        else:
            errors += len(forms)
    # One agent and one csession per run: entries that share either are all dropped (a forged
    # claim can neither take over nor shadow the real run). ``previous_run`` may repeat.
    agents = collections.Counter(r.agent_id for r in kept if r.agent_id is not None)
    sessions = collections.Counter(r.csession_id for r in kept if r.csession_id is not None)
    unique = [
        r
        for r in kept
        if (r.agent_id is None or agents[r.agent_id] == 1)
        and (r.csession_id is None or sessions[r.csession_id] == 1)
    ]
    return unique, errors + len(kept) - len(unique), doc["truncated"]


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


def classify_review(stored: tuple[Any, ...] | None, record: ReviewRecord) -> Upsert | None:
    """What to do with ``record`` given its stored row (the ``REVIEW_COLUMNS`` values) or None:
    ``INSERTED`` (no stored row), ``UPDATED`` (rewrite), ``UNCHANGED``, or None for a violation of
    the immutability rules (an error; the stored row stays as it is)."""
    if stored is None:
        return Upsert.INSERTED
    now = record.values()
    old = dict(zip(REVIEW_COLUMNS, stored, strict=True))
    new = dict(zip(REVIEW_COLUMNS, now, strict=True))
    if any(old[name] != new[name] for name in _REVIEW_IDENTITY):
        return None
    if any(old[name] is not None and old[name] != new[name] for name in _REVIEW_SET_ONCE):
        return None
    if old["finished_at"] is not None and any(old[name] != new[name] for name in _REVIEW_FINAL):
        return None
    return Upsert.UNCHANGED if stored == now else Upsert.UPDATED


_REVIEW_UPSERT = (
    f"INSERT INTO review_records ({', '.join(REVIEW_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in REVIEW_COLUMNS)}) "
    "ON CONFLICT (run_id) DO UPDATE SET "
    + ", ".join(f"{name} = excluded.{name}" for name in REVIEW_COLUMNS[1:])
)


def _claimed_elsewhere(conn: sqlite3.Connection, record: ReviewRecord) -> bool:
    """Whether a stored row of another run already holds this run's agent or csession (the first
    claim wins; review-run gives each run its own agent)."""
    for column, value in (("agent_id", record.agent_id), ("csession_id", record.csession_id)):
        if (
            value is not None
            and conn.execute(
                f"SELECT 1 FROM review_records WHERE {column} = ? AND run_id != ? LIMIT 1",
                (value, record.run_id),
            ).fetchone()
        ):
            return True
    return False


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


MS_MAX = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z, the last instant ``format_ms`` renders


def _is_ms(value: object) -> bool:
    """A stored instant: an exact int from 1970 to the last renderable millisecond (so a value
    that passes here always formats; ``_ts`` and every "was it ever set" test share this bound)."""
    return type(value) is int and 0 <= value <= MS_MAX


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
    """The state of one agent-spawn collection; ``_ReviewCollection`` is the review-run one."""

    SOURCE = AGENT_SPAWN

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
        self.truncated = False  # review-run's list had more runs than the limit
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
            self.warnings.append(f"records_unusable: {self.SOURCE}: {state}")
        elif state == SKIPPED:
            self.warnings.append(f"records_capture_skipped: {self.SOURCE}")
        elif state == PARTIAL:
            self.warnings.append(f"records_capture_partial: {self.SOURCE}")
        if self.truncated:
            self.warnings.append(f"records_truncated: {self.SOURCE}")
        if self.capped:
            self.warnings.append(f"records_capped: {self.SOURCE}")
        if self.nulled:
            self.warnings.append(f"records_values_nulled: {self.SOURCE}")
        meta_key = f"records.{self.SOURCE}"
        with self.store.transaction() as conn:
            stored = _loads(_meta_text(conn, meta_key))
            last_ok = stored.get("last_ok_at") if isinstance(stored, dict) else None
            if not (last_ok is None or _is_ms(last_ok)):
                last_ok = None
            _set_meta(
                conn,
                meta_key,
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

    def check_version(self) -> VersionCheck:
        return asversion.check_version(
            self.gateway,
            self.command,
            asversion.MIN_AS_RECORDS,
            timeout=min(asversion.VERSION_TIMEOUT, self.remaining()),
        )

    def run(self) -> None:
        if self.remaining() < MIN_CALL_SECONDS:
            self.finish(SKIPPED)
            return
        check = self.check_version()
        self.version = check.version
        if check.presence is Presence.MISSING:
            self.finish(ABSENT)
        elif check.presence is Presence.FAILED:
            self.finish(FAILED)
        elif check.presence is not Presence.OK:
            self.finish(TOO_OLD)
        else:
            self.collect_source()

    def collect_source(self) -> None:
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
                # No show: its upsert would be refused. A capped table recovers only as ``prune``
                # removes rows past retention (``retention.record_rows``); nothing is evicted here.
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


class _ReviewCollection(_Collection):
    """One review-run collection: ``--version``, one ``list`` call, then the compare-and-write
    batches. No failure cache and no cursor (there is no per-run call to fail or to rotate)."""

    SOURCE = REVIEW_RUN

    def check_version(self) -> VersionCheck:
        return rrversion.check_version(
            self.gateway, self.command, timeout=min(rrversion.VERSION_TIMEOUT, self.remaining())
        )

    def collect_source(self) -> None:
        if self.remaining() < MIN_CALL_SECONDS:
            self.finish(SKIPPED)
            return
        listed = self.run_call(
            [
                self.command,
                "list",
                "--since",
                f"{self.days}d",
                "--limit",
                str(REVIEW_LIMIT),
                "--json",
            ],
            LIST_TIMEOUT,
            LIST_OUTPUT_LIMIT,
        )
        if not listed.ok:
            self.finish(FAILED)
            return
        try:
            found, dropped, self.truncated = parse_review_list(
                listed.stdout, now_ms=self.now_ms, cutoff_ms=self.cutoff_ms
            )
        except Invalid:
            self.finish(FAILED)
            return
        self.counts.errors += dropped
        self.counts.listed = len(found)
        # Newest first, so a table at its cap keeps the runs that matter most.
        order = sorted(found, key=lambda r: (r.created_at, r.run_id), reverse=True)
        budget_ended = False
        for start in range(0, len(order), REVIEW_BATCH):
            if self.remaining() < MIN_CALL_SECONDS:
                budget_ended = True
                break
            with self.store.transaction() as conn:
                self.write_batch(conn, order[start : start + REVIEW_BATCH])
        self.finish(PARTIAL if budget_ended or self.capped else OK)

    def write_batch(self, conn: sqlite3.Connection, batch: list[ReviewRecord]) -> None:
        """Compare each run with its stored row (read in this transaction) and write what
        differs; nothing else is written."""
        marks = ", ".join("?" for _ in batch)
        stored = {
            row[0]: tuple(row)
            for row in conn.execute(
                f"SELECT {', '.join(REVIEW_COLUMNS)} FROM review_records WHERE run_id IN ({marks})",
                [r.run_id for r in batch],
            )
        }
        rows = conn.execute("SELECT COUNT(*) FROM review_records").fetchone()[0]
        for record in batch:
            verdict = classify_review(stored.get(record.run_id), record)
            if verdict is None or (
                verdict is not Upsert.UNCHANGED and _claimed_elsewhere(conn, record)
            ):
                self.counts.errors += 1
            elif verdict is Upsert.INSERTED and rows >= ROW_CAP:
                # Recovers only as ``prune`` removes rows past retention; nothing is evicted here.
                self.capped = True
            elif verdict is not Upsert.UNCHANGED:
                conn.execute(_REVIEW_UPSERT, record.values())
                self.counts.captured += 1
                rows += 1 if verdict is Upsert.INSERTED else 0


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
        review = _ReviewCollection(
            gateway,
            store,
            settings.harness.review_run_cmd,
            window_days(settings.retention.sessions),
            settings.retention.sessions,
            deadline,
        )
        review.run()
        counts.review_run = review.counts
        counts.warnings.extend(review.warnings)
    return counts


# --- the query-time join (interface, Record enrichment, The join; design E2, E9, E17, E19) ------

SESSION_ID = "session_id"
CSESSION_ID = "csession_id"
AGENT_ID = "agent_id"
BOTH = "both"
MATCHED = "matched"
UNMATCHED = "unmatched"
NOT_COLLECTED = "not_collected"
SLOT_NAMES = {AGENT_SPAWN: "agent_spawn", REVIEW_RUN: "review_run"}
COLLECTION_STATES = (SKIPPED, ABSENT, TOO_OLD, FAILED, PARTIAL, OK)
_STRENGTH = {BOTH: 3, SESSION_ID: 2, AGENT_ID: 2, CSESSION_ID: 1}
_RECORD_TABLES = {
    AGENT_SPAWN: ("agent_records", "agent_record_runs"),
    REVIEW_RUN: ("review_records",),
}


@contextlib.contextmanager
def _lenient_text(conn: sqlite3.Connection | None) -> Iterator[None]:
    """Read stored TEXT that is not UTF-8 as replacement characters (which fail every grammar)
    instead of raising ``OperationalError`` out of the read."""
    if conn is None:
        yield
        return
    before = conn.text_factory
    conn.text_factory = lambda raw: raw.decode("utf-8", "replace")
    try:
        yield
    finally:
        conn.text_factory = before


def _decoding[F: Callable[..., Any]](function: F) -> F:
    """Run a function of ``(conn, ...)`` under ``_lenient_text``."""

    @functools.wraps(function)
    def wrapper(conn: sqlite3.Connection | None, *args: Any, **kwargs: Any) -> Any:
        with _lenient_text(conn):
            return function(conn, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


Links = dict[str, "str | set[str]"]  # a key to its one id (the common case) or its ids


def _link(links: Links, key: str, value: str) -> None:
    """Add ``value`` to ``key``; one id costs a pointer, not a set."""
    found = links.get(key)
    if found is None:
        links[key] = value
    elif isinstance(found, str):
        if found != value:
            links[key] = {found, value}
    else:
        found.add(value)


def _linked(links: Links, key: str) -> frozenset[str]:
    found = links.get(key)
    if found is None:
        return frozenset()
    return frozenset((found,)) if isinstance(found, str) else frozenset(found)


@dataclass
class RecordIndex:
    """The ids and times of the stored rows of the listed sources that carry a link, built once per
    read transaction. It holds no text (the chosen rows' columns are read, validated, by
    ``records_for``) and nothing of an unlisted source. Every id passed its grammar and every time
    its bound, or the row is not here. ``base`` is ``unmatched`` for a listed source with a
    successful collection and ``not_collected`` otherwise."""

    base: dict[str, str] = field(default_factory=dict)
    agent_by_claude: Links = field(default_factory=dict)
    agent_by_csession: Links = field(default_factory=dict)
    agent_updated: dict[str, int] = field(default_factory=dict)
    review_by_agent: Links = field(default_factory=dict)
    review_by_csession: Links = field(default_factory=dict)
    review_created: dict[str, int] = field(default_factory=dict)
    review_agent: dict[str, str] = field(default_factory=dict)  # only of csession-linked reviews

    def base_state(self, source: str) -> str:
        return self.base.get(source, NOT_COLLECTED)


@dataclass(frozen=True)
class Match:
    """The chosen candidate of a slot: its id, how it matched, how many matched and whether the
    best two candidates tie."""

    record_id: str
    via: str
    matches: int
    conflict: bool


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'") if r[0]
    }


def _collected(conn: sqlite3.Connection, source: str) -> dict[str, Any]:
    """The stored ``meta records.<source>`` object, or {} (absent, not JSON or not an object)."""
    found = _loads(_meta_text(conn, f"records.{source}"))
    return found if isinstance(found, dict) else {}


_AGENT_SELECT = "SELECT agent_id, csession_id, updated_at FROM agent_records"
_RUN_SELECT = "SELECT claude_session_id, agent_id FROM agent_record_runs"
_REVIEW_SELECT = "SELECT run_id, agent_id, csession_id, created_at FROM review_records"
_AGENT_OF_SESSION = (
    "agent_id IN (SELECT agent_id FROM agent_record_runs WHERE claude_session_id = ?)"
)
_AGENT_OF_CSESSION = "agent_id IN (SELECT agent_id FROM agent_records WHERE csession_id = ?)"


def _queries(
    full: str, only: tuple[str, str | None] | None, narrow: list[tuple[str, tuple[str, ...]]]
) -> list[tuple[str, tuple[str, ...]]]:
    return [(full, ())] if only is None else narrow


@_decoding
def record_index(
    conn: sqlite3.Connection,
    listed: Iterable[str],
    *,
    only: tuple[str, str | None] | None = None,
) -> RecordIndex:
    """Read the join keys of the sources in ``listed`` (``harness.records``). A source that is not
    listed is never read (its rows join nothing, whether it was never listed or was removed from
    the list), and a table that does not exist (a store no ``ingest`` has migrated since the
    upgrade) reads as empty.

    ``only=(session_id, csession_id)`` (``show``) reads just the rows that can join that session:
    the runs naming it, the agents of those runs or of the csession, and the reviews naming those
    agents or the csession. Without it (``sessions``, ``export``, ``usage``) every row that
    carries a link is read: one id string per run naming a session (the runs partial index), one
    int per agent and review, so the memory is linear in the stored links (about 0.3 KB per
    run; see design, Implemented in PR 4). A stored value that fails its grammar or bound drops
    its row (an unusable id) or reads as the lowest time, never as an error."""
    index = RecordIndex()
    wanted = [source for source in SOURCES if source in set(listed)]
    if not wanted:
        return index
    present = _tables(conn)
    for source in wanted:
        if _is_ms(_collected(conn, source).get("last_ok_at")):
            index.base[source] = UNMATCHED
    session, csession = (None, None) if only is None else only
    own = (session or "",)
    by_cs: tuple[str, ...] = () if csession is None else (csession,)
    if AGENT_SPAWN in wanted and set(_RECORD_TABLES[AGENT_SPAWN]) <= present:
        for sql_text, params in _queries(
            _AGENT_SELECT,
            only,
            [(f"{_AGENT_SELECT} WHERE {_AGENT_OF_SESSION}", own)]
            + ([(f"{_AGENT_SELECT} WHERE csession_id = ?", by_cs)] if by_cs else []),
        ):
            for agent_id, csession_id, updated in conn.execute(sql_text, params):
                agent = _read_text(agent_id, _AGENT_ID, _MAX_ID)
                if agent is None:
                    continue
                agent = sys.intern(agent)
                index.agent_updated[agent] = updated if _is_ms(updated) else 0
                cs = _read_text(csession_id, _CSESSION_ID, _MAX_ID)
                if cs is not None:
                    _link(index.agent_by_csession, cs, agent)
        run_sql = (
            f"{_RUN_SELECT} WHERE claude_session_id IS NOT NULL"
            if only is None
            else f"{_RUN_SELECT} WHERE claude_session_id = ?"
        )
        for claude_id, agent_id in conn.execute(run_sql, () if only is None else own):
            claude = _read_text(claude_id, _UUID, 36)
            agent = _read_text(agent_id, _AGENT_ID, _MAX_ID)
            if claude is not None and agent is not None and agent in index.agent_updated:
                _link(index.agent_by_claude, claude, sys.intern(agent))
    if REVIEW_RUN in wanted and "review_records" in present:
        for sql_text, params in _queries(
            f"{_REVIEW_SELECT} WHERE agent_id IS NOT NULL OR csession_id IS NOT NULL",
            only,
            [(f"{_REVIEW_SELECT} WHERE {_AGENT_OF_SESSION}", own)]
            + (
                [
                    (f"{_REVIEW_SELECT} WHERE {_AGENT_OF_CSESSION}", by_cs),
                    (f"{_REVIEW_SELECT} WHERE csession_id = ?", by_cs),
                ]
                if by_cs
                else []
            ),
        ):
            for run_id, agent_id, csession_id, created in conn.execute(sql_text, params):
                run = _read_text(run_id, _REVIEW_ID, _MAX_ID)
                agent = _read_text(agent_id, _AGENT_ID, _MAX_ID)
                cs = _read_text(csession_id, _CSESSION_ID, _MAX_ID)
                if run is None or (agent is None and cs is None):
                    continue
                index.review_created[run] = created if _is_ms(created) else 0
                if agent is not None:
                    _link(index.review_by_agent, sys.intern(agent), run)
                if cs is not None:
                    _link(index.review_by_csession, cs, run)
                    if agent is not None:
                        index.review_agent[run] = agent
    return index


def _rank(candidates: dict[str, str], recency: dict[str, int]) -> Match | None:
    """The best candidate by via strength, then the newest time, then the smallest id; ``conflict``
    when the best two differ only in id and time (the same via strength). Never raises: a missing
    time ranks as 0."""
    if not candidates:
        return None
    ordered = sorted(candidates, key=lambda i: (-_STRENGTH[candidates[i]], -recency.get(i, 0), i))
    best = ordered[0]
    tie = len(ordered) > 1 and _STRENGTH[candidates[ordered[1]]] == _STRENGTH[candidates[best]]
    return Match(best, candidates[best], len(ordered), tie)


def _joined(
    claude: frozenset[str],
    by_csession: frozenset[str],
    first: str,
    second: str,
    both: str = BOTH,
) -> dict[str, str]:
    found: dict[str, str] = {}
    for key in claude | by_csession:
        if key in claude and key in by_csession:
            found[key] = both
        else:
            found[key] = first if key in claude else second
    return found


def agent_candidates(
    index: RecordIndex, session_id: str, csession_id: str | None
) -> dict[str, str]:
    """Every agent that matches a session, with its ``via``: its runs name the transcript, or its
    ``csession_id`` is the harness snapshot's (never a label, a name or a path)."""
    direct = _linked(index.agent_by_claude, session_id)
    linked = _linked(index.agent_by_csession, csession_id) if csession_id else frozenset()
    return _joined(direct, linked, SESSION_ID, CSESSION_ID)


def match_agent(index: RecordIndex, session_id: str, csession_id: str | None) -> Match | None:
    return _rank(agent_candidates(index, session_id, csession_id), index.agent_updated)


def match_review(
    index: RecordIndex,
    agent: Match | None,
    csession_id: str | None,
    candidates: Container[str] | None = None,
) -> Match | None:
    """The review of a session: by the matched agent's id, or by the snapshot's ``csession_id``
    (never the matched agent's). A review that names an agent joins by ``csession_id`` only when
    that agent is one of the session's candidates (``candidates``: every agent that matched, not
    just the winner, so a forged agent that ties and wins cannot push out the real review); with
    no agent matched there is no exclusion."""
    owners: Container[str] = (
        candidates if candidates is not None else (() if agent is None else (agent.record_id,))
    )
    direct = _linked(index.review_by_agent, agent.record_id) if agent is not None else frozenset()
    linked: set[str] = set()
    if csession_id:
        for run_id in _linked(index.review_by_csession, csession_id):
            owner = index.review_agent.get(run_id)
            if owner is not None and agent is not None and owner not in owners:
                continue
            linked.add(run_id)
    return _rank(_joined(direct, frozenset(linked), AGENT_ID, CSESSION_ID), index.review_created)


def _match_pair(
    index: RecordIndex, session_id: str, snapshot: Any
) -> tuple[Match | None, Match | None]:
    cs = _snapshot_csession(snapshot)
    candidates = agent_candidates(index, session_id, cs)
    agent = _rank(candidates, index.agent_updated)
    return agent, match_review(index, agent, cs, candidates)


# --- reading stored values back (a row may hold anything; CHECKs are length-only) --------------


class _Unusable(Exception):
    """A required value of a stored row is not what its column's grammar says."""


def _read_text(
    value: object, pattern: re.Pattern[str], maximum: int, *, required: bool = False
) -> str | None:
    """``value`` when it is a ``str`` of the grammar and length of its schema, else None (or
    ``_Unusable`` when the value is required)."""
    if isinstance(value, str) and len(value) <= maximum and pattern.fullmatch(value):
        return value
    if required:
        raise _Unusable
    return None


def _read_int(value: object, low: int, high: int, *, required: bool = False) -> int | None:
    if type(value) is int and low <= value <= high:
        return value
    if required:
        raise _Unusable
    return None


def _read_ts(value: object, *, required: bool = False) -> str | None:
    """A stored instant as a ``timestamp``, or None for anything unusable."""
    found = format_ms(value) if _is_ms(value) else None  # type: ignore[arg-type]
    if found is None and required:
        raise _Unusable
    return found


def _read_flag(value: object) -> bool:
    if type(value) is int and value in (0, 1):
        return value == 1
    raise _Unusable


def _read_cost(value: object) -> float | None:
    return _cost(value)


def _snapshot_csession(snapshot: Any) -> str | None:
    return None if snapshot is None else snapshot.csession_id


def _agent_run(r: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "run": _read_int(r[0], 1, _RUN_MAX, required=True),
        "csession_id": _read_text(r[1], _CSESSION_ID, _MAX_ID, required=True),
        "claude_session_id": _read_text(r[2], _UUID, 36),
        "run_kind": _read_text(r[3], _KIND, 64),
        "mode": _read_text(r[4], _TOKEN, 64, required=True),
        "promoted": _read_flag(r[5]),
        "auto_resumed": _read_flag(r[6]),
        "adopted_at": _read_ts(r[7]),
        "ended_at": _read_ts(r[8]),
        "outcome": _read_text(r[9], _TOKEN, 64),
        "end_reason": _read_text(r[10], _REASON, 128),
        "exit_code": _read_int(r[11], 0, 255),
        "cost_usd": _read_cost(r[12]),
    }


@_decoding
def _agent_doc(conn: sqlite3.Connection, agent_id: str, session_id: str) -> dict[str, Any] | None:
    """The agent record of a session, every value read through its schema's grammar (a value that
    does not fit reads as null; a row whose required value does not fit is no record)."""
    row = conn.execute(
        "SELECT agent_id, csession_id, status, kind, run_kind, mode, placement, park_reason, "
        "needs_attention, last_outcome, last_end_reason, run, forked_from, ephemeral, created_at, "
        "updated_at, torn_down_at FROM agent_records WHERE agent_id = ?",
        (agent_id,),
    ).fetchone()
    if row is None:
        return None
    runs: list[dict[str, Any]] = []
    for r in conn.execute(
        "SELECT run, csession_id, claude_session_id, run_kind, mode, promoted, auto_resumed, "
        "adopted_at, ended_at, outcome, end_reason, exit_code, cost_usd "
        "FROM agent_record_runs WHERE agent_id = ? AND claude_session_id = ? "
        "ORDER BY run LIMIT ?",
        (agent_id, session_id, MAX_RUNS),
    ):
        try:
            runs.append(_agent_run(r))
        except _Unusable:
            continue
    count = conn.execute(
        "SELECT COUNT(*) FROM agent_record_runs WHERE agent_id = ?", (agent_id,)
    ).fetchone()[0]
    try:
        return {
            "agent_id": agent_id,
            "csession_id": _read_text(row[1], _CSESSION_ID, _MAX_ID),
            "status": _read_text(row[2], _TOKEN, 64, required=True),
            "kind": _read_text(row[3], _KIND, 64),
            "run_kind": _read_text(row[4], _KIND, 64),
            "mode": _read_text(row[5], _TOKEN, 64, required=True),
            "placement": _read_text(row[6], _TOKEN, 64),
            "park_reason": _read_text(row[7], _TOKEN, 64),
            "needs_attention": _read_text(row[8], _TOKEN, 64),
            "last_outcome": _read_text(row[9], _TOKEN, 64),
            "last_end_reason": _read_text(row[10], _REASON, 128),
            "run": _read_int(row[11], 1, _RUN_MAX),
            "forked_from": _read_text(row[12], _AGENT_ID, _MAX_ID),
            "ephemeral": _read_flag(row[13]),
            "created_at": _read_ts(row[14], required=True),
            "updated_at": _read_ts(row[15], required=True),
            "torn_down_at": _read_ts(row[16]),
            "runs": runs,
            "run_count": min(_read_int(count, 0, 2**63 - 1) or 0, MAX_RUNS),
            "source": AGENT_SPAWN,
        }
    except _Unusable:
        return None


def _stored_json(text: object, kind: type) -> Any:
    found = _loads(text if isinstance(text, str) else None)
    return found if isinstance(found, kind) else None


def _read_counts(text: object) -> dict[str, int] | None:
    """The six severity counts, or None unless the stored JSON is exactly them as ints."""
    found = _stored_json(text, dict)
    if found is None or set(found) != set(SEVERITIES):
        return None
    counts = {key: _read_int(found[key], 0, COUNT_MAX) for key in SEVERITIES}
    return None if any(v is None for v in counts.values()) else counts  # type: ignore[return-value]


def _read_warnings(text: object) -> list[str]:
    """The closed warning codes of the stored array (anything else dropped), at most 16."""
    found = _stored_json(text, list) or []
    kept = (w for w in found if _read_text(w, _TOKEN, 64) is not None)
    return list(itertools.islice(kept, MAX_WARNINGS))


@_decoding
def _review_doc(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    """The review record of a session, every value read through its schema's grammar (see
    ``_agent_doc``)."""
    row = conn.execute(
        "SELECT run_id, agent_id, csession_id, state, phase, reason, exit_code, mode, skill, repo, "
        "pr, previous_run, verdict, risk, severity_counts, coverage_status, teardown, warnings, "
        "created_at, escalated_at, finished_at FROM review_records WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        return {
            "run_id": run_id,
            "agent_id": _read_text(row[1], _AGENT_ID, _MAX_ID),
            "csession_id": _read_text(row[2], _CSESSION_ID, _MAX_ID),
            "state": _read_text(row[3], _TOKEN, 64, required=True),
            "phase": _read_text(row[4], _TOKEN, 64),
            "reason": _read_text(row[5], _TOKEN, 64),
            "exit_code": _read_int(row[6], 0, 255),
            "mode": _read_text(row[7], _TOKEN, 64, required=True),
            "skill": _read_text(row[8], _SKILL, 128, required=True),
            "repo": _read_text(row[9], _REPO, 255, required=True),
            "pr": _read_text(row[10], _PR, 266, required=True),
            "previous_run": _read_text(row[11], _REVIEW_ID, _MAX_ID),
            "verdict": _read_text(row[12], _TOKEN, 64),
            "risk": _read_text(row[13], _TOKEN, 64),
            "severity_counts": _read_counts(row[14]),
            "coverage_status": _read_text(row[15], _TOKEN, 64),
            "teardown": _read_text(row[16], _TOKEN, 64),
            "warnings": _read_warnings(row[17]),
            "created_at": _read_ts(row[18], required=True),
            "escalated_at": _read_ts(row[19]),
            "finished_at": _read_ts(row[20]),
            "source": REVIEW_RUN,
        }
    except _Unusable:
        return None


def _slot(
    index: RecordIndex, source: str, match: Match | None, record: dict[str, Any] | None
) -> dict[str, Any]:
    if match is None or record is None:
        return {
            "state": index.base_state(source),
            "via": None,
            "matches": 0,
            "conflict": False,
            "record": None,
        }
    return {
        "state": MATCHED,
        "via": match.via,
        "matches": match.matches,
        "conflict": match.conflict,
        "record": record,
    }


def empty_records() -> dict[str, Any]:
    """The ``records`` object while no source is listed."""
    return {name: _slot(RecordIndex(), source, None, None) for source, name in SLOT_NAMES.items()}


def records_for(
    conn: sqlite3.Connection, index: RecordIndex, session_id: str, snapshot: Any
) -> dict[str, Any]:
    """The ``records`` object of a session: two slots, each ``matched``, ``unmatched`` or
    ``not_collected``. ``snapshot`` is the session's harness snapshot (or None); only its
    ``csession_id`` and ``session_id`` are ever compared. A chosen row that does not read back
    as a record (see ``_agent_doc``) leaves its slot ``unmatched``."""
    agent, review = _match_pair(index, session_id, snapshot)
    agent_doc = None if agent is None else _agent_doc(conn, agent.record_id, session_id)
    review_doc = None if review is None else _review_doc(conn, review.record_id)
    return {
        "agent_spawn": _slot(index, AGENT_SPAWN, agent if agent_doc else None, agent_doc),
        "review_run": _slot(index, REVIEW_RUN, review if review_doc else None, review_doc),
    }


@_decoding
def review_key(
    conn: sqlite3.Connection, index: RecordIndex, session_id: str, snapshot: Any
) -> tuple[str | None, str | None] | None:
    """``(repo, state)`` of the matched review record, for ``usage --by review_repo|review_state``
    (None without a match or while ``review-run`` is not listed). The winner is read as the slot
    reads it (``_review_doc``): a winner whose required fields are unusable leaves the slot
    ``unmatched`` and the key None (fail-closed, no fallback to the next candidate); an optional
    value that does not fit is null, never a label of its own."""
    review = _match_pair(index, session_id, snapshot)[1]
    if review is None:
        return None
    doc = _review_doc(conn, review.record_id)  # the slot's own validation: fail-closed together
    if doc is None:
        return None
    return doc["repo"], doc["state"]


@_decoding
def store_records(conn: sqlite3.Connection | None, listed: Iterable[str]) -> dict[str, Any]:
    """``store.records``: the last stored collection of each source, null for a source that is not
    listed or never ran."""
    out: dict[str, Any] = {}
    for source, name in SLOT_NAMES.items():
        found = _collected(conn, source) if conn is not None and source in set(listed) else {}
        state = found.get("state")
        out[name] = {
            "state": state if state in COLLECTION_STATES else None,
            "checked_at": _read_ts(found.get("checked_at")),
            "last_ok_at": _read_ts(found.get("last_ok_at")),
        }
    return out


__all__ = [
    "AGENT_SPAWN",
    "CAP_PER_RUN",
    "FAILED_CACHE",
    "REVIEW_BATCH",
    "REVIEW_LIMIT",
    "ROW_CAP",
    "AgentRecord",
    "ListEntry",
    "RecordCounts",
    "ReviewRecord",
    "RunRow",
    "SourceCounts",
    "classify_review",
    "collect",
    "empty_records",
    "agent_candidates",
    "match_agent",
    "match_review",
    "record_index",
    "records_for",
    "review_key",
    "store_records",
    "parse_list",
    "parse_review_list",
    "parse_show",
    "upsert_agent_record",
]
