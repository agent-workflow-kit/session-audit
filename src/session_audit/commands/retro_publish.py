"""``retro publish``: send the stored summary and findings of one ``done`` retro to a configured
target (interface, Retro publish, ``retro publish``; design.md D28). The tool's only external
action: off until ``publish.targets`` is configured.

Issue #42 is built in steps (the implementation split of design.md). This module holds the order
of checks as far as the dry run: ``check`` is P1 (flags and their grammars), ``run`` is P2 (an
unsafe or invalid config is refused by the CLI before ``run``; a newer store is ``store_newer``),
P3 (``publish_disabled``; an unknown or missing ``--target``), P4 (``unattended_disabled``), P5
(``confirmation_required``), P6 (the target checks), P7 to P11 (the retro, its state, the payload,
``--expect-payload``, the pair and the daily limit) and P12 (``--dry-run``: print the plan). A dry
run stores nothing, runs no hook and starts no program; a real run ends in the usual "not
implemented" error after P11 (the confirmation, the claim, the send and the audit record are the
next step).
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sqlite3
from dataclasses import dataclass
from typing import Any

from .. import args as a
from .. import errors, publish, publishtarget, publishtext, redact
from .. import retro as retro_module
from ..command import Command, Context
from ..config import CommandTarget, Target, config_paths, home_dir
from ..grammar import (
    GrammarError,
    parse_decision_id,
    parse_payload_sha256,
    parse_retro_prefix,
    parse_target_name,
)
from ..retroquery import resolve_retro, superseded_by
from ..retroview import load_retro
from ..sessionquery import read_store
from .retro_show import not_fit

_SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)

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


def target_unsafe(name: str) -> errors.CliError:
    return errors.CliError(
        "refused",
        "the publish target failed its safety check",
        details={"reason": "target_unsafe", "field": f"publish.targets.{name}"},
        hint="Run session-audit validate; the program or directory must be owned by you or "
        "root and not writable by others (see the interface, Retro publish, Targets).",
    )


def target_reason(ctx: Context, target: Target) -> str | None:
    """P6 (and P17 of the sending step): the checks of the target's program or directory; the
    closed reason ``target_unsafe`` or None. Nothing is run or written."""
    home = home_dir(os.environ)
    if isinstance(target, CommandTarget):
        return publishtarget.check_command(ctx.gateway, target.argv, home)
    return publishtarget.check_directory(ctx.gateway, target.directory, refused(ctx), home)


def refused(ctx: Context) -> list[str]:
    """The directories a note may not be written in (state, config, transcript roots, ...)."""
    env = os.environ
    return publishtarget.refused_directories(
        env,
        home_dir(env),
        state_directory=ctx.state_path(),
        config_directory=os.path.dirname(config_paths(env, ctx.config).file),
        transcript_roots=ctx.settings.transcript_roots,
    )


def redactor(ctx: Context) -> redact.Redactor:
    """The redactor of Retro validation, check 8, with the masks of this process's environment
    (no warning: ``validate`` and ``retro run`` already report short or missing masks)."""
    masks = redact.build_masks(os.environ, ctx.settings.redaction.mask_env, lambda _message: None)
    return redact.Redactor(masks, ctx.settings.redaction.extra_token_prefixes)


@dataclass(frozen=True)
class Plan:
    """What P7 to P11 found: the retro, the payload built from it, the pair's decision."""

    retro_id: str
    key: str
    superseded_by: str | None
    built: publishtext.Built
    payload: bytes
    decision: publish.Decision


def read_retro(conn: sqlite3.Connection | None, prefix: str) -> tuple[dict[str, Any], str]:
    """P7 and P8: the stored retro of ``prefix`` (as ``retro show``: unknown or unfit is exit 10,
    ambiguous exit 21) and ``retros.digest_sha256`` of the same connection (NULL or not a SHA-256
    is exit 10); a retro that is not ``done`` is exit 20 ``not_publishable``."""
    try:
        retro_id = resolve_retro(conn, prefix)
    except GrammarError as exc:
        raise errors.from_grammar(exc) from None
    assert conn is not None
    found = load_retro(conn, retro_id)
    if found is None:
        raise not_fit(retro_id)
    if found["state"] != "done":
        raise errors.CliError(
            "refused",
            "only a done retro can be published",
            details={"reason": "not_publishable", "retro_id": retro_id},
            hint="Publish a retro whose state is done (session-audit retro list).",
        )
    row = conn.execute("SELECT digest_sha256 FROM retros WHERE id = ?", (retro_id,)).fetchone()
    digest = None if row is None else row[0]
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest) or found["finished_at"] is None:
        raise not_fit(retro_id)
    return found, digest


def build_plan(
    ctx: Context,
    args: argparse.Namespace,
    name: str,
    target: Target,
    conn: sqlite3.Connection | None,
) -> Plan:
    """P7 to P11, read only."""
    found, digest = read_retro(conn, args.retro_id)
    assert conn is not None
    # P9: the payload, and its size against the target's limit (nothing is cut).
    built = publishtext.build_payload(found, digest, target.include, redactor(ctx))
    payload = built.payload_json if isinstance(target, CommandTarget) else built.body_bytes
    if len(payload) > target.max_bytes:
        raise errors.CliError(
            "refused",
            "the payload is larger than the target allows",
            details={
                "reason": "payload_too_large",
                "retro_id": found["id"],
                "limit": target.max_bytes,
                "matched": len(payload),
            },
            hint="Raise max_bytes of the target or narrow its include list.",
        )
    # P10
    sha = hashlib.sha256(payload).hexdigest()
    if args.expect_payload is not None and args.expect_payload != sha:
        raise errors.CliError(
            "refused",
            "the payload differs from the one that was expected",
            details={"reason": "payload_changed", "retro_id": found["id"]},
            hint="Preview again with --dry-run and compare the payload_sha256.",
        )
    # P11
    day = retro_module.local_day(ctx)
    pair = publish.pair_state(conn, found["id"], name, day)
    decision = publish.decide(
        ctx.gateway, pair, again=args.again, per_day=ctx.settings.publish.per_day
    )
    return Plan(
        found["id"], found["key"], superseded_by(conn, found["id"]), built, payload, decision
    )


def refusal(plan: Plan, limit: int) -> errors.CliError | None:
    """The refusal of P11 for a real run (a dry run reports it as ``would_refuse``)."""
    kind, row = plan.decision.kind, plan.decision.row
    if kind in ("already_running", "previous_unknown"):
        assert row is not None
        message = {
            "already_running": "another publication of this retro to this target is in progress",
            "previous_unknown": "an earlier publication of this retro to this target has an "
            "unknown outcome",
        }[kind]
        return errors.CliError(
            "refused",
            message,
            details={"reason": kind, "publication_id": row.id, "retro_id": plan.retro_id},
            hint=None if kind == "already_running" else "Check the target, then pass --again.",
        )
    if kind == "publish_limit":
        return errors.CliError(
            "refused",
            "the daily publication limit is reached",
            details={
                "reason": "publish_limit",
                "retro_id": plan.retro_id,
                "limit": limit,
            },
            hint="Raise publish.per_day or try again tomorrow.",
        )
    return None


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
    name = choose_target(ctx, args)
    target = ctx.settings.publish.targets[name]
    # P4: unattended publishing needs the opt-in (a dry run publishes nothing: exempt).
    if ctx.yes and not ctx.dry_run and not ctx.settings.publish.allow_yes:
        raise unattended_disabled()
    # P5: without --yes a human must be able to answer: a terminal on stdin and on stderr.
    if not ctx.yes and not ctx.dry_run and not (ctx.stdin_is_tty and ctx.stderr_is_tty):
        raise confirmation_required()
    # P6
    if target_reason(ctx, target) is not None:
        raise target_unsafe(name)
    # P7 to P11, one consistent read of the store.
    plan = read_store(ctx, lambda conn: build_plan(ctx, args, name, target, conn))
    sha = hashlib.sha256(plan.payload).hexdigest()
    warnings = ["retro_superseded"] if plan.superseded_by is not None else []
    if plan.superseded_by is not None:
        ctx.note(f"retro {plan.retro_id} is superseded by {plan.superseded_by}")
    already = plan.decision.kind == "already"
    if already and plan.decision.row is not None and plan.decision.row.payload_sha256 != sha:
        ctx.note("the stored publication has a different payload hash than the current one")
    # P12
    if ctx.dry_run:
        return dry_run(ctx, name, target, plan, sha, warnings)
    if already:
        return print_already(ctx, plan, name, target, sha, warnings)
    refused_run = refusal(plan, ctx.settings.publish.per_day)
    if refused_run is not None:
        raise refused_run
    # todo(#42): P13 to P19 (the confirmation, the claim, the hooks, the audit record, the send):
    # the later steps of the implementation split in design.md, Retro publish.
    raise a.not_implemented()


def document(
    ctx: Context,
    name: str,
    target: Target,
    plan: Plan,
    sha: str,
    warnings: list[str],
    *,
    dry: bool,
) -> dict[str, Any]:
    """The ``--json`` document of ``schemas/cli/retro-publish.json``."""
    decision = plan.decision
    already = decision.kind == "already"
    row = decision.row if already else None
    result: dict[str, Any] = {
        "dry_run": dry,
        "already": already,
        "retro": {
            "id": plan.retro_id,
            "key": plan.key,
            "superseded": plan.superseded_by is not None,
        },
        "payload_sha256": sha,
        "payload_bytes": len(plan.payload),
        "pipeline": dict(plan.built.counts),
        "publication": publish.publication_document(
            row,
            retro_id=plan.retro_id,
            target=name,
            target_type=target.type,
            include=plan.built.include,
            payload_sha256=sha,
            payload_bytes=len(plan.payload),
            actor=ctx.actor,
            confirmed="yes" if ctx.yes else "prompt",
            again_of=decision.again_of,
        ),
        "would_refuse": decision.kind
        if dry and decision.kind in ("already_running", "previous_unknown", "publish_limit")
        else None,
        "warnings": warnings,
    }
    if dry:
        result["payload"] = plan.payload.decode("utf-8")
        result["publish_remaining"] = decision.remaining
    return result


def header_lines(ctx: Context, name: str, target: Target, plan: Plan, sha: str) -> list[str]:
    """The lines of the confirmation text above the body (each is sanitized when written)."""
    built = plan.built
    where = (
        f"program: {target.argv[0]}"
        if isinstance(target, CommandTarget)
        else f"directory: {target.directory}"
    )
    parts = []
    for part in built.include:
        count = {"findings": built.findings, "candidates": built.candidates}.get(part)
        parts.append(part if count is None else f"{part} ({count})")
    steps = " ".join(f"{k}={v}" for k, v in built.counts.items())
    lines = [
        f"retro: {plan.retro_id}",
        f"target: {name} ({target.type})",
        where,
        f"payload: {len(plan.payload)} bytes, sha256 {sha}",
        "include: " + ", ".join(parts),
        f"pipeline: {steps}",
    ]
    if plan.superseded_by is not None:
        lines.append(f"retro {plan.retro_id} is superseded by {plan.superseded_by}")
    return lines


def not_displayable() -> errors.CliError:
    return errors.CliError(
        "internal",
        "the payload body holds a character that cannot be shown safely; nothing was sent",
    )


def dry_run(
    ctx: Context, name: str, target: Target, plan: Plan, sha: str, warnings: list[str]
) -> int:
    """P12: the plan, printed; nothing is stored, no hook runs, no program starts."""
    lines = plan.built.body.split("\n")[:-1]
    if not ctx.json and not all(publishtext.display_safe(line) for line in lines):
        raise not_displayable()
    doc = document(ctx, name, target, plan, sha, warnings, dry=True)
    if ctx.json:
        ctx.emit_json(doc)
        return 0
    if ctx.quiet:
        return 0
    decision = plan.decision
    ctx.say("dry run: nothing was stored, sent or run")
    for line in header_lines(ctx, name, target, plan, sha):
        ctx.say(line)
    if decision.kind == "already" and decision.row is not None:
        ctx.say(f"already published: {decision.row.id} (pass --again to publish it again)")
    elif doc["would_refuse"] is not None:
        ctx.say(f"a real run would refuse: {doc['would_refuse']}")
    ctx.say(f"publications left today: {decision.remaining}")
    ctx.say(f"confirmed: {doc['publication']['confirmed']}")
    ctx.say("--- payload body (exact text) ---")
    for line in lines:
        ctx.say_raw(line)
    ctx.say("--- end ---")
    return 0


def print_already(
    ctx: Context, plan: Plan, name: str, target: Target, sha: str, warnings: list[str]
) -> int:
    """P11, a real run: the pair is already published and ``--again`` was not given."""
    row = plan.decision.row
    assert row is not None
    if ctx.json:
        ctx.emit_json(document(ctx, name, target, plan, sha, warnings, dry=False))
        return 0
    if not ctx.quiet:
        ctx.say(
            f"{plan.retro_id} was already published to {name} (publication {row.id}); "
            "pass --again to publish it again"
        )
    return 0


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
