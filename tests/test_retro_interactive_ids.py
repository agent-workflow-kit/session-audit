"""Interactive retro: what an id out of agent-spawn's printed text may be used for (#40, round 1).

An id recorded from ``launch_failed`` or from the deferred document is only grammar-checked until
``claude-session status`` shows this retro's labels on it; before that it gets no ``stop``, no
refund test, no ``forget --purge``. The agent-spawn side is the fake."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from session_audit import retrointeractive

from .fake_agent_spawn import (
    AGENT,
    CSID,
    RETRO,
    agent_doc,
    deferred_doc,
    error_doc,
    show_doc,
    teardown_doc,
)
from .fake_agent_spawn import step as as_step
from .fake_claude_session import forget_doc, stop_doc
from .fake_claude_session import step as cs_step
from .interactivehelp import Rig, final_status, pending_status
from .test_retro_launch import error_of, rows, the_retro

FOREIGN = ["kind=audit", "owner=somebody-else", "retro=ra-zzzzzzzz"]
TOUCHING = ("forget", "stop")  # claude-session calls that change a session


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _private_environment: Path) -> Rig:
    return Rig(monkeypatch, tmp_path, _private_environment)


def failed_launch(csid: str = CSID) -> dict[str, Any]:
    lower = {"code": "launch_failed", "csession_id": csid, "run": 1, "end_reason": "never_adopted"}
    return error_doc("launch_failed", "x", tool="claude-session", agent_id=AGENT, lower_error=lower)


def assert_untouched(rig: Rig) -> None:
    assert [k for k in rig.cs_keys() if k in TOUCHING] == []
    assert "teardown" not in rig.keys()


# --- R1: a foreign session id is never stopped, refunded, forgotten or purged -------------------


def test_a_launch_failed_session_without_this_retros_labels_is_recorded_skipped_and_left_alone(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("blocked")
    rig.ag.script("launch --defer-placement", as_step(failed_launch(), exit=12))
    rig.cs.script(
        "status",
        cs_step(
            final_status(launch_phase=True, outcome="not-started", changes={"labels": FOREIGN})
        ),
    )
    result = rig.run(capsys)
    error_of(result, 12, "session_not_started")
    home = rig.corpus.home
    assert [r["cleanup_state"] for r in rows(home, "retro_sessions")] == ["skipped"]
    assert [r["teardown_state"] for r in rows(home, "retro_agents")] == ["skipped"]
    assert len(rows(home, "retro_starts")) == 1  # not provably ours: no refund
    assert_untouched(rig)
    assert "left alone" in result.err


def test_a_launch_failed_session_whose_status_fails_is_unconfirmed_too(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("blocked")
    rig.ag.script("launch --defer-placement", as_step(failed_launch(), exit=12))
    rig.cs.script("status", cs_step("", exit=12, unvalidated=True))
    error_of(rig.run(capsys), 12, "session_not_started")
    assert [r["cleanup_state"] for r in rows(rig.corpus.home, "retro_sessions")] == ["skipped"]
    assert_untouched(rig)


def test_a_deferred_session_with_foreign_labels_is_never_stopped_or_purged(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done", bind=pending_status(changes={"labels": FOREIGN}))
    rig.cs.script("status", cs_step(pending_status(changes={"labels": FOREIGN})))
    error_of(rig.run(capsys), 12, "claude_session_error")
    home = rig.corpus.home
    assert "place" not in rig.keys()
    assert [r["cleanup_state"] for r in rows(home, "retro_sessions")] == ["skipped"]
    assert [r["teardown_state"] for r in rows(home, "retro_agents")] == ["skipped"]
    assert len(rows(home, "retro_starts")) == 1
    assert_untouched(rig)


def test_a_deferred_session_whose_status_cannot_be_read_is_never_stopped_or_purged(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done")
    rig.cs.script("status", cs_step("", exit=12, unvalidated=True))
    error_of(rig.run(capsys), 12, "claude_session_error")
    assert_untouched(rig)
    assert [r["cleanup_state"] for r in rows(rig.corpus.home, "retro_sessions")] == ["pending"]


def test_a_confirmed_session_that_fails_another_bind_check_is_stopped_and_purged(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done", bind=pending_status(run_changes={"mode": "headless"}))
    rig.cs.script("status", cs_step(pending_status(run_changes={"mode": "headless"})))
    error_of(rig.run(capsys), 12, "claude_session_error")
    assert "stop" in rig.cs_keys() and "forget" in rig.cs_keys()


# --- R2: a session id that validated_session refuses ends agent_spawn_error, never an assert -----


def test_a_deferred_csession_id_refused_by_the_session_check_ends_agent_spawn_error(
    rig: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done")
    monkeypatch.setattr(retrointeractive, "validated_session", lambda *a: None)
    rig.cs.script("status", cs_step(pending_status()))
    rig.ag.script("show", as_step(show_doc(agent_doc(status="parked"))))
    result = rig.run(capsys)
    error_of(result, 12, "agent_spawn_error")
    assert "Traceback" not in result.err
    home = rig.corpus.home
    row = the_retro(home)
    assert (row["state"], row["reason"]) == ("failed", "agent_spawn_error")
    assert (row["agent_id"], row["csession_id"]) == (AGENT, None)
    [agent] = rows(home, "retro_agents")
    assert agent["csession_id"] is None
    assert rows(home, "retro_sessions") == []
    assert "place" not in rig.keys()  # never placed, no window
    assert "stop" in rig.cs_keys()  # the pending run: labels confirmed, so stopped by its id
    assert "forget" not in rig.cs_keys()


def test_a_refused_csession_id_with_foreign_labels_is_not_even_stopped(
    rig: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done")
    monkeypatch.setattr(retrointeractive, "validated_session", lambda *a: None)
    rig.cs.script("status", cs_step(pending_status(changes={"labels": FOREIGN})))
    error_of(rig.run(capsys), 12, "agent_spawn_error")
    assert_untouched(rig)


# --- R4: an unusable document with an agent id goes the scraped path ----------------------------


def test_an_unusable_deferred_document_with_an_agent_id_records_the_agent_after_show(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done")
    rig.ag.script(
        "launch --defer-placement",
        as_step(deferred_doc(agent_doc(status="live")), unvalidated=True),
    )
    rig.ag.script("show", as_step(show_doc(agent_doc())))  # carries the retro's labels
    rig.cs.script("status", cs_step(pending_status()))
    error_of(rig.run(capsys), 12, "agent_spawn_error")
    home = rig.corpus.home
    assert the_retro(home)["agent_id"] == AGENT
    assert "show" in rig.keys() and "place" not in rig.keys()
    assert [r["teardown_state"] for r in rows(home, "retro_agents")] == ["done"]


def test_an_unusable_deferred_document_whose_agent_show_does_not_confirm_records_nothing(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done")
    rig.ag.script(
        "launch --defer-placement",
        as_step(deferred_doc(agent_doc(status="live")), unvalidated=True),
    )
    rig.ag.script(
        "show", as_step(show_doc(agent_doc(labels=["owner=session-audit", "retro=ra-zzzzzzzz"])))
    )
    error_of(rig.run(capsys), 12, "agent_spawn_error")
    assert rows(rig.corpus.home, "retro_agents") == []


def test_a_document_without_a_valid_agent_id_never_calls_show(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done")
    bad = deferred_doc(agent_doc("ag-AAAAAAAA"))
    rig.ag.script("launch --defer-placement", as_step(bad, unvalidated=True))
    error_of(rig.run(capsys), 12, "agent_spawn_error")
    assert "show" not in rig.keys()


# --- R5: --opt=value so an id that starts with "-" is not an option -----------------------------


def test_a_decision_id_that_starts_with_a_dash_reaches_agent_spawn_as_one_argv_item(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("blocked")
    error_of(rig.run(capsys, "--decision-id=-x"), 13)
    [real] = [c for c in rig.ag.calls() if c["key"] == "launch --defer-placement"]
    assert "--decision-id=-x" in real["argv"]
    assert "<usage>" not in rig.keys()  # the fake would have refused a split option
    teardown = [c for c in rig.ag.calls() if c["key"] == "teardown"][0]
    assert any(a.startswith("--actor=") for a in teardown["argv"])


# --- R7: quiet means no warning ------------------------------------------------------------------


def test_a_refused_id_of_a_launch_failed_is_silent_but_a_refused_deferred_id_warns(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("blocked")
    error_of(rig.run(capsys), 13)  # the first retro records AGENT and CSID
    rig.script_run(
        "blocked",
        bind=pending_status(retro_id="ra-bbbbbbbb"),
        agent=agent_doc(labels=["owner=session-audit", "retro=ra-bbbbbbbb"]),
    )
    warned = rig.run(capsys, "--again")
    error_of(warned, 12, "agent_spawn_error")
    assert "was refused" in warned.err
    rig.ag.script("launch --defer-placement", as_step(failed_launch(), exit=12))
    rig.cs.script(
        "status",
        cs_step(final_status(retro_id="ra-cccccccc", launch_phase=True, outcome="not-started")),
    )
    quiet = rig.run(capsys, "--again")
    error_of(quiet, 12, "session_not_started")
    assert "was refused" not in quiet.err


_ = (RETRO, forget_doc, stop_doc, teardown_doc)
