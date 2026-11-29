"""Housekeeping recovery of an interactive retro (#40): the recorded session is recovered exactly
as a headless one (status, stop, forget --purge), then the recorded agent is torn down after the
session's forget. A retro with only an agent id needs no claude-session; a session without the
tool's labels skips both rows."""

from __future__ import annotations

from pathlib import Path

import pytest

from session_audit import asversion

from .fake_agent_spawn import (
    AGENT,
    FakeAgentSpawn,
    agent_doc,
    show_doc,
    teardown_doc,
    version_step,
)
from .fake_agent_spawn import step as as_step
from .fake_claude_session import (
    FakeClaudeSession,
    plan_doc,
)
from .fake_claude_session import step as cs_step
from .fake_claude_session import (
    version_step as cs_version,
)
from .ingesthelp import Corpus, connect
from .recoveryhelp import (
    CSID,
    housekeep,
    keys,
    orphan,
    plant_session,
    retro_rows,
    script_cleanup,
    script_status,
    session_rows,
)
from .retrohelp import RETRO, RetroGateway


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> RetroGateway:
    gateway = RetroGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    monkeypatch.setattr(asversion, "MIN_AS", (0, 99, 0))
    return gateway


@pytest.fixture
def corpus(_private_environment: Path) -> Corpus:
    return Corpus(_private_environment)


@pytest.fixture
def cs(gw: RetroGateway, tmp_path: Path) -> FakeClaudeSession:
    (tmp_path / "fake").mkdir()
    fake = FakeClaudeSession(tmp_path / "fake")
    fake.script("--version", cs_version())
    fake.script("start --dry-run", cs_step(plan_doc()))
    gw.fake = fake
    return fake


@pytest.fixture
def ag(gw: RetroGateway, tmp_path: Path) -> FakeAgentSpawn:
    (tmp_path / "fake-as").mkdir()
    fake = FakeAgentSpawn(tmp_path / "fake-as")
    fake.script("--version", version_step())
    gw.agent = fake
    return fake


def interactive_orphan(corpus: Corpus, *, csid: str | None = CSID) -> None:
    """A dead interactive run that recorded its agent (and, usually, its session)."""
    if csid is not None:
        plant_session(corpus.home, csid, RETRO)
    orphan(corpus.home, RETRO, csid=csid, mode="interactive", agent_id=AGENT)
    conn = connect(corpus.home)
    try:
        conn.execute(
            "INSERT INTO retro_agents (agent_id, retro_id, csession_id, teardown_state, created_at)"
            " VALUES (?, ?, ?, 'pending', 1)",
            (AGENT, RETRO, csid),
        )
        conn.commit()
    finally:
        conn.close()


def agent_state(corpus: Corpus) -> str:
    conn = connect(corpus.home)
    try:
        return str(conn.execute("SELECT teardown_state FROM retro_agents").fetchone()[0])
    finally:
        conn.close()


def test_the_session_is_recovered_as_a_headless_one_and_the_agent_is_torn_down_after(
    gw: RetroGateway, corpus: Corpus, cs: FakeClaudeSession, ag: FakeAgentSpawn
) -> None:
    interactive_orphan(corpus)
    script_status(cs, live=True)
    script_cleanup(cs)
    ag.script("show", as_step(show_doc(agent_doc(status="parked"))))
    ag.script("teardown", as_step(teardown_doc()))
    assert housekeep(gw, corpus).recovered == [RETRO]
    assert keys(cs) == ["status", "stop", "forget"]
    assert ag.keys() == ["show", "teardown"]
    row = retro_rows(corpus.home)[RETRO]
    assert (row["state"], row["reason"]) == ("failed", "runner_lost")
    assert session_rows(corpus.home)[CSID]["cleanup_state"] == "done"
    assert agent_state(corpus) == "done"


def test_a_retro_with_only_an_agent_id_needs_no_claude_session(
    gw: RetroGateway, corpus: Corpus, cs: FakeClaudeSession, ag: FakeAgentSpawn
) -> None:
    interactive_orphan(corpus, csid=None)
    ag.script("show", as_step(show_doc(agent_doc(csession_id=None, status="parked"))))
    ag.script("teardown", as_step(teardown_doc()))
    assert housekeep(gw, corpus).recovered == [RETRO]
    assert keys(cs) == []
    assert ag.keys() == ["show", "teardown"]
    assert agent_state(corpus) == "done"


def test_a_session_without_the_tools_labels_skips_the_session_row_and_the_agent_row(
    gw: RetroGateway, corpus: Corpus, cs: FakeClaudeSession, ag: FakeAgentSpawn
) -> None:
    interactive_orphan(corpus)
    script_status(cs, labels=["owner=someone-else"])
    script_cleanup(cs)
    assert housekeep(gw, corpus).recovered == [RETRO]
    assert "forget" not in keys(cs) and "stop" not in keys(cs)
    assert session_rows(corpus.home)[CSID]["cleanup_state"] == "skipped"
    assert agent_state(corpus) == "skipped"
    assert ag.calls() == []  # agent-spawn's plain forget must never reach that session


def test_without_agent_spawn_the_agent_row_waits_for_a_later_housekeeping(
    gw: RetroGateway, corpus: Corpus, cs: FakeClaudeSession, ag: FakeAgentSpawn
) -> None:
    interactive_orphan(corpus)
    script_status(cs, live=False)
    script_cleanup(cs)
    ag.script("--version", version_step("0.50.0"))  # older than the floor
    assert housekeep(gw, corpus).recovered == [RETRO]
    assert session_rows(corpus.home)[CSID]["cleanup_state"] == "done"
    assert agent_state(corpus) == "pending" and ag.keys() == []
    ag.script("--version", version_step())
    ag.script("show", as_step(show_doc(agent_doc(status="parked"))))
    ag.script("teardown", as_step(teardown_doc()))
    housekeep(gw, corpus)
    assert agent_state(corpus) == "done"
