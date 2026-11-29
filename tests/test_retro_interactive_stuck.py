"""The interactive retro's wait for ``place --wait`` when the child does not end (#40): the deadline
(16c), the forwarded signal once, ``claude-session stop`` after ``FORWARD_WAIT``, the group's end
after ``STOP_WAIT``, a second signal that abandons the child, and a window that could not be opened
for a run that did or did not reach the model. Foreground only; the only processes killed are the
``place`` fakes the run itself started (their pids come from the fake's own pid file)."""

from __future__ import annotations

import os
import signal
import time
from pathlib import Path
from typing import Any

import pytest

from session_audit import retrolaunch

from .fake_agent_spawn import CSID, error_doc, result_doc
from .fake_agent_spawn import step as as_step
from .fake_claude_session import step as cs_step
from .interactivehelp import Rig, final_status, pending_status
from .procs import gone, wait_until_gone
from .test_retro_launch import error_of, rows, the_retro


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _private_environment: Path) -> Rig:
    return Rig(monkeypatch, tmp_path, _private_environment)


@pytest.fixture
def real(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _private_environment: Path) -> Rig:
    return Rig(monkeypatch, tmp_path, _private_environment, real_clock=True)


def script_stuck_place(rig: Rig, pid_file: Path, *, sleep: float, ignore_term: bool) -> None:
    rig.script_run("blocked")
    rig.ag.script(
        "place",
        as_step(
            result_doc("blocked"), exit=13, sleep=sleep, pid_file=pid_file, ignore_term=ignore_term
        ),
    )


class Watch:
    """What the run does to the ``place`` child and to ``claude-session stop``, in order."""

    def __init__(
        self, rig: Rig, pid_file: Path, *, fire: bool = True, second: bool = False
    ) -> None:
        self.events: list[str] = []
        self.pid_file = pid_file
        real_spawn, real_run = rig.gw.spawn, rig.gw.run

        def spawn(argv: Any, **kwargs: Any) -> Any:
            handle = real_spawn(argv, **kwargs)
            if "place" not in argv:
                return handle
            real_signal, real_end, real_abandon = handle.signal, handle.end_group, handle.abandon

            def signal_(signum: int) -> bool:
                self.events.append(f"signal:{signal.Signals(signum).name}")
                done = bool(real_signal(signum))
                if second:
                    os.kill(os.getpid(), signal.SIGTERM)  # a second signal right behind
                return done

            def end_group(*args: Any, **kw: Any) -> Any:
                self.events.append("end_group")
                return real_end(*args, **kw)

            def abandon(*args: Any, **kw: Any) -> Any:
                self.events.append("abandon")
                return real_abandon(*args, **kw)

            handle.signal, handle.end_group, handle.abandon = signal_, end_group, abandon  # type: ignore[method-assign]
            if fire:
                # the child must ignore TERM before the signal comes: the fake writes its pid
                # file after it does
                end = time.monotonic() + 15
                while not (pid_file.exists() and pid_file.read_text()) and time.monotonic() < end:
                    time.sleep(0.01)
                os.kill(os.getpid(), signal.SIGTERM)
            return handle

        def run(argv: Any, **kwargs: Any) -> Any:
            if "stop" in argv:
                self.events.append("stop")
            return real_run(argv, **kwargs)

        rig.monkeypatch.setattr(rig.gw, "spawn", spawn)
        rig.monkeypatch.setattr(rig.gw, "run", run)

    def pid(self) -> int:
        return int(self.pid_file.read_text())


def stop_ids(rig: Rig) -> list[str]:
    return [c["argv"][1] for c in rig.cs.calls() if c["key"] == "stop"]


def test_the_deadline_ends_the_place_child_and_maps_to_claude_session_error(
    real: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pid_file = tmp_path / "place.pid"
    script_stuck_place(real, pid_file, sleep=60, ignore_term=False)
    monkeypatch.setattr(retrolaunch, "EXEC_SLACK", 0.0)
    monkeypatch.setattr(retrolaunch, "TERM_WAIT", 2.0)
    watch = Watch(real, pid_file, fire=False)
    real.corpus_ready(capsys)
    started = time.monotonic()
    result = real.run(capsys, "--timeout", "1s")
    assert time.monotonic() - started < 40
    error_of(result, 12, "claude_session_error")
    assert watch.events == ["signal:SIGTERM"]  # once, to the exact child
    assert wait_until_gone(watch.pid())
    row = the_retro(real.corpus.home)
    assert (row["state"], row["reason"]) == ("failed", "claude_session_error")
    assert len(rows(real.corpus.home, "retro_starts")) == 1  # the run was past its start: no refund
    assert [r["cleanup_state"] for r in rows(real.corpus.home, "retro_sessions")] == ["done"]
    assert [r["teardown_state"] for r in rows(real.corpus.home, "retro_agents")] == ["done"]


def test_stop_by_id_comes_after_forward_wait_and_the_group_is_left_alone_before_stop_wait(
    real: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(retrolaunch, "FORWARD_WAIT", 0.6)
    monkeypatch.setattr(retrolaunch, "STOP_WAIT", 600.0)
    pid_file = tmp_path / "place.pid"
    # ignores the forwarded TERM and ends by itself after three seconds
    script_stuck_place(real, pid_file, sleep=3, ignore_term=True)
    watch = Watch(real, pid_file)
    real.corpus_ready(capsys)
    result = real.run(capsys)
    assert (result.code, result.out) == (143, "")
    assert watch.events == ["signal:SIGTERM", "stop"]  # TERM once, then stop; never end_group
    assert stop_ids(real) == [CSID]
    row = the_retro(real.corpus.home)
    assert (row["state"], row["reason"]) == ("canceled", "interrupted")
    assert wait_until_gone(watch.pid())


def test_the_group_is_ended_after_stop_wait_when_the_child_ignores_term_and_stop(
    real: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("FORWARD_WAIT", "STOP_WAIT", "END_GRACE"):
        monkeypatch.setattr(retrolaunch, name, 0.6)
    pid_file = tmp_path / "place.pid"
    script_stuck_place(real, pid_file, sleep=60, ignore_term=True)
    watch = Watch(real, pid_file)
    real.corpus_ready(capsys)
    started = time.monotonic()
    result = real.run(capsys)
    assert (result.code, result.out) == (143, "")
    assert time.monotonic() - started < 40
    assert watch.events == ["signal:SIGTERM", "stop", "end_group"]
    assert stop_ids(real) == [CSID]
    assert wait_until_gone(watch.pid())  # the group's end did it
    row = the_retro(real.corpus.home)
    assert (row["state"], row["reason"]) == ("canceled", "interrupted")
    assert [r["cleanup_state"] for r in rows(real.corpus.home, "retro_sessions")] == ["done"]


def test_a_second_signal_abandons_the_place_child_and_exits_at_once(
    real: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(retrolaunch, "FORWARD_WAIT", 600.0)
    pid_file = tmp_path / "place.pid"
    script_stuck_place(real, pid_file, sleep=60, ignore_term=True)
    watch = Watch(real, pid_file, second=True)
    real.corpus_ready(capsys)
    started = time.monotonic()
    pid = 0
    try:
        result = real.run(capsys)
        pid = watch.pid()
        assert (result.code, result.out) == (143, "")  # the code of the FIRST signal
        assert time.monotonic() - started < 20  # not the child's 60 s
        assert watch.events == ["signal:SIGTERM", "abandon"]
        assert "stop" not in watch.events and "end_group" not in watch.events
        assert not gone(pid)  # left to recovery: the retro does not wait for it
    finally:
        # the one process this test started through the run, named by its own pid file and
        # checked to be the fake place call before it is killed
        if pid_file.exists() and pid_file.read_text():
            pid = int(pid_file.read_text())
            try:
                cmdline = Path(f"/proc/{pid}/cmdline").read_text()
            except OSError:
                cmdline = ""
            if "agent-spawn" in cmdline and "place" in cmdline:
                os.kill(pid, signal.SIGKILL)
                wait_until_gone(pid)


# --- the window could not be opened ---------------------------------------------------------------

HANDOFF = error_doc("handoff_failed", "x", tool="termctl", lower_code="x", lower_error={"a": 1})


@pytest.mark.parametrize(
    "after",
    [
        cs_step(final_status(outcome="done")),
        cs_step("", exit=12, unvalidated=True),
    ],
    ids=["run_started", "status_unreadable"],
)
def test_a_window_failure_for_a_run_that_may_have_reached_the_model_is_agent_spawn_error(
    rig: Rig, capsys: pytest.CaptureFixture[str], after: dict[str, Any]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done")
    rig.ag.script("place", as_step(HANDOFF, exit=12))
    rig.cs.script("status", cs_step(pending_status()), after)
    error_of(rig.run(capsys), 12, "agent_spawn_error")
    assert "stop" in rig.cs_keys()  # stopped first, then judged
    row = the_retro(rig.corpus.home)
    assert (row["state"], row["reason"]) == ("failed", "agent_spawn_error")
    assert len(rows(rig.corpus.home, "retro_starts")) == 1  # not refunded
