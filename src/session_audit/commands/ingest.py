"""``ingest``: read new transcript bytes into the store (interface, Commands, ``ingest``).

The flow of a run (``docs/design.md``, Ingest run):

1. Discovery opens the roots and lists the transcripts (``reader``); ``--since`` keeps the sessions
   with a file modified at or after the time; files with a lower rules version come first
   (``incremental.stale_first``); ``--rebuild`` marks every listed file's row as lower-version so
   a run stopped by its budget is finished by the next plain run.
2. The ingest lease is taken (``lease``): a second caller reports ``already_running`` and writes
   nothing. Files are opened one by one through ``Discovery.open``; a file whose stored progress,
   size and hashes say nothing changed is counted and never written; any other file goes to
   ``eventstore.read_file`` (its own chunked transactions, under the lease).
3. A completed run appends the ``ingest`` log entry and sets the ``meta`` freshness and failure
   counters; the lease is released on every exit path.

``--dry-run`` takes the same steps over a read-only view of the store and writes nothing: no lease,
no log line, no ``meta`` change, no store when there is none yet.

4. Unless ``--dry-run``, ``--no-harness`` or ``harness.enabled: off``, the claude-session version
   is checked before anything is read (``harness.enabled: on`` and no usable claude-session is exit
   12) and, after the file reads of the same run and still under the lease, ``harness.capture``
   writes the snapshots (short transactions that never need the lease). The opt-in record
   collection (``records.collect``, sources in ``harness.records``) follows in the same step,
   whether or not claude-session is usable, and never changes the exit code or ``complete``.
   ``--session CSESSION_ID``
   writes one snapshot first, without the lease, then reads that snapshot's transcripts when the
   lease is free (``files_deferred`` otherwise).

5. A full ingest that fails (exit 1 or 12) counts in ``meta`` and, when ``ingest_failing_due``
   says so, fires the ``post-attention`` hook ``ingest_failing`` (``fire_ingest_failing``): after
   the lease is released and with no write lock held, best effort, and never a change to the
   run's exit code or output. A full ingest that exits 0 resets the counters, so nothing is ever
   due after one; a partial run never counts.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from .. import args as a
from .. import errors, harness, hooks, pathkey, records
from ..command import Command, Context
from ..csversion import Presence, check_version
from ..eventstore import FileResult, WriteGuard, read_file
from ..grammar import (
    INGEST_BUDGET_MAX,
    GrammarError,
    format_timestamp,
    parse_csession_id,
    parse_duration,
    parse_when,
)
from ..incremental import (
    IncrementalRead,
    Progress,
    Reason,
    Stop,
    current_rules_version,
    file_has_rollups,
    load_progress,
    run_deadline,
    signed_id,
    stale_first,
    stale_rules_paths,
)
from ..lease import IngestTarget, Lease, acquire
from ..parser import FileFacts, ParseContext, parse_line
from ..reader import (
    AgentMeta,
    Candidate,
    Discovery,
    Opened,
    Skip,
    discover,
    open_discovery,
    store_closed,
    store_excluded,
    store_pruned_at,
)
from ..store import ReadConnection, Store, has_rollups, read_consistent, state_dir
from ..textsafe import fix_surrogates, sanitize

# The ``meta.rules_version`` a fresh store is seeded with (migration 800); a dry run with no
# store yet reads with it.
FRESH_RULES_VERSION = 1
WARNING_CAP = 512
WARNINGS_MAX = 200
ATTENTION_QUIET = timedelta(hours=24)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    a.add_time_filters(parser, until=False)
    parser.add_argument(
        "--path", action="append", metavar="PATH", help="only files under this root"
    )
    parser.add_argument("--session", metavar="CSESSION_ID", help="capture one claude-session run")
    parser.add_argument("--no-harness", action="store_true", help="skip claude-session")
    parser.add_argument(
        "--rebuild", action="store_true", help="re-read every transcript from the start"
    )
    parser.add_argument("--budget", metavar="DURATION", help="overall time budget")
    a.add_dry_run(parser)
    a.add_yes(parser)


def check(ctx: Context, args: argparse.Namespace) -> None:
    if args.since is not None:
        a.check_when(ctx, args.since, "--since")
    for path in args.path or []:
        a.check_path(path, "--path")
    try:
        if args.session is not None:
            parse_csession_id(args.session, field="--session")
        if args.budget is not None:
            args.budget = parse_duration(args.budget, field="--budget", maximum=INGEST_BUDGET_MAX)
    except GrammarError as exc:
        raise errors.from_grammar(exc) from None
    if args.rebuild:
        for flag, given in (
            ("--path", args.path),
            ("--since", args.since),
            ("--session", args.session),
        ):
            if given:
                raise errors.usage(
                    "--rebuild cannot be combined with this flag",
                    field="--rebuild",
                    hint=f"Drop {flag} or --rebuild.",
                )
    if args.dry_run and args.session is not None:
        raise errors.usage(
            "--dry-run cannot be combined with --session",
            field="--dry-run",
            hint="Drop --dry-run or --session.",
        )
    if args.no_harness and args.session is not None:
        raise errors.usage(
            "--no-harness cannot be combined with --session",
            field="--no-harness",
            hint="Drop --no-harness or --session.",
        )
    if args.rebuild and not args.dry_run:
        a.require_confirmation(ctx)


# --- the report ------------------------------------------------------------------------------


@dataclass
class Tally:
    """The counts of one run (``schemas/defs.json`` ``ingest_files``, ``ingest_lines``,
    ``ingest_sessions``)."""

    seen: int = 0
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    unsafe: int = 0
    excluded: int = 0
    vanished: int = 0
    rewritten: int = 0
    remaining: int = 0
    parsed: int = 0
    errors: int = 0
    oversized: int = 0
    unknown: int = 0
    sessions_new: int = 0
    sessions_updated: int = 0
    complete: bool = True
    warnings: list[str] = field(default_factory=list)

    def files(self) -> dict[str, int]:
        return {
            "seen": self.seen,
            "new": self.new,
            "changed": self.changed,
            "unchanged": self.unchanged,
            "unsafe": self.unsafe,
            "excluded": self.excluded,
            "vanished": self.vanished,
            "rewritten": self.rewritten,
            "remaining": self.remaining,
        }

    def lines(self) -> dict[str, int]:
        return {
            "parsed": self.parsed,
            "errors": self.errors,
            "oversized": self.oversized,
            "unknown": self.unknown,
        }

    def sessions(self) -> dict[str, int]:
        return {"new": self.sessions_new, "updated": self.sessions_updated}


def build_report(
    tally: Tally,
    *,
    dry_run: bool,
    already_running: bool = False,
    harness_counts: harness.Counts | None = None,
    files_deferred: bool = False,
    record_counts: records.RecordCounts,
) -> dict[str, Any]:
    """The ``--json`` document (``schemas/cli/ingest.json``). Warnings are sanitized and bounded
    here, whatever put them in. ``harness_counts`` is None when claude-session was not used;
    ``record_counts`` is what the record collection reported (``RecordCounts.not_run`` when there
    was no harness step)."""
    extra = [
        *(harness_counts.warnings if harness_counts is not None else []),
        *record_counts.warnings,
    ]
    warnings = [sanitize(w, WARNING_CAP) for w in [*tally.warnings, *extra] if w][:WARNINGS_MAX]
    return {
        "complete": tally.complete and not already_running and not files_deferred,
        "already_running": already_running,
        "files_deferred": files_deferred,
        "dry_run": dry_run,
        "files": tally.files(),
        "lines": tally.lines(),
        "sessions": tally.sessions(),
        "harness": (
            harness_counts.to_json()
            if harness_counts is not None
            else {"enabled": False, "matched": 0, "captured": 0, "errors": 0}
        ),
        "records": record_counts.to_json(),
        "warnings": warnings,
    }


def print_report(ctx: Context, report: dict[str, Any]) -> None:
    if ctx.json:
        ctx.emit_json(report)
        return
    if ctx.quiet:
        return
    if report["already_running"]:
        state = "already running"
    else:
        state = "complete" if report["complete"] else "partial (budget reached)"
    prefix = "ingest (dry run)" if report["dry_run"] else "ingest"
    f, ln, s = report["files"], report["lines"], report["sessions"]
    ctx.say(f"{prefix}: {state}")
    ctx.say(" ".join(f"files.{k}={v}" for k, v in f.items()))
    ctx.say(" ".join(f"lines.{k}={v}" for k, v in ln.items()))
    ctx.say(f"sessions.new={s['new']} sessions.updated={s['updated']}")
    for text in report["warnings"]:
        ctx.say(f"warning: {text}")


# --- scanning --------------------------------------------------------------------------------


@dataclass
class _Read:
    """What reading one file produced, whoever read it."""

    lines: int
    errors: int
    unknown: int
    oversized: int
    stop: Stop | None
    reading: bool = True


class _Reader:
    """How a run reads one opened file: the real one writes through ``read_file``, a dry run only
    iterates and parses."""

    def read(
        self,
        opened: Opened,
        previous: Progress | None,
        probe: IncrementalRead,
        meta: AgentMeta | None,
    ) -> _Read:
        raise NotImplementedError

    def agent_meta(self, discovery: Discovery, candidate: Candidate) -> AgentMeta | None:
        # Read-only, so a dry run counts an unsafe meta file exactly as a live run does.
        return discovery.read_meta(candidate)


class _Live(_Reader):
    def __init__(
        self, store: Store, lease: WriteGuard, rules: int, file_budget: timedelta, deadline: float
    ) -> None:
        self.store, self.lease, self.rules = store, lease, rules
        self.file_budget, self.deadline = file_budget, deadline
        self.force = False
        self.rollups_table = has_rollups(store.conn)

    def read(
        self,
        opened: Opened,
        previous: Progress | None,
        probe: IncrementalRead,
        meta: AgentMeta | None,
    ) -> _Read:
        result: FileResult = read_file(
            self.store,
            self.lease,
            opened,
            previous,
            rules_version=self.rules,
            file_budget=self.file_budget,
            run_deadline=self.deadline,
            force=self.force,
            meta=meta,
            rollups_table=self.rollups_table,
        )
        return _Read(
            result.lines,
            result.errors,
            result.unknown,
            result.oversized,
            result.stop,
            result.reading,
        )


class _Dry(_Reader):
    def read(
        self,
        opened: Opened,
        previous: Progress | None,
        probe: IncrementalRead,
        meta: AgentMeta | None,
    ) -> _Read:
        facts = FileFacts()
        context = ParseContext(
            mtime_ns=opened.stat.st_mtime_ns, main=opened.candidate.kind == "main"
        )
        for line in probe:
            facts.add(parse_line(line.data, context))
        return _Read(
            probe.counts.lines,
            facts.parse_errors,
            facts.unknown_lines,
            probe.counts.oversized,
            probe.stop,
        )


def _since_ns(ctx: Context, args: argparse.Namespace) -> int | None:
    if args.since is None:
        return None
    moment = parse_when(
        args.since, field="--since", now=ctx.gateway.now(), time_zone=ctx.settings.zone()
    )
    return int((moment - _EPOCH) / timedelta(microseconds=1)) * 1000


def plan(
    discovery: Discovery,
    conn: sqlite3.Connection | None,
    rules: int,
    since_ns: int | None,
    only: frozenset[str] | None = None,
    listed_out: list[Candidate] | None = None,
) -> tuple[list[Candidate], int]:
    """The candidates to visit, in order, and how many listed files ``--since`` left out. A
    session is kept when any file of it (main or agent) was modified at or after the time.
    ``listed_out`` receives every listed file, before any filter (the files a run saw present).
    ``only`` (``--session``) keeps just the files of those Claude Code session ids; the files it
    leaves out are not "left out" in the count (they were never asked for)."""
    listed = list(discovery.candidates())
    if listed_out is not None:
        listed_out.extend(listed)
    wanted = listed if only is None else [c for c in listed if c.session_id in only]
    if since_ns is not None:
        recent = {c.session_id for c in wanted if c.mtime_ns >= since_ns}
        kept = [c for c in wanted if c.session_id in recent]
    else:
        kept = wanted
    stale = stale_rules_paths(conn, rules) if conn is not None else set()
    return stale_first(kept, stale), len(listed) - len(kept)


def _rereading(conn: sqlite3.Connection | None, path: bytes) -> bool:
    if conn is None:
        return False
    row = conn.execute("SELECT rereading FROM files WHERE path = ?", (path,)).fetchone()
    return row is not None and bool(row[0])


def _probably_unchanged(
    conn: sqlite3.Connection | None, candidate: Candidate, rules: int, rebuild: bool
) -> bool:
    """A listed file the store says nothing is left to read of, judged by the listing alone (ids
    as stored, size equal to the offset, current rules). Used only to keep ``remaining`` from
    counting files an interrupted run never needed to open; it never decides ``unchanged``."""
    if conn is None or rebuild:
        return False
    row = conn.execute(
        "SELECT dev, inode, offset, rules_version, rereading FROM files WHERE path IN (?, ?) "
        "ORDER BY path DESC LIMIT 1",  # a pathed row wins over a key row
        pathkey.lookup_paths(candidate.path),
    ).fetchone()
    return (
        row is not None
        and row[0] == signed_id(candidate.dev)
        and row[1] == signed_id(candidate.ino)
        and row[2] == candidate.size
        and row[3] >= rules
        and not row[4]
    )


def _session_known(conn: sqlite3.Connection | None, session_id: str) -> bool:
    if conn is None:
        return False
    row = conn.execute("SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
    return row is not None


def scan(
    ctx: Context,
    args: argparse.Namespace,
    discovery: Discovery,
    conn: sqlite3.Connection | None,
    reader: _Reader,
    *,
    rules: int,
    deadline: float,
    file_budget: timedelta,
    ordered: list[Candidate],
    left_out: int,
) -> Tally:
    """Visit the planned candidates until they are done or the run budget ends."""
    tally = Tally()
    gateway = ctx.gateway
    known: dict[str, bool] = {}
    touched: set[str] = set()
    rollups_table = conn is not None and has_rollups(conn)
    unmatched = False
    for index, candidate in enumerate(ordered):
        if gateway.monotonic() >= deadline:
            for rest in ordered[index:]:
                if discovery.settled(rest) or _probably_unchanged(conn, rest, rules, args.rebuild):
                    continue  # excluded, pruned or nothing left to read: not remaining
                tally.remaining += 1
            if tally.remaining:
                tally.complete = False
            break
        opened = discovery.open(candidate)
        if isinstance(opened, Skip):
            continue
        try:
            previous = load_progress(conn, candidate.path) if conn is not None else None
            if (
                previous is None
                and conn is not None
                and pathkey.key_row_exists(conn, candidate.path)
            ):
                # Known only by its key (a restore was skipped): reading it as new would insert its
                # events beside the stored buckets. A per-file error: counted, retried next run.
                unmatched = _unmatched(discovery, tally, unmatched)
                continue
            rolled = (
                rollups_table
                and previous is not None
                and conn is not None
                and file_has_rollups(conn, candidate.session_id, candidate.path)
            )
            probe = IncrementalRead(
                opened,
                previous,
                gateway=gateway,
                rules_version=rules,
                file_budget=file_budget,
                run_deadline=deadline,
                force=args.rebuild,
                rolled=rolled,
            )
            reason = probe.reason
            if (
                reason is Reason.CONTINUE
                and previous is not None
                and opened.stat.st_size == previous.offset
                and not _rereading(conn, candidate.path)
            ):
                tally.unchanged += 1  # size equals the offset and the hashes matched
                continue
            session = candidate.session_id
            known.setdefault(session, _session_known(conn, session))
            meta = reader.agent_meta(discovery, candidate) if candidate.kind != "main" else None
            try:
                outcome = reader.read(opened, previous, probe, meta)
            except pathkey.KeyRowNotRestored:
                unmatched = _unmatched(discovery, tally, unmatched)
                continue
        finally:
            opened.close()
        touched.add(session)
        if reason is Reason.NEW:
            tally.new += 1
        elif reason.reread:
            tally.rewritten += 1
        else:
            tally.changed += 1
        tally.parsed += outcome.lines
        tally.errors += outcome.errors
        tally.unknown += outcome.unknown
        tally.oversized += outcome.oversized
        if not outcome.reading or outcome.stop is not Stop.EOF:
            tally.complete = False
            tally.remaining += 1
    stats = discovery.stats
    tally.seen = stats.seen - left_out
    tally.unsafe, tally.excluded, tally.vanished = stats.unsafe, stats.excluded, stats.vanished
    # A pruned session's unchanged file, and a new file of a closed session (#45) that is skipped:
    # neither adds anything of its own.
    tally.unchanged += stats.pruned + stats.closed
    tally.sessions_new = sum(1 for s in touched if not known[s])
    tally.sessions_updated = sum(1 for s in touched if known[s])
    tally.warnings.extend(_discovery_warnings(discovery))
    return tally


def _unmatched(discovery: Discovery, tally: Tally, warned: bool) -> bool:
    """A listed file known only by its path key: counted as ``files.unsafe`` (like any listed file
    that cannot be read, and it keeps the run from being a clean full ingest) with one fixed
    warning per run. Returns the new "warned" flag."""
    discovery.stats.unsafe += 1
    if not warned:
        tally.warnings.append("path_key_unmatched")
    return True


def _discovery_warnings(discovery: Discovery) -> list[str]:
    found: list[str] = []
    for root, why in discovery.unusable_roots:
        # Sanitized once, by build_report; display_path would escape the markers a second time.
        found.append(f"root_unusable: {fix_surrogates(os.fsdecode(root))} ({why})")
    found.extend(w for w in discovery.warnings if w != "root_unusable")
    return found


# --- meta ------------------------------------------------------------------------------------


def _now_ms(ctx: Context) -> int:
    return int(ctx.gateway.now().timestamp() * 1000)


def _set_meta(conn: sqlite3.Connection, key: str, value: object) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


META_INT_MAX = 2**62


def _meta_int(conn: sqlite3.Connection, key: str) -> int | None:
    """An untyped ``meta`` value as an int (None when missing, not a whole number, or outside
    ``0..META_INT_MAX``: a tampered value near SQLite's int64 limit would overflow the ``+ 1``
    that follows it)."""
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    if row is None or row[0] is None:
        return None
    try:
        value = int(row[0])
    except (TypeError, ValueError, OverflowError):
        return None
    return value if 0 <= value <= META_INT_MAX else None


def is_clean_full(args: argparse.Namespace, tally: Tally, discovery: Discovery) -> bool:
    """Interface, ingest meta: a run over every file under the roots (no ``--path``, ``--since``
    or ``--session``; a ``--rebuild`` and a stopped-by-nothing run qualify) that ended ``complete``
    with no unsafe file and none of the warnings ``scan_capped``, ``root_unusable`` and
    ``dirs_unreadable``. The rollup gate counts only such runs (#45)."""
    return (
        not (args.path or args.since or args.session)
        and tally.complete
        and discovery.stats.unsafe == 0
        and not discovery.warnings
    )


def record_success(
    conn: sqlite3.Connection,
    now_ms: int,
    *,
    complete_scope: bool,
    complete: bool,
    full: bool,
    clean: bool = False,
) -> None:
    """``last_ingest_at`` for every finished run; ``last_complete_ingest_at`` for a complete run
    over every file under the roots (no ``--path``, no ``--since``); a full ingest that exits 0,
    complete or not, resets the failure counters (Hooks, ``ingest_failing``). A ``clean`` run (see
    ``is_clean_full``) also adds 1 to ``meta.clean_ingest_seq`` in this transaction (absent or
    unreadable counts as 0)."""
    _set_meta(conn, "last_ingest_at", now_ms)
    if clean:
        _set_meta(conn, "clean_ingest_seq", max(_meta_int(conn, "clean_ingest_seq") or 0, 0) + 1)
    if complete and complete_scope:
        _set_meta(conn, "last_complete_ingest_at", now_ms)
    if full:
        _set_meta(conn, "fail_count", 0)
        conn.execute("DELETE FROM meta WHERE key = 'first_failed_at'")


def record_failure(store: Store, now_ms: int) -> None:
    """A full ingest that ended with exit 1 or 12: ``fail_count`` + 1, ``last_failed_at``, and
    ``first_failed_at`` when it is not set. Best effort: a store that cannot be written is the
    very failure being recorded."""
    try:
        with store.transaction() as conn:
            count = _meta_int(conn, "fail_count") or 0
            _set_meta(conn, "fail_count", max(count, 0) + 1)
            _set_meta(conn, "last_failed_at", now_ms)
            if _meta_int(conn, "first_failed_at") is None:
                _set_meta(conn, "first_failed_at", now_ms)
    except Exception:  # noqa: BLE001 - never hides the error being reported
        return


def ingest_failing_due(
    conn: sqlite3.Connection, threshold: int, now_ms: int
) -> dict[str, Any] | None:
    """The ``post-attention`` details of ``ingest_failing`` when it is due (``fail_count`` has
    reached ``ingest.fail_threshold`` and the last firing is over 24 h ago), else None. It does not
    set ``meta.last_fired_at``: ``fire_ingest_failing`` does, in the same transaction."""
    count = _meta_int(conn, "fail_count") or 0
    if count < threshold or count < 1:
        return None
    fired = _meta_int(conn, "last_fired_at")
    if fired is not None and now_ms - fired < ATTENTION_QUIET / timedelta(milliseconds=1):
        return None
    first = _meta_int(conn, "first_failed_at")
    last = _meta_int(conn, "last_failed_at")

    def stamp(ms: int | None) -> str:
        moment = _EPOCH + timedelta(milliseconds=ms if ms is not None else now_ms)
        return format_timestamp(moment)

    return {
        "consecutive_failures": count,
        "first_failed_at": stamp(first),
        "last_failed_at": stamp(last),
    }


# --- the run ---------------------------------------------------------------------------------


def is_full(args: argparse.Namespace) -> bool:
    """A "full ingest" (Hooks): no ``--path``, ``--session``, ``--since``, ``--rebuild`` and no
    ``--dry-run``."""
    return not (args.path or args.session or args.since or args.rebuild or args.dry_run)


def _exit_code(exc: Exception) -> int:
    return exc.exit_code if isinstance(exc, errors.CliError) else 1


def fire_ingest_failing(ctx: Context, store: Store) -> None:
    """Fire ``post-attention`` ``ingest_failing`` when it is due. The rule check and
    ``meta.last_fired_at`` are one write transaction, so two failing runs fire once; the hooks run
    after it commits. Nothing is claimed when no entry is configured. Best effort: whatever goes
    wrong here (an unwritable store, a hook) is never the ingest's error."""
    if not ctx.settings.hooks.post_attention:
        return
    try:
        now = _now_ms(ctx)
        with store.transaction() as conn:
            details = ingest_failing_due(conn, ctx.settings.ingest.fail_threshold, now)
            if details is None:
                return
            _set_meta(conn, "last_fired_at", now)
        payload = hooks.ingest_failing_payload(ctx.gateway, details)
        outcome = hooks.run_hooks(ctx.gateway, ctx.settings.hooks, payload)
        for line in hooks.warning_text(outcome, hooks.POST_ATTENTION):
            ctx.note(line)
    except Exception:  # noqa: BLE001 - best effort, never changes the ingest's result
        return


def run(ctx: Context, args: argparse.Namespace) -> int:
    if ctx.dry_run:
        report = run_dry(ctx, args)
    else:
        store = ctx.store()
        try:
            if args.session is not None:
                report = run_session(ctx, args, store)
            else:
                report = run_live(ctx, args, store)
        except Exception as exc:
            if is_full(args) and _exit_code(exc) in (1, 12):
                record_failure(store, _now_ms(ctx))
                fire_ingest_failing(ctx, store)
            raise
    print_report(ctx, report)
    return 0


def _not_run(ctx: Context) -> records.RecordCounts:
    """The record states of a run with no harness step."""
    return records.RecordCounts.not_run(ctx.settings.harness.records)


def _budget(ctx: Context, args: argparse.Namespace) -> timedelta:
    return args.budget if args.budget is not None else ctx.settings.ingest.budget


def run_dry(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    """Read and parse, write nothing: a read-only view of the store (none when there is none),
    no lease, no log line, no ``meta``, no claude-session."""
    from ..config import home_dir  # lazy: config imports args, which imports command

    directory = ctx.state_directory or state_dir(os.environ, home_dir(os.environ))
    deadline = run_deadline(ctx.gateway, _budget(ctx, args))
    conn = read_consistent(ctx.gateway, directory, _snapshot)
    try:
        view = _View(conn)
        discovery = open_discovery(
            ctx.gateway,
            ctx.settings.transcript_roots,
            excluded=store_excluded(view) if conn is not None else (lambda _name: False),
            pruned_at=store_pruned_at(view) if conn is not None else (lambda _id: None),
            closed=store_closed(view) if conn is not None else None,
            paths=args.path or (),
        )
        with discovery:
            rules = current_rules_version(conn) if conn is not None else FRESH_RULES_VERSION
            since = _since_ns(ctx, args)
            listed: list[Candidate] = []
            ordered, left_out = plan(discovery, conn, rules, since, None, listed)
            restored = pathkey.restore_snapshot(conn, listed) if conn is not None else None
            if restored is not None:
                discovery.stats.unsafe += restored.conflicts
            tally = scan(
                ctx,
                args,
                discovery,
                conn,
                _Dry(),
                rules=rules,
                deadline=deadline,
                file_budget=ctx.settings.ingest.file_budget,
                ordered=ordered,
                left_out=left_out,
            )
    finally:
        if conn is not None:
            conn.close()
    if restored is not None:
        tally.warnings.extend(restored.warnings)
    return build_report(tally, dry_run=True, record_counts=_not_run(ctx))


@dataclass
class _View:
    conn: Any


_SNAPSHOT_TABLES = ("meta", "files", "retro_sessions", "pruned_sessions")


def _snapshot(source: ReadConnection | None) -> sqlite3.Connection | None:
    """Everything a dry run reads from the store (``meta``, ``files``, the retro and prune tables
    and the ids of ``sessions``), copied into memory inside the read transaction that
    ``store.read_consistent`` opened, which then closes the file connection. The scan is long and
    a live ingest may write and checkpoint meanwhile; a connection kept open across it could read
    torn pages. The copy is checked before it is returned (``StaleRead`` repeats the copy). None
    when no store."""
    if source is None:
        return None
    mem = sqlite3.connect(":memory:", isolation_level=None)
    try:
        for table in _SNAPSHOT_TABLES:
            row = source.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            ).fetchone()
            mem.execute(row[0])
            cursor = source.execute(f"SELECT * FROM {table}")
            marks = ",".join("?" * len(cursor.description))
            mem.executemany(f"INSERT INTO {table} VALUES ({marks})", cursor)
        # The rolled-up facts the reader rules read (#45), with the columns a store before
        # migration 4500 lacks read as null / empty.
        has_rolled_at = any(
            r[1] == "rolled_at" for r in source.execute("PRAGMA table_info(sessions)")
        )
        has_rollups_table = (
            source.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'rollups'"
            ).fetchone()
            is not None
        )
        mem.execute(
            "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, rolled_at INTEGER, "
            "main_file_id INTEGER)"
        )
        mem.executemany(
            "INSERT INTO sessions VALUES (?, ?, ?)",
            source.execute(
                "SELECT session_id, rolled_at, main_file_id FROM sessions"
                if has_rolled_at
                else "SELECT session_id, NULL, main_file_id FROM sessions"
            ),
        )
        # ``session_of_file`` (the restore guard) also reads which file each agent has.
        mem.execute("CREATE TABLE agents (session_id TEXT, file_id INTEGER)")
        mem.executemany(
            "INSERT INTO agents VALUES (?, ?)",
            source.execute("SELECT session_id, file_id FROM agents"),
        )
        # ``pathkey._referenced`` asks whether any event names a file row: only the ids are copied.
        mem.execute("CREATE TABLE events (file_id INTEGER)")
        mem.executemany(
            "INSERT INTO events VALUES (?)",
            source.execute("SELECT DISTINCT file_id FROM events WHERE file_id IS NOT NULL"),
        )
        mem.execute("CREATE TABLE rollups (session_id TEXT, file_id INTEGER)")
        mem.execute("CREATE INDEX rollups_session_file ON rollups (session_id, file_id)")
        if has_rollups_table:
            mem.executemany(
                "INSERT INTO rollups VALUES (?, ?)",
                source.execute("SELECT DISTINCT session_id, file_id FROM rollups"),
            )
        source.check()
    except BaseException:
        mem.close()
        raise
    return mem


def mark_for_rebuild(store: Store, lease: Lease, ordered: list[Candidate]) -> None:
    """``--rebuild``: every listed file that has a row gets a rules version of 0, so the files
    are reread (lower rules first) and a run stopped by its budget is finished by the next plain
    run. Rows of files that are gone are not touched and are kept."""
    batch = 1000
    for start in range(0, len(ordered), batch):
        with store.transaction() as conn:
            lease.check_still_holder(conn)
            conn.executemany(
                "UPDATE files SET rules_version = 0 WHERE path = ?",
                [(c.path,) for c in ordered[start : start + batch]],
            )


@dataclass
class HarnessUse:
    """Whether this run uses claude-session (``command`` is None when it does not) and the
    warnings the decision produced."""

    command: str | None = None
    warnings: list[str] = field(default_factory=list)
    # The run has a harness step (not ``--no-harness``, not ``harness.enabled: off``): the record
    # collection runs in it whether or not claude-session is usable.
    records: bool = False


def decide_harness(ctx: Context, args: argparse.Namespace) -> HarnessUse:
    """Whether a real ingest captures harness snapshots. ``--no-harness`` and ``harness.enabled:
    off`` skip claude-session entirely (no call). Otherwise ``claude-session --version`` decides:
    with ``on`` anything but a usable claude-session is exit 12; with ``auto`` a missing one is
    silent (``harness.enabled: false`` in the report) and an unusable one adds a warning."""
    mode = ctx.settings.harness.enabled
    if args.no_harness or mode == "off":
        return HarnessUse()
    command = ctx.settings.harness.claude_session_cmd
    check = check_version(ctx.gateway, command)
    if check.ok:
        return HarnessUse(command, records=True)
    if mode == "on":
        raise harness.unavailable(check)
    if check.presence is Presence.MISSING:
        return HarnessUse(records=True)
    return HarnessUse(warnings=[f"claude_session_unusable: {check.presence.value}"], records=True)


def run_session(ctx: Context, args: argparse.Namespace, store: Store) -> dict[str, Any]:
    """``--session CSESSION_ID``: the snapshot of one claude-session run, written without the
    ingest lease, then (lease free) the transcripts of its Claude session ids."""
    if ctx.settings.harness.enabled == "off":
        raise errors.usage(
            "harness.enabled is off",
            field="harness.enabled",
            hint="Set harness.enabled to auto or on to capture a claude-session run.",
        )
    command = ctx.settings.harness.claude_session_cmd
    check = check_version(ctx.gateway, command)
    if not check.ok:
        raise harness.unavailable(check)
    deadline = run_deadline(ctx.gateway, _budget(ctx, args))
    remaining = deadline - ctx.gateway.monotonic()
    if remaining < harness.MIN_CALL_SECONDS:
        raise harness.status_failed()  # the budget is spent: no call, as a failed status maps
    fetched = harness.fetch_status(
        ctx.gateway,
        command,
        args.session,
        timeout=min(harness.STATUS_TIMEOUT, remaining),
    )
    if fetched.kind is harness.Fetch.FORGOTTEN:
        raise errors.CliError(
            "not_found",
            "claude-session does not know this session",
            details={"id": args.session},
            hint="It may have been forgotten.",
        )
    if fetched.row is None:
        raise harness.status_failed()
    try:
        written = harness.store_row(store, fetched.row)
    except harness.Invalid:
        raise harness.status_failed() from None
    counts = harness.Counts(matched=1, captured=1 if written else 0)
    ids = frozenset(fetched.row.claude_session_ids)
    if not ids:
        return build_report(
            Tally(), dry_run=False, harness_counts=counts, record_counts=_not_run(ctx)
        )
    lease = acquire(store, IngestTarget())
    if lease is None:
        return build_report(
            Tally(),
            dry_run=False,
            harness_counts=counts,
            files_deferred=True,
            record_counts=_not_run(ctx),
        )
    try:
        with discover(ctx, args.path or ()) as discovery, lease:
            return _locked(
                ctx,
                args,
                store,
                lease,
                discovery,
                deadline,
                _since_ns(ctx, args),
                only=ids,
                harness_counts=counts,
            )
    finally:
        with contextlib.suppress(errors.CliError):
            lease.release()


def run_live(ctx: Context, args: argparse.Namespace, store: Store) -> dict[str, Any]:
    deadline = run_deadline(ctx.gateway, _budget(ctx, args))
    since = _since_ns(ctx, args)
    use = decide_harness(ctx, args)
    with discover(ctx, args.path or ()) as discovery:
        lease = acquire(store, IngestTarget())
        if lease is None:
            tally = Tally(complete=False)
            if args.rebuild:
                tally.warnings.append(
                    "--rebuild did not run: another ingest holds the lease; run it again later"
                )
            return build_report(
                tally, dry_run=False, already_running=True, record_counts=_not_run(ctx)
            )
        try:
            with lease:
                return _locked(ctx, args, store, lease, discovery, deadline, since, use=use)
        finally:
            with contextlib.suppress(errors.CliError):
                lease.release()


def _locked(
    ctx: Context,
    args: argparse.Namespace,
    store: Store,
    lease: Lease,
    discovery: Discovery,
    deadline: float,
    since: int | None,
    *,
    use: HarnessUse | None = None,
    only: frozenset[str] | None = None,
    harness_counts: harness.Counts | None = None,
) -> dict[str, Any]:
    conn = store.conn
    rules = current_rules_version(conn)
    listed: list[Candidate] = []
    ordered, left_out = plan(discovery, conn, rules, since, only, listed)
    # One step matches every listed file by path or key, gives a key row its path back and clears
    # the gone marks; before scan, _rereading, mark_for_rebuild and every other lookup by path.
    restored = pathkey.restore_listed(store, lease, listed)
    discovery.stats.unsafe += restored.conflicts  # a skipped conflict is no clean full ingest
    if args.rebuild:
        mark_for_rebuild(store, lease, ordered)
        ordered, left_out = stale_first(ordered, stale_rules_paths(conn, rules)), left_out
    file_budget = ctx.settings.ingest.file_budget
    live = _Live(store, lease, rules, file_budget, deadline)
    live.force = args.rebuild
    tally = scan(
        ctx,
        args,
        discovery,
        conn,
        live,
        rules=rules,
        deadline=deadline,
        file_budget=file_budget,
        ordered=ordered,
        left_out=left_out,
    )
    lease.raise_if_lost()
    tally.warnings.extend(restored.warnings)
    if use is not None:
        tally.warnings.extend(use.warnings)
        if use.command is not None:
            harness_counts = harness.capture(
                ctx.gateway,
                store,
                command=use.command,
                days=harness.window_days(ctx.settings.retention.sessions),
                deadline=deadline,
            )
    record_counts = records.RecordCounts.not_run(ctx.settings.harness.records)
    if use is not None and use.records:
        lease.raise_if_lost()
        record_counts = records.collect(ctx.gateway, store, ctx.settings, deadline)
    report = build_report(
        tally, dry_run=False, harness_counts=harness_counts, record_counts=record_counts
    )
    assert ctx.actor is not None
    now = _now_ms(ctx)
    with store.transaction() as tx:
        # The lease first: a lost lease writes neither the log line nor the meta.
        lease.check_still_holder(tx)
        store.log.append(
            ctx.actor,
            "ingest",
            complete=report["complete"],
            files=report["files"],
            lines=report["lines"],
            sessions=report["sessions"],
        )
        record_success(
            tx,
            now,
            complete_scope=not (args.path or args.since or args.session),
            complete=tally.complete,
            full=is_full(args),
            clean=is_clean_full(args, tally, discovery),
        )
    return report


def run_files(
    ctx: Context,
    store: Store,
    lease: Lease,
    discovery: Discovery,
    deadline: float,
    session_ids: frozenset[str],
) -> dict[str, Any]:
    """An ingest run over the files of ``session_ids`` only, no harness, under a lease the caller
    holds (``retro run``'s refresh and disk lookup, Freshness). It is a partial run: it logs an
    ``ingest`` entry and sets ``last_ingest_at``, never ``last_complete_ingest_at`` or the failure
    counters. The report's ``complete`` is false when the budget ended first."""
    args = argparse.Namespace(rebuild=False, path=None, session="files", since=None, dry_run=False)
    return _locked(ctx, args, store, lease, discovery, deadline, None, only=session_ids)


class _NoLease:
    """The ``WriteGuard`` of a run on a private in-memory store: nobody else writes there, so
    nothing can be lost and nothing needs renewing."""

    expires_ms = 1 << 62

    def check_still_holder(self, conn: sqlite3.Connection) -> None:
        return None

    def raise_if_lost(self) -> None:
        return None

    def renew(self, store: Store | None = None) -> bool:
        return True


def run_files_memory(
    ctx: Context,
    store: Store,
    discovery: Discovery,
    deadline: float,
    session_ids: frozenset[str],
) -> bool:
    """The files of ``session_ids`` read to their current end into ``store``, a private in-memory
    copy (``store.open_memory_copy``): the dry run of ``retro run`` (Freshness: the same bytes a
    real run would ingest, with nothing written). No lease, log line or ``meta`` row. True when
    every file was read to its end within the budgets."""
    args = argparse.Namespace(rebuild=False, path=None, session="files", since=None, dry_run=False)
    conn = store.conn
    rules = current_rules_version(conn)
    listed: list[Candidate] = []
    ordered, left_out = plan(discovery, conn, rules, None, session_ids, listed)
    lease = _NoLease()
    pathkey.restore_listed(store, lease, listed, clear_marks=False)
    file_budget = ctx.settings.ingest.file_budget
    live = _Live(store, lease, rules, file_budget, deadline)
    tally = scan(
        ctx,
        args,
        discovery,
        conn,
        live,
        rules=rules,
        deadline=deadline,
        file_budget=file_budget,
        ordered=ordered,
        left_out=left_out,
    )
    return tally.complete


COMMANDS = (
    Command(
        ("ingest",),
        "read new transcript bytes into the store",
        add_arguments,
        check,
        run,
        accepts_actor=True,
        refuses_unsafe_config=True,
    ),
)
