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
    result_doc,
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
