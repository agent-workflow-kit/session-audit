"""SIGTERM during the three interactive launch steps (#40): 16a (the deferred launch), 16b (the
bind check) and 16c (``place --wait``). The signal reaches the exact ``place`` child once; every
path stops what exists, forgets the session before the agent is torn down, and exits 128+n."""

from __future__ import annotations

import os
import signal
from pathlib import Path
from typing import Any

import pytest

from .fake_agent_spawn import result_doc
from .fake_agent_spawn import step as as_step
from .interactivehelp import Rig
from .test_retro_launch import rows, the_retro


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _private_environment: Path) -> Rig:
    return Rig(monkeypatch, tmp_path, _private_environment)


def fire_before(rig: Rig, needle: str, sig: signal.Signals = signal.SIGTERM) -> list[str]:
    """Send ``sig`` to this process just before the first call whose argv holds ``needle``."""
    seen: list[str] = []
    real_run, real_spawn = rig.gw.run, rig.gw.spawn

    def fire(argv: Any) -> None:
        if needle in argv and not seen:
            seen.append(needle)
            os.kill(os.getpid(), sig)

    def run(argv: Any, **kwargs: Any) -> Any:
        fire(argv)
        return real_run(argv, **kwargs)

    def spawn(argv: Any, **kwargs: Any) -> Any:
        fire(argv)
        return real_spawn(argv, **kwargs)

    rig.monkeypatch.setattr(rig.gw, "run", run)
    rig.monkeypatch.setattr(rig.gw, "spawn", spawn)
    return seen


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
@pytest.mark.parametrize("needle", ["--defer-placement", "place"])
def test_a_signal_at_16a_or_16c_cancels_the_retro_and_exits_128_plus_n(
    rig: Rig, capsys: pytest.CaptureFixture[str], sig: signal.Signals, needle: str
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("blocked")
    fire_before(rig, needle, sig)
    result = rig.run(capsys)
    assert (result.code, result.out) == (128 + int(sig), "")
    row = the_retro(rig.corpus.home)
    assert (row["state"], row["reason"]) == ("canceled", "interrupted")
    # whatever exists is ended: the session forgotten, then the agent torn down
    for session in rows(rig.corpus.home, "retro_sessions"):
        assert session["cleanup_state"] == "done"
    for agent in rows(rig.corpus.home, "retro_agents"):
        assert agent["teardown_state"] == "done"
    order = [k for k in [*rig.cs_keys(), *rig.keys()] if k in ("forget", "teardown")]
    assert order in ([], ["forget", "teardown"], ["forget"])


def test_a_signal_during_place_reaches_the_child_and_the_run_is_canceled(
    rig: Rig, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("blocked")
    killed = result_doc("killed", end_reason="forwarded_term")
    rig.ag.script(
        "place",
        as_step(
            result_doc("done"),
            sleep=30,
            pid_file=tmp_path / "place.pid",
            on_term={"stdout": killed, "exit": 15},
        ),
    )
    real_spawn = rig.gw.spawn

    def spawn(argv: Any, **kwargs: Any) -> Any:
        handle = real_spawn(argv, **kwargs)
        if "place" in argv:
            import time

            deadline = time.monotonic() + 15
            while not (tmp_path / "place.pid").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            os.kill(os.getpid(), signal.SIGTERM)
        return handle

    rig.monkeypatch.setattr(rig.gw, "spawn", spawn)
    result = rig.run(capsys)
    assert (result.code, result.out) == (143, "")
    row = the_retro(rig.corpus.home)
    assert (row["state"], row["reason"]) == ("canceled", "interrupted")
    assert [r["teardown_state"] for r in rows(rig.corpus.home, "retro_agents")] == ["done"]
    assert [r["cleanup_state"] for r in rows(rig.corpus.home, "retro_sessions")] == ["done"]


def test_a_signal_at_16b_stops_the_pending_run_by_id(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("blocked")
    fire_before(rig, "status")
    result = rig.run(capsys)
    assert result.code == 143
    assert "place" not in rig.keys()  # never placed
    assert "stop" in rig.cs_keys()
    row = the_retro(rig.corpus.home)
    assert (row["state"], row["reason"]) == ("canceled", "interrupted")
