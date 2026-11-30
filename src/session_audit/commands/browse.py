"""``browse``: the read-only terminal browser (interface, ``browse`` and TUI; design.md, D29).

The checks run in a fixed order, and nothing of the store is read before them:

1. ``check`` (before the config is loaded): ``--json`` (exit 2, ``details.field``), the ``tui``
   extra (``find_spec``; exit 2 ``tui_missing``), standard input and error being terminals (exit 2
   ``no_terminal``), ``TERM`` and the encoding of standard error (exit 2 ``terminal_unsupported``).
2. ``cli._dispatch`` checks the config.
3. ``run``: every ``TEXTUAL*`` variable and the exact names ``COLUMNS`` and ``LINES`` (they would
   override the real terminal size) are dropped from the environment, THEN ``tui.app`` is
   imported (it is the one module that imports the toolkit; a failing import is ``tui_missing``),
   the installed toolkit is checked for the three private attributes the app relies on (exit 1,
   ``internal error (incompatible textual)``), the first view is read once (exit 12 and 20 as for
   the read commands; ``--focus`` resolves and reads in that one read: exit 10 and 21), the app is
   built and run with the signals in deferred mode (a second signal is ignored, never raised into
   the toolkit's event loop). A malformed ``--focus`` is checked with the flags in ``check``.
"""

from __future__ import annotations

import argparse
import contextlib
import sys
from importlib.util import find_spec

from .. import args as a
from .. import errors
from ..browsemodel import Model
from ..command import Command, Context
from ..gateway import discard_stream
from ..grammar import GrammarError, parse_time_zone

EXTRA_HINT = (
    "Install the extra: uv tool install "
    "'session-audit[tui] @ git+https://github.com/agent-workflow-kit/session-audit'"
)
PACKAGE = "textual"
ENV_PREFIX = "TEXTUAL"
# The toolkit's Linux driver reads the size of the terminal through ``shutil.get_terminal_size``,
# where an exported ``COLUMNS`` or ``LINES`` wins over the real size.
ENV_SIZE = ("COLUMNS", "LINES")


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--focus", metavar="ID", help="open on one retro (ra-...) or one session (a prefix of 8+)"
    )
    parser.add_argument("--tz", metavar="ZONE", help="a time zone for day, week and month")
    a.add_owner_filter(parser)


def _tui_missing() -> errors.CliError:
    return errors.usage("browse needs the tui extra", reason="tui_missing", hint=EXTRA_HINT)


def check(ctx: Context, args: argparse.Namespace) -> None:
    if ctx.json:
        raise errors.usage(
            "browse has no JSON form",
            field="--json",
            hint="Use the read commands (usage, sessions, show, retro list, retro show).",
        )
    if args.tz is not None:
        try:
            parse_time_zone(args.tz, field="--tz")
        except GrammarError as exc:
            raise errors.from_grammar(exc) from None
    if args.focus is not None:
        Model.parse_focus(args.focus)  # a malformed value is exit 2 with the flag named
    if find_spec(PACKAGE) is None:
        raise _tui_missing()
    if not (ctx.stdin_is_tty and ctx.stderr_is_tty):
        raise errors.usage(
            "browse needs a terminal on standard input and standard error",
            reason="no_terminal",
            hint="Run it in a terminal; standard output may be redirected.",
        )
    terminal = ctx.gateway.terminal()
    if terminal.term in (None, "", "dumb"):
        raise errors.usage(
            "the terminal is not supported: TERM is unset or dumb",
            reason="terminal_unsupported",
            hint="Set TERM to the terminal's type, such as xterm-256color.",
        )
    encoding = (terminal.encoding or "").lower().replace("_", "-")
    if encoding not in ("utf-8", "utf8"):
        raise errors.usage(
            "the terminal is not supported: standard error is not UTF-8",
            reason="terminal_unsupported",
            hint="Use a UTF-8 locale, such as LANG=C.UTF-8.",
        )


def run(ctx: Context, args: argparse.Namespace) -> int:
    gateway = ctx.gateway
    gateway.drop_env_prefix(ENV_PREFIX)  # before the first import of the toolkit
    gateway.drop_env_names(ENV_SIZE)
    try:
        from ..tui.app import BrowseApp, compatible
    except ImportError:  # find_spec found it, but the install is broken or partial
        raise _tui_missing() from None
    if not compatible():
        ctx.stderr_line("internal error (incompatible textual)")
        return 1
    zone = None
    if args.tz is not None:
        try:
            zone = parse_time_zone(args.tz, field="--tz")
        except GrammarError as exc:
            raise errors.from_grammar(exc) from None
    self_improve = bool(args.include_self_improve)
    if args.focus is not None:
        # resolved and read in one read transaction; unknown is exit 10, ambiguous exit 21
        model = Model.focused(ctx, args.focus, zone=zone, include_self_improve=self_improve)
    else:
        model = Model(ctx, zone=zone, include_self_improve=self_improve)
        ticket = model.poll()  # the first read, before the screen opens: errors are the commands'
        assert ticket is not None
        document, extras = Model.run(ctx, ticket)
        model.load(ticket, document, extras)
    app = BrowseApp(model, ctx)
    signals = ctx.interrupts
    try:
        with (
            signals.defer(force_on_second=False)
            if signals is not None
            else contextlib.nullcontext()
        ):
            code = gateway.run_app(app)
    finally:
        app.finish()
    if signals is not None and signals.pending:
        # After a hangup the terminal is gone: whatever is still buffered for it must not fail
        # the interpreter's flush at exit (that would turn 129 into 120).
        discard_stream(sys.stdout)
        discard_stream(sys.stderr)
        return signals.exit_code()
    if app.crash_type is not None:
        ctx.stderr_line(f"internal error ({app.crash_type})")
        return 1
    return code or 0


COMMANDS = (
    Command(
        ("browse",), "browse usage, sessions and retros in a terminal", add_arguments, check, run
    ),
)
