"""``retro list``: list stored retros (interface, Commands, ``retro list``).

Reads the store only (the read-only path of ``sessionquery.read_store``), never checks liveness
and prints no model text: a row is built from columns (``retroview.list_row``).
"""

from __future__ import annotations

import argparse

from .. import args as a
from .. import errors
from ..command import Command, Context
from ..grammar import GrammarError, parse_session_prefix, parse_when
from ..readdocs import RetroListRequest, retro_list_document
from ..retention import epoch_ms
from ..retroquery import ListFilters
from ..sessionquery import one_line, put


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--state", action="append", choices=a.RETRO_STATES, help="a retro state (repeatable)"
    )
    a.add_time_filters(parser, until=False)
    parser.add_argument("--key", metavar="K", help="a retro key")
    parser.add_argument("--skill", metavar="S", help="a plugin skill, plugin:skill")
    parser.add_argument("--session", metavar="ID", help="a session id or prefix")
    a.add_limit(parser)


def check(ctx: Context, args: argparse.Namespace) -> None:
    if args.since is not None:
        a.check_when(ctx, args.since, "--since")
    if args.key is not None:
        a.check_retro_key(args.key)
    if args.skill is not None:
        a.check_skill(args.skill)
    if args.session is not None:
        try:
            args.session = parse_session_prefix(args.session, field="--session")
        except GrammarError as exc:
            raise errors.from_grammar(exc) from None
    a.check_limit(args)


def run(ctx: Context, args: argparse.Namespace) -> int:
    since_ms = None
    if args.since is not None:
        since = parse_when(
            args.since, field="--since", now=ctx.gateway.now(), time_zone=ctx.settings.zone()
        )
        since_ms = epoch_ms(since)

    filters = ListFilters(
        states=tuple(dict.fromkeys(args.state or ())),
        since_ms=since_ms,
        key=args.key,
        skill=args.skill,
    )
    document, extras = retro_list_document(
        ctx, RetroListRequest(filters, args.limit, session=args.session)
    )
    rows, truncated = document["retros"], document["truncated"]
    if extras.unfit:
        ctx.note(f"session-audit: {extras.unfit} stored retro(s) did not fit and were not listed")
    if ctx.json:
        ctx.emit_json(document)
        return 0
    if ctx.quiet:
        return 0
    for row in rows:
        state = row["state"] if row["reason"] is None else f"{row['state']}/{row['reason']}"
        extra = " superseded" if row["superseded"] else ""
        put(
            ctx,
            f"{one_line(row['id'])} {one_line(state)} {one_line(row['created_at'])} "
            f"findings={row['findings']} candidates={row['candidates']} "
            f"key={one_line(row['key'][:12])}{extra}",
        )
    if not rows:
        ctx.say("no retros")
    if truncated:
        ctx.note("session-audit: more retros match; raise --limit")
    return 0


COMMANDS = (Command(("retro", "list"), "list stored retros", add_arguments, check, run),)
