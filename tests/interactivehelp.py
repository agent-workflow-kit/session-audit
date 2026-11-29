"""Helpers for the interactive retro tests (#40): a rig of the two fakes behind one gateway, the
claude-session ``status`` documents of a pending and a finished interactive run, and the scripts of
whole runs.

``MIN_AS`` is ``None`` in the build until PR 2 (the live verification): the one seam is a
monkeypatched ``asversion.MIN_AS``, set by ``Rig`` so the tests reach step 3 and later. Everything
agent-spawn does here is the PROPOSED interface (``tests/fake_agent_spawn.py``).
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from session_audit import asversion, cli, retrostate

from .fake_agent_spawn import (
    AGENT,
    CSID,
    DEFER_KEY,
    RETRO,
    FakeAgentSpawn,
    agent_doc,
    deferred_doc,
    dry_run_doc,
    exit_of,
    result_doc,
    show_doc,
    teardown_doc,
    tombstone_doc,
    version_step,
)
from .fake_agent_spawn import step as as_step
from .fake_claude_session import (
    FakeClaudeSession,
    forget_doc,
    plan_doc,
    status_doc,
    stop_doc,
)
from .fake_claude_session import step as cs_step
from .fake_claude_session import version_step as cs_version
from .ingesthelp import S1, S2, Corpus, Run
from .retrohelp import RetroGateway, ingested, seed
from .signalhelp import RealMonotonicGateway

__all__ = [
    "AGENT",
    "CSID",
    "RETRO",
    "Rig",
    "final_status",
    "pending_status",
]

MIN_AS = (0, 99, 0)


def pending_status(
    csid: str = CSID,
    *,
    retro_id: str = RETRO,
    agent_id: str = AGENT,
    run: int = 1,
    changes: dict[str, Any] | None = None,
    run_changes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """``status --json`` of the interactive run right after the deferred launch: pending, in the
    launch phase, interactive, third-party-reading, tainted, with the tool's labels."""
    doc = status_doc(
        csid,
        outcome=None,
        launch_kind="audit",
        labels=["kind=audit", "owner=session-audit", f"retro={retro_id}", f"agent={agent_id}"],
    )
    doc.update(tainted=True, pending=True, current_run=run, expires_at="2026-01-01T00:10:00Z")
    doc["run"].update(
        run=run,
        run_kind="audit",
        reads_third_party=True,
        implicit_done=False,
        mode="interactive",
        sandbox="required",
        sandbox_active=False,  # false for a pending run
        cwd=None,
        permission_profile=None,
        pending=True,
        expires_at="2026-01-01T00:10:00Z",
        started_at=None,
        session_started_at=None,
        state="starting",
        phase="launch",
        cost_usd=None,
        num_turns=None,
    )
    doc.update(changes or {})
    doc["run"].update(run_changes or {})
    return doc


def final_status(
    csid: str = CSID,
    outcome: str = "done",
    *,
    retro_id: str = RETRO,
    agent_id: str = AGENT,
    run: int = 1,
    sandbox_active: bool | None = True,
    artifact: bool = False,
    launch_phase: bool = False,
    end_reason: str | None = None,
    changes: dict[str, Any] | None = None,
    run_changes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """``status --json`` of the interactive run after it ended with ``outcome`` (no cost: an
    interactive run reports none). ``launch_phase`` is a run that ended before ``claude`` was
    spawned (``not-started``)."""
    doc = status_doc(
        csid,
        outcome="failed" if launch_phase else outcome,  # reshaped below
        launch_kind="audit",
        labels=["kind=audit", "owner=session-audit", f"retro={retro_id}", f"agent={agent_id}"],
        cost_usd=None,
        num_turns=None,
        sandbox_active=sandbox_active,
        artifact=artifact,
    )
    doc.update(tainted=True, current_run=run)
    doc["run"].update(
        run=run,
        run_kind="audit",
        reads_third_party=True,
        implicit_done=False,
        mode="interactive",
        sandbox="required",
        cwd=f"/state/sessions/{csid}/work",
    )
    if launch_phase:
        doc["state"] = "not-started"
        doc["run"].update(
            outcome="not-started",
            state="not-started",
            phase="launch",
            end_reason=end_reason or "never_adopted",
            exit_code=12,
            report=None,
            session_started_at=None,
            sandbox_active=False,
            cost_usd=None,
            num_turns=None,
        )
    doc.update(changes or {})
    doc["run"].update(run_changes or {})
    return doc


class Rig:
    """Both fakes behind one gateway, a corpus of two old sessions and the scripts of a whole run.

    ``MIN_AS`` is patched so the interactive mode is offered; the retro id is fixed (``RETRO``) so
    the scripted documents can carry the labels the tool sets."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        home: Path,
        *,
        retro_id: str = RETRO,
        offered: bool = True,
        real_clock: bool = False,
    ) -> None:
        self.monkeypatch = monkeypatch
        self.retro_id = retro_id
        if offered:  # False: the build as shipped, with ``MIN_AS`` unset
            monkeypatch.setattr(asversion, "MIN_AS", MIN_AS)
        self.ids = iter([retro_id, *(f"ra-{c * 8}" for c in "bcdefghijklmnopqrstuvwxyz")])
        monkeypatch.setattr(retrostate, "new_retro_id", lambda _gw: next(self.ids))
        # ``real_clock``: the waits (``FORWARD_WAIT`` and the like) measure real seconds
        self.gw = RealMonotonicGateway() if real_clock else RetroGateway()
        monkeypatch.setattr(self.gw, "machine_time_zone", lambda env: "UTC")
        (tmp_path / "fake-cs").mkdir()
        (tmp_path / "fake-as").mkdir()
        self.cs = FakeClaudeSession(tmp_path / "fake-cs")
        self.ag = FakeAgentSpawn(tmp_path / "fake-as")
        self.gw.fake = self.cs
        self.gw.agent = self.ag
        self.corpus = Corpus(home)
        self.cs.script("--version", cs_version())
        self.ag.script("--version", version_step())
        self.ag.script("launch --dry-run", as_step(self.plan()))

    # -- the plan -------------------------------------------------------------------------

    @staticmethod
    def claude_session_path() -> str:
        """What agent-spawn lists as the resolved claude-session: the very program the tool's own
        ``claude-session`` command name resolves to on ``PATH`` (the realpath is compared)."""
        found = shutil.which("claude-session")
        assert found is not None
        return os.path.realpath(found)

    def plan(self, **kwargs: Any) -> dict[str, Any]:
        kwargs.setdefault("claude_session", self.claude_session_path())
        return dry_run_doc(**kwargs)

    # -- the corpus -----------------------------------------------------------------------

    def corpus_ready(self, capsys: pytest.CaptureFixture[str]) -> None:
        seed(self.corpus, S1, "first secret prompt")
        seed(self.corpus, S2, "second", project="p2")
        ingested(capsys, self.gw)

    # -- running --------------------------------------------------------------------------

    def run(
        self,
        capsys: pytest.CaptureFixture[str],
        *flags: str,
        tty: bool = True,
        out_tty: bool | None = None,
        scope: tuple[str, ...] = ("--project", "/work"),
    ) -> Run:
        capsys.readouterr()
        code = cli.main(
            ["retro", "run", "--json", "--mode", "interactive", *scope, *flags],
            gateway=self.gw,
            stdin_is_tty=tty,
            stdout_is_tty=tty if out_tty is None else out_tty,
        )
        captured = capsys.readouterr()
        return Run(code, captured.out, captured.err)

    # -- scripts --------------------------------------------------------------------------

    def script_run(
        self,
        outcome: str = "done",
        *,
        sandbox: bool | None = True,
        artifact: bool = False,
        place_exit: int | None = None,
        bind: dict[str, Any] | None = None,
        agent: dict[str, Any] | None = None,
        teardown: bool = True,
    ) -> None:
        """Script a whole launch that ends with ``outcome``: the deferred launch, the bind check,
        ``place --wait``, the collect, the forget of the session and the teardown of the agent."""
        self.ag.script(
            DEFER_KEY, as_step(deferred_doc(agent if agent is not None else agent_doc()))
        )
        self.ag.script(
            "place",
            as_step(
                result_doc(outcome), exit=exit_of(outcome) if place_exit is None else place_exit
            ),
        )
        self.cs.script(
            "status",
            cs_step(bind if bind is not None else pending_status()),
            cs_step(
                final_status(outcome=outcome, sandbox_active=sandbox, artifact=artifact),
                unvalidated=sandbox is None,
            ),
        )
        self.cs.script("forget", cs_step(forget_doc(CSID)))
        self.cs.script("stop", cs_step(stop_doc(CSID)))
        if teardown:
            self.ag.script("show", as_step(show_doc(agent_doc(status="parked"))))
            self.ag.script("teardown", as_step(teardown_doc()))

    def headless_scripts(self) -> None:
        self.cs.script("start --dry-run", cs_step(plan_doc()))

    def keys(self) -> list[str]:
        return self.ag.keys()

    def cs_keys(self) -> list[str]:
        return [
            c["key"] for c in self.cs.calls() if c["key"] not in ("--version", "start --dry-run")
        ]


_ = tombstone_doc  # used by the cleanup tests
