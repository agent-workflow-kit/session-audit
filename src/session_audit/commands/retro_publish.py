"""``retro publish``: send the stored summary and findings of one ``done`` retro to a configured
target (interface, Retro publish, ``retro publish``; design.md D28). The tool's only external
action: off until ``publish.targets`` is configured.

Issue #42 is built in steps (the implementation split of design.md). ``check`` is P1 (flags and
their grammars), ``run`` is P2 (an unsafe or invalid config is refused by the CLI before ``run``; a
newer store is ``store_newer``), P3 (``publish_disabled``; an unknown or missing ``--target``), P4
(``unattended_disabled``), P5 (``confirmation_required``), P6 (the target checks), P7 to P11 (the
retro, its state, the payload, ``--expect-payload``, the pair and the daily limit, with dead
``sending`` rows resolved), P12 (``--dry-run``: print the plan, nothing stored or run) and, for
a real run, P13 (the confirmation of the exact bytes), P14 (the claim: the payload is rebuilt
inside ``BEGIN IMMEDIATE`` and sent only when its hash equals the confirmed one), P16 (the
``attempted`` audit record, synced), P17 (the target checks again, ``send_started_at``, the send)
and P18 (the final write and the outcome record), with the ``pre-publish`` hook (P15) and the
``post-publish`` hook (P19). From P14 on the signals are deferred (``interrupt.Signals.defer``): the
first one is acted on at the next safe point, so a send is never cut off and left unrecorded.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Any

from .. import args as a
from .. import derive, errors, hooks, lease, publish, publishtarget, publishtext, redact
from .. import retro as retro_module
from ..audit import AuditFailed, AuditWriter
from ..command import Command, Context, StdoutFailed
from ..config import CommandTarget, FileTarget, Target, config_paths, home_dir
from ..gateway import discard_stream
from ..grammar import (
    GrammarError,
    parse_decision_id,
    parse_payload_sha256,
    parse_retro_prefix,
    parse_target_name,
)
from ..interrupt import Interrupted, Signals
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
    pair: publish.Pair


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


def payload_changed(retro_id: str) -> errors.CliError:
    return errors.CliError(
        "refused",
        "the payload differs from the one that was expected",
        details={"reason": "payload_changed", "retro_id": retro_id},
        hint="Preview again with --dry-run and compare the payload_sha256.",
    )


def build(
    ctx: Context, conn: sqlite3.Connection | None, prefix: str, target: Target
) -> tuple[dict[str, Any], str, publishtext.Built, bytes]:
    """P7 to P9: the retro (exit 10, 20 ``not_publishable``), its payload and the payload's size
    against the target's limit (nothing is cut). Used for the preview and, again, inside the
    claim transaction."""
    found, digest = read_retro(conn, prefix)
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
    return found, digest, built, payload


def build_plan(
    ctx: Context,
    args: argparse.Namespace,
    name: str,
    target: Target,
    conn: sqlite3.Connection | None,
) -> Plan:
    """P7 to P11, read only."""
    found, digest, built, payload = build(ctx, conn, args.retro_id, target)
    assert conn is not None
    # P10
    sha = hashlib.sha256(payload).hexdigest()
    if args.expect_payload is not None and args.expect_payload != sha:
        raise payload_changed(found["id"])
    # P11
    day = retro_module.local_day(ctx)
    pair = publish.pair_state(conn, found["id"], name, day)
    decision = publish.decide(
        ctx.gateway, pair, again=args.again, per_day=ctx.settings.publish.per_day
    )
    return Plan(
        found["id"], found["key"], superseded_by(conn, found["id"]), built, payload, decision, pair
    )


def refusal(plan: Plan, limit: int) -> errors.CliError | None:
    """The refusal of P11 for a real run (a dry run reports it as ``would_refuse``)."""
    return refuse(plan.decision, plan.retro_id, limit)


def refuse(decision: publish.Decision, retro_id: str, limit: int) -> errors.CliError | None:
    kind, row = decision.kind, decision.row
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
            details={"reason": kind, "publication_id": row.id, "retro_id": retro_id},
            hint=None if kind == "already_running" else "Check the target, then pass --again.",
        )
    if kind == "publish_limit":
        return errors.CliError(
            "refused",
            "the daily publication limit is reached",
            details={
                "reason": "publish_limit",
                "retro_id": retro_id,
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
    resolutions: dict[str, publish.Resolution] = {}
    if not ctx.dry_run:
        plan, resolutions = assess(ctx, args, target, plan, plan.pair)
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
    ended = end_without_claim(ctx, name, target, plan, sha, warnings, resolutions)
    if ended is not None:
        return ended
    return send(ctx, args, name, target, plan, sha, warnings)


def assess(
    ctx: Context, args: argparse.Namespace, target: Target, plan: Plan, pair: publish.Pair
) -> tuple[Plan, dict[str, publish.Resolution]]:
    """P11 of a real run: what each dead ``sending`` row of ``pair`` becomes, and the pair's
    decision with those resolutions applied."""
    resolutions = resolve_dead(ctx, pair, target)
    settled = publish.settle(pair, resolutions, now_ms(ctx))
    decision = publish.decide(
        ctx.gateway, settled, again=args.again, per_day=ctx.settings.publish.per_day
    )
    return replace(plan, pair=pair, decision=decision), resolutions


def end_without_claim(
    ctx: Context,
    name: str,
    target: Target,
    plan: Plan,
    sha: str,
    warnings: list[str],
    resolutions: dict[str, publish.Resolution],
) -> int | None:
    """The runs that end at the decision of P11 (``already``, or a refusal), with no claim: the
    resolutions of the dead rows are committed first (compare-and-set) for ``already``,
    ``previous_unknown`` and ``publish_limit`` and their ``auto:recover`` records appended after
    that commit; ``already_running`` stores nothing. None when the run goes on to the claim."""
    kind = plan.decision.kind
    if kind in publish.PERSISTING and resolutions:
        store = ctx.store()
        moved = publish.persist_resolutions(
            store,
            retro_id=plan.retro_id,
            name=name,
            day=retro_module.local_day(ctx),
            resolutions=resolutions,
        )
        record_recoveries(ctx, store, moved, warnings)
    if kind == "already":
        return print_already(ctx, plan, name, target, sha, warnings)
    refused_run = refusal(plan, ctx.settings.publish.per_day)
    if refused_run is not None:
        raise refused_run
    return None


def now_ms(ctx: Context) -> int:
    return int(ctx.gateway.now().timestamp() * 1000)


def resolve_dead(ctx: Context, pair: publish.Pair, target: Target) -> dict[str, publish.Resolution]:
    """P11 of a real run (and again before the claim): what each dead ``sending`` row of the pair
    becomes (interface, Idempotency). Inspected here, outside the write lock; the claim, or the
    commit of an ending run, only moves the rows. A row
    that never began its send is ``canceled/runner_lost``; a command row that did is
    ``unknown/runner_lost``; a file row is looked at only when it was written for the target as
    configured now (its ``target_sha256`` equals the current one), by the exact note's size and
    SHA-256."""
    found: dict[str, publish.Resolution] = {}
    current = publish.target_sha256(target)
    for row in publish.dead_rows(ctx.gateway, pair):
        state: str
        reason: str | None = "runner_lost"
        state = "unknown"
        if row.send_started_at is None:
            state = "canceled"
        elif (
            row.target_type == "file"
            and row.target_sha256 == current
            and (isinstance(target, FileTarget))
        ):
            state, reason = inspect_note(ctx, target, row)
        found[row.id] = publish.Resolution(row, state, reason)
    return found


def inspect_note(
    ctx: Context, target: FileTarget, row: publish.Publication
) -> tuple[str, str | None]:
    """The state of a dead file row from its note; ``unknown`` when the directory cannot be
    opened safely (nothing is guessed)."""
    handle, reason = publishtarget.open_directory(
        ctx.gateway, target.directory, refused(ctx), home_dir(os.environ)
    )
    if handle is None or reason is not None:
        return "unknown", "runner_lost"
    try:
        state, why, unlinked = publishtarget.resolve_file(
            ctx.gateway, handle, row.retro_id, row.id, row.payload_sha256, row.payload_bytes
        )
    finally:
        handle.close()
    if not unlinked:
        ctx.note(f"warning: the stale temporary note of {row.id} could not be removed")
    return state, why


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


# --- P13 to P19: the confirmation, the claim, the audit record, the send ------------------------

FILE_SEND_SECONDS = 30.0  # the wall-clock bound of a file send (the lease is sized with it)
LEASE_MARGIN_SECONDS = 60.0  # a lease outlives the send timeout by this much
RENEW_BOUND_SECONDS = 600.0  # the renewal thread stops this long after the send timeout
SEND_MARGIN_SECONDS = 30.0  # P16: at least timeout + this much of the lease must be left
ANSWER = "yes"
POST_HOOK_BOUND_SECONDS = 30.0  # P19 after a signal: the post hook is ended this long after it
PRE_HOOK_MAX_SECONDS = 600.0  # the longest timeout config allows a hook entry


def cannot_show() -> errors.CliError:
    return errors.CliError(
        "internal",
        "the confirmation could not be shown; nothing was sent",
        hint="Standard error is closed or broken.",
    )


def confirm(ctx: Context, name: str, target: Target, plan: Plan, sha: str) -> None:
    """P13: show the exact bytes and the hash that are sent, then ask for the word ``yes``. Every
    line of the body is checked before anything is printed (one not safe to display is exit 1,
    nothing sent); the body lines are written raw, so the human reads what the hash covers.
    Anything but ``yes``, an empty line and the end of input is exit 2 ``confirmation_required``."""
    lines = plan.built.body.split("\n")[:-1]
    if not all(publishtext.display_safe(line) for line in lines):
        raise not_displayable()
    try:
        for line in header_lines(ctx, name, target, plan, sha):
            ctx.stderr_line(line)
        ctx.stderr_line("--- payload body (exact text) ---")
        for line in lines:
            ctx.stderr_raw(line)
        ctx.stderr_line("--- end ---")
    except (OSError, ValueError):
        raise cannot_show() from None
    answer = ctx.gateway.ask("This cannot be undone by session-audit. Type yes to publish: ")
    if not answer.isascii() or answer.strip().lower() != ANSWER:
        raise confirmation_required()


def actor_source(ctx: Context, args: argparse.Namespace) -> str:
    if getattr(args, "actor", None) is not None:
        return "flag"
    return "tty" if ctx.stdin_is_tty else "default"


def send_environment(
    target: CommandTarget, publication_id: str, retro_id: str, name: str, sha: str
) -> dict[str, str]:
    """The whole environment of the command: each ``env_allowlist`` name that is set here, and the
    four tool-validated ``SESSION_AUDIT_*`` values (ids, a target name and a hex hash)."""
    env = {n: os.environ[n] for n in target.env_allowlist if n in os.environ}
    env.update(
        SESSION_AUDIT_PUBLICATION_ID=publication_id,
        SESSION_AUDIT_RETRO_ID=retro_id,
        SESSION_AUDIT_TARGET=name,
        SESSION_AUDIT_PAYLOAD_SHA256=sha,
    )
    return env


def audit_incomplete(ctx: Context, warnings: list[str]) -> None:
    """The warning ``audit_incomplete``: in ``warnings`` and on stderr whatever ``--quiet`` says
    (a missing record of a publication is never silent)."""
    if "audit_incomplete" not in warnings:
        warnings.append("audit_incomplete")
    ctx.stderr_line("warning: a record of audit.jsonl could not be written (audit_incomplete)")


def record_recoveries(
    ctx: Context, store: Any, resolved: Sequence[publish.Resolution], warnings: list[str]
) -> None:
    """The ``auto:recover`` outcome records of the rows a committed transaction resolved (always
    appended, also for a row whose ``attempted`` record never existed); after that commit."""
    writer = AuditWriter(ctx.gateway, store.directory)
    for resolution in resolved:
        row = resolution.row
        result, reason = resolution.audit_outcome()
        failure = writer.outcome(
            {
                "attempt_id": row.id,
                "actor": "auto:recover",
                "actor_source": None,
                "stdin_tty": None,
                "decision_id": [],
                "target": {"name": row.target, "type": row.target_type},
                "action": "retro_publish",
                "inputs": publish.recovery_inputs(row),
            },
            result,
            reason,
        )
        if failure is not None:
            audit_incomplete(ctx, warnings)


def failure_error(state: str, reason: str | None, publication_id: str) -> errors.CliError:
    """Exit 12 for a ``failed`` or ``unknown`` send (the target definitely received nothing, or may
    have received the payload)."""
    unknown = state == "unknown"
    return errors.CliError(
        "failed",
        "the target may have received the payload" if unknown else "the target did not get it",
        details={
            "reason": "publish_unknown" if unknown else "publish_failed",
            "retryable": not unknown and reason != "link_unsupported",
            "publication_id": publication_id,
        },
        hint=(f"outcome: {state}/{reason}. "
              + ("Check the target, then pass --again." if unknown else "")),
    )  # fmt: skip


FINISH_ATTEMPTS = 3  # P18: the compare-and-set is tried this often when the store is busy
FINISH_RETRY_SECONDS = 0.5
FINISH_BUSY_MS = 1000  # each try waits this long for the write lock (the payload is already sent)


def write_final(ctx: Context, held: lease.Lease, sent: publishtarget.SendResult) -> bool | None:
    """P18: the final write by compare-and-set. True when written; False when the row is no longer
    this holder's; None when the store could not be written (``CliError`` ``store_unwritable``) in
    ``FINISH_ATTEMPTS`` short tries: the row stays ``sending``."""
    for attempt in range(FINISH_ATTEMPTS):
        try:
            with publish._busy(held.store.conn, FINISH_BUSY_MS):
                return publish.finish(held, sent.state, sent.reason, sent.ref)
        except errors.CliError:
            if attempt + 1 < FINISH_ATTEMPTS:
                ctx.gateway.sleep(FINISH_RETRY_SECONDS)
    return None


def note_unsure(target: FileTarget, retro_id: str, publication_id: str) -> str:
    """The stderr line naming the note of a file send whose row could not be finished (the note is
    the evidence: its path is in no record, the row or the audit log)."""
    return (
        f"error: the note {target.directory}/{retro_id}-{publication_id}.md may have been "
        "written, but its publication row could not be updated"
    )


def canceled_error(reason: str, name: str, publication_id: str) -> errors.CliError:
    """The error of a row that ended ``canceled`` (nothing was sent), by its reason."""
    if reason == "audit_failed":
        return errors.CliError(
            "failed",
            "the audit record could not be written; nothing was sent",
            details={"reason": "store_unwritable", "retryable": True,
                     "publication_id": publication_id},
            hint="Check the state directory (audit.jsonl).",
        )  # fmt: skip
    if reason == "target_unsafe":
        return errors.CliError(
            "refused",
            "the publish target failed its safety check",
            details={"reason": "target_unsafe", "field": f"publish.targets.{name}",
                     "publication_id": publication_id},
            hint="Run session-audit validate.",
        )  # fmt: skip
    return errors.CliError(
        "failed",
        "the publication lost its lease; nothing was sent",
        details={"reason": "publish_failed", "retryable": True, "publication_id": publication_id},
    )


def send(
    ctx: Context,
    args: argparse.Namespace,
    name: str,
    target: Target,
    plan: Plan,
    sha: str,
    warnings: list[str],
) -> int:
    """P13 to P19 of a real run."""
    # P13
    if not ctx.yes:
        confirm(ctx, name, target, plan, sha)
    confirmed = "yes" if ctx.yes else "prompt"
    # Before the claim, outside the lock: the dead rows are inspected again (a holder whose lease
    # ran out may have linked its note while the human read the confirmation). A decision that is
    # no longer "go on" ends the run through the normal decision path; never a send on it.
    fresh = read_store(
        ctx,
        lambda conn: publish.pair_state(conn, plan.retro_id, name, retro_module.local_day(ctx)),
    )
    plan, resolutions = assess(ctx, args, target, plan, fresh)
    ended = end_without_claim(ctx, name, target, plan, sha, warnings, resolutions)
    if ended is not None:
        return ended
    # P14
    limit = ctx.settings.publish.per_day

    def rebuild(conn: sqlite3.Connection) -> publish.Basis:
        found, digest, built, payload = build(ctx, conn, plan.retro_id, target)
        again = hashlib.sha256(payload).hexdigest()
        if again != sha:
            raise payload_changed(found["id"])
        return publish.Basis(found["id"], found["key"], digest, payload, again, built.include)

    def refusing(decision: publish.Decision, retro_id: str) -> errors.CliError:
        return refuse(decision, retro_id, limit) or errors.CliError(
            "internal", "an unhandled publication decision"
        )

    timeout = (
        target.timeout.total_seconds() if isinstance(target, CommandTarget) else FILE_SEND_SECONDS
    )
    store = ctx.store()
    # The renewal outlives the send by its bound and by every pre-publish hook's timeout.
    hook_seconds = sum(
        min(entry.timeout.total_seconds(), PRE_HOOK_MAX_SECONDS)
        for entry in ctx.settings.hooks.pre_publish
    )
    signals = ctx.interrupts or Signals()
    # From P14 on a signal is only recorded; the run acts on it at its next safe point (Signals).
    with signals.defer(), signals.ignoring_stop():
        try:
            claimed = publish.claim(
                store,
                rebuild=rebuild,
                refuse=refusing,
                name=name,
                target_type=target.type,
                target_hash=publish.target_sha256(target),
                actor=ctx.actor or "auto:unknown",
                confirmed=confirmed,
                again=args.again,
                per_day=limit,
                day=retro_module.local_day(ctx),
                resolutions=resolutions,
                ttl=max(lease.LEASE_SECONDS, timeout + LEASE_MARGIN_SECONDS),
                renew_every=lease.RENEW_SECONDS,
                renew_until=ctx.gateway.monotonic() + timeout + RENEW_BOUND_SECONDS + hook_seconds,
            )
        except publish.AlreadyPublished as done:
            record_recoveries(ctx, store, done.resolved, warnings)
            meanwhile = replace(
                plan,
                decision=publish.Decision("already", done.row, None, plan.decision.remaining),
            )
            signals.raise_if_pending()
            return print_already(ctx, meanwhile, name, target, sha, warnings)
        except publish.ClaimRefused as refused_claim:
            record_recoveries(ctx, store, refused_claim.resolved, warnings)
            signals.raise_if_pending()
            raise refused_claim.error from None
        record_recoveries(ctx, store, claimed.resolved, warnings)
        writer = AuditWriter(ctx.gateway, store.directory)
        with claimed.lease:
            return send_claimed(
                ctx, args, name, target, plan, sha, warnings, claimed, writer, timeout, signals
            )


def hook_fields(
    ctx: Context,
    args: argparse.Namespace,
    plan: Plan,
    sha: str,
    claimed: publish.Claimed,
    name: str,
    target: Target,
) -> dict[str, Any]:
    """The fields both publish hooks share (ids, counts, enums and hashes; no payload text)."""
    return {
        "publication_id": claimed.id,
        "retro_id": plan.retro_id,
        "key": plan.key,
        "target": name,
        "target_type": target.type,
        "include": list(plan.built.include),
        "payload_sha256": sha,
        "payload_bytes": len(claimed.basis.payload),
        "findings": plan.built.findings,
        "candidates": plan.built.candidates,
        "again_of": claimed.again_of,
        "actor": ctx.actor or "auto:unknown",
        "confirmed": "yes" if ctx.yes else "prompt",
        "pipeline": dict(plan.built.counts),
    }


def vetoed_error(publication_id: str) -> errors.CliError:
    return errors.CliError(
        "vetoed",
        "a pre-publish hook vetoed the publication",
        details={"reason": "hook_vetoed", "hook": hooks.PRE_PUBLISH,
                 "publication_id": publication_id},
    )  # fmt: skip


def escalated_error(publication_id: str) -> errors.CliError:
    return errors.CliError(
        "needs_human",
        "a pre-publish hook asked for a human decision",
        details={"reason": "hook_escalated", "hook": hooks.PRE_PUBLISH,
                 "publication_id": publication_id},
        hint="Nothing was sent. Decide, then run the command again.",
    )  # fmt: skip


def send_claimed(
    ctx: Context,
    args: argparse.Namespace,
    name: str,
    target: Target,
    plan: Plan,
    sha: str,
    warnings: list[str],
    claimed: publish.Claimed,
    writer: AuditWriter,
    timeout: float,
    signals: Signals,
) -> int:
    """P15 to P19 of a claimed row. Signals are deferred here (``send`` entered the mode): each one
    is acted on at a safe point (see the interface, Signals): before the send starts the row ends
    ``canceled/interrupted`` and nothing is sent; a command send is ended by the event of
    ``Signals.watch`` and ends ``unknown/interrupted``; a file send completes; after the send the
    final write, the outcome record and the post hook run as usual and the exit is by the signal.
    A second signal raises ``Interrupted`` and leaves the row ``sending`` (the next run of the
    pair resolves it)."""
    held, pid = claimed.lease, claimed.id
    shared = hook_fields(ctx, args, plan, sha, claimed, name, target)
    fields: dict[str, Any] = {
        "attempt_id": pid,
        "actor": ctx.actor or "auto:unknown",
        "actor_source": actor_source(ctx, args),
        "stdin_tty": ctx.stdin_is_tty,
        "decision_id": list(args.decision_id or []),
        "target": {"name": name, "type": target.type},
        "action": "retro_publish",
        "inputs": {
            "retro_id": plan.retro_id,
            "key": plan.key,
            "digest_sha256": claimed.basis.digest_sha256,
            "payload_sha256": sha,
            "payload_bytes": len(claimed.basis.payload),
            "payload_format": 1,
            "include": list(plan.built.include),
            "confirmed": "yes" if ctx.yes else "prompt",
            "expect_payload": args.expect_payload is not None,
            "again_of": claimed.again_of,
            "target_sha256": publish.target_sha256(target),
            "pipeline": dict(plan.built.counts),
        },
    }
    attempted = False
    posted = False

    def post(state: str, reason: str | None) -> None:
        """P19: once per row that reached a final state, after its final write; best effort."""
        nonlocal posted
        if posted:
            return
        posted = True
        payload = hooks.post_publish_payload(ctx.gateway, state=state, reason=reason, **shared)
        # a signal ends a running hook 30 s after it, never earlier than it began
        outcome = hooks.run_hooks(
            ctx.gateway,
            ctx.settings.hooks,
            payload,
            cancel=signals.bound(POST_HOOK_BOUND_SECONDS),
        )
        for line in hooks.warning_text(outcome, hooks.POST_PUBLISH):
            ctx.note(f"session-audit: {line}")

    def cancel(reason: str) -> BaseException:
        """End the row ``canceled`` (nothing was sent) and return what the run raises: the exit by
        the signal for ``interrupted``, else the reason's error."""
        if publish.finish(held, "canceled", reason, None):
            if attempted:
                writer.outcome(fields, "failed", reason)  # a failure here changes nothing more
            post("canceled", reason)
        if reason == "interrupted":
            return Interrupted(signals.first or 0)
        if reason == "hook_vetoed":
            return vetoed_error(pid)
        if reason == "hook_escalated":
            return escalated_error(pid)
        return canceled_error(reason, name, pid)

    # a signal during the claim: the row exists, nothing else does
    if signals.pending:
        raise cancel("interrupted")
    # P15: the pre-publish hook; a signal ends its group and one already pending starts none
    pre = hooks.pre_publish_payload(ctx.gateway, **shared)
    with signals.watch(preset=True) as stop_hook:
        decided = hooks.run_hooks(
            ctx.gateway,
            ctx.settings.hooks,
            pre,
            flag_decision_ids=tuple(args.decision_id or ()),
            cancel=stop_hook,
        )
    for line in hooks.warning_text(decided, hooks.PRE_PUBLISH):
        ctx.note(f"session-audit: {line}")
    if signals.pending:  # a signal wins over what the ended hook looks like
        raise cancel("interrupted")
    fields["decision_id"] = list(decided.decision_ids)
    if decided.decision is hooks.Decision.VETO:
        raise cancel("hook_vetoed")
    if decided.decision is hooks.Decision.ESCALATE:
        raise cancel("hook_escalated")
    # P16: the attempted record, synced before anything is sent; then the lease for the send.
    try:
        writer.attempted(fields)
    except AuditFailed:
        # The line may have been written before the sync failed: close the pair with a failed
        # outcome (a failure of that changes nothing more).
        attempted = True
        raise cancel("audit_failed") from None
    attempted = True
    if not publish.renew_for_send(held, timeout + SEND_MARGIN_SECONDS):
        raise cancel("lease_lost")
    if signals.pending:
        raise cancel("interrupted")
    # P17: the checks again, then the send starts (one compare-and-set, nothing in between).
    handle = None
    if isinstance(target, FileTarget):
        handle, reason = publishtarget.open_directory(
            ctx.gateway, target.directory, refused(ctx), home_dir(os.environ)
        )
        if handle is None:
            raise cancel(reason or "target_unsafe")
    elif target_reason(ctx, target) is not None:
        raise cancel("target_unsafe")
    try:
        # A signal after this check is acted on after the send starts: the event ends a command
        # (``unknown/interrupted``, or not spawned at all when it is set before the spawn), a file
        # write completes. ``send_started_at`` is set only when nothing is pending.
        with signals.watch() as stop_send:
            if signals.pending:
                raise cancel("interrupted")
            if not publish.start_send(held):
                raise cancel("lease_lost")
            try:
                if isinstance(target, CommandTarget):
                    sent = publishtarget.send_command(
                        ctx.gateway,
                        target.argv,
                        timeout=timeout,
                        payload=claimed.basis.payload,
                        env=send_environment(target, pid, plan.retro_id, name, sha),
                        cancel=stop_send,
                    )
                else:
                    assert handle is not None
                    sent = publishtarget.send_file(
                        ctx.gateway, handle, plan.retro_id, pid, claimed.basis.payload
                    )
            except Interrupted:
                # A second signal: the group was ended and a half-written note removed on the way
                # out; the row stays ``sending`` and its lease expires (the next run resolves it).
                if isinstance(target, FileTarget):
                    ctx.stderr_line(note_unsure(target, plan.retro_id, pid))
                raise
    finally:
        if handle is not None:
            handle.close()
    # P18
    for text in sent.notes:
        ctx.note(f"note: {text}")
    if ctx.verbose and sent.stderr:
        ctx.stderr_line("command stderr (untrusted):")
        for line in sent.stderr.splitlines():
            ctx.stderr_line(line)
    written = write_final(ctx, held, sent)
    if written is not True:
        # The send happened but the row could not be finished: unknown, never a retryable failure.
        if isinstance(target, FileTarget) and sent.state != "failed":
            ctx.stderr_line(note_unsure(target, plan.retro_id, pid))
        if written is None and writer.outcome(fields, "unknown", "runner_lost") is not None:
            audit_incomplete(ctx, warnings)
        signals.raise_if_pending()
        return report_final(ctx, failure_error("unknown", "runner_lost", pid))
    # The row is final: the outcome record and the post hook run to completion even when a second
    # signal arrives meanwhile (it is re-raised afterwards, so the exit is by the signal).
    second: Interrupted | None = None
    result = {"published": "ok", "failed": "failed", "unknown": "unknown"}[sent.state]

    def record_outcome() -> None:
        if writer.outcome(fields, result, sent.reason, once=True) is not None:
            audit_incomplete(ctx, warnings)

    def finish() -> None:
        record_outcome()
        for token in sent.warnings:
            if token == "publish_ref_ignored" and not ctx.json:
                ctx.note("warning: the command's output named no usable ref (publish_ref_ignored)")

    try:
        finish()
    except Interrupted as exc:
        second = exc
        # ``outcome`` is idempotent per writer: a retry never appends a second record
        try:
            record_outcome()
        except Interrupted:
            pass
    warnings.extend(sent.warnings)
    # P19, whatever the outcome; then the exit: by the signal when one came (no envelope), else the
    # result. After P18 the outcome stands: a failed write to stdout changes neither state nor exit.
    try:
        post(sent.state, sent.reason)
    except Interrupted as exc:  # the hook ran (or was ended) once: it is never run again
        second = second or exc
    if second is not None:
        raise second
    signals.raise_if_pending()
    if sent.state != "published":
        return report_final(ctx, failure_error(sent.state, sent.reason, pid))
    try:
        print_result(ctx, name, target, plan, sha, warnings, claimed, sent)
    except StdoutFailed:
        discard_stream(ctx.out.stream())  # else the exit flush of the interpreter fails (120)
    return 0


def report_final(ctx: Context, error: errors.CliError) -> int:
    """The error of a run whose row is already final, printed like ``cli`` prints one, except that
    a standard output that cannot be written is discarded and the error's own exit code stays
    (the outcome stands; ``cli`` would turn it into 1)."""
    for line in errors.stderr_lines(error, prog="session-audit"):
        ctx.stderr_line(line)
    if ctx.json:
        try:
            ctx.emit_json(error.envelope())
        except StdoutFailed:
            discard_stream(ctx.out.stream())
    return error.exit_code


def print_result(
    ctx: Context,
    name: str,
    target: Target,
    plan: Plan,
    sha: str,
    warnings: list[str],
    claimed: publish.Claimed,
    sent: publishtarget.SendResult,
) -> None:
    done = replace(
        plan, decision=publish.Decision(None, None, claimed.again_of, plan.decision.remaining)
    )
    if ctx.json:
        doc = document(ctx, name, target, done, sha, warnings, dry=False)
        doc["publication"].update(
            id=claimed.id,
            state=sent.state,
            reason=sent.reason,
            ref=sent.ref,
            created_at=derive.format_ms(claimed.created_at),
            finished_at=derive.format_ms(now_ms(ctx)),
        )
        ctx.emit_json(doc)
        return
    if ctx.quiet:
        return
    ctx.say(
        f"published {plan.retro_id} to {name} (publication {claimed.id}, "
        f"{len(claimed.basis.payload)} bytes, sha256 {sha[:12]})"
    )
    if sent.ref is not None:
        ctx.say(f"ref: {sent.ref}")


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
