"""``retro run --mode interactive``, availability (Interactive retro, Availability; #40): with
``MIN_AS`` unset every interactive run exits 2 ``mode_unsupported`` (the build as shipped), the
terminal gate, ``--max-turns``, the sandbox rule, agent-spawn missing or too old, and what a
headless run, ``prune``, ``validate``, ``cron`` and the config do with agent-spawn."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from session_audit import asversion, cli
from session_audit.config import DEFAULT_AGENT_SPAWN_CMD

from .fake_agent_spawn import step as as_step
from .fake_agent_spawn import version_step
from .ingesthelp import Run, state_dir_of
from .interactivehelp import Rig
from .retrohelp import retro as run_headless
from .test_retro_launch import error_of, rows, write_config


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _private_environment: Path) -> Rig:
    return Rig(monkeypatch, tmp_path, _private_environment)


@pytest.fixture
def shipped(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _private_environment: Path) -> Rig:
    """The build as shipped: ``MIN_AS`` is unset."""
    return Rig(monkeypatch, tmp_path, _private_environment, offered=False)


def agent_calls(rig: Rig) -> list[Any]:
    return [r for r in rig.gw.runs if Path(str(r[0])).name == "agent-spawn"]  # type: ignore[index]


def nothing_stored(rig: Rig) -> None:
    home = rig.corpus.home
    assert rows(home) == [] and rows(home, "retro_starts") == []
    assert rows(home, "retro_sessions") == [] and rows(home, "retro_agents") == []
    assert not list((state_dir_of(home) / "tmp").glob("plan-*"))  # the placeholder is removed


# --- MIN_AS unset ------------------------------------------------------------------------------


def test_the_build_as_shipped_has_no_qualifying_agent_spawn() -> None:
    assert asversion.MIN_AS is None
    assert asversion.available() is False
    with pytest.raises(ValueError, match="MIN_AS"):
        asversion.check_version(None, "agent-spawn")  # type: ignore[arg-type]


@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
def test_min_as_unset_is_mode_unsupported_also_with_dry_run(
    shipped: Rig, capsys: pytest.CaptureFixture[str], flags: list[str]
) -> None:
    shipped.corpus_ready(capsys)
    result = shipped.run(capsys, *flags)
    error = error_of(result, 2, "mode_unsupported")
    assert error["code"] == "usage"
    assert agent_calls(shipped) == []
    assert shipped.cs.calls() == []  # not even claude-session
    nothing_stored(shipped)


def test_max_turns_is_tested_after_mode_unsupported(
    shipped: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    result = shipped.run(capsys, "--max-turns", "5")
    error_of(result, 2, "mode_unsupported")


# --- the terminal gate -------------------------------------------------------------------------


@pytest.mark.parametrize(("tty", "out_tty"), [(False, True), (True, False), (False, False)])
def test_no_terminal_on_stdin_or_stdout_is_mode_unsupported(
    rig: Rig, capsys: pytest.CaptureFixture[str], tty: bool, out_tty: bool
) -> None:
    rig.corpus_ready(capsys)
    result = rig.run(capsys, tty=tty, out_tty=out_tty)
    error_of(result, 2, "mode_unsupported")
    assert agent_calls(rig) == [] and rig.cs.calls() == []
    nothing_stored(rig)


def test_a_dry_run_is_exempt_from_the_terminal_gate(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    result = rig.run(capsys, "--dry-run", tty=False, out_tty=False)
    assert result.code == 0, result.err
    assert result.doc["mode"] == "interactive" and result.doc["launcher"] == "agent-spawn"


def test_max_turns_with_interactive_is_a_usage_error_naming_the_flag(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    error = error_of(rig.run(capsys, "--max-turns", "5"), 2)
    assert error["details"] == {"field": "--max-turns"}
    error = error_of(rig.run(capsys, "--max-turns", "5", "--dry-run"), 2)
    assert error["details"] == {"field": "--max-turns"}
    assert agent_calls(rig) == []


def test_the_terminal_gate_comes_before_max_turns(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    error_of(rig.run(capsys, "--max-turns", "5", tty=False), 2, "mode_unsupported")


def test_headless_max_turns_is_unchanged(rig: Rig, capsys: pytest.CaptureFixture[str]) -> None:
    capsys.readouterr()
    code = cli.main(
        ["retro", "run", "--json", "--project", "/work", "--max-turns", "1001"],
        gateway=rig.gw,
        stdin_is_tty=False,
    )
    assert code == 2 and json.loads(capsys.readouterr().out)["error"]["details"] == {
        "field": "--max-turns"
    }


# --- the sandbox rule (step 2) -----------------------------------------------------------------


@pytest.mark.parametrize("flags", [[], ["--dry-run"]])
@pytest.mark.parametrize("level", ["preferred", "off"])
def test_a_lowered_sandbox_is_config_unsafe_with_interactive(
    rig: Rig, capsys: pytest.CaptureFixture[str], flags: list[str], level: str
) -> None:
    write_config(rig.corpus.home, f'retro:\n  sandbox: "{level}"\n')
    rig.corpus_ready(capsys)
    error = error_of(rig.run(capsys, *flags), 20, "config_unsafe")
    assert error["details"]["field"] == "retro.sandbox"
    assert agent_calls(rig) == []
    nothing_stored(rig)


def test_a_lowered_sandbox_with_a_terminal_is_still_allowed_for_headless(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    """The headless rule (a lowered sandbox is refused only without a terminal) is unchanged."""
    write_config(rig.corpus.home, 'retro:\n  sandbox: "preferred"\n')
    rig.corpus_ready(capsys)
    rig.cs.script("start --dry-run", as_step({}, unvalidated=True, exit=12))  # type: ignore[arg-type]
    result = run_headless(capsys, rig.gw, "--project", "/work", "--dry-run", tty=True)
    assert result.code != 20, result.err


# --- agent-spawn missing or too old (step 3) ----------------------------------------------------


def test_missing_agent_spawn_is_agent_spawn_missing(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.gw.agent = None
    rig.gw.agent_missing = True
    error = error_of(rig.run(capsys), 12, "agent_spawn_missing")
    assert error["details"]["retryable"] is False
    assert "uv tool install" in json.dumps(error) or "agent-spawn" in error["message"]
    nothing_stored(rig)


@pytest.mark.parametrize(
    "version_step_",
    [
        version_step("0.0.0"),  # a source tree: unknown
        version_step("0.98.9"),  # below MIN_AS
        version_step("0.4.0"),  # a lower tuple, not a lower string
        as_step("agent-spawn\n", unvalidated=True),  # no version
        as_step("claude-session 0.99.0\n", unvalidated=True),  # another program
        as_step("garbage", unvalidated=True),
        as_step("agent-spawn 0.99.0\n", exit=1, unvalidated=True),  # a failed call
    ],
    ids=["0.0.0", "lower", "tuple", "no_version", "other_program", "garbage", "failed"],
)
def test_an_unusable_agent_spawn_is_agent_spawn_too_old(
    rig: Rig, capsys: pytest.CaptureFixture[str], version_step_: dict[str, Any]
) -> None:
    rig.corpus_ready(capsys)
    rig.ag.script("--version", version_step_)
    error = error_of(rig.run(capsys), 12, "agent_spawn_too_old")
    assert error["details"]["retryable"] is False
    nothing_stored(rig)


def test_a_higher_version_tuple_is_enough(rig: Rig, capsys: pytest.CaptureFixture[str]) -> None:
    rig.corpus_ready(capsys)
    rig.ag.script("--version", version_step("0.100.0"))
    result = rig.run(capsys, "--dry-run")
    assert result.code == 0, result.err


def test_claude_session_is_checked_before_agent_spawn(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.gw.fake = None
    rig.gw.version = None  # claude-session is missing
    error_of(rig.run(capsys), 12, "claude_session_missing")
    assert agent_calls(rig) == []


# --- a headless run, prune and validate ---------------------------------------------------------


def test_a_headless_run_and_prune_never_call_agent_spawn_without_a_pending_row(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    from .fake_claude_session import plan_doc, step

    rig.gw.agent = None  # a tripwire: a call is an AssertionError
    rig.corpus_ready(capsys)
    rig.cs.script("start --dry-run", step(plan_doc()))
    result = run_headless(capsys, rig.gw, "--project", "/work", "--dry-run")
    assert result.code == 0, result.err
    capsys.readouterr()
    assert cli.main(["prune", "--json"], gateway=rig.gw, stdin_is_tty=False) == 0
    assert json.loads(capsys.readouterr().out)["warnings"] == []
    assert agent_calls(rig) == []


def test_validate_reads_the_agent_spawn_version_only_when_it_can_matter(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    def validate() -> dict[str, Any]:
        capsys.readouterr()
        code = cli.main(["validate", "--json"], gateway=rig.gw, stdin_is_tty=False)
        document = json.loads(capsys.readouterr().out)
        assert code in (0, 12)
        return document  # type: ignore[no-any-return]

    assert "agent_spawn_too_old" not in validate()["warnings"]  # installed and recent
    for old in (
        version_step("0.0.0"),
        version_step("0.5.0"),
        as_step("nonsense", unvalidated=True),
        as_step("agent-spawn 0.99.0", exit=1, unvalidated=True),
    ):
        rig.ag.script("--version", old)
        document = validate()
        assert "agent_spawn_too_old" in document["warnings"]
        assert all(check["reason"] != "agent_spawn_too_old" for check in document["checks"])
        assert "nonsense" not in json.dumps(document)  # agent-spawn's output is never echoed
    rig.ag.script("--version", version_step("0.99.0"))
    # missing: no warning
    rig.gw.agent, rig.gw.agent_missing = None, True
    assert "agent_spawn_too_old" not in validate()["warnings"]


def test_validate_never_calls_agent_spawn_while_min_as_is_unset(
    shipped: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    shipped.ag.script("--version", version_step("0.0.0"))
    capsys.readouterr()
    cli.main(["validate", "--json"], gateway=shipped.gw, stdin_is_tty=False)
    document = json.loads(capsys.readouterr().out)
    assert "agent_spawn_too_old" not in document["warnings"]
    assert agent_calls(shipped) == []


def test_an_unsafe_config_never_runs_its_own_agent_spawn_command(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(rig.corpus.home, "harness:\n  agent_spawn_cmd: my-agent-spawn\n")
    config = rig.corpus.home / ".config" / "session-audit" / "config.yaml"
    config.chmod(0o666)  # group and other writable: an unsafe config
    capsys.readouterr()
    cli.main(["validate", "--json"], gateway=rig.gw, stdin_is_tty=False)
    capsys.readouterr()
    called = [Path(str(r[0])).name for r in rig.gw.runs if "agent" in str(r[0])]  # type: ignore[index]
    assert called and set(called) == {DEFAULT_AGENT_SPAWN_CMD}


def test_the_configured_agent_spawn_command_is_the_one_called(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(rig.corpus.home, "harness:\n  agent_spawn_cmd: /opt/tools/agent-spawn\n")
    rig.corpus_ready(capsys)
    rig.ag.script("--version", version_step("0.0.0"))
    error_of(rig.run(capsys), 12, "agent_spawn_too_old")
    assert rig.gw.runs[-1][0] == "/opt/tools/agent-spawn"  # type: ignore[index]


@pytest.mark.parametrize("value", ["a b", "", "x" * 257, "a;b", "$(x)", "-"])
def test_the_agent_spawn_command_has_the_shape_of_the_claude_session_one(
    rig: Rig, capsys: pytest.CaptureFixture[str], value: str
) -> None:
    write_config(rig.corpus.home, f"harness:\n  agent_spawn_cmd: '{value}'\n")
    capsys.readouterr()
    code = cli.main(["validate", "--json"], gateway=rig.gw, stdin_is_tty=False)
    document = json.loads(capsys.readouterr().out)
    if value == "-":
        assert code in (0, 12)  # a single dash matches the pattern, as for claude_session_cmd
    else:
        assert code == 2 and document["checks"][0] == {
            "name": "config",
            "ok": False,
            "reason": "config_invalid",
        }


def test_the_default_agent_spawn_command_is_agent_spawn() -> None:
    from session_audit.config import Settings

    assert Settings().harness.agent_spawn_cmd == "agent-spawn" == DEFAULT_AGENT_SPAWN_CMD


# --- never from cron ----------------------------------------------------------------------------


def test_cron_never_emits_the_interactive_mode(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(
        rig.corpus.home,
        "schedule:\n  retro:\n    weekday: 1\n    hour: 9\n    scope:\n      since: 7d\n",
    )
    capsys.readouterr()
    code = cli.main(
        ["cron", "install", "--dry-run", "--json", "--ingest-every", "1h"],
        gateway=rig.gw,
        stdin_is_tty=False,
    )
    out = capsys.readouterr().out
    assert code == 0, out
    assert "retro run" in out and "interactive" not in out and "--mode" not in out


def _unused(_: Run) -> None:  # keeps the import for the type of ``Run`` in the helpers
    return None
