"""``sessions``: list stored sessions (interface, Commands, ``sessions``).

Flow: the arguments become a ``readdocs.SessionsRequest``; ``readdocs.sessions_document`` reads
the store (none yet: an empty list), keeping a bounded heap of the ``limit + 1`` best sessions by
the sort key, and builds the document (only for ``--json``).

Snapshots are read from ``harness_runs`` (written by ``ingest``, see ``harness``).
"""

from __future__ import annotations

import argparse
from typing import Any

from .. import args as a
from .. import derive
from ..command import Command, Context
from ..readdocs import ENTRYPOINTS, SORTS, Row, SessionsRequest, sessions_document
from ..sessionquery import build_filters, one_line, put


def add_arguments(parser: argparse.ArgumentParser) -> None:
    a.add_time_filters(parser)
    a.add_session_filters(parser)
    parser.add_argument("--entrypoint", choices=ENTRYPOINTS, help="interactive or headless")
    parser.add_argument("--model", metavar="M", help="an exact model name")
    parser.add_argument("--sort", choices=SORTS, default="start", help="the order of the rows")
    a.add_owner_filter(parser)
    a.add_limit(parser)


def check(ctx: Context, args: argparse.Namespace) -> None:
    a.check_filters(ctx, args)
    if args.model is not None:
        a.check_model(args.model, "--model")
    a.check_limit(args)


def run(ctx: Context, args: argparse.Namespace) -> int:
    request = SessionsRequest(build_filters(ctx, args), args.sort, args.limit)
    document, extras = sessions_document(ctx, request, want_document=ctx.json)
    if ctx.json:
        ctx.emit_json(document)
        return 0
    print_table(ctx, list(extras.rows), document["truncated"], document["store"])
    return 0


def print_table(ctx: Context, rows: list[Row], truncated: bool, store: dict[str, Any]) -> None:
    """One line per session; every stored text goes through ``one_line`` (the sanitizer, once)
    and the line is printed with ``put``."""
    for values, _snapshot in rows:
        started = values.to_json()["started_at"] or "-"
        tokens = values.tokens.total + values.subagent_tokens
        cost = derive.usd_json(values.cost.estimated)
        project = one_line(values.project or "-")
        put(
            ctx,
            f"{one_line(values.session_id)}  {started}  {tokens} tokens  ${cost:.2f}  {project}",
        )
    noun = "session" if len(rows) == 1 else "sessions"
    more = " (more matched; raise --limit)" if truncated else ""
    put(ctx, f"{len(rows)} {noun}{more}")
    put(ctx, f"last ingest: {store['last_ingest_at'] or 'never'}")


COMMANDS = (Command(("sessions",), "list stored sessions", add_arguments, check, run),)
