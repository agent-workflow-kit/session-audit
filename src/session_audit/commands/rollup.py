"""``rollup``: roll the events of old, vanished sessions up into 15-minute totals (interface,
Commands, ``rollup``; Counting rules 9; ``rollup.py`` holds the pass).

The flow of a real run:

1. The flags are checked (``--after`` 1 d to 3650 d, ``--budget`` up to 3600 s) and the deletion is
   confirmed: on a terminal the command asks, without one it needs ``--yes``. ``--dry-run`` needs
   neither.
2. The ingest lease is taken as ingest and ``prune`` take it. When it is held the command exits 0
   with ``already_running``, every count 0 and ``complete`` false.
3. The pass runs under the lease (``rollup.run_pass``); the lease is released as soon as it ends.
   The renewal thread stops ``--budget`` plus ``RENEW_SLACK_SECONDS`` after the start, so a pass
   wedged in a file-system call loses the lease and fails closed at its next write.
4. A pass that rolled anything or vacuumed appends one ``rollup`` log entry (``complete`` false
   when it ended by an error: its committed batches are real), then ``Store.checkpoint()`` runs
   on every path (a reader holding the log is the retryable exit 12: the rollup itself is
   committed, and its counts are still printed, on stderr).

``--dry-run`` takes no lease, applies no migration, creates no store and writes nothing, not even
the gate's ``gone_seq`` marks.

``--vacuum`` (``vacuum.py``): after a complete pass, still under the lease, ``VACUUM`` shrinks
``state.db`` when its checks pass; the report's ``vacuum`` object says whether it ran and why not.
It is null without the flag and in a dry run. A vacuum that fails does not make the pass
incomplete: the committed rollup is logged with its own ``complete``.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import sqlite3
from datetime import timedelta
from typing import Any

from .. import args as a
from .. import errors
from ..command import Command, Context
from ..grammar import INGEST_BUDGET_MAX, RETENTION_MAX, GrammarError, parse_duration
from ..lease import IngestTarget, acquire
from ..log import timestamp_ms
from ..rollup import (  # noqa: F401  (RENEW_SLACK_SECONDS is re-exported)
    RENEW_SLACK_SECONDS,
    Counts,
    bound_lease,
    log_pass,
    plan_pass,
    run_pass,
)
from ..vacuum import VacuumResult, VacuumState, skipped, vacuum

AFTER_MIN = timedelta(days=1)
HINT_NO_CLEAN_INGEST = (
    "some sessions wait for a clean full ingest: run `session-audit ingest` without --path, "
    "--since or --session, and fix any unsafe file or unusable root it reports"
)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--after",
        metavar="DURATION",
        help="minimum session age (1d to 3650d, default rollup.after)",
    )
    parser.add_argument(
        "--budget", metavar="DURATION", help="time budget of the pass (default rollup.budget)"
    )
    parser.add_argument(
        "--vacuum",
        action="store_true",
        help="after a complete pass, shrink state.db with VACUUM (needs free disk about equal "
        "to the live data)",
    )
    a.add_dry_run(parser)
    a.add_yes(parser)


def check(ctx: Context, args: argparse.Namespace) -> None:
    try:
        if args.after is not None:
            args.after = parse_duration(
                args.after,
                field="--after",
                maximum=RETENTION_MAX,
                minimum=AFTER_MIN,
                allow_days=True,
            )
        if args.budget is not None:
            args.budget = parse_duration(args.budget, field="--budget", maximum=INGEST_BUDGET_MAX)
    except GrammarError as exc:
        raise errors.from_grammar(exc) from None
    if not ctx.dry_run:
        a.require_confirmation(ctx)


def _shown(after: timedelta) -> str:
    seconds = int(after.total_seconds())
    return f"{seconds // 86400}d" if seconds % 86400 == 0 else f"{seconds}s"


def _confirm(ctx: Context, after: timedelta) -> None:
    if ctx.yes:
        return
    answer = ctx.gateway.ask(
        f"Roll up the events of sessions older than {_shown(after)}? "
        "Their per-event rows cannot be restored. [y/N] "
    )
    if answer.strip().lower() not in ("y", "yes"):
        raise errors.usage(
            "the rollup was not confirmed",
            reason="confirmation_required",
            hint="Answer y, or pass --yes.",
        )


def build_report(
    counts: Counts,
    *,
    dry_run: bool,
    already_running: bool,
    cutoff: str,
    vacuum_result: VacuumResult | None = None,
) -> dict[str, Any]:
    document = counts.document()
    if already_running:
        document["complete"] = False
    warnings = ["no_clean_ingest"] if counts.waiting["no_clean_ingest"] else []
    return {
        "dry_run": dry_run,
        "already_running": already_running,
        "cutoff": cutoff,
        "complete": document["complete"],
        "sessions": document["sessions"],
        "waiting": document["waiting"],
        "events": document["events"],
        "rows": document["rows"],
        "vacuum": None if vacuum_result is None else vacuum_result.document(),
        "warnings": warnings,
    }


def summary(document: dict[str, Any], *, checkpointed: bool = True) -> list[str]:
    """The human lines. ``checkpointed`` false (the final checkpoint failed) says only that the
    vacuum ran: the file shrinks once the reader holding the log lets go."""
    sessions, waiting, events = document["sessions"], document["waiting"], document["events"]
    verb = "would roll" if document["dry_run"] else "rolled"
    lines = [
        f"rollup: {verb} {sessions['rolled']} sessions ({events['rolled']} events into "
        f"{document['rows']} rows), kept {events['kept']} events; {sum(waiting.values())} waiting "
        f"(present {waiting['present']}, first seen gone {waiting['first_seen_gone']}, "
        f"no clean ingest {waiting['no_clean_ingest']}, rereading {waiting['rereading']})"
    ]
    if document["already_running"]:
        lines.append("rollup: not run, an ingest, prune or rollup holds the lease")
    elif not document["complete"]:
        lines.append(f"rollup: incomplete, {sessions['remaining']} sessions remaining")
    result = document.get("vacuum")  # prune passes no such key (it never vacuums)
    if result is not None and result["ran"] and not checkpointed:
        lines.append(
            "rollup: vacuum ran; state.db shrinks once the reader releases it, run rollup again"
        )
    elif result is not None and result["ran"]:
        before, after = result["bytes_before"], result["bytes_after"]
        if after < before:
            lines.append(f"rollup: vacuum shrank state.db from {before} to {after} bytes")
        else:
            lines.append(f"rollup: vacuumed state.db ({before} bytes before, {after} after)")
    elif result is not None:
        lines.append(f"rollup: vacuum skipped ({result['reason']})")
    return lines


def print_report(ctx: Context, document: dict[str, Any]) -> None:
    if document["warnings"]:
        ctx.note(f"rollup: {HINT_NO_CLEAN_INGEST}")
    if ctx.json:
        ctx.emit_json(document)
        return
    if ctx.quiet:
        return
    ctx.say("\n".join(summary(document)))


def _log(
    ctx: Context, store: Any, counts: Counts, *, complete: bool, vacuumed: bool = False
) -> None:
    assert ctx.actor is not None
    log_pass(store, ctx.actor, counts, complete=complete, vacuumed=vacuumed)


def run(ctx: Context, args: argparse.Namespace) -> int:
    after = args.after if args.after is not None else ctx.settings.rollup.after
    budget = args.budget if args.budget is not None else ctx.settings.rollup.budget
    roots = ctx.settings.transcript_roots
    now = ctx.gateway.now()
    cutoff = timestamp_ms(now - after)
    if ctx.dry_run:
        from ..config import home_dir  # lazy: config imports args, which imports command
        from ..store import state_dir

        directory = ctx.state_directory or state_dir(os.environ, home_dir(os.environ))
        counts = plan_pass(ctx.gateway, directory, roots, after=after, budget=budget, now=now)
        print_report(ctx, build_report(counts, dry_run=True, already_running=False, cutoff=cutoff))
        return 0
    _confirm(ctx, after)
    store = ctx.store()
    lease = acquire(store, IngestTarget())
    if lease is None:
        counts = Counts()
        result = skipped(store, "incomplete") if args.vacuum else None
        print_report(
            ctx,
            build_report(
                counts, dry_run=False, already_running=True, cutoff=cutoff, vacuum_result=result
            ),
        )
        return 0
    bound_lease(lease, ctx.gateway, budget)
    counts = Counts()  # live: what the pass committed is known even when it raises
    result: VacuumResult | None = None
    vacuum_state = VacuumState()  # set the moment VACUUM succeeds, whatever fails after it
    pass_done = False  # run_pass returned: a later failure (the vacuum) leaves it complete
    try:
        try:
            try:
                with lease:
                    run_pass(
                        store,
                        lease,
                        ctx.gateway,
                        roots,
                        after=after,
                        budget=budget,
                        now=now,
                        counts=counts,
                    )
                    pass_done = True
                    if args.vacuum:
                        result = (
                            vacuum(store, lease, vacuum_state)
                            if counts.complete
                            else skipped(store, "incomplete")
                        )
            finally:
                with contextlib.suppress(errors.CliError):
                    lease.release()
        except BaseException:
            # Committed batches are rolled for good: log them (complete false), the failure wins.
            with contextlib.suppress(errors.CliError, OSError, sqlite3.Error):
                _log(
                    ctx,
                    store,
                    counts,
                    complete=pass_done and counts.complete,
                    vacuumed=vacuum_state.ran,
                )
            raise
        _log(
            ctx,
            store,
            counts,
            complete=counts.complete,
            vacuumed=vacuum_state.ran,
        )
    except BaseException:
        # The deleted bytes should leave the disk even when a step failed; the failure wins.
        with contextlib.suppress(errors.CliError, sqlite3.Error):
            store.checkpoint()
        raise
    document = build_report(
        counts, dry_run=False, already_running=False, cutoff=cutoff, vacuum_result=result
    )
    try:
        store.checkpoint()
    except errors.CliError:
        # The rollup is committed: say what it did (stderr, so a --json error document stays
        # alone on stdout), then fail with the checkpoint's retryable exit 12.
        for line in summary(document, checkpointed=False):
            ctx.stderr_line(line)
        raise
    print_report(ctx, document)
    return 0


COMMANDS = (
    Command(
        ("rollup",),
        "roll old events of vanished sessions up into 15-minute totals",
        add_arguments,
        check,
        run,
        accepts_actor=True,
        refuses_unsafe_config=True,
    ),
)
