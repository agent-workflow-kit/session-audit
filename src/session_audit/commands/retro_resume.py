"""``retro resume``: a new attempt of a failed or escalated retro (interface, Commands, ``retro
resume``; Retro resume; issue #44).

``check`` is R1 (the id and the two bounds). ``run`` walks the Order of checks of the interface:
R2 config, R3 claude-session, R4 housekeeping (not with ``--dry-run``), R5 and R6 the retro and its
eligibility (``retroresume.read_snapshot``), R7 the interactive rules (a seam until PR 3), R8 the
skill preflight of the stored skill, R9 the run files check, R10 the launch plan check, R11 the
resume plan with ``--dry-run``; then ``retrolaunch.run_resume`` (R12 to R16: the transition, the
files check again, the hook, the start, the adopting ``exec``, the outcome and the cleanup).

Nothing is stored before R12. Nothing is digested again and no transcript is read: the new attempt
runs over the stored digest and manifest.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from typing import Any

from .. import args as a
from .. import (
    errors,
    launchplan,
    plugins,
    redact,
    retro,
    retroartifact,
    retrofiles,
    retrolaunch,
    retroquery,
    retrorecovery,
    retroresume,
)
from ..command import Command, Context
from ..grammar import (
    MAX_TURNS_RANGE,
    RETRO_TIMEOUT_MAX,
    RETRO_TIMEOUT_MIN,
    GrammarError,
    parse_decision_id,
    parse_duration,
    parse_int,
    parse_retro_prefix,
)
from ..sessionquery import one_line, put, read_store


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("retro_id", metavar="RETRO_ID", help="a retro id or a prefix")
    parser.add_argument("--timeout", metavar="DURATION", help="1 s to 2 h")
    parser.add_argument("--max-turns", metavar="N", help="1 to 1000")
    parser.add_argument(
        "--decision-id", action="append", metavar="ID", help="a hook decision id (repeatable)"
    )
    a.add_dry_run(parser)


def check(ctx: Context, args: argparse.Namespace) -> None:
    """R1: one retro id or prefix, the two bounds, the decision ids."""
    try:
        args.retro_id = parse_retro_prefix(args.retro_id, field="RETRO_ID")
        if args.timeout is not None:
            args.timeout = parse_duration(
                args.timeout,
                field="--timeout",
                minimum=RETRO_TIMEOUT_MIN,
                maximum=RETRO_TIMEOUT_MAX,
            )
        if args.max_turns is not None:
            args.max_turns = parse_int(
                args.max_turns,
                field="--max-turns",
                minimum=MAX_TURNS_RANGE[0],
                maximum=MAX_TURNS_RANGE[1],
            )
        for decision in args.decision_id or []:
            parse_decision_id(decision, field="--decision-id")
    except GrammarError as exc:
        raise errors.from_grammar(exc) from None


def _housekeeping(ctx: Context) -> None:
    """R4, as ``retro run`` step 5: it may recover the retro being resumed (a non-final retro whose
    holder died) to ``failed/runner_lost``. Never changes the command's exit code."""
    result = retrorecovery.run_housekeeping(ctx)
    if result.recovered:
        ctx.note(f"session-audit: recovered {len(result.recovered)} retro(s)")
    for warning in result.warnings:
        ctx.note(f"session-audit: warning: {warning}")


def _snapshot(ctx: Context, prefix: str) -> retroresume.Snapshot:
    """R5 and R6 in one read: resolve the id (unknown 10, ambiguous 21), load it, refuse."""

    def read(conn: sqlite3.Connection | None) -> retroresume.Snapshot:
        try:
            retro_id = retroquery.resolve_retro(conn, prefix)
        except GrammarError as exc:
            raise errors.from_grammar(exc) from None
        assert conn is not None
        return retroresume.read_snapshot(ctx, conn, retro_id)

    return read_store(ctx, read)


def _check_files(
    ctx: Context, facts: retroresume.RowFacts, marker: str | None
) -> retroresume.StoredRun:
    """R9: the run files check, its refusals as exit 20 envelopes (the reason of the check,
    ``details.retro_id``) and an I/O error as exit 12 ``store_unwritable``."""
    try:
        return retroresume.check_run_files(ctx.gateway, ctx.state_path(), facts, marker=marker)
    except retroresume.RunFilesError as exc:
        raise errors.CliError(
            "refused",
            "the stored run files of the retro cannot be used",
            details={"reason": exc.reason, "retro_id": facts.id},
        ) from None
    except retrofiles.FilesError as exc:
        raise errors.CliError(
            "failed",
            "the retro's stored files cannot be read",
            details={
                "reason": "store_unwritable",
                "retryable": exc.retryable,
                "retro_id": facts.id,
            },
        ) from None


def _print_done(ctx: Context, found: dict[str, Any]) -> None:
    if ctx.json:
        ctx.emit_json(found)
        return
    ctx.say(f"retro {found['id']} is done (key {found['key']}, attempt {found['attempt']})")
    put(ctx, "summary: " + one_line(found["summary"]))  # model text: one sanitized line


def _plan_document(
    ctx: Context,
    snapshot: retroresume.Snapshot,
    stored: retroresume.StoredRun,
    launch: launchplan.Launch,
    remaining: int,
) -> dict[str, Any]:
    found = snapshot.retro
    return {
        "dry_run": True,
        "retro_id": snapshot.id,
        "attempt": snapshot.attempt + 1,
        "key": found["key"],
        "skill": found["skill"],
        "model": found["model"],
        "mode": found["mode"],
        "launcher": "claude-session",
        "launch_flags": launchplan.plan_flags(launch),
        "digest_bytes": stored.digest_bytes,
        "items": found["counts"]["items"],
        "daily_remaining": remaining,
    }


def _print_plan(ctx: Context, plan: dict[str, Any]) -> None:
    if ctx.json:
        ctx.emit_json(plan)
        return
    ctx.say(f"retro resume plan (dry run): {plan['retro_id']} attempt {plan['attempt']}")
    ctx.say(f"  key: {plan['key']}")
    ctx.say(f"  items: {plan['items']}, digest bytes: {plan['digest_bytes']}")
    ctx.say(f"  skill: {plan['skill']}, daily remaining: {plan['daily_remaining']}")


def run(ctx: Context, args: argparse.Namespace) -> int:
    retro.check_config(ctx, os.environ)  # R2
    retro.check_claude_session(ctx)  # R3
    if not ctx.dry_run:
        _housekeeping(ctx)  # R4
    snapshot = _snapshot(ctx, args.retro_id)  # R5, R6
    found, facts = snapshot.retro, snapshot.facts
    if facts.mode == "interactive":  # R7
        # TODO(#44): PR 3 applies the rules of Interactive retro, Availability, and resumes an
        # interactive retro (16a to 16d); until then no stored interactive retro is resumed.
        raise errors.usage(
            "interactive mode is not supported",
            reason="mode_unsupported",
            hint="Only headless retros can be resumed in this release.",
        )
    choice = plugins.skill_preflight(  # R8
        ctx.gateway,
        facts.skill,
        plugin_dirs=ctx.settings.retro.plugin_dirs,
        env=os.environ,
        state_directory=ctx.state_path(),
    )
    marker = retroartifact.expected_marker(
        ctx.gateway, choice.dirs, choice.bundled, ctx.settings.retro.skill_marker
    )
    stored = _check_files(ctx, facts, marker)  # R9
    launch = launchplan.Launch.of(
        ctx.settings.retro,
        skill=facts.skill,
        plugin_dirs=choice.dirs,
        bundled=choice.bundled,
        model=facts.model,
        timeout=args.timeout,
        max_turns=args.max_turns,
    )
    plan = launchplan.plan_check(  # R10: nothing is stored, nothing is spent
        ctx.gateway,
        ctx.settings.harness.claude_session_cmd,
        launch,
        state_directory=ctx.state_path(),
    )
    if ctx.dry_run:  # R11
        remaining = read_store(ctx, lambda conn: retro.daily_remaining(ctx, conn))
        _print_plan(ctx, _plan_document(ctx, snapshot, stored, launch, remaining))
        return 0
    prepared = retroresume.ResumePrepared(
        key=found["key"],
        skill=facts.skill,
        model=facts.model,
        mode=facts.mode,
        scope=found["scope"],
        kept=found["counts"]["sessions"],
        items=found["counts"]["items"],
        digest_bytes=stored.digest_bytes,
        facts=facts,
        plugin_dirs=tuple(choice.dirs),
        bundled_plugin=choice.bundled,
        masks=tuple(
            redact.build_masks(os.environ, ctx.settings.redaction.mask_env, lambda _m: None)
        ),
    )
    return retrolaunch.run_resume(
        ctx, args, prepared, launch, plan, snapshot, on_done=lambda done: _print_done(ctx, done)
    )


COMMANDS = (
    Command(
        ("retro", "resume"),
        "start a new attempt of a failed or escalated retro",
        add_arguments,
        check,
        run,
        accepts_actor=True,
        refuses_unsafe_config=True,
    ),
)
