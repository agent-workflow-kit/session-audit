"""Drive the fake agent-spawn (``tests/fakebin/agent-spawn``) from a test.

    fake = FakeAgentSpawn(tmp_path)
    fake.script("--version", version_step())
    fake.script("launch --defer-placement", step(deferred_doc(agent_doc())))
    gateway = SystemGateway()
    result = gateway.run([str(fake.program), "launch", "--json"], env=fake.env(), timeout=10)
    assert fake.calls()[0]["argv"] == ["launch", "--json"]

PROPOSED INTERFACE, NOT YET REAL (``tests/schemas/agent-spawn/README.md``): ``launch --tools``
(ask A1), ``launch --defer-placement`` and ``place`` (ask A2) exist in no agent-spawn release;
they are exactly what ``docs/design.md`` (Interactive retro, agent-spawn requirements) proposes.
Everything else is agent-spawn 0.38.3: every scripted document is validated against its pinned
schemas (``tests/schemas/agent-spawn``) when the step is written, and ``assert_outputs_valid``
validates what the fake actually printed. The deferred launch document (``{"agent": ...}``) is
checked by hand: the agent against the pinned ``$defs/agent`` (status ``launching``) and the
wrapper against its two proposed members. A step that is deliberately not valid (a hostile or
malformed output a test wants the code to refuse) says so with ``unvalidated=True``.

A step is also checked against what the real program can do (``_check_exit``): the exit must be
one the command ends with and an error ``code`` must come with its exit.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .conftest import FAKEBIN
from .fake_claude_session import plan_doc
from .schemas import AGENT_SPAWN_PINNED_VERSION, validate

FAKE_PROGRAM = FAKEBIN / "agent-spawn"
UNSCRIPTED_EXIT = 99

AGENT_SCHEMA = "agent-spawn/defs.json#/$defs/agent"
ERROR_SCHEMA = "agent-spawn/cli/error.json"
SCHEMA_FOR_KEY = {
    "launch --dry-run": "agent-spawn/cli/launch-dry-run.json",
    "launch": "agent-spawn/cli/launch.json",
    "place": "agent-spawn/cli/launch.json",  # PROPOSED: the result object of ``launch --wait``
    "show": "agent-spawn/cli/show.json",
    "list": "agent-spawn/cli/list.json",
    "teardown": "agent-spawn/cli/teardown.json",
}
DEFER_KEY = "launch --defer-placement"  # PROPOSED (ask A2)

# Real references (read-only, never imported): output.py DEFAULT_EXIT, ENVELOPE_EXITS and
# CliError's field rules; docs/interface.md, Exit codes and Output by exit code.
EXIT_FOR_CODE = {
    "usage": {2},
    "config_invalid": {2},
    "not_found": {10},
    "vetoed": {11},
    "escalated": {13},
    "refused": {20},
    "ambiguous": {21},
    "confirmation_required": {13},
    "tool_missing": {12},
    "handoff_failed": {12},
    "no_window": {12},
    "no_run": {12},
    "worktree_gone": {12},
    "partial": {12},
    "launch_failed": {12, 130, 143},  # 130/143: details.cause interrupted only
    "failed": {12},
    "schema_newer": {12},
    "internal": {1},
}
TOOLS = ("agent-spawn", "claude-session", "termctl", "wtctl")
_INTERRUPTED_EXITS = frozenset({130, 143})
_ERROR_EXITS = frozenset({1, 2, 10, 11, 12, 13, 20, 21})
_RESULT_EXITS = frozenset({0, 11, 12, 13, 14, 15, 16, 17, 18, 22})
EXITS_FOR_KEY = {
    "launch --dry-run": frozenset({0, 20, 1, 2, 12}),
    DEFER_KEY: frozenset({0}) | _ERROR_EXITS | _INTERRUPTED_EXITS,
    "launch": _RESULT_EXITS | _ERROR_EXITS | _INTERRUPTED_EXITS,
    "place": _RESULT_EXITS | _ERROR_EXITS | _INTERRUPTED_EXITS,
    # show reads one agent: not found, an ambiguous prefix, an expected failure (docs/interface.md,
    # Exit codes); it has no hook, no refusal and no wait
    "show": frozenset({0, 1, 2, 10, 12, 21}),
    # list reads many agents: an expected failure (an older schema, a damaged row) or a usage error
    "list": frozenset({0, 1, 2, 12}),
    "teardown": frozenset({0}) | _ERROR_EXITS,
}

AGENT = "ag-aaaaaaaa"
CSID = "cs-aaaaaaab"
RETRO = "ra-abcdefgh"
STAMP = "2026-01-01T00:00:00Z"


def _key(key: str) -> str:
    return "show" if key.startswith("show ag-") else key


def agent_doc(
    agent_id: str = AGENT,
    *,
    csession_id: str | None = CSID,
    run: int | None = 1,
    status: str = "launching",
    labels: list[str] | None = None,
    retro_id: str = RETRO,
    changes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A valid agent object (``$defs/agent``): an interactive retro's agent, by default in the
    ``launching`` status the deferred launch returns it in."""
    if labels is None:
        labels = ["owner=session-audit", f"retro={retro_id}"]
    final = status == "torn_down"
    doc: dict[str, Any] = {
        "agent_id": agent_id,
        "status": status,
        "needs_attention": None,
        "park_reason": None,
        "kind": "audit",
        "run_kind": "audit" if csession_id else None,
        "escalated_by": None,
        "mode": "interactive",
        "placement": "window",
        "term_placement": None,
        "name": f"session-audit {retro_id}",
        "repo": None,
        "cwd": "session-dir",
        "labels": labels,
        "csession_id": csession_id,
        "run": run if csession_id else None,
        "session_state": None,
        "activity": None,
        "needs_input_reason": None,
        "forked_from": None,
        "worktree": None,
        "holds": [],
        "window": None,
        "promote": None,
        "promotion_pending": False,
        "ephemeral": False,
        "last_outcome": None,
        "last_end_reason": None,
        "tainted": True if csession_id else None,
        "supervisor_lost": False,
        "teardown_step": None,
        "created": STAMP,
        "last_live_at": None,
        "updated": STAMP,
        "torn_down_at": STAMP if final else None,
        "warnings": [],
    }
    doc.update(changes or {})
    return doc


def deferred_doc(agent: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    """PROPOSED (ask A2): what ``launch --defer-placement --json`` prints on exit 0."""
    return {"agent": agent if agent is not None else agent_doc(), **extra}


def outcome_object(
    agent_id: str = AGENT,
    csession_id: str = CSID,
    outcome: str = "done",
    *,
    phase: str = "session",
    end_reason: str | None = None,
    run: int = 1,
    cost_usd: float | None = None,
) -> dict[str, Any]:
    """The outcome object ``place --wait`` reports (claude-session's, plus agent-spawn's members).
    Interactive runs report no cost."""
    from .fake_claude_session import exec_doc

    doc = exec_doc(csession_id, outcome, phase=phase, end_reason=end_reason, run=run)
    del doc["num_turns"]
    doc["cost_usd"] = cost_usd
    return {
        **doc,
        "agent_id": agent_id,
        "promoted": False,
        "auto_resumed": False,
        "first_working_at": None,
    }


_EXIT_OF_OUTCOME = {
    "done": 0, "blocked": 13, "needs-input": 13, "failed": 18, "exited-unreported": 14,
    "killed": 15, "timeout": 16, "lost": 17, "not-started": 12, "vetoed": 11, "escalated": 13,
}  # fmt: skip


def result_doc(
    outcome: str = "done",
    *,
    agent_id: str = AGENT,
    csession_id: str = CSID,
    phase: str = "session",
    end_reason: str | None = None,
    run: int = 1,
    status: str = "live",
    changes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The result object of ``place --wait`` (``cli/launch.json``): ``agent``, the run's outcome
    and the members that mirror it."""
    obj = outcome_object(
        agent_id, csession_id, outcome, phase=phase, end_reason=end_reason, run=run
    )
    doc = {
        "agent": agent_doc(agent_id, csession_id=csession_id, run=run, status=status),
        "phase": obj["phase"],
        "outcome": obj["outcome"],
        "end_reason": obj["end_reason"],
        "exit_code": obj["exit_code"],
        "run": obj,
        "first_working_at": None,
        "timed_out": False,
        "warnings": [],
    }
    doc.update(changes or {})
    return doc


def exit_of(outcome: str) -> int:
    return _EXIT_OF_OUTCOME[outcome]


def dry_run_doc(
    session_changes: dict[str, Any] | None = None,
    changes: dict[str, Any] | None = None,
    *,
    claude_session: str | None = None,
    labels: list[str] | None = None,
    tools: list[str] | None = None,
    env_allowlist: list[str] | None = None,
    start_argv: list[str] | None = None,
) -> dict[str, Any]:
    """A valid ``launch --dry-run --json`` document of the interactive retro launch: what
    agent-spawn prints for the flags of ``interactiveplan.interactive_flags`` with no config that
    changes a safety setting. ``session_changes`` changes claude-session's plan inside it (dotted
    paths, as ``plan_doc``), ``changes`` the document's own members (dotted paths). ``tools``,
    ``env_allowlist`` and ``start_argv`` shape ``session_start_argv`` (the flags agent-spawn
    would pass to ``claude-session start``)."""
    tool_names = ["Read", "Write", "Bash", "Skill"] if tools is None else tools
    allow = ["PATH", "HOME", "USER", "LANG", "TERM"] if env_allowlist is None else env_allowlist
    session = plan_doc(
        {
            "mode": "interactive",
            "labels": ["kind=audit", "owner=session-audit", "retro=ra-aaaaaaaa"],
        }
    )
    for path, value in (session_changes or {}).items():
        target = session
        *parents, last = path.split(".")
        for part in parents:
            target = target[part]
        target[last] = value
    argv = start_argv
    if argv is None:
        argv = [
            "--mode=interactive",
            "--kind=audit",
            "--skill=session-audit:audit",
            "--timeout=1200s",
            "--sandbox=required",
            "--setting-sources=",
            "--reads-third-party",
            *([f"--env-allowlist-only={n}" for n in allow] if allow else ["--env-allowlist-only="]),
            "--no-implicit-done",
            "--cwd=session-dir",
            "--label=owner=session-audit",
            "--label=retro=ra-aaaaaaaa",
            "--label=agent=ag-aaaaaaaa",
            "--tools",
            *tool_names,
        ]
    doc: dict[str, Any] = {
        "dry_run": True,
        "resume": False,
        "agent_settings": {
            "kind": "audit",
            "mode": "interactive",
            "placement": "window",
            "term_placement": None,
            "name": "session-audit ra-aaaaaaaa",
            "repo": None,
            "worktree": "none",
            "branch": None,
            "base": None,
            "ref": None,
            "detach": False,
            "worktree_name": None,
            "no_bootstrap": False,
            "copy_env": False,
            "cwd": "session-dir",
            "labels": labels
            if labels is not None
            else ["owner=session-audit", "retro=ra-aaaaaaaa"],
            "skill": "session-audit:audit",
            "has_prompt": True,
            "input_names": ["digest.md", "manifest.json"],
            "plugin_dirs": [],
            "promote": None,
            "ephemeral": False,
            "wait": False,
            "wait_timeout": None,
        },
        "reads_third_party": True,
        "session_plan": session,
        "would_refuse": session["would_refuse"],
        "tools": {
            "claude-session": [claude_session or "/usr/bin/claude-session"],
            "termctl": ["/usr/bin/termctl"],
            "wtctl": None,
        },
        "worktree_plan": None,
        "term_plan": {"match": {"placement": "default"}},
        "session_start_argv": argv,
        "hooks": [],
        "warnings": [],
    }
    for path, value in (changes or {}).items():
        target = doc
        *parents, last = path.split(".")
        for part in parents:
            target = target[part]
        target[last] = value
    return doc


def show_doc(
    agent: dict[str, Any] | None = None, *, runs: list[Any] | None = None
) -> dict[str, Any]:
    """A valid ``show --no-liveness --json`` document: the tool always passes ``--no-liveness``, so
    the TOP-LEVEL member ``liveness_checked: false`` is present (cli/show.json allows it there; the
    agent object does not carry it)."""
    found = agent if agent is not None else agent_doc(status="parked")
    doc: dict[str, Any] = {
        "agent": found,
        "runs": runs or [],
        "session": None,
        "supervisor": None,
        "third_party_run": None,
        "repo_config_changed": None,
        "warnings": [],
        "liveness_checked": False,
    }
    return doc


def list_doc(agents: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """A valid ``list --no-liveness --json`` document: the tool always passes ``--no-liveness``, so
    the top-level ``liveness_checked: false`` is present (cli/list.json allows it there only)."""
    return {"agents": agents if agents is not None else [], "liveness_checked": False}


def run_doc(
    run: int = 1,
    *,
    csession_id: str = CSID,
    agent_id: str = AGENT,
    claude_session_id: str | None = "0b9a3c1e-4d5f-4a6b-8c7d-9e0f1a2b3c4d",
    outcome: str | None = "done",
    cost_usd: float | None = 0.25,
    changes: dict[str, Any] | None = None,
    outcome_changes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One valid item of ``show``'s ``runs`` (``outcome`` None: a run still live or pending)."""
    result: dict[str, Any] | None = None
    if outcome is not None:
        result = outcome_object(agent_id, csession_id, outcome, run=run, cost_usd=cost_usd)
        result["claude_session_id"] = claude_session_id
        result.update(outcome_changes or {})
    doc: dict[str, Any] = {
        "run": run,
        "csession_id": csession_id,
        "run_kind": "audit",
        "mode": "headless",
        "promoted": False,
        "auto_resumed": False,
        "adopted_at": "2026-01-01T00:00:10Z",
        "ended_at": None if result is None else "2026-01-01T00:05:00Z",
        "first_working_at": None,
        "window": None,
        "outcome": result,
    }
    doc.update(changes or {})
    return doc


def tombstone_doc(agent_id: str = AGENT, **kwargs: Any) -> dict[str, Any]:
    """``show`` of a torn-down agent: exit 0 with its tombstone."""
    return show_doc(agent_doc(agent_id, status="torn_down", **kwargs))


def teardown_doc(agent_id: str = AGENT, **kwargs: Any) -> dict[str, Any]:
    return {
        "agent": agent_doc(agent_id, status="torn_down", **kwargs),
        "worktrees": [],
        "session_forgotten": True,
        "windows_closed": [],
        "warnings": [],
    }


def error_doc(
    code: str,
    message: str = "scripted",
    *,
    tool: str | None = "agent-spawn",
    agent_id: str | None = None,
    lower_code: str | None = None,
    lower_error: dict[str, Any] | None = None,
    reason: str | None = None,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A valid agent-spawn error envelope."""
    return {
        "error": {
            "code": code,
            "message": message,
            "reason": reason,
            "agent_id": agent_id,
            "tool": tool,
            "lower_code": lower_code,
            "lower_error": lower_error,
            "details": details,
            "candidates": [],
            "hook": None,
            "hook_stderr": None,
            "decision_ids": [],
        }
    }


def version_step(version: str = "0.99.0", *, exit: int = 0) -> dict[str, Any]:  # noqa: A002
    """A ``--version`` call printing what argparse prints for agent-spawn."""
    return step(f"agent-spawn {version}\n", exit=exit)


def step(
    stdout: object = "",
    *,
    exit: int = 0,  # noqa: A002 (the key of the scenario format)
    stderr: str = "",
    sleep: float = 0.0,
    sleep_after: float = 0.0,
    ignore_term: bool = False,
    on_term: dict[str, Any] | None = None,
    read_stdin: bool = False,
    pid_file: Path | None = None,
    schema: str | None = None,
    unvalidated: bool = False,
) -> dict[str, Any]:
    """One scripted call. ``schema`` overrides the schema chosen from the key. ``on_term`` is a
    step of its own (``stdout`` and ``exit``) printed when SIGTERM arrives, and is validated like
    one."""
    out: dict[str, Any] = {"stdout": stdout, "exit": exit}
    if stderr:
        out["stderr"] = stderr
    if sleep:
        out["sleep"] = sleep
    if sleep_after:
        out["sleep_after"] = sleep_after
    if ignore_term:
        out["ignore_term"] = True
    if on_term is not None:
        out["on_term"] = on_term
    if read_stdin:
        out["stdin"] = True
    if pid_file is not None:
        out["pid_file"] = str(pid_file)
    if schema:
        out["schema"] = schema
    if unvalidated:
        out["unvalidated"] = True
    return out


class FakeAgentSpawn:
    def __init__(self, directory: Path) -> None:
        self.program = FAKE_PROGRAM
        self.scenario_path = directory / "fake-agent-spawn.scenario.json"
        self.log_path = directory / "fake-agent-spawn.log"
        self._steps: dict[str, list[dict[str, Any]]] = {}
        self._write()

    def env(self) -> dict[str, str]:
        """The environment to give the fake: the test's own plus the two paths it needs."""
        return {
            **os.environ,
            "FAKE_AGENT_SPAWN_SCENARIO": str(self.scenario_path),
            "FAKE_AGENT_SPAWN_LOG": str(self.log_path),
        }

    def script(self, key: str, *steps: dict[str, Any]) -> None:
        """Script the calls with ``key`` (see the fake's docstring), validating every step.
        ``show <agent id>`` scripts the calls of one agent; plain ``show`` the others."""
        for one in steps:
            self._check(key, one)
        self._steps[key] = list(steps)
        self._write()

    def calls(self) -> list[dict[str, Any]]:
        """The calls in the order they started. ``printed`` is None for a call that never got to
        print (killed while it slept); a call refused by the grammar has the key ``<usage>``."""
        if not self.log_path.exists():
            return []
        calls: list[dict[str, Any]] = []
        by_id: dict[str, dict[str, Any]] = {}
        for line in self.log_path.read_text("utf-8").splitlines():
            record = json.loads(line)
            if "done" in record:
                by_id[record["done"]]["printed"] = record["printed"]
            elif "stdin_of" in record:
                by_id[record["stdin_of"]]["stdin"] = record["stdin"]
            else:
                calls.append(record)
                if "id" in record:
                    by_id[record["id"]] = record
        return calls

    def keys(self, *, skip: tuple[str, ...] = ("--version",)) -> list[str]:
        return [c["key"] for c in self.calls() if c["key"] not in skip]

    def assert_outputs_valid(self) -> None:
        """Validate what the fake printed in every logged call against the pinned schemas."""
        counts: dict[str, int] = {}
        for call in self.calls():
            key = call["key"]
            index = counts.get(key, 0)
            counts[key] = index + 1
            steps = self._steps.get(key)
            if not steps:
                continue
            one = steps[min(index, len(steps) - 1)]
            if one.get("unvalidated") or key == "--version":
                continue
            printed = call["printed"]
            if printed is None:
                continue  # never got to print
            self._validate(key, json.loads(printed["stdout"]), printed["exit"], one.get("schema"))

    # -- internals ---------------------------------------------------------------------

    def _write(self) -> None:
        scenario = {
            key: [
                {k: v for k, v in one.items() if k not in ("schema", "unvalidated")}
                for one in steps
            ]
            for key, steps in self._steps.items()
        }
        self.scenario_path.write_text(json.dumps(scenario), encoding="utf-8")

    def _check(self, key: str, one: dict[str, Any]) -> None:
        if one.get("unvalidated") or key == "--version":
            return
        stdout = one.get("stdout")
        if isinstance(stdout, str):
            raise AssertionError(
                f"step for {key!r} prints text; pass unvalidated=True for a deliberate non-document"
            )
        self._validate(key, stdout, one.get("exit", 0), one.get("schema"))
        self._check_exit(key, stdout, one.get("exit", 0))
        term = one.get("on_term")
        if term is not None:
            self._validate(key, term["stdout"], term.get("exit", 0), one.get("schema"))
            self._check_exit(key, term["stdout"], term.get("exit", 0))

    @staticmethod
    def _validate(key: str, document: object, exit_code: int, override: str | None) -> None:
        base = _key(key)
        if override:
            validate(document, override)
        elif isinstance(document, dict) and "error" in document and exit_code != 0:
            validate(document, ERROR_SCHEMA)
        elif base == DEFER_KEY:
            # PROPOSED: no pinned schema. The agent is a pinned $defs/agent in status launching.
            assert isinstance(document, dict) and "agent" in document, "no agent member"
            assert set(document) <= {"agent", "session_start_argv", "warnings"}, sorted(document)
            validate(document["agent"], AGENT_SCHEMA)
            assert document["agent"]["status"] == "launching"
        else:
            validate(document, SCHEMA_FOR_KEY[base])

    @staticmethod
    def _check_exit(key: str, stdout: object, exit_code: int) -> None:
        """Refuse a step the real program could not produce: an exit it never ends that command
        with, an error envelope whose fields or exit break ``CliError``'s rules, a non-zero exit
        without an envelope (other than a launch or place result and a dry run's exit 20), a
        result whose ``exit_code`` is not the exit, a dry run whose exit disagrees with
        ``would_refuse``."""
        base = _key(key)
        allowed = EXITS_FOR_KEY.get(base)
        if allowed is not None and exit_code not in allowed:
            raise AssertionError(
                f"step for {key!r}: exit {exit_code} is not one of {sorted(allowed)}"
            )
        if not isinstance(stdout, dict):
            return
        error = stdout.get("error")
        if isinstance(error, dict) and "code" in error:
            FakeAgentSpawn._check_envelope(key, error, exit_code)
            return
        if base == "launch --dry-run" and "would_refuse" in stdout:
            if (exit_code == 20) != bool(stdout["would_refuse"]):
                raise AssertionError(
                    f"step for {key!r}: a dry run exits 20 exactly when would_refuse is set"
                )
        elif base in ("place", "launch") and stdout.get("exit_code") is not None:
            if stdout["exit_code"] != exit_code:
                raise AssertionError(
                    f"step for {key!r}: the result says exit_code {stdout['exit_code']} "
                    f"but the step exits {exit_code}"
                )
        elif exit_code != 0 and not (exit_code == 20 and stdout.get("would_refuse") is True):
            raise AssertionError(
                f"step for {key!r}: exit {exit_code} carries an error envelope, not a document"
            )
        if exit_code in _INTERRUPTED_EXITS and base not in ("place", "launch"):
            raise AssertionError(f"step for {key!r}: exit {exit_code} is a launcher's or waiter's")

    @staticmethod
    def _check_envelope(key: str, error: dict[str, Any], exit_code: int) -> None:
        """``output.CliError``'s rules for the fields of an envelope."""
        code, tool = error["code"], error.get("tool")
        if exit_code not in EXIT_FOR_CODE.get(code, set()):
            raise AssertionError(
                f"step for {key!r}: error code {code!r} goes with exit "
                f"{sorted(EXIT_FOR_CODE.get(code, set()))}, not {exit_code}"
            )
        details = error.get("details") or {}
        if exit_code in _INTERRUPTED_EXITS and details.get("cause") != "interrupted":
            raise AssertionError(
                f"step for {key!r}: exit {exit_code} needs details.cause interrupted"
            )
        if code == "launch_failed" and details.get("cause") == "interrupted":
            if exit_code not in _INTERRUPTED_EXITS | {12}:
                raise AssertionError(f"step for {key!r}: bad exit for an interrupted launch")
        checks = (
            (tool in TOOLS, "unknown tool"),
            ((code == "refused") == (error.get("reason") is not None), "reason goes with refused"),
            (
                tool != "agent-spawn" or error.get("lower_code") is None,
                "lower_code with agent-spawn",
            ),
            (
                error.get("lower_code") is None or error.get("lower_error") is not None,
                "lower_code needs lower_error",
            ),
            (
                error.get("hook") is not None or error.get("hook_stderr") is None,
                "hook_stderr needs hook",
            ),
            (
                error.get("hook") is None
                or (code in ("vetoed", "escalated") and tool == "agent-spawn"),
                "hook only with agent-spawn's own vetoed/escalated",
            ),
            (
                len(error.get("candidates") or []) >= 2
                if (tool == "agent-spawn" and code == "ambiguous")
                else not error.get("candidates"),
                "candidates only for agent-spawn's ambiguous, at least two",
            ),
        )
        for ok, why in checks:
            if not ok:
                raise AssertionError(f"step for {key!r}: {why}")


__all__ = [
    "AGENT",
    "AGENT_SPAWN_PINNED_VERSION",
    "CSID",
    "DEFER_KEY",
    "ERROR_SCHEMA",
    "FAKE_PROGRAM",
    "RETRO",
    "FakeAgentSpawn",
    "agent_doc",
    "deferred_doc",
    "dry_run_doc",
    "error_doc",
    "exit_of",
    "list_doc",
    "outcome_object",
    "result_doc",
    "run_doc",
    "show_doc",
    "step",
    "teardown_doc",
    "tombstone_doc",
    "version_step",
]
