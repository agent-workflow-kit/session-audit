"""``prune``: apply the retention rules (interface, Commands, ``prune`` and Retention).

The flow of a real run (``retention`` holds the rules):

1. The ingest lease is taken as ingest takes it. When it is held, session retention (sessions and
   the old ``pruned_sessions`` rows) is skipped with the warning ``ingest_busy`` and the rest runs.
   When ``rollup.enabled`` is true the rollup pass runs right after session retention under the same
   lease (``_rollup_pass``; skipped with it when the lease is busy, ``rollup`` null then).
   The lease is released as soon as session retention (and the pass) is done. A pass that fails
   (an ``Exception``, after its own ``complete: false`` log entry) does not stop the run: every
   step below still runs and the ``prune`` entry is written, then the run fails with the pass's
   error. ``KeyboardInterrupt`` and the like propagate at once.
2. ``harness_runs``, the record rows (``agent_records`` and ``review_records`` by their own age,
   every row of a source not in ``harness.records``), final retros with their artifacts and
   digests, expired digests, ``retro_starts``, ``retro_resume_starts`` and ``retro_sessions``,
   each in its own transaction.
3. Old ``log.jsonl`` entries (rewritten under ``log.lock``), then this run's ``prune`` entry.
4. ``Store.checkpoint()``: a checkpoint that cannot finish is a retryable exit 12, never
   swallowed. It also runs when a step failed, so the bytes deleted so far leave the disk.

``--dry-run`` takes no lease and writes nothing: it plans the same rules over a read-only view of
the store (none when there is none).

Housekeeping (``retrorecovery``: recovery of retros left behind, cleanup retries, old temporary
files) runs after session retention and before the retro rules, so a recovered retro's cleanup is
settled before ``retro_sessions`` rows are judged; ``recoveries`` lists the retro ids recovered
and the warning ``recovery_deferred`` says something had to wait (no claude-session, or the 120 s
bound). The expired digests are the retention rule's. ``--dry-run`` only lists the retros it would
recover.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sqlite3
from typing import Any

from .. import args as a
from .. import errors, retrorecovery
from ..command import Command, Context
from ..lease import IngestTarget, Lease, acquire
from ..retention import (
    PRUNE_TABLES,
    Report,
    Settings,
    TranscriptRoots,
    epoch_ms,
    harness_runs,
    ingest_is_running,
    log_entries,
    ms,
    plan_sessions,
    record_rows,
    retro_agents,
    retro_publications,
    retro_resume_starts,
    retro_sessions,
    retro_starts,
    retros,
    session_retention,
)
from ..rollup import Counts, bound_lease, log_pass, plan_pass, run_pass
from ..store import ReadConnection, Store, read_consistent, state_dir


def add_arguments(parser: argparse.ArgumentParser) -> None:
    a.add_dry_run(parser)


def check(ctx: Context, args: argparse.Namespace) -> None:
    return None


def _settings(ctx: Context) -> Settings:
    s = ctx.settings
    return Settings(
        s.retention.sessions,
        s.retention.retros,
        s.retention.digests,
        s.retention.log,
        s.transcript_roots,
        s.zone(),
        s.harness.records,
    )


def build_report(report: Report, *, dry_run: bool) -> dict[str, Any]:
    return {
        "dry_run": dry_run,
        "tables": {name: report.tables[name] for name in PRUNE_TABLES},
        "recoveries": list(report.recoveries),
        "warnings": list(report.warnings),
        "rollup": report.rollup,
    }


def print_report(ctx: Context, report: Report, document: dict[str, Any]) -> None:
    for note in report.notes:
        ctx.note(f"prune: {note}")
    if ctx.json:
        ctx.emit_json(document)
        return
    if ctx.quiet:
        return
    ctx.say("prune (dry run): would delete" if document["dry_run"] else "prune: deleted")
    ctx.say(" ".join(f"{k}={v}" for k, v in document["tables"].items()))
    for text in document["warnings"]:
        ctx.say(f"warning: {text}")
    if document["rollup"] is not None:
        from .rollup import summary  # lazy: both are command modules

        shown = {"dry_run": document["dry_run"], "already_running": False, **document["rollup"]}
        ctx.say("\n".join(summary(shown)))


def run(ctx: Context, args: argparse.Namespace) -> int:
    if ctx.dry_run:
        from ..config import home_dir  # lazy: config imports args, which imports command

        directory = ctx.state_directory or state_dir(os.environ, home_dir(os.environ))
        # The plan is repeated (with a fresh report) when a writer disturbs its read.
        report = read_consistent(ctx.gateway, directory, lambda conn: _plan(ctx, directory, conn))
        if ctx.settings.rollup.enabled and "ingest_busy" not in report.warnings:
            report.rollup = _plan_rollup(ctx, directory)
        print_report(ctx, report, build_report(report, dry_run=True))
        return 0
    report = Report()
    store = ctx.store()
    try:
        _apply(ctx, store, report)
    except BaseException:
        # The deleted bytes should leave the disk even when a step failed; the failure wins.
        with contextlib.suppress(errors.CliError, sqlite3.Error):
            store.checkpoint()
        raise
    try:
        store.checkpoint()
    except errors.CliError:
        if report.rollup is not None:
            # The rollup is committed: say what it did (stderr, so a --json error document stays
            # alone on stdout), then fail with the checkpoint's retryable exit 12.
            from .rollup import summary  # lazy: both are command modules

            shown = {"dry_run": False, "already_running": False, **report.rollup}
            for line in summary(shown):
                ctx.stderr_line(line)
        raise
    print_report(ctx, report, build_report(report, dry_run=False))
    return 0


def _retention_cutoff(ctx: Context, now: Any) -> int:
    """The sessions older than this are deleted by retention before the pass looks at anything."""
    return epoch_ms(now) - ms(ctx.settings.retention.sessions)


def _plan_rollup(ctx: Context, directory: str) -> dict[str, Any]:
    """What the pass would do after the retention step (``--dry-run``: nothing is written, no
    lease is taken). The sessions retention would delete are left out, as the real pass finds
    them gone."""
    # The plan is a lower bound: when retention deletes the owner of copied (counted 0) events it
    # re-owns the copies (counted 1, retention.py) and the real pass then rolls them too.
    rollup = ctx.settings.rollup
    now = ctx.gateway.now()
    counts = plan_pass(
        ctx.gateway,
        directory,
        ctx.settings.transcript_roots,
        after=rollup.after,
        budget=rollup.budget,
        now=now,
        not_before_ms=_retention_cutoff(ctx, now),
    )
    return counts.document()


def _rollup_pass(ctx: Context, store: Store, lease: Lease, report: Report) -> None:
    """The rollup pass, right after session retention and under its lease (Counting rules 9). The
    lease is renewed only until the budget plus ten minutes (a pass wedged in a file-system call
    loses it and fails closed). A pass that fails after committing batches logs them (``complete``
    false) and the failure wins (the checkpoint still runs, as for every other step)."""
    rollup = ctx.settings.rollup
    gateway = ctx.gateway
    assert ctx.actor is not None
    now = gateway.now()
    counts = Counts()  # live: what the pass committed is known even when it raises
    bound_lease(lease, gateway, rollup.budget)
    try:
        run_pass(
            store,
            lease,
            gateway,
            ctx.settings.transcript_roots,
            after=rollup.after,
            budget=rollup.budget,
            now=now,
            counts=counts,
            not_before_ms=_retention_cutoff(ctx, now),
        )
    except BaseException:
        with contextlib.suppress(errors.CliError, OSError, sqlite3.Error):
            log_pass(store, ctx.actor, counts, complete=False)
        raise
    log_pass(store, ctx.actor, counts, complete=counts.complete)
    report.rollup = counts.document()


def _now(ctx: Context) -> Any:
    return ctx.gateway.now()


def _plan(ctx: Context, directory: str, conn: ReadConnection | None) -> Report:
    """The dry-run report, read from ``conn`` inside the read transaction of ``read_consistent``
    (which closes it). No store, nothing to prune: an empty report, and none is created."""
    report = Report()
    if conn is None:
        return report
    settings = _settings(ctx)
    now = _now(ctx)
    now_ms = epoch_ms(now)
    roots = TranscriptRoots(ctx.gateway, settings.roots)
    from ..log import LogWriter

    try:
        if ingest_is_running(conn, ctx.gateway):
            report.warnings.append("ingest_busy")
        else:
            plan_sessions(conn, now_ms, settings, report)
        report.recoveries.extend(retrorecovery.planned(conn, ctx.gateway))
        harness_runs(conn, None, now, settings, report)
        record_rows(conn, None, now_ms, settings, report)
        retros(conn, None, ctx.gateway, directory, now_ms, settings, report)
        retro_starts(conn, now, settings, report, apply=False)
        retro_resume_starts(conn, now, settings, report, apply=False)
        retro_sessions(conn, None, roots, now_ms, report)
        retro_agents(conn, None, now_ms, report)
        retro_publications(conn, None, now_ms, report)
        log_entries(LogWriter(ctx.gateway, directory), now, settings, report, apply=False)
        conn.check()
    finally:
        roots.close()
    return report


def _apply(ctx: Context, store: Store, report: Report) -> None:
    settings = _settings(ctx)
    gateway = ctx.gateway

    def now_ms() -> int:
        return epoch_ms(gateway.now())

    pass_error: Exception | None = None  # the failure of the rollup pass, raised after the rest
    lease = acquire(store, IngestTarget())
    if lease is None:
        report.warnings.append("ingest_busy")
    else:
        try:
            with lease:
                session_retention(store, lease, now_ms, settings, report)
                if ctx.settings.rollup.enabled:
                    try:
                        _rollup_pass(ctx, store, lease, report)
                    except Exception as exc:  # noqa: BLE001 - re-raised below, after the rest
                        pass_error = exc
        finally:
            with contextlib.suppress(errors.CliError):
                lease.release()
    housekeeping = retrorecovery.run_housekeeping(ctx, digests=False)
    report.recoveries.extend(housekeeping.recovered)
    for warning in housekeeping.warnings:
        if warning not in report.warnings:
            report.warnings.append(warning)
    now = gateway.now()
    harness_runs(store.conn, store.transaction, now, settings, report)
    record_rows(store.conn, store.transaction, now_ms(), settings, report)
    retros(store.conn, store.transaction, gateway, store.directory, now_ms(), settings, report)
    roots = TranscriptRoots(gateway, settings.roots)
    try:
        with store.transaction() as conn:
            retro_starts(conn, now, settings, report, apply=True)
        with store.transaction() as conn:
            retro_resume_starts(conn, now, settings, report, apply=True)
        retro_sessions(store.conn, store.transaction, roots, now_ms(), report)
        retro_agents(store.conn, store.transaction, now_ms(), report)
        retro_publications(store.conn, store.transaction, now_ms(), report)
    finally:
        roots.close()
    log_entries(store.log, now, settings, report, apply=True)
    assert ctx.actor is not None
    store.log.append(
        ctx.actor,
        "prune",
        tables={name: report.tables[name] for name in PRUNE_TABLES},
        recovered=len(report.recoveries),
    )
    if pass_error is not None:
        raise pass_error  # the other steps ran; the run fails with the pass's error


COMMANDS = (
    Command(
        ("prune",),
        "apply the retention rules",
        add_arguments,
        check,
        run,
        accepts_actor=True,
        refuses_unsafe_config=True,
    ),
)
