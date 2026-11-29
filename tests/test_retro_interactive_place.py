"""``retro run --mode interactive``: the bind check (16b) and ``place --wait`` with the Outcome
mapping (16c) (#40). Everything agent-spawn does is the PROPOSED interface (see the fake)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from .fake_agent_spawn import (
    AGENT,
    CSID,
    DEFER_KEY,
    agent_doc,
    deferred_doc,
    error_doc,
    exit_of,
    result_doc,
    show_doc,
    teardown_doc,
)
from .fake_agent_spawn import step as as_step
from .fake_claude_session import forget_doc, stop_doc
from .fake_claude_session import step as cs_step
from .interactivehelp import Rig, final_status, pending_status
from .test_retro_launch import error_of, rows, the_retro


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _private_environment: Path) -> Rig:
    return Rig(monkeypatch, tmp_path, _private_environment)


# --- 16c: the Outcome mapping -------------------------------------------------------------------

MAPPED: list[tuple[str, str, str]] = [
    ("blocked", "escalated", "session_blocked"),
    ("needs-input", "escalated", "session_needs_input"),
    ("failed", "failed", "session_failed"),
    ("exited-unreported", "failed", "session_failed"),
    ("timeout", "failed", "session_failed"),
    ("lost", "failed", "session_failed"),
]


@pytest.mark.parametrize(("outcome", "state", "reason"), MAPPED, ids=[m[0] for m in MAPPED])
def test_every_session_outcome_of_place_maps_to_the_state_and_reason_of_the_table(
    rig: Rig, capsys: pytest.CaptureFixture[str], outcome: str, state: str, reason: str
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run(outcome)
    result = rig.run(capsys)
    assert result.code == exit_of(outcome)
    row = the_retro(rig.corpus.home)
    assert (row["state"], row["reason"]) == (state, reason)
    assert [r["cleanup_state"] for r in rows(rig.corpus.home, "retro_sessions")] == ["done"]
    assert [r["teardown_state"] for r in rows(rig.corpus.home, "retro_agents")] == ["done"]
    assert len(rows(rig.corpus.home, "retro_starts")) == 1  # it reached the model: no refund


@pytest.mark.parametrize("stdout", ["not json", "[]", '{"outcome": "done"}'])
def test_an_unparseable_place_result_is_agent_spawn_error_and_the_run_is_not_refunded(
    rig: Rig, capsys: pytest.CaptureFixture[str], stdout: str
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done")
    rig.ag.script("place", as_step(stdout, exit=0, unvalidated=True))
    error_of(rig.run(capsys), 12, "agent_spawn_error")
    assert the_retro(rig.corpus.home)["reason"] == "agent_spawn_error"


def test_a_place_exit_that_disagrees_with_its_result_is_agent_spawn_error(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done")
    rig.ag.script("place", as_step(result_doc("blocked"), exit=0, unvalidated=True))
    error_of(rig.run(capsys), 12, "agent_spawn_error")


def test_a_handoff_failure_that_never_reached_the_model_is_refunded_after_the_stop(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done")
    failed = error_doc("handoff_failed", "x", tool="termctl", lower_code="x", lower_error={"a": 1})
    rig.ag.script("place", as_step(failed, exit=12))
    rig.cs.script("status", cs_step(pending_status()), cs_step(pending_status()))
    error_of(rig.run(capsys), 12, "session_not_started")
    assert "stop" in rig.cs_keys()
    assert rows(rig.corpus.home, "retro_starts") == []  # the run is still pending: refunded


# --- 16b: the bind check ------------------------------------------------------------------------

BAD_BINDS: dict[str, dict[str, Any]] = {
    "other_run": {"changes": {"current_run": 2}},
    "not_pending": {"run_changes": {"pending": False}},
    "headless": {"run_changes": {"mode": "headless"}},
    "first_party": {"run_changes": {"reads_third_party": False}},
    "not_tainted": {"changes": {"tainted": False}},
    "implicit_done": {"run_changes": {"implicit_done": True}},
    "other_sandbox": {"run_changes": {"sandbox": "preferred"}},
    "no_owner_label": {"changes": {"labels": ["retro=ra-aaaaaaaa", f"agent={AGENT}"]}},
    "other_retro": {
        "changes": {"labels": ["owner=session-audit", "retro=ra-zzzzzzzz", f"agent={AGENT}"]}
    },
    "other_agent": {
        "changes": {"labels": ["owner=session-audit", "retro=ra-aaaaaaaa", "agent=ag-bbbbbbbb"]}
    },
}


@pytest.mark.parametrize("changes", BAD_BINDS.values(), ids=BAD_BINDS.keys())
def test_a_bind_check_that_fails_stops_the_pending_run_and_ends_claude_session_error(
    rig: Rig, capsys: pytest.CaptureFixture[str], changes: dict[str, Any]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done", bind=pending_status(**changes), teardown=True)
    error_of(rig.run(capsys), 12, "claude_session_error")
    assert rig.keys().count("place") == 0  # never placed
    assert "stop" in rig.cs_keys()
    stop = [c for c in rig.cs.calls() if c["key"] == "stop"][0]
    assert CSID in stop["argv"]
    assert [r["teardown_state"] for r in rows(rig.corpus.home, "retro_agents")] == ["done"]


def test_a_pending_runs_null_cwd_and_permission_profile_do_not_fail_the_bind_check(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run(
        "blocked", bind=pending_status(run_changes={"cwd": None, "permission_profile": None})
    )
    error_of(rig.run(capsys), 13, "session_blocked")


def test_a_collect_in_another_cwd_than_the_launch_fails_the_retro(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done")
    rig.cs.script(
        "status",
        cs_step(pending_status()),
        cs_step(final_status(run_changes={"cwd": "/somewhere/else"})),
    )
    result = rig.run(capsys)
    assert result.code != 0
    assert the_retro(rig.corpus.home)["state"] != "done"


# --- the sandbox rule ---------------------------------------------------------------------------


def test_a_done_run_whose_sandbox_was_not_active_is_not_a_done_retro(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done", sandbox=False, artifact=True)
    result = rig.run(capsys)
    assert result.code != 0
    assert the_retro(rig.corpus.home)["state"] != "done"


_ = (DEFER_KEY, agent_doc, deferred_doc, show_doc, teardown_doc, forget_doc, stop_doc)
