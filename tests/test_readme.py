"""The README's command examples are real: every ``session-audit`` command in a shell fence
(``bash``, ``sh``, ``shell``, ``console``, ``zsh``; backtick or tilde fences; after ``&&``, ``;``,
a pipe or a ``VAR=value``) parses with the CLI's own parser (a subcommand or flag the CLI lacks
fails), a ``session-audit`` line in a fence of another language fails, and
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
# An opening fence: optional indentation, 3 or more backticks or tildes, then an info string.
OPEN_FENCE = re.compile(r"^\s*(`{3,}|~{3,})\s*(.*?)\s*$")
SHELL_LANGUAGES = {"bash", "sh", "shell", "console", "zsh"}
# Tokens (with ``punctuation_chars``) that end one command and start the next.
SEPARATORS = {"|", "||", "&&", ";", "&"}
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def fenced_blocks(text: str) -> list[tuple[str, list[str]]]:
    """Every fenced block as (lowercase first word of its info string, its raw lines). Fences are
    3 or more backticks or tildes, may be indented, and close on the same character with at least
    as many; a block left open at the end of the text still counts."""
    blocks: list[tuple[str, list[str]]] = []
    fence: str | None = None
    language = ""
    body: list[str] = []
    for raw in text.splitlines():
        if fence is None:
            match = OPEN_FENCE.match(raw)
            if match:
                fence = match.group(1)
                words = match.group(2).split()
                language = words[0].lower() if words else ""
                body = []
            continue
        stripped = raw.strip()
        if stripped and set(stripped) == {fence[0]} and len(stripped) >= len(fence):
            blocks.append((language, body))
            fence = None
            continue
        body.append(raw)
    if fence is not None:
        blocks.append((language, body))
    return blocks


def shell_lines(text: str) -> list[str]:
    """Logical lines (backslash continuations joined) of every shell fenced block (``bash``,
    ``sh``, ``shell``, ``console``, ``zsh``). A leading ``$ `` prompt is stripped; in a
    ``console`` block only prompt lines are commands (the rest is output)."""
    lines: list[str] = []
    for language, body in fenced_blocks(text):
        if language not in SHELL_LANGUAGES:
            continue
        pending = ""
        for raw in body:
            line = raw.strip()
            if language == "console" and not pending:
                if not line.startswith("$ "):
                    continue
            if not pending and line.startswith("$ "):
                line = line[2:]
            if line.endswith("\\"):
                pending += line[:-1] + " "
                continue
            lines.append((pending + line).strip())
            pending = ""
        if pending.strip():
            lines.append(pending.strip())
    return lines


def misplaced_session_audit_lines(text: str) -> list[str]:
    """Lines starting with ``session-audit`` inside a fenced block of a language that is not a
    shell: such an example would escape the parse check."""
    found: list[str] = []
    for language, body in fenced_blocks(text):
        if language in SHELL_LANGUAGES:
            continue
        found += [raw.strip() for raw in body if raw.strip().startswith("session-audit")]
    return found


def _strip_redirections(tokens: list[str]) -> list[str]:
    """Drop ``> file``, ``>> file``, ``< file``, ``2> file`` and ``2>&1`` (an fd number just
    before the operator goes with it)."""
    kept: list[str] = []
    skip = False
    for token in tokens:
        if skip:
            skip = False
            continue
        if set(token) <= set("<>&") and set(token) & set("<>"):
            if kept and kept[-1].isdigit():
                kept.pop()
            skip = True
            continue
        kept.append(token)
    return kept


def argvs_of(line: str) -> list[list[str]]:
    """The argv of every ``session-audit`` command of a shell line. The line is split on ``&&``,
    ``||``, ``;``, ``|`` and ``&``; leading ``VAR=value`` assignments and redirections are
    skipped, so ``cd x && FOO=1 session-audit usage 2>&1 | tee f`` has one command."""
    lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    segments: list[list[str]] = [[]]
    for token in lexer:
        if token in SEPARATORS:
            segments.append([])
        else:
            segments[-1].append(token)
    found: list[list[str]] = []
    for segment in segments:
        tokens = _strip_redirections(segment)
        while tokens and ASSIGNMENT.match(tokens[0]):
            tokens = tokens[1:]
        if tokens and tokens[0] == "session-audit":
            found.append(tokens[1:])
    return found


def commands_in(text: str) -> list[list[str]]:
    # ``--version`` prints and exits inside the parser, so it has no command to check.
    found = [argv for line in shell_lines(text) for argv in argvs_of(line)]
    return [argv for argv in found if argv != ["--version"]]


def readme_commands() -> list[list[str]]:
    return commands_in(README.read_text(encoding="utf-8"))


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


def fails_to_parse(argv: list[str]) -> bool:
    try:
        namespace = parse(argv)
    except CliError:
        return True
    return getattr(namespace, _COMMAND_ATTR, None) is None


def unparsable(text: str) -> list[list[str]]:
    return [argv for argv in commands_in(text) if fails_to_parse(argv)]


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
    assert argvs_of(lines[0]) == [["retro", "run", "--since", "7d", "--dry-run"]]
    assert argvs_of(lines[1]) == [["usage", "--by", "day"]]


def test_a_command_after_cd_and_an_assignment_is_checked() -> None:
    text = "```bash\ncd x && session-audit ingest --bogus\n```\n"
    assert unparsable(text) == [["ingest", "--bogus"]]
    text = "```bash\nFOO=1 BAR=2 session-audit ingest --bogus\n```\n"
    assert unparsable(text) == [["ingest", "--bogus"]]


@pytest.mark.parametrize(
    "line",
    [
        "session-audit ingest --dry-run || session-audit ingest --bogus",
        "echo hi; session-audit ingest --bogus",
        "cat x | session-audit ingest --bogus",
        "session-audit ingest --dry-run & session-audit ingest --bogus",
    ],
)
def test_every_segment_of_a_compound_line_is_checked(line: str) -> None:
    assert unparsable(f"```bash\n{line}\n```\n") == [["ingest", "--bogus"]]


def test_redirections_are_stripped_before_parsing() -> None:
    line = "session-audit export sessions --since 30d > out.jsonl 2>&1"
    assert argvs_of(line) == [["export", "sessions", "--since", "30d"]]
    assert argvs_of("session-audit usage --by day 2> err.txt") == [["usage", "--by", "day"]]
    assert argvs_of("session-audit usage >> log.txt") == [["usage"]]


def test_a_console_fence_with_a_prompt_is_checked() -> None:
    text = "```console\n$ session-audit ingest --bogus\nsession-audit 0.1.0\n```\n"
    assert unparsable(text) == [["ingest", "--bogus"]]


@pytest.mark.parametrize("info", ["Bash", "sh", "shell", "zsh", "bash title=x"])
def test_the_shell_info_strings_are_recognized(info: str) -> None:
    assert unparsable(f"```{info}\nsession-audit ingest --bogus\n```\n") == [["ingest", "--bogus"]]


def test_tilde_and_long_and_indented_fences_are_recognized() -> None:
    assert unparsable("~~~bash\nsession-audit ingest --bogus\n~~~\n") == [["ingest", "--bogus"]]
    assert unparsable("````bash\nsession-audit ingest --bogus\n````\n") == [["ingest", "--bogus"]]
    assert unparsable("  ```sh\n  session-audit ingest --bogus\n  ```\n") == [["ingest", "--bogus"]]


def test_a_long_fence_is_not_closed_by_a_shorter_one() -> None:
    text = "````bash\n```\nsession-audit ingest --bogus\n````\n"
    assert unparsable(text) == [["ingest", "--bogus"]]


def test_a_continuation_left_open_at_the_fence_close_is_kept() -> None:
    text = "```bash\nsession-audit ingest \\\n  --bogus \\\n```\n"
    assert unparsable(text) == [["ingest", "--bogus"]]


def test_a_session_audit_line_in_another_language_fence_fails() -> None:
    text = "```python\nsession-audit ingest\n```\n"
    assert misplaced_session_audit_lines(text) == ["session-audit ingest"]
    mid_line = '```python\nsubprocess.run(["session-audit", "ingest"])  # session-audit\n```\n'
    assert misplaced_session_audit_lines(mid_line) == []
    assert misplaced_session_audit_lines("```yaml\n  session-audit x\n```\n") == ["session-audit x"]


def test_the_readme_has_no_session_audit_line_outside_a_shell_fence() -> None:
    assert misplaced_session_audit_lines(README.read_text(encoding="utf-8")) == []


def test_the_readme_shows_every_command_of_the_registry() -> None:
    shown = {tuple(argv[: len(c.path)]) for argv in readme_commands() for c in COMMANDS}
    missing = [c.path for c in COMMANDS if c.path not in {s[: len(c.path)] for s in shown}]
    assert missing == []


def test_the_readme_shows_validate_probe_and_the_cron_env_file() -> None:
    commands = readme_commands()
    assert ["validate", "--probe"] in [argv[:2] for argv in commands]
    assert any(argv[:2] == ["cron", "install"] and "--env-file" in argv for argv in commands)
    assert any(argv[:2] == ["cron", "uninstall"] for argv in commands)
