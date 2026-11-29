"""The README's command examples are real: every fenced ``bash``/``sh`` line that starts with
``session-audit`` parses with the CLI's own parser (a subcommand or flag the CLI lacks fails), and
the README shows every command of the registry at least once. Nothing runs: parsing only, no
network, no claude-session."""

from __future__ import annotations

import argparse
import re
import shlex
from pathlib import Path

import pytest

from session_audit.cli import _COMMAND_ATTR, build_parser
from session_audit.command import Output
from session_audit.commands import COMMANDS
from session_audit.errors import CliError

README = Path(__file__).resolve().parent.parent / "README.md"
FENCE = re.compile(r"^```(\w*)\s*$")
SHELL_FENCES = {"bash", "sh"}
OPERATORS = {"|", "||", "&&", ";", "&", ">", ">>", "<", "2>", "2>&1"}


def shell_lines(text: str) -> list[str]:
    """Logical lines (backslash continuations joined) of every ``bash``/``sh`` fenced block."""
    lines: list[str] = []
    info: str | None = None
    pending = ""
    for raw in text.splitlines():
        match = FENCE.match(raw)
        if match and info is None:
            info = match.group(1)
            continue
        if match and info is not None:
            info = None
            pending = ""
            continue
        if info not in SHELL_FENCES:
            continue
        if raw.rstrip().endswith("\\"):
            pending += raw.rstrip()[:-1] + " "
            continue
        lines.append((pending + raw).strip())
        pending = ""
    return lines


def argv_of(line: str) -> list[str] | None:
    """The ``session-audit`` argv of a shell line (up to the first shell operator), or None when
    the line is not a ``session-audit`` command."""
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    tokens = list(lexer)
    if not tokens or tokens[0] != "session-audit":
        return None
    argv: list[str] = []
    for token in tokens[1:]:
        if token in OPERATORS:
            break
        argv.append(token)
    return argv


def readme_commands() -> list[list[str]]:
    found = [argv_of(line) for line in shell_lines(README.read_text(encoding="utf-8"))]
    # ``--version`` prints and exits inside the parser, so it has no command to check.
    return [argv for argv in found if argv is not None and argv != ["--version"]]


def parse(argv: list[str]) -> argparse.Namespace:
    return build_parser(COMMANDS, Output()).parse_args(argv)


def test_the_readme_has_session_audit_examples() -> None:
    assert len(readme_commands()) >= 15


@pytest.mark.parametrize("argv", readme_commands(), ids=lambda argv: " ".join(argv))
def test_every_readme_example_parses_with_the_real_cli(argv: list[str]) -> None:
    namespace = parse(argv)
    assert getattr(namespace, _COMMAND_ATTR, None) is not None


@pytest.mark.parametrize(
    "argv",
    [
        ["retro", "frobnicate"],
        ["ingest", "--no-such-flag"],
        ["usage", "--bogus"],
        ["cron", "install", "--env-fil", "x"],
        ["retro"],
    ],
)
def test_the_checker_rejects_an_unknown_subcommand_or_flag(argv: list[str]) -> None:
    with pytest.raises(CliError):
        namespace = parse(argv)
        if getattr(namespace, _COMMAND_ATTR, None) is None:
            raise CliError("usage", "a command is required")


def test_the_line_reader_joins_continuations_and_drops_comments_and_other_fences() -> None:
    text = (
        "```bash\n"
        "session-audit retro run \\\n  --since 7d --dry-run   # a comment\n"
        "echo hi | session-audit usage --by day\n"
        "```\n"
        "```yaml\nsession-audit not-a-command\n```\n"
    )
    lines = shell_lines(text)
    assert len(lines) == 2
    assert argv_of(lines[0]) == ["retro", "run", "--since", "7d", "--dry-run"]
    assert argv_of(lines[1]) is None


def test_the_readme_shows_every_command_of_the_registry() -> None:
    shown = {tuple(argv[: len(c.path)]) for argv in readme_commands() for c in COMMANDS}
    missing = [c.path for c in COMMANDS if c.path not in {s[: len(c.path)] for s in shown}]
    assert missing == []


def test_the_readme_shows_validate_probe_and_the_cron_env_file() -> None:
    commands = readme_commands()
    assert ["validate", "--probe"] in [argv[:2] for argv in commands]
    assert any(argv[:2] == ["cron", "install"] and "--env-file" in argv for argv in commands)
    assert any(argv[:2] == ["cron", "uninstall"] for argv in commands)
