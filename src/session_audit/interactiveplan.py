"""The agent-spawn flags and the launch plan check of an interactive retro (interface, Interactive
retro, Launch flags and Plan check; issue #40).

``interactive_flags`` is the one builder of the ``agent-spawn launch`` flags, shared by the plan
check and the real launch (as ``launchplan.launch_flags`` is for headless), from the same settings
as Retro launch item 4. No flag value is untrusted text: the skill, the plugin directories, the
model, the labels, the actor and the decision ids were validated by the grammar; the name is built
from the tool's constant and the retro id; the prompt and the inputs are file paths.

``interactive_plan_check`` is Order of checks step 11 for ``--mode interactive``: it runs
``agent-spawn launch --dry-run --json`` with the real flags and EMPTY placeholder files (a 0700
directory under ``<state>/tmp``, removed on every path), parses the document strictly, applies
``launchplan.check_plan`` to the claude-session plan inside it (``session_plan``, verbatim) and adds
the checks of the agent-spawn layer. Nothing agent-spawn prints is echoed except the three
grammar-checked tokens of an error envelope (its code, tool and lower code), on one stderr note.

The agent-spawn document is ``schemas/cli/launch-dry-run.json`` of agent-spawn (pinned under
``tests/schemas/agent-spawn``; the pinned schema is a test-time dependency only: the closed field
list this module reads is validated by hand).
"""

from __future__ import annotations

import os
import re
import stat as statmod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from . import errors
from .gateway import Gateway
from .harness import Invalid, strict_loads
from .launchplan import (
    PLACEHOLDER_RETRO_ID,
    PLAN_OUTPUT_LIMIT,
    PLAN_TIMEOUT,
    Launch,
    LaunchPlan,
    Plan,
    _Placeholders,
    check_plan,
    parse_plan_document,
    project_dir_name,
)

__all__ = [
    "AGENT_ID",
    "AgentSettings",
    "agent_name",
    "interactive_flags",
    "interactive_plan_check",
    "launch_seconds",
    "parse_dry_run",
    "plan_flags",
    "resolve_command",
]

AGENT_ID = re.compile(r"ag-[a-z2-7]{8}", re.ASCII)
_TOKEN = re.compile(r"[a-z][a-z0-9_-]{0,63}", re.ASCII)
_OWNER_LABEL = "owner=session-audit"
_JOB_KEY = "job"


def agent_name(retro_id: str) -> str:
    """The window and agent name of a retro: the tool's constant and the retro id."""
    return f"session-audit {retro_id}"


def launch_seconds(launch: Launch) -> int:
    """``--timeout`` in whole seconds (never below 1). A fraction is cut, not rounded up: the
    session is bounded by no more than ``retro.timeout`` says."""
    return max(1, int(launch.timeout.total_seconds()))


# --- the flags -----------------------------------------------------------------------------------


def interactive_flags(
    launch: Launch,
    retro_id: str,
    *,
    prompt_file: str,
    input_files: Sequence[str],
    actor: str,
    decision_ids: Sequence[str] = (),
) -> list[str]:
    """The flags of ``agent-spawn launch`` (after ``launch``, without ``--json``,
    ``--dry-run`` and ``--defer-placement``), Interactive retro, Launch flags, in a fixed order.
    Never passed: ``--max-turns``, ``--ephemeral``, ``--promote``, ``--wait``, ``--wait-timeout``,
    ``--result-file``, ``--hook``, ``--override-escalation``, ``--repo``, ``--term-placement`` and
    ``--prompt``."""
    s = launch.settings
    flags = ["--mode", "interactive", "--placement", "window", "--worktree", "none"]
    flags += ["--cwd", "session-dir"]
    flags += ["--kind", "audit", "--reads-third-party", "--no-implicit-done"]
    flags += ["--skill", launch.skill]
    for directory in launch.plugin_dirs:
        flags += ["--plugin-dir", directory]
    flags += ["--prompt-file", prompt_file]
    for path in input_files:
        flags += ["--input-file", path]
    flags += ["--permission-profile", launch.permission_profile]
    flags += ["--sandbox", s.sandbox, f"--setting-sources={','.join(s.setting_sources)}"]
    if s.env_allowlist:
        for name in s.env_allowlist:
            flags += ["--env-allowlist-only", name]
    else:
        flags.append("--env-allowlist-only=")  # an empty list is one flag with no value
    flags += ["--tools", *s.tools]  # ask A1: one flag, the names after it
    flags += ["--timeout", f"{launch_seconds(launch)}s"]
    if launch.model is not None:
        flags += ["--model", launch.model]
    flags += ["--label", _OWNER_LABEL, "--label", f"retro={retro_id}"]
    flags += ["--name", agent_name(retro_id)]
    # one argv item each: an id may start with "-", which argparse reads as an option when it is
    # a separate item
    flags.append(f"--actor={actor}")
    for decision in decision_ids:
        flags.append(f"--decision-id={decision}")
    return flags


def plan_flags(launch: Launch, *, actor: str, decision_ids: Sequence[str] = ()) -> list[str]:
    """``interactive_flags`` for the dry-run plan: without the prompt and the input files (their
    paths are temporary) and with ``<retro_id>`` where the retro id will be."""
    flags = interactive_flags(
        launch,
        "<retro_id>",
        prompt_file="",
        input_files=(),
        actor=actor,
        decision_ids=decision_ids,
    )
    index = flags.index("--prompt-file")
    return [*flags[:index], *flags[index + 2 :]]


# --- resolving a command like the tool that runs it ---------------------------------------


def resolve_command(gateway: Gateway, command: str, search_path: str | None) -> str | None:
    """The realpath of the program ``command`` names (a path as written, else the first executable
    regular file on ``search_path``), or None. Reads the file system through the gateway only."""
    if "/" in command:
        candidates = [command]
    else:
        candidates = [
            os.path.join(directory or ".", command)
            for directory in (search_path or os.defpath).split(os.pathsep)
        ]
    for candidate in candidates:
        try:
            info = gateway.stat(candidate)
        except (OSError, ValueError):
            continue
        if statmod.S_ISREG(info.st_mode) and info.st_mode & 0o111:
            return os.path.realpath(candidate)
    return None


# --- the dry-run document -------------------------------------------------------------------------


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise Invalid("not an object")
    return value


def _need(document: dict[str, Any], key: str) -> Any:
    if key not in document:
        raise Invalid("missing field")
    return document[key]


def _bool(value: Any) -> bool:
    if not isinstance(value, bool):
        raise Invalid("not a boolean")
    return value


def _strings(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise Invalid("not a list of strings")
    return list(value)


def _argv_or_none(value: Any) -> list[str] | None:
    return None if value is None else _strings(value)


@dataclass(frozen=True)
class AgentSettings:
    """The members of ``agent_settings`` the check reads."""

    mode: str
    placement: str | None
    worktree: str
    cwd: str | None
    ephemeral: bool
    wait: bool
    repo: str | None
    labels: tuple[str, ...]


@dataclass(frozen=True)
class AgentPlan:
    """The fields of agent-spawn's dry-run document the check reads."""

    dry_run: bool
    resume: bool
    settings: AgentSettings
    reads_third_party: bool
    session_plan: Plan
    would_refuse: str | None
    claude_session_argv: list[str] | None
    termctl_argv: list[str] | None
    worktree_plan_is_null: bool
    term_plan_is_null: bool
    session_start_argv: list[str]


def _settings(value: Any) -> AgentSettings:
    s = _object(value)
    placement = _need(s, "placement")
    cwd = _need(s, "cwd")
    repo = _need(s, "repo")
    for member in (placement, cwd, repo):
        if member is not None and not isinstance(member, str):
            raise Invalid("not a string")
    mode, worktree = _need(s, "mode"), _need(s, "worktree")
    if not isinstance(mode, str) or not isinstance(worktree, str):
        raise Invalid("not a string")
    return AgentSettings(
        mode,
        placement,
        worktree,
        cwd,
        _bool(_need(s, "ephemeral")),
        _bool(_need(s, "wait")),
        repo,
        tuple(_strings(_need(s, "labels"))),
    )


def parse_dry_run(text: str) -> AgentPlan:
    """The dry-run document of ``agent-spawn launch --dry-run --json`` (strict JSON), or
    ``Invalid`` (not an object, a duplicate key, a field the check reads that is missing or has
    the wrong type)."""
    document = _object(strict_loads(text))
    tools = _object(_need(document, "tools"))
    refuse = _need(document, "would_refuse")
    if refuse is not None and (not isinstance(refuse, str) or not _TOKEN.fullmatch(refuse)):
        raise Invalid("would_refuse is not a token")
    session_plan = _need(document, "session_plan")
    return AgentPlan(
        dry_run=_need(document, "dry_run") is True,
        resume=_bool(_need(document, "resume")),
        settings=_settings(_need(document, "agent_settings")),
        reads_third_party=_bool(_need(document, "reads_third_party")),
        session_plan=parse_plan_document(session_plan),
        would_refuse=refuse,
        claude_session_argv=_argv_or_none(_need(tools, "claude-session")),
        termctl_argv=_argv_or_none(_need(tools, "termctl")),
        worktree_plan_is_null=_need(document, "worktree_plan") is None,
        term_plan_is_null=_need(document, "term_plan") is None,
        session_start_argv=_strings(_need(document, "session_start_argv")),
    )


@dataclass(frozen=True)
class StartFlags:
    """What a ``claude-session start`` argv says about the flags the plan check compares. Both
    spellings are read: ``--flag value`` and ``--flag=value`` (agent-spawn passes the second)."""

    values: dict[str, list[str]]
    present: set[str]
    tools: list[str]

    @staticmethod
    def of(argv: Sequence[str]) -> StartFlags:
        values: dict[str, list[str]] = {}
        present: set[str] = set()
        tools: list[str] = []
        valued = {"--sandbox", "--kind", "--mode", "--setting-sources", "--env-allowlist-only"}
        index = 0
        while index < len(argv):
            token = argv[index]
            name, equals, value = (
                token.partition("=") if token.startswith("--") else (token, "", "")
            )
            index += 1
            present.add(name)
            if name == "--tools":
                if equals:
                    tools.append(value)
                while not equals and index < len(argv) and not argv[index].startswith("--"):
                    tools.append(argv[index])
                    index += 1
            elif name in valued:
                if equals:
                    values.setdefault(name, []).append(value)
                elif index < len(argv) and not argv[index].startswith("--"):
                    values.setdefault(name, []).append(argv[index])
                    index += 1
        return StartFlags(values, present, tools)

    def one(self, name: str) -> str | None:
        found = self.values.get(name, [])
        return found[0] if len(found) == 1 else None

    def env_names(self) -> list[str]:
        return sorted(v for v in self.values.get("--env-allowlist-only", []) if v != "")

    def env_empty_form(self) -> bool:
        return "" in self.values.get("--env-allowlist-only", [])


def _plan_mismatches(
    plan: AgentPlan,
    launch: Launch,
    own_claude_session: str | None,
    search_path: str | None,
    gateway: Gateway,
) -> list[str]:
    """The names of the agent-spawn layer checks that fail (fixed words of this tool)."""
    bad: list[str] = []
    s, sp, settings = plan.settings, plan.session_plan, launch.settings
    if sp.mode != "interactive":
        bad.append("session_mode")
    if plan.reads_third_party is not True:
        bad.append("reads_third_party")
    cs = plan.claude_session_argv
    resolved = (
        resolve_command(gateway, cs[0], search_path) if cs is not None and len(cs) == 1 else None
    )
    if own_claude_session is None or resolved is None or resolved != own_claude_session:
        bad.append("claude_session_tool")
    if plan.termctl_argv is None or plan.term_plan_is_null or not plan.worktree_plan_is_null:
        bad.append("window_plan")
    if not (
        s.mode == "interactive"
        and s.placement == "window"
        and s.worktree == "none"
        and s.cwd == "session-dir"
        and s.ephemeral is False
        and s.wait is False
        and s.repo is None
    ):
        bad.append("agent_settings")
    placeholder = f"retro={PLACEHOLDER_RETRO_ID}"
    labels = list(s.labels)
    if (
        labels.count(_OWNER_LABEL) != 1
        or labels.count(placeholder) != 1
        or any(
            label.split("=", 1)[0] != _JOB_KEY
            for label in labels
            if label not in (_OWNER_LABEL, placeholder)
        )
    ):
        bad.append("labels")
    if settings.sandbox != "required" or sp.sandbox_mode != "required":
        bad.append("sandbox")
    argv = StartFlags.of(plan.session_start_argv)
    if sorted(argv.tools) != sorted(settings.tools):
        bad.append("tools")
    if argv.one("--setting-sources") != ",".join(settings.setting_sources):
        bad.append("setting_sources")
    if sorted(settings.env_allowlist) != argv.env_names() or (
        argv.env_empty_form() != (not settings.env_allowlist)
    ):
        bad.append("env_allowlist")
    if (
        argv.one("--sandbox") != "required"
        or argv.one("--kind") != "audit"
        or argv.one("--mode") != "interactive"
        or "--reads-third-party" not in argv.present
        or "--no-implicit-done" not in argv.present
        or "--implicit-done" in argv.present
    ):
        bad.append("session_start_argv")
    return bad


# --- the check -----------------------------------------------------------------------------------


def _agent_spawn_error(retryable: bool = False) -> errors.CliError:
    return errors.CliError(
        "failed",
        "an agent-spawn call failed",
        details={"reason": "agent_spawn_error", "retryable": retryable},
    )


def error_tokens(text: str) -> str | None:
    """``code=<code> tool=<tool> lower_code=<lower_code>`` of an agent-spawn error envelope, only
    the members that match ``^[a-z][a-z0-9_-]{0,63}$``, or None when there is none. Nothing else
    agent-spawn printed is returned."""
    try:
        document = _object(strict_loads(text))
        error = _object(_need(document, "error"))
    except Invalid:
        return None
    found = []
    for key in ("code", "tool", "lower_code"):
        value = error.get(key)
        if isinstance(value, str) and _TOKEN.fullmatch(value):
            found.append(f"{key}={value}")
    return " ".join(found) or None


def interactive_plan_check(
    gateway: Gateway,
    command: str,
    launch: Launch,
    *,
    state_directory: str,
    claude_session_cmd: str,
    actor: str,
    decision_ids: Sequence[str],
    env: Mapping[str, str],
    note: Callable[[str], None],
) -> LaunchPlan:
    """Order of checks step 11 for ``--mode interactive``. Nothing is allocated or stored; the
    retro id of the labels is a placeholder (no row exists yet)."""
    placeholders = _Placeholders(gateway, state_directory)
    try:
        prompt, *inputs = placeholders.files
        flags = interactive_flags(
            launch,
            PLACEHOLDER_RETRO_ID,
            prompt_file=prompt,
            input_files=inputs,
            actor=actor,
            decision_ids=decision_ids,
        )
        result = gateway.run(
            [command, "launch", *flags, "--dry-run", "--json"],
            timeout=PLAN_TIMEOUT,
            stdout_limit=PLAN_OUTPUT_LIMIT,
        )
    finally:
        placeholders.remove()
    if not result.exit_is(0, 20):
        tokens = error_tokens(result.stdout) if result.exit_is(2, 12) else None
        if tokens is not None:
            note(f"session-audit: agent-spawn refused the plan: {tokens}")
        raise _agent_spawn_error()
    try:
        plan = parse_dry_run(result.stdout)
    except Invalid:
        raise _agent_spawn_error() from None
    # The exit and the document agree (the schema's own rule): 20 exactly when would_refuse is set.
    if plan.dry_run is not True or plan.resume is not False:
        raise _agent_spawn_error()
    if (result.returncode == 20) != (plan.would_refuse is not None):
        raise _agent_spawn_error()
    if plan.would_refuse is not None and plan.would_refuse != plan.session_plan.would_refuse:
        # agent-spawn's own third_party_cwd or third_party_run; a refusal it passes up from
        # claude-session is handled by check_plan below
        raise _agent_spawn_error()
    # The rules of Retro launch item 1 on claude-session's own plan: would_refuse, would_fail, the
    # settings list, the origins, the ASCII session directory and the project directory name.
    checked = check_plan(plan.session_plan, launch.settings)
    own = resolve_command(gateway, claude_session_cmd, env.get("PATH"))
    bad = _plan_mismatches(plan, launch, own, env.get("PATH"), gateway)
    if bad:
        raise errors.CliError(
            "failed",
            "the interactive launch plan differs from the required settings",
            details={"reason": "launch_settings_mismatch", "retryable": False},
            hint="agent-spawn's plan differs in: " + ", ".join(bad) + ".",
        )
    return LaunchPlan(checked.cwd, project_dir_name(checked.cwd))
