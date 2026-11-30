"""SIGTERM during the three interactive launch steps (#40): 16a (the deferred launch), 16b (the
bind check) and 16c (``place --wait``). The signal reaches the exact ``place`` child once; every
path stops what exists, forgets the session before the agent is torn down, and exits 128+n."""

from __future__ import annotations

import os
import signal
import time
from pathlib import Path
from typing import Any

import pytest

from session_audit import retrolaunch

from .fake_agent_spawn import CSID, result_doc
from .fake_agent_spawn import step as as_step
from .interactivehelp import Rig
from .test_retro_launch import rows, the_retro


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _private_environment: Path) -> Rig:
    return Rig(monkeypatch, tmp_path, _private_environment)


def fire_before(rig: Rig, needle: str, sig: signal.Signals = signal.SIGTERM) -> list[str]:
    """Send ``sig`` to this process at the call whose argv holds ``needle``: just before a ``run``
    call, and for a spawned child (``place``) right after the child has logged its start. The tool
    forwards a signal to that child on its first poll; a child still starting up (a loaded
    machine) would die before it wrote its log line, and the test would see no ``place`` call."""
    seen: list[str] = []
    real_run, real_spawn = rig.gw.run, rig.gw.spawn

    def fire(argv: Any) -> None:
        if needle in argv and not seen:
            seen.append(needle)
            os.kill(os.getpid(), sig)

    def logged(needle: str) -> None:
        deadline = time.monotonic() + 15
        while needle not in rig.keys() and time.monotonic() < deadline:
            time.sleep(0.01)

    def run(argv: Any, **kwargs: Any) -> Any:
        fire(argv)
        return real_run(argv, **kwargs)

    def spawn(argv: Any, **kwargs: Any) -> Any:
        handle = real_spawn(argv, **kwargs)
        if needle in argv and not seen:
            logged(needle)  # the child is running (it logged its start) before the signal lands
            fire(argv)
        return handle

    rig.monkeypatch.setattr(rig.gw, "run", run)
    rig.monkeypatch.setattr(rig.gw, "spawn", spawn)
    return seen


SIGNALS = [signal.SIGTERM, signal.SIGINT, signal.SIGHUP]

# what a signal at the point leaves behind, in the order the calls that change something are made:
# the pending run is stopped by its id (16a, 16b; 16c's child ends by itself), the session is
# forgotten, then the agent is torn down
TOUCHES = {"--defer-placement": ["stop", "forget", "teardown"], "place": ["forget", "teardown"]}


def touching_calls(rig: Rig) -> list[str]:
    """``stop``, ``forget`` and ``teardown`` calls of the run, in the order they started (the id of
    a logged call ends with the nanosecond it started at, one clock for both fakes)."""
    calls = [c for c in rig.cs.calls() if c["key"] in ("stop", "forget")]
    calls += [c for c in rig.ag.calls() if c["key"] == "teardown"]
    calls.sort(key=lambda c: int(c["id"].rsplit("-", 1)[1]))
    return [c["key"] for c in calls]


@pytest.mark.parametrize("sig", SIGNALS)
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
    # the session and the agent the call recorded are ended, in the documented order
    assert [r["cleanup_state"] for r in rows(rig.corpus.home, "retro_sessions")] == ["done"]
    assert [r["teardown_state"] for r in rows(rig.corpus.home, "retro_agents")] == ["done"]
    assert touching_calls(rig) == TOUCHES[needle]
    assert ("place" in rig.keys()) == (needle == "place")


@pytest.mark.parametrize("sig", SIGNALS)
def test_a_signal_at_16b_stops_the_pending_run_by_id(
    rig: Rig, capsys: pytest.CaptureFixture[str], sig: signal.Signals
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("blocked")
    fire_before(rig, "status", sig)
    result = rig.run(capsys)
    assert (result.code, result.out) == (128 + int(sig), "")
    assert "place" not in rig.keys()  # never placed
    stops = [c for c in rig.cs.calls() if c["key"] == "stop"]
    assert [CSID in c["argv"] for c in stops] == [True]
    row = the_retro(rig.corpus.home)
    assert (row["state"], row["reason"]) == ("canceled", "interrupted")
    assert [r["cleanup_state"] for r in rows(rig.corpus.home, "retro_sessions")] == ["done"]
    assert [r["teardown_state"] for r in rows(rig.corpus.home, "retro_agents")] == ["done"]
    assert touching_calls(rig) == ["stop", "forget", "teardown"]


def test_a_signal_at_16c_is_deterministic_even_when_the_first_poll_comes_at_once(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    """The interleaving of the flake (#117), forced: the tool polls the ``place`` child at once
    after the signal lands, so only the child's own start-up decides whether it is logged."""
    rig.monkeypatch.setattr(retrolaunch, "EXEC_POLL", 0.0001)
    rig.corpus_ready(capsys)
    rig.script_run("blocked")
    fire_before(rig, "place")
    result = rig.run(capsys)
    assert (result.code, result.out) == (128 + int(signal.SIGTERM), "")
    assert "place" in rig.keys()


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
