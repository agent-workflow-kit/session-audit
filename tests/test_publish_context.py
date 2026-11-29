"""``Context.stderr_is_tty``, ``Context.stderr_line``, ``Context.stderr_raw`` and the
``stderr_is_tty`` parameter of ``cli.main`` (issue #42): the confirmation of ``retro publish`` is
shown on stderr, so the command needs to know that stderr is a terminal, and it writes the exact
bytes of the body without the sanitizer, which would rewrite the tool's own ``<U+XXXX>``
markers."""

from __future__ import annotations

import argparse
import dataclasses
import io
import sys

import pytest

from session_audit.cli import main
from session_audit.command import Command, Context, Output
from session_audit.commands import COMMANDS
from session_audit.gateway import SystemGateway

from .fake_gateway import FakeGateway

SEEN: list[Context] = []


def _record(command: Command) -> Command:
    def run(ctx: Context, args: argparse.Namespace) -> int:
        SEEN.append(ctx)
        return 0

    return dataclasses.replace(command, run=run, check=lambda ctx, args: None)


STUBBED = tuple(_record(c) for c in COMMANDS)


@pytest.fixture(autouse=True)
def _clear() -> None:
    SEEN.clear()


def test_stderr_is_not_a_terminal_by_default_in_a_context() -> None:
    ctx = Context(gateway=FakeGateway(), out=Output())
    assert ctx.stderr_is_tty is False and ctx.stdin_is_tty is False and ctx.stdout_is_tty is False


@pytest.mark.parametrize("value", [True, False])
def test_main_passes_the_stderr_terminal_state_to_the_context(value: bool) -> None:
    assert main(["prune"], commands=STUBBED, stdin_is_tty=False, stderr_is_tty=value) == 0
    assert SEEN[0].stderr_is_tty is value


def test_the_three_terminal_states_are_independent() -> None:
    main(["prune"], commands=STUBBED, stdin_is_tty=True, stdout_is_tty=False, stderr_is_tty=True)
    ctx = SEEN[0]
    assert (ctx.stdin_is_tty, ctx.stdout_is_tty, ctx.stderr_is_tty) == (True, False, True)


def test_the_default_is_what_the_real_stderr_says(monkeypatch: pytest.MonkeyPatch) -> None:
    class Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr(sys, "stderr", Tty())
    main(["prune"], commands=STUBBED, stdin_is_tty=False)
    assert SEEN[0].stderr_is_tty is True
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    main(["prune"], commands=STUBBED, stdin_is_tty=False)
    assert SEEN[1].stderr_is_tty is False


def test_a_stderr_without_isatty_is_not_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stderr", None)
    main(["prune"], commands=STUBBED, stdin_is_tty=False)
    assert SEEN[0].stderr_is_tty is False


# --- the two writers -----------------------------------------------------------------------------

MARKER = "tool marker <U+200B> and <run split>"


def test_stderr_line_sanitizes_and_stderr_raw_does_not(capsys: pytest.CaptureFixture[str]) -> None:
    ctx = Context(gateway=SystemGateway(), out=Output())
    ctx.stderr_line(MARKER)
    ctx.stderr_raw(MARKER)
    err = capsys.readouterr().err.splitlines()
    assert err[0] != MARKER and "<U+003C>U+200B>" in err[0]  # the sanitizer rewrote the marker
    assert err[1] == MARKER  # the body line is exactly what is sent


def test_stderr_raw_goes_through_the_gateway() -> None:
    gw = FakeGateway()
    ctx = Context(gateway=gw, out=Output())
    ctx.stderr_raw("a‹b")
    ctx.stderr_raw("")
    assert gw.stderr_raw == ["a‹b\n", "\n"]


def test_stderr_raw_adds_exactly_one_line_feed(capsys: pytest.CaptureFixture[str]) -> None:
    Context(gateway=SystemGateway(), out=Output()).stderr_raw("x")
    assert capsys.readouterr().err == "x\n"


@pytest.mark.parametrize(
    "line",
    [
        "a\x1bb",  # ESC
        "a\x9bb",  # a C1 control (the 8-bit CSI)
        "a\x1b[31mb",  # a CSI sequence
        "a\u202eb",  # a bidi override
        "a\ud800b",  # a lone surrogate
        "a\x00b",  # NUL
        "a\nb",  # an embedded line feed
        "a\rb",
        "a\u200bb",  # a format character
    ],
    ids=["esc", "c1", "csi", "bidi", "surrogate", "nul", "newline", "cr", "zero-width"],
)
def test_stderr_raw_refuses_a_line_the_sanitizer_would_change(line: str) -> None:
    gw = FakeGateway()
    ctx = Context(gateway=gw, out=Output())
    with pytest.raises(ValueError):
        ctx.stderr_raw(line)
    assert gw.stderr_raw == []  # nothing was written


@pytest.mark.parametrize("exc", [OSError(32, "pipe"), ValueError("closed")])
def test_a_broken_stderr_propagates_to_the_caller(
    exc: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = FakeGateway()

    def boom(text: str) -> None:
        raise exc

    monkeypatch.setattr(gw, "write_stderr", boom)
    with pytest.raises(type(exc)):
        Context(gateway=gw, out=Output()).stderr_raw("x")


def test_an_attribute_error_of_the_gateway_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gw = FakeGateway()

    def boom(text: str) -> None:
        raise AttributeError("x")

    monkeypatch.setattr(gw, "write_stderr", boom)
    with pytest.raises(AttributeError):
        Context(gateway=gw, out=Output()).stderr_raw("x")


@pytest.mark.parametrize(
    "line",
    ["<U+U+0041>", "<U+41>", "<U+0041", "<U+zzzz>", "x<U+", "<U+003c>", "<U+200B", "a<U+ b"],
    ids=["double", "short", "open", "nonhex", "bare", "lower", "unclosed", "space"],
)
def test_a_forged_or_partial_marker_is_refused_by_both_raw_writers(line: str) -> None:
    gw = FakeGateway()
    stdout = io.StringIO()
    ctx = Context(gateway=gw, out=Output(lambda: stdout))
    with pytest.raises(ValueError):
        ctx.stderr_raw(line)
    with pytest.raises(ValueError):
        ctx.say_raw(line)
    assert gw.stderr_raw == [] and stdout.getvalue() == ""


def test_a_whole_marker_and_a_tool_marker_are_written_as_they_are() -> None:
    gw = FakeGateway()
    stdout = io.StringIO()
    ctx = Context(gateway=gw, out=Output(lambda: stdout))
    ctx.stderr_raw("a <U+200B> b <run split>")
    ctx.say_raw("a <U+E0041> b")
    assert gw.stderr_raw == ["a <U+200B> b <run split>\n"]
    assert stdout.getvalue() == "a <U+E0041> b\n"


# --- review round 1: raw lines are never re-encoded with replacement ----------------------------

_LINE = "café › ‹U+00E9› � 中"


def _latin1() -> tuple[io.BytesIO, io.TextIOWrapper]:
    raw = io.BytesIO()
    return raw, io.TextIOWrapper(raw, encoding="latin-1", newline="\n")


def test_say_raw_writes_the_utf8_bytes_whatever_the_stream_encoding() -> None:
    raw, stream = _latin1()
    ctx = Context(gateway=FakeGateway(), out=Output(lambda: stream))
    ctx.say_raw(_LINE)
    assert raw.getvalue() == (_LINE + "\n").encode()


def test_say_raw_keeps_the_text_layer_in_order_with_earlier_writes() -> None:
    raw, stream = _latin1()
    ctx = Context(gateway=FakeGateway(), out=Output(lambda: stream))
    ctx.say("first")
    ctx.say_raw("中")
    ctx.say("last")
    assert raw.getvalue() == b"first\n" + "中\n".encode() + b"last\n"


def test_say_raw_on_a_stream_without_a_buffer_writes_the_text() -> None:
    stream = io.StringIO()
    Context(gateway=FakeGateway(), out=Output(lambda: stream)).say_raw(_LINE)
    assert stream.getvalue() == _LINE + "\n"


def test_the_system_gateway_writes_stderr_as_utf8_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    raw, stream = _latin1()
    monkeypatch.setattr(sys, "stderr", stream)
    SystemGateway().write_stderr(_LINE + "\n")
    assert raw.getvalue() == (_LINE + "\n").encode()


def test_the_system_gateway_writes_stderr_text_when_there_is_no_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stream)
    SystemGateway().write_stderr(_LINE + "\n")
    assert stream.getvalue() == _LINE + "\n"
