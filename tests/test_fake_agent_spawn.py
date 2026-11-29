"""The fake agent-spawn: scriptable per test, every document it prints valid against the pinned
schemas (and, for the proposed deferred launch, the hand-written checks)."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from jsonschema import ValidationError

from session_audit.gateway import CallStatus, SystemGateway

from .fake_agent_spawn import (
    AGENT_SPAWN_PINNED_VERSION,
    FakeAgentSpawn,
    agent_doc,
    deferred_doc,
    dry_run_doc,
    error_doc,
    exit_of,
    list_doc,
    result_doc,
    run_doc,
    show_doc,
    step,
    teardown_doc,
    tombstone_doc,
    version_step,
)
from .fake_claude_session import plan_doc
from .procs import wait_until_gone
from .schemas import AGENT_SPAWN_SCHEMA_ROOT, validate


def call(fake: FakeAgentSpawn, *args: str, timeout: float = 10, stdin: str | None = None):  # noqa: ANN201
    return SystemGateway(kill_grace=1).run(
        [str(fake.program), *args], env=fake.env(), timeout=timeout, stdin=stdin
    )


def test_the_pinned_schemas_say_where_they_come_from_and_what_is_proposed() -> None:
    text = (AGENT_SPAWN_SCHEMA_ROOT / "README.md").read_text(encoding="utf-8")
    assert AGENT_SPAWN_PINNED_VERSION in text
    for proposed in ("--tools", "--defer-placement", "place"):
        assert proposed in text
    assert "PROPOSED" in text


def test_the_fake_says_it_is_the_proposed_interface() -> None:
    text = (Path(__file__).parent / "fakebin" / "agent-spawn").read_text(encoding="utf-8")
    assert "PROPOSED INTERFACE, NOT YET REAL" in text


def test_every_builder_makes_a_valid_document() -> None:
    validate(agent_doc(), "agent-spawn/defs.json#/$defs/agent")
    validate(agent_doc(csession_id=None), "agent-spawn/defs.json#/$defs/agent")
    validate(show_doc(), "agent-spawn/cli/show.json")
    validate(tombstone_doc(), "agent-spawn/cli/show.json")
    validate(teardown_doc(), "agent-spawn/cli/teardown.json")
    validate(dry_run_doc(), "agent-spawn/cli/launch-dry-run.json")
    validate(error_doc("failed"), "agent-spawn/cli/error.json")
    for outcome in ("done", "blocked", "needs-input", "failed", "exited-unreported", "killed",
                    "timeout", "lost"):  # fmt: skip
        document = result_doc(outcome)
        validate(document, "agent-spawn/cli/launch.json")
        assert document["exit_code"] == exit_of(outcome)
    for outcome in ("not-started", "vetoed", "escalated"):
        reason = {
            "not-started": "never_adopted",
            "vetoed": "hook_veto",
            "escalated": "hook_escalate",
        }
        validate(
            result_doc(outcome, phase="launch", end_reason=reason[outcome]),
            "agent-spawn/cli/launch.json",
        )


def test_the_list_and_run_builders_make_valid_documents() -> None:
    validate(list_doc(), "agent-spawn/cli/list.json")
    validate(list_doc([agent_doc(status="parked")]), "agent-spawn/cli/list.json")
    runs = [run_doc(1), run_doc(2, outcome=None), run_doc(3, claude_session_id=None, cost_usd=None)]
    validate(show_doc(agent_doc(status="parked"), runs=runs), "agent-spawn/cli/show.json")
    with pytest.raises(ValidationError):  # the pinned list schema has no other top-level member
        validate({**list_doc(), "next": None}, "agent-spawn/cli/list.json")


def test_the_fake_lists_with_the_calls_the_collection_makes(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    fake.script("list", step(list_doc([agent_doc(status="parked")])))
    argv = ["list", "--no-liveness"]
    for status in ("launching", "live", "parked", "tearing_down", "torn_down"):
        argv += ["--status", status]
    done = call(fake, *argv, "--since", "400d", "--json")
    assert done.ok and json.loads(done.stdout)["liveness_checked"] is False
    assert call(fake, "list", "--status", "gone", "--json").returncode == 2  # a status that is none
    assert call(fake, "list", "--since", "soon", "--json").returncode == 2
    assert call(fake, "list", "--stat", "live", "--json").returncode == 2  # no abbreviations
    assert fake.keys() == ["list", "<usage>", "<usage>", "<usage>"]
    fake.assert_outputs_valid()


def test_a_list_step_the_real_program_could_not_produce_is_refused(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    with pytest.raises(AssertionError):  # list never ends with 10
        fake.script("list", step(error_doc("not_found"), exit=10))
    with pytest.raises(ValidationError):
        fake.script("list", step({"agents": [{}]}))


def test_a_dry_run_carries_claude_sessions_plan_verbatim() -> None:
    document = dry_run_doc(session_changes={"sandbox.mode": "off"})
    assert document["session_plan"]["sandbox"]["mode"] == "off"
    assert document["session_plan"]["mode"] == "interactive"
    assert plan_doc()["mode"] == "headless"  # the headless plan is not touched


def test_scripted_documents_are_printed_and_calls_are_logged(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    fake.script("launch --defer-placement", step(deferred_doc()))
    fake.script("place", step(result_doc("done"), exit=0))
    deferred = call(fake, "launch", "--defer-placement", "--json", "--tools", "Read", "Write")
    assert deferred.ok and json.loads(deferred.stdout)["agent"]["status"] == "launching"
    assert call(fake, "place", "ag-aaaaaaaa", "--wait", "--json").ok
    assert fake.keys() == ["launch --defer-placement", "place"]
    assert fake.calls()[0]["argv"][-3:] == ["--tools", "Read", "Write"]
    fake.assert_outputs_valid()


def test_steps_play_in_order_and_the_last_repeats(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    fake.script(
        "teardown",
        step(error_doc("not_found"), exit=10),
        step(teardown_doc()),
        step(teardown_doc()),
    )
    codes = [call(fake, "teardown", "ag-aaaaaaaa", "--json").returncode for _ in range(4)]
    assert codes == [10, 0, 0, 0]
    fake.assert_outputs_valid()


def test_show_has_one_script_per_agent(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    fake.script("show", step(error_doc("not_found"), exit=10))
    fake.script("show ag-bbbbbbbb", step(show_doc(agent_doc("ag-bbbbbbbb", status="parked"))))
    assert call(fake, "show", "ag-aaaaaaaa", "--no-liveness", "--json").returncode == 10
    assert call(fake, "show", "ag-bbbbbbbb", "--no-liveness", "--json").returncode == 0


def test_a_step_that_is_not_valid_is_refused_unless_it_says_so(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    with pytest.raises(ValidationError):
        fake.script("show", step({"agent": {}}))
    with pytest.raises(AssertionError):  # the deferred launch's agent must be launching
        fake.script("launch --defer-placement", step(deferred_doc(agent_doc(status="live"))))
    with pytest.raises(AssertionError):  # text needs unvalidated
        fake.script("place", step("hello"))
    fake.script("place", step("hello", unvalidated=True))
    fake.script("place", step({"x": 1}, unvalidated=True, exit=77))


def test_a_step_the_real_program_could_not_produce_is_refused(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    with pytest.raises(AssertionError):  # an exit launch --dry-run never ends with
        fake.script("launch --dry-run", step(dry_run_doc(), exit=14))
    with pytest.raises(AssertionError):  # not_found goes with exit 10
        fake.script("show", step(error_doc("not_found"), exit=12))
    with pytest.raises(AssertionError):  # the result's exit_code is the exit
        fake.script("place", step(result_doc("blocked"), exit=0))


def test_the_fake_refuses_calls_that_break_the_grammar(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    fake.script("launch", step(result_doc("done")))
    for argv in (
        ("launch", "--bogus", "--json"),
        ("launch", "--tools", "--json"),  # --tools needs at least one name
        ("place", "--json"),  # needs an agent id
        ("place", "ag-aaaaaaaa", "extra"),
        ("show", "--json"),
        ("teardown", "ag-aaaaaaaa", "--wait"),  # not a teardown flag
    ):
        result = call(fake, *argv)
        assert result.returncode == 2, argv
        assert "agent-spawn: error:" in result.stderr
    assert {c["key"] for c in fake.calls()} == {"<usage>"}
    envelope = json.loads(call(fake, "place", "--json").stdout)
    validate(envelope, "agent-spawn/cli/error.json")


def test_an_unscripted_call_exits_99_and_the_version_is_scripted_like_the_rest(
    tmp_path: Path,
) -> None:
    fake = FakeAgentSpawn(tmp_path)
    assert call(fake, "show", "ag-aaaaaaaa", "--json").returncode == 99
    fake.script("--version", version_step("0.99.1"))
    assert call(fake, "--version").stdout == "agent-spawn 0.99.1\n"


def test_sigterm_prints_the_on_term_document_and_exits_with_its_code(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    killed = result_doc("killed", end_reason="forwarded_term")
    pid_file = tmp_path / "pid"
    fake.script(
        "place",
        step(
            result_doc("done"),
            sleep=30,
            pid_file=pid_file,
            on_term={"stdout": killed, "exit": 15},
        ),
    )
    process = subprocess.Popen(
        [sys.executable, str(fake.program), "place", "ag-aaaaaaaa", "--wait", "--json"],
        env=fake.env(),
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pid_file.exists()
        process.send_signal(signal.SIGTERM)  # the exact child we started
        out, _ = process.communicate(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    assert process.returncode == 15
    assert json.loads(out)["outcome"] == "killed"
    wait_until_gone(int(pid_file.read_text()))
    fake.assert_outputs_valid()
    assert CallStatus.EXITED  # (the status type is the gateway's, used by the other fake tests)


# --- fidelity to agent-spawn's own parser and output (cli.py build_parser, output.py) -------------


def _usage(fake: FakeAgentSpawn, *argv: str):  # noqa: ANN202
    result = call(fake, *argv)
    assert result.returncode == 2, argv
    return result


def test_the_global_flags_come_before_or_after_the_subcommand_and_options_take_an_equals_value(
    tmp_path: Path,
) -> None:
    fake = FakeAgentSpawn(tmp_path)
    fake.script("show", step(show_doc()))
    ok = (
        ("--json", "--actor", "human:me", "show", "ag-aaaaaaaa", "--no-liveness"),
        ("--config=/x", "--verbose", "--quiet", "--yes", "show", "ag-aaaaaaaa", "--json"),
        ("show", "ag-aaaaaaaa", "--decision-id=-x", "--actor=auto:me", "--json"),
        ("--decision-id=a", "show", "--decision-id=b", "ag-aaaaaaaa"),
    )
    for argv in ok:
        assert call(fake, *argv).returncode == 0, argv
    assert fake.keys() == ["show"] * len(ok)


def test_a_decision_id_that_starts_with_a_dash_needs_the_equals_form(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    fake.script("show", step(show_doc()))
    result = _usage(fake, "show", "ag-aaaaaaaa", "--decision-id", "-x", "--json")
    assert "expected one argument" in result.stderr
    assert call(fake, "show", "ag-aaaaaaaa", "--decision-id=-x").returncode == 0


def test_usage_errors_carry_the_real_envelope_and_the_usage_text(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    result = _usage(
        fake, "--decision-id=d1", "teardown", "--json", "--state-dir", "/x", "ag-aaaaaaaa"
    )
    assert result.stderr.startswith("usage: agent-spawn teardown")
    assert "agent-spawn: error: --state-dir is only for internal commands" in result.stderr
    assert result.stdout.endswith("\n")
    envelope = json.loads(result.stdout)
    validate(envelope, "agent-spawn/cli/error.json")
    assert envelope["error"]["tool"] == "agent-spawn"
    assert envelope["error"]["decision_ids"] == ["d1"]
    assert "AGENT_ID" in _usage(fake, "show").stderr


def test_the_human_only_flags_need_an_explicit_human_actor(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    fake.script("teardown", step(teardown_doc()))
    for flag in ("--force", "--override-escalation"):
        assert "needs a human" in _usage(fake, "teardown", "ag-aaaaaaaa", flag).stderr
        assert (
            "needs a human"
            in _usage(fake, "teardown", "ag-aaaaaaaa", flag, "--actor", "auto:x").stderr
        )
        human = call(fake, "teardown", "ag-aaaaaaaa", flag, "--actor", "human:me")
        assert human.returncode == 0


def test_teardown_takes_its_real_flags(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    fake.script("teardown", step(teardown_doc()))
    head = "a" * 40
    argv = (
        "teardown",
        "ag-aaaaaaaa",
        "--merged-head",
        head,
        "--hook",
        "pre-teardown=true",
        "--hook=x=y",
    )
    assert call(fake, *argv).returncode == 0
    assert "--merged-head" in _usage(fake, "teardown", "ag-aaaaaaaa", "--merged-head", "abc").stderr


def test_choices_exclusive_pairs_ids_and_labels_follow_the_real_grammar(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    for argv in (
        ("launch", "--mode", "both"),
        ("launch", "--placement", "tab"),
        ("launch", "--prompt", "a", "--prompt-file", "b"),
        ("launch", "--promote", "--no-promote"),
        ("launch", "--auto-exit", "--no-auto-exit"),
        ("launch", "--implicit-done", "--no-implicit-done"),
        ("launch", "--label", "NoEquals"),
        ("show", "xyz"),  # fewer than 4 after the optional ag-
        ("show", "ag-AAAAAAAA"),
        ("show", "ag-aaaaaaaaa"),
    ):
        _usage(fake, *argv)


def test_version_is_a_top_level_flag_and_help_prints_help(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    fake.script("--version", version_step())
    assert call(fake, "--json", "--version").stdout == "agent-spawn 0.99.0\n"
    assert (
        "unrecognized arguments: --version"
        in _usage(fake, "show", "ag-aaaaaaaa", "--version").stderr
    )
    helped = call(fake, "show", "--help")
    assert helped.returncode == 0 and "AGENT_ID" in helped.stdout


def test_a_scripted_error_envelope_also_prints_its_stderr_line(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    fake.script("show", step(error_doc("not_found", "no agent ag-aaaaaaaa"), exit=10))
    result = call(fake, "show", "ag-aaaaaaaa", "--json")
    assert result.stderr == "agent-spawn: error: no agent ag-aaaaaaaa\n"
    assert result.stdout.endswith("\n")


def test_show_prints_liveness_checked_at_the_top_level_only() -> None:
    document = show_doc()
    assert document["liveness_checked"] is False
    assert "liveness_checked" not in document["agent"]
    validate(document, "agent-spawn/cli/show.json")


def test_the_exit_invariants_of_the_real_program_are_enforced(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    with pytest.raises((AssertionError, ValidationError)):  # confirmation_required is exit 13
        fake.script("teardown", step(error_doc("confirmation_required"), exit=12))
    fake.script("teardown", step(error_doc("confirmation_required"), exit=13))
    with pytest.raises((AssertionError, ValidationError)):  # show has no refusal
        fake.script("show", step(error_doc("refused", reason="live"), exit=20))
    with pytest.raises(
        (AssertionError, ValidationError)
    ):  # a non-zero exit of a plain command has an envelope
        fake.script("teardown", step(teardown_doc(), exit=12))
    with pytest.raises(
        (AssertionError, ValidationError)
    ):  # a dry run exits 20 exactly when would_refuse
        fake.script("launch --dry-run", step(dry_run_doc(), exit=20))
    with pytest.raises((AssertionError, ValidationError)):  # reason goes with refused only
        fake.script("teardown", step(error_doc("failed", reason="live"), exit=12))
    with pytest.raises(
        (AssertionError, ValidationError)
    ):  # candidates only for ambiguous, two at least
        fake.script("teardown", step(error_doc("ambiguous"), exit=21))
    with pytest.raises((AssertionError, ValidationError)):  # 130 is an interrupted launch only
        fake.script("place", step(error_doc("failed"), exit=130))


def test_an_interrupted_launch_exits_130_or_143(tmp_path: Path) -> None:
    fake = FakeAgentSpawn(tmp_path)
    interrupted = error_doc("launch_failed", details={"cause": "interrupted"})
    fake.script("launch", step(interrupted, exit=130))
    fake.script("place", step(interrupted, exit=143))
    fake.script("launch --defer-placement", step(interrupted, exit=130))
    with pytest.raises((AssertionError, ValidationError)):
        fake.script("launch", step(error_doc("launch_failed"), exit=130))
