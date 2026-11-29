"""``retro publish``: send the stored summary and findings of one ``done`` retro to a configured
target (interface, Retro publish, ``retro publish``; design.md D28). The tool's only external
action: off until ``publish.targets`` is configured.

This module holds the order of checks as far as the foundations go (issue #42, step 1 of its
implementation split): ``check`` is P1 (flags and their grammars), ``run`` is P2 (an unsafe or
invalid config is refused by the CLI before ``run``; a newer store is ``store_newer``), P3
(``publish_disabled``; an unknown or missing ``--target``), P4 (``unattended_disabled``) and P5
(``confirmation_required``). Nothing is read from the store beyond P2, nothing is stored, no hook
runs and no program starts: every later step is not implemented yet and ends in the usual
"not implemented" error, so with a target configured the command still cannot send anything.
"""

from __future__ import annotations

import argparse

from .. import args as a
from .. import errors
from ..command import Command, Context
from ..grammar import (
    GrammarError,
    parse_decision_id,
    parse_payload_sha256,
    parse_retro_prefix,
    parse_target_name,
)
from ..sessionquery import read_store

# Hook ids and ``--decision-id`` values together are at most 32 (interface, ``retro publish``);
# the hooks of a later step add theirs to these.
MAX_DECISION_IDS = 32


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("retro_id", metavar="RETRO_ID", help="a retro id or a prefix")
    parser.add_argument("--target", metavar="NAME", help="a key of publish.targets")
    parser.add_argument(
        "--again",
        action="store_true",
        help="publish again although this retro was already published to this target "
        "or an earlier outcome is unknown",
    )
    parser.add_argument(
        "--expect-payload",
        metavar="SHA256",
        help="proceed only when the SHA-256 of the exact payload equals this (64 hex characters)",
    )
    parser.add_argument(
        "--decision-id", action="append", metavar="ID", help="a gate decision id (repeatable)"
    )
    a.add_dry_run(parser)
    a.add_yes(parser)


def check(ctx: Context, args: argparse.Namespace) -> None:
    """P1: the flags and their grammars; ``--yes`` needs ``--expect-payload`` (a dry run not)."""
    try:
        args.retro_id = parse_retro_prefix(args.retro_id, field="RETRO_ID")
        if args.target is not None:
            args.target = parse_target_name(args.target, field="--target")
        if args.expect_payload is not None:
            args.expect_payload = parse_payload_sha256(
                args.expect_payload, field="--expect-payload"
            )
        a.check_list_max(args.decision_id, "--decision-id", MAX_DECISION_IDS)
        for decision in args.decision_id or []:
            parse_decision_id(decision, field="--decision-id")
    except GrammarError as exc:
        raise errors.from_grammar(exc) from None
    if args.yes and not args.dry_run and args.expect_payload is None:
        raise errors.usage(
            "--yes needs a hash bound to a preview",
            field="--expect-payload",
            hint="Preview with --dry-run, then pass --yes --expect-payload <payload_sha256>.",
        )


def publish_disabled() -> errors.CliError:
    return errors.CliError(
        "refused",
        "retro publish is off: no publish target is configured",
        details={"reason": "publish_disabled"},
        hint="Name a target under publish.targets (see config.example.yaml).",
    )


def unattended_disabled() -> errors.CliError:
    return errors.CliError(
        "refused",
        "unattended publishing is not enabled",
        details={"reason": "unattended_disabled"},
        hint="Set publish.allow_yes: true in the config, or publish from a terminal.",
    )


def confirmation_required() -> errors.CliError:
    return errors.usage(
        "confirmation required",
        reason="confirmation_required",
        hint="Run it from a terminal, or pass --yes --expect-payload (publish.allow_yes).",
    )


def choose_target(ctx: Context, args: argparse.Namespace) -> str:
    """P3: the target to publish to. ``--target`` may be left out only when exactly one target is
    configured; a name that is not a key of ``publish.targets`` is a usage error naming the
    flag."""
    targets = ctx.settings.publish.targets
    if args.target is None:
        if len(targets) != 1:
            raise errors.usage(
                "--target is needed when more than one publish target is configured",
                field="--target",
                hint="Give --target NAME, one of the keys of publish.targets.",
            )
        return next(iter(targets))
    if args.target not in targets:
        raise errors.usage(
            "no such publish target",
            field="--target",
            hint="Give one of the keys of publish.targets.",
        )
    return args.target


def run(ctx: Context, args: argparse.Namespace) -> int:
    # P2: an unsafe or invalid config was refused before ``run``; a store written by a newer
    # version is refused here, and only that: any other store error is deferred (publish_disabled
    # at P3 must stay reachable with a damaged store) and surfaces where the store is first used.
    # The store is opened read-only (a missing one is not created).
    try:
        read_store(ctx, lambda conn: None)
    except errors.CliError as exc:
        if exc.details.get("reason") == "store_newer":
            raise
    # P3
    if not ctx.settings.publish.targets:
        raise publish_disabled()
    choose_target(ctx, args)
    # P4: unattended publishing needs the opt-in (a dry run publishes nothing: exempt).
    if ctx.yes and not ctx.dry_run and not ctx.settings.publish.allow_yes:
        raise unattended_disabled()
    # P5: without --yes a human must be able to answer: a terminal on stdin and on stderr.
    if not ctx.yes and not ctx.dry_run and not (ctx.stdin_is_tty and ctx.stderr_is_tty):
        raise confirmation_required()
    # todo(#42): P6 to P12 (target checks, the retro lookup, the payload, the dry run), P13 to P19
    # (the confirmation, the claim, the hooks, the audit record, the send): the later steps of the
    # implementation split in design.md, Retro publish.
    raise a.not_implemented()


COMMANDS = (
    Command(
        ("retro", "publish"),
        "publish the summary and findings of a done retro to a configured target",
        add_arguments,
        check,
        run,
        accepts_actor=True,
        refuses_unsafe_config=True,
    ),
)
