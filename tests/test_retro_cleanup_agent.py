"""``cleanup_agent(ra)``: the idempotent teardown of one ``retro_agents`` row (#40). The agent is
torn down only after its session row was forgotten, only when ``show`` says it carries the retro's
labels, and never while its retro still owns it. The agent-spawn side is the fake (PROPOSED
interface only for the deferred launch; ``show`` and ``teardown`` are real commands)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from session_audit.retrocleanup import cleanup_agent, load_agent_row

from .fake_agent_spawn import (
    AGENT,
    FakeAgentSpawn,
    agent_doc,
    error_doc,
    show_doc,
    teardown_doc,
    tombstone_doc,
    version_step,
)
from .fake_agent_spawn import step as as_step
from .ingesthelp import Corpus, connect
from .recoveryhelp import CSID, ensure_store, plant_session
from .retrohelp import RETRO, RetroGateway, add_retro, retro_ctx

KEY = "k" * 64


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> RetroGateway:
    gateway = RetroGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    return gateway


@pytest.fixture
def corpus(_private_environment: Path) -> Corpus:
    return Corpus(_private_environment)


@pytest.fixture
def ag(gw: RetroGateway, tmp_path: Path) -> FakeAgentSpawn:
    (tmp_path / "fake-as").mkdir()
    fake = FakeAgentSpawn(tmp_path / "fake-as")
    gw.agent = fake
    return fake


def plant_agent(
    home: Path,
    agent_id: str = AGENT,
    retro_id: str = RETRO,
    csid: str | None = None,
    state: str = "pending",
) -> None:
    ensure_store(home)
    conn = connect(home)
    try:
        conn.execute(
            "INSERT INTO retro_agents (agent_id, retro_id, csession_id, teardown_state, created_at)"
            " VALUES (?, ?, ?, ?, 1)",
            (agent_id, retro_id, csid, state),
        )
        conn.commit()
    finally:
        conn.close()


def run(
    gw: RetroGateway,
    corpus: Corpus,
    *,
    agent_id: str = AGENT,
    as_ok: bool = True,
    actor: str = "auto:session-audit",
) -> str:
    ctx = retro_ctx(gw, corpus)
    store = ctx.store()
    try:
        row = load_agent_row(store, agent_id)
        assert row is not None
        return cleanup_agent(ctx, store, row, None, actor=actor, as_ok=lambda: as_ok)
    finally:
        ctx.close()


def state_of(corpus: Corpus) -> str:
    conn = connect(corpus.home)
    try:
        return conn.execute("SELECT teardown_state FROM retro_agents").fetchone()[0]
    finally:
        conn.close()


def parked() -> dict[str, Any]:
    return show_doc(agent_doc(status="parked", csession_id=None))  # a row with no session id


def test_a_parked_agent_with_the_retros_labels_is_torn_down(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn
) -> None:
    plant_agent(corpus.home)
    ag.script("show", as_step(parked()))
    ag.script("teardown", as_step(teardown_doc()))
    assert run(gw, corpus) == "done" and state_of(corpus) == "done"
    assert ag.keys() == ["show", "teardown"]
    show, teardown = ag.calls()
    assert show["argv"] == ["show", AGENT, "--no-liveness", "--json"]
    assert teardown["argv"] == ["teardown", AGENT, "--actor=auto:session-audit", "--json"]


def test_a_done_row_is_returned_without_a_call(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn
) -> None:
    plant_agent(corpus.home, state="done")
    assert run(gw, corpus) == "done"
    assert ag.calls() == []


def test_an_unknown_agent_or_a_tombstone_is_done_without_a_teardown(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn
) -> None:
    plant_agent(corpus.home)
    ag.script("show", as_step(error_doc("not_found"), exit=10))
    assert run(gw, corpus) == "done" and ag.keys() == ["show"]


def test_a_tombstone_is_done_without_a_teardown(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn
) -> None:
    plant_agent(corpus.home)
    ag.script("show", as_step(tombstone_doc()))
    assert run(gw, corpus) == "done" and ag.keys() == ["show"]


@pytest.mark.parametrize(
    "labels",
    [["owner=other", f"retro={RETRO}"], ["owner=session-audit", "retro=ra-zzzzzzzz"], []],
    ids=["other_owner", "other_retro", "no_labels"],
)
def test_an_agent_without_the_retros_labels_is_skipped_and_never_torn_down(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn, labels: list[str]
) -> None:
    plant_agent(corpus.home)
    ag.script("show", as_step(show_doc(agent_doc(status="parked", labels=labels))))
    assert run(gw, corpus) == "skipped" and state_of(corpus) == "skipped"
    assert ag.keys() == ["show"]


@pytest.mark.parametrize(
    "shown",
    [(error_doc("failed"), 12), ("garbage", 0), (show_doc(agent_doc("ag-bbbbbbbb")), 0)],
    ids=["show_fails", "unparseable", "other_agent"],
)
def test_a_show_that_cannot_be_trusted_leaves_the_row_pending(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn, shown: tuple[Any, int]
) -> None:
    plant_agent(corpus.home)
    ag.script("show", as_step(shown[0], exit=shown[1], unvalidated=True))
    assert run(gw, corpus) == "pending" and state_of(corpus) == "pending"
    assert ag.keys() == ["show"]


@pytest.mark.parametrize(
    ("code", "exit_", "state"),
    [("vetoed", 11, "pending"), ("escalated", 13, "pending"), ("failed", 12, "pending"),
     ("not_found", 10, "done")],
)  # fmt: skip
def test_the_teardown_exit_decides_the_state(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn, code: str, exit_: int, state: str
) -> None:
    plant_agent(corpus.home)
    ag.script("show", as_step(parked()))
    ag.script("teardown", as_step(error_doc(code), exit=exit_, unvalidated=True))
    assert run(gw, corpus) == state and state_of(corpus) == state


def test_agent_spawn_missing_or_too_old_defers_the_teardown(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn
) -> None:
    plant_agent(corpus.home)
    assert run(gw, corpus, as_ok=False) == "pending"
    assert ag.calls() == []


# --- the session row comes first ----------------------------------------------------------------


def test_the_agent_waits_while_its_session_row_is_not_forgotten(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn
) -> None:
    plant_session(corpus.home)
    plant_agent(corpus.home, csid=CSID)
    assert run(gw, corpus) == "pending"
    assert ag.calls() == []  # a plain forget by teardown must never come before the purge


def test_a_forgotten_session_lets_the_teardown_go_on(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn
) -> None:
    plant_session(corpus.home, state="done", forgotten_at=5)
    plant_agent(corpus.home, csid=CSID)
    ag.script("show", as_step(parked()))
    ag.script("teardown", as_step(teardown_doc()))
    assert run(gw, corpus) == "done"


def test_a_skipped_session_row_skips_the_agent_without_a_call(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn
) -> None:
    plant_session(corpus.home, state="skipped")
    plant_agent(corpus.home, csid=CSID)
    assert run(gw, corpus) == "skipped" and state_of(corpus) == "skipped"
    assert ag.calls() == []


def test_a_removed_session_row_does_not_hold_the_agent(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn
) -> None:
    plant_agent(corpus.home, csid=CSID)  # no retro_sessions row: its cleanup ended
    ag.script("show", as_step(parked()))
    ag.script("teardown", as_step(teardown_doc()))
    assert run(gw, corpus) == "done"


# --- the retro that owns the agent ---------------------------------------------------------------


def test_a_retro_that_is_not_final_still_owns_its_agent(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn
) -> None:
    ensure_store(corpus.home)
    add_retro(corpus.home, KEY, state="running", agent_id=AGENT)
    plant_agent(corpus.home)
    assert run(gw, corpus) == "pending"
    assert ag.calls() == []


def test_a_final_retro_that_records_another_agent_skips_the_row(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn
) -> None:
    ensure_store(corpus.home)
    add_retro(corpus.home, KEY, state="failed", agent_id="ag-bbbbbbbb")
    plant_agent(corpus.home)
    assert run(gw, corpus) == "skipped"
    assert ag.calls() == []


def test_a_final_retro_that_records_the_agent_lets_the_teardown_go_on(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn
) -> None:
    ensure_store(corpus.home)
    add_retro(corpus.home, KEY, state="failed", agent_id=AGENT)
    plant_agent(corpus.home)
    ag.script("show", as_step(parked()))
    ag.script("teardown", as_step(teardown_doc()))
    assert run(gw, corpus) == "done"


@pytest.mark.parametrize(("agent_id", "retro_id"), [("ag-short", RETRO), (AGENT, "ra-bad")])
def test_a_malformed_row_is_skipped_without_a_call(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn, agent_id: str, retro_id: str
) -> None:
    ensure_store(corpus.home)
    conn = connect(corpus.home)
    try:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        conn.execute(
            "INSERT INTO retro_agents (agent_id, retro_id, teardown_state, created_at) "
            "VALUES (?, ?, 'pending', 1)",
            (agent_id, retro_id),
        )
        conn.commit()
    finally:
        conn.close()
    assert run(gw, corpus, agent_id=agent_id) == "skipped"
    assert ag.calls() == []


# --- housekeeping retries the pending rows ------------------------------------------------------


def housekeeping(gw: RetroGateway, corpus: Corpus) -> None:
    from .recoveryhelp import housekeep

    housekeep(gw, corpus)


def test_housekeeping_tears_down_a_pending_agent_row_of_a_deleted_retro(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    from session_audit import asversion

    monkeypatch.setattr(asversion, "MIN_AS", (0, 99, 0))
    ag.script("--version", version_step())
    plant_agent(corpus.home)
    ag.script("show", as_step(parked()))
    ag.script("teardown", as_step(teardown_doc()))
    housekeeping(gw, corpus)
    assert state_of(corpus) == "done"
    assert ag.keys() == ["show", "teardown"]


def test_housekeeping_leaves_the_row_alone_when_agent_spawn_is_not_offered(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn
) -> None:
    plant_agent(corpus.home)  # MIN_AS is None in the build: no call at all
    housekeeping(gw, corpus)
    assert state_of(corpus) == "pending" and ag.calls() == []


def test_housekeeping_defers_the_row_when_agent_spawn_is_older_than_the_floor(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn, monkeypatch: pytest.MonkeyPatch
) -> None:
    from session_audit import asversion

    monkeypatch.setattr(asversion, "MIN_AS", (0, 99, 0))
    ag.script("--version", version_step("0.50.0"))
    plant_agent(corpus.home)
    housekeeping(gw, corpus)
    assert state_of(corpus) == "pending" and ag.keys() == []  # only the version was asked


# --- the session agent-spawn would forget must be the row's own ---------------------------


@pytest.mark.parametrize(
    "row_csid", [None, "cs-bbbbbbbb"], ids=["row_has_no_session", "row_has_another_session"]
)
def test_an_agent_whose_session_is_not_the_rows_is_skipped_and_never_torn_down(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn, row_csid: str | None
) -> None:
    plant_agent(corpus.home, csid=row_csid)
    ag.script("show", as_step(show_doc(agent_doc(status="parked", csession_id=CSID))))
    assert run(gw, corpus) == "skipped" and state_of(corpus) == "skipped"
    assert ag.keys() == ["show"]  # no teardown: its plain forget would reach an unrecorded session


def test_an_agent_with_no_session_in_show_is_torn_down_when_the_row_has_one(
    gw: RetroGateway, corpus: Corpus, ag: FakeAgentSpawn
) -> None:
    plant_agent(corpus.home, csid=CSID)  # no retro_sessions row: its cleanup ended
    ag.script("show", as_step(show_doc(agent_doc(status="parked", csession_id=None))))
    ag.script("teardown", as_step(teardown_doc()))
    assert run(gw, corpus) == "done"


# --- skipping a session row that is not active changes nothing else -------------


@pytest.mark.parametrize("state", ["done", "skipped"])
def test_skipping_a_session_row_that_is_already_final_leaves_its_agent_rows_pending(
    gw: RetroGateway, corpus: Corpus, state: str
) -> None:
    from session_audit.retrocleanup import set_cleanup_state

    plant_session(corpus.home, state=state)
    plant_agent(corpus.home, csid=CSID)
    ctx = retro_ctx(gw, corpus)
    try:
        set_cleanup_state(ctx.store(), None, CSID, "skipped")
    finally:
        ctx.close()
    assert state_of(corpus) == "pending"


def test_skipping_an_active_session_row_skips_its_pending_agent_rows(
    gw: RetroGateway, corpus: Corpus
) -> None:
    from session_audit.retrocleanup import set_cleanup_state

    plant_session(corpus.home)
    plant_agent(corpus.home, csid=CSID)
    ctx = retro_ctx(gw, corpus)
    try:
        set_cleanup_state(ctx.store(), None, CSID, "skipped")
    finally:
        ctx.close()
    assert state_of(corpus) == "skipped"
