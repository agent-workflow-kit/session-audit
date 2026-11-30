"""``usage``: deterministic analytics over counted events (interface, Commands, ``usage``).

Flow: the arguments become a ``readdocs.UsageRequest`` (the Session filters without time bounds:
``--since`` and ``--until`` narrow events here); ``readdocs.usage_document`` runs the query.
"""

from __future__ import annotations

import argparse
from typing import Any

from .. import args as a
from .. import errors
from ..command import Command, Context
from ..grammar import GrammarError, parse_time_zone, parse_when
from ..readdocs import DIMENSIONS, UsageRequest, parse_dimensions, usage_document
from ..sessionquery import build_filters, one_line, put


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--by", metavar="DIM[,DIM]", required=True, help="one or two dimensions")
    a.add_time_filters(parser)
    a.add_session_filters(parser)
    parser.add_argument(
        "--entrypoint", choices=("interactive", "headless"), help="interactive or headless"
    )
    parser.add_argument("--model", metavar="M", help="an exact model name")
    parser.add_argument("--tz", metavar="ZONE", help="a time zone for day, week and month")
    a.add_owner_filter(parser)
    a.add_limit(parser)


def check(ctx: Context, args: argparse.Namespace) -> None:
    args.by = parse_dimensions(args.by)
    a.check_filters(ctx, args)
    if args.model is not None:
        a.check_model(args.model, "--model")
    if args.tz is not None:
        try:
            parse_time_zone(args.tz, field="--tz")
        except GrammarError as exc:
            raise errors.from_grammar(exc) from None
    a.check_limit(args)


def run(ctx: Context, args: argparse.Namespace) -> int:
    filters = build_filters(ctx, args)
    zone = ctx.settings.zone()
    if args.tz is not None:
        try:
            zone = parse_time_zone(args.tz, field="--tz")
        except GrammarError as exc:
            raise errors.from_grammar(exc) from None
    now = ctx.gateway.now()

    def when(name: str):  # noqa: ANN202
        value = getattr(args, name)
        if value is None:
            return None
        return parse_when(value, field=f"--{name}", now=now, time_zone=ctx.settings.zone())

    request = UsageRequest(tuple(args.by), filters, zone, when("since"), when("until"), args.limit)
    document, _extras = usage_document(ctx, request)
    if document["window_rounded"]:
        ctx.note(
            "note: rolled-up totals were windowed by 15-minute slot at a --since/--until bound"
        )
    if ctx.json:
        ctx.emit_json(document)
        return 0
    print_table(ctx, document)
    return 0


def _money(cost: object) -> str:
    if not isinstance(cost, dict):
        return "-"
    reported = cost["reported_usd"]
    shown = "-" if reported is None else f"${reported:.2f}"
    unpriced = cost["unknown_tokens"]
    note = f" +{unpriced} unpriced" if unpriced else ""
    return f"est ${cost['estimated_usd']:.2f} reported {shown}{note}"


def _count(n: object, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _line(label: str, row: dict[str, object]) -> str:
    tokens = row["tokens"]
    total = "-" if not isinstance(tokens, dict) else str(sum(tokens.values()))
    return (
        f"{label}  {_count(row['sessions'], 'session')}  {total} tokens  {_money(row['cost'])}  "
        f"calls {row['tool_calls']} errors {row['tool_errors']} denials {row['denials']}"
    )


def print_table(ctx: Context, document: dict[str, Any]) -> None:
    """One line per row; every key part is untrusted and goes through ``one_line`` once."""
    put(ctx, "by " + ", ".join(one_line(d) for d in document["by"]))
    for row in document["rows"]:
        keys = row["key"]
        assert isinstance(keys, list)
        label = " / ".join("(none)" if k is None else one_line(k) for k in keys)
        put(ctx, _line(label, row))
    more = " (more matched; raise --limit)" if document["truncated"] else ""
    put(ctx, f"{_count(len(document['rows']), 'row')}{more}")
    put(ctx, _line("total", document["totals"]))
    put(ctx, f"last ingest: {document['store']['last_ingest_at'] or 'never'}")


__all__ = ["COMMANDS", "DIMENSIONS", "parse_dimensions", "print_table"]

COMMANDS = (Command(("usage",), "usage analytics over counted events", add_arguments, check, run),)
