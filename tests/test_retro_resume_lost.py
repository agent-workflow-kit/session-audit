"""``retro resume`` fails closed on a run whose state was lost (#44, PR 2, R1): a retro whose
``exec`` ran but left no ``outcome`` and no ``sandbox`` (a timeout, an output that does not parse,
a ``status`` call that failed) may have run without a sandbox, so it is ``not_resumable``; a retro
that ended in its launch phase (``session_not_started``) stays resumable."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from session_audit import retrolaunch

from .fake_claude_session import FakeClaudeSession, error_doc, exec_doc, step
from .ingesthelp import Corpus
from .resumehelp import (
    CSID1,
    fake_cs,
    first_attempt,
    freeze_resume,
    resume,
    retro_row,
    script_attempt,
    set_row,
)
from .retrohelp import RetroGateway
from .test_retro_launch import error_of, launch, prepared_corpus, rows


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> RetroGateway:
    gateway = RetroGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    return gateway


@pytest.fixture
def corpus(_private_environment: Path) -> Corpus:
    return Corpus(_private_environment)


@pytest.fixture
def cs(gw: RetroGateway, tmp_path: Path) -> FakeClaudeSession:
    return fake_cs(gw, tmp_path)


def _lost(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exec_step: dict[str, Any],
    *,
    status_step: dict[str, Any] | None = None,
    timeout: str | None = None,
) -> str:
    prepared_corpus(gw, corpus, capsys)
    script_attempt(cs, tmp_path, CSID1, "failed")
    cs.script("exec", exec_step)
    if status_step is not None:
        cs.script("status", status_step)
    flags = ("--timeout", timeout) if timeout else ()
    launch(capsys, gw, *flags)
    [row] = rows(corpus.home)
    return str(row["id"])


def test_exit_18_with_unparseable_output(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    retro_id = _lost(
        corpus,
        gw,
        cs,
        capsys,
        tmp_path,
        monkeypatch,
        step("garbage", exit=18, unvalidated=True),
        status_step=step(error_doc("internal", "boom"), exit=1),
    )
    row = retro_row(corpus.home, retro_id)
    assert (row["state"], row["reason"], row["sandbox"], row["outcome"]) == (
        "failed",
        "claude_session_error",
        None,
        None,
    )
    result = resume(capsys, gw, retro_id)
    error_of(result, 20, "not_resumable")
    assert "hint: retro run --again" in result.err


def test_a_timeout_with_a_failing_status_is_not_resumable(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(retrolaunch, "EXEC_SLACK", 0.0)
    retro_id = _lost(
        corpus,
        gw,
        cs,
        capsys,
        tmp_path,
        monkeypatch,
        step(exec_doc(CSID1, "timeout"), sleep=30, exit=16),
        status_step=step(error_doc("internal", "boom"), exit=1),
        timeout="1s",
    )
    row = retro_row(corpus.home, retro_id)
    assert (row["state"], row["reason"], row["sandbox"], row["outcome"]) == (
        "failed",
        "claude_session_error",
        None,
        None,
    )
    error_of(resume(capsys, gw, retro_id), 20, "not_resumable")


def test_a_launch_phase_session_not_started_stays_resumable(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freeze_resume(monkeypatch, tmp_path)
    retro_id = first_attempt(capsys, gw, corpus, cs, tmp_path, "failed")
    set_row(
        corpus.home,
        retro_id,
        state="failed",
        reason="session_not_started",
        sandbox=None,
        outcome=None,
    )
    assert resume(capsys, gw, retro_id, "--dry-run").code == 0


def test_a_runner_lost_after_a_session_was_recorded_is_not_resumable(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freeze_resume(monkeypatch, tmp_path)
    retro_id = first_attempt(capsys, gw, corpus, cs, tmp_path, "failed")
    set_row(corpus.home, retro_id, state="failed", reason="runner_lost", sandbox=None, outcome=None)
    assert retro_row(corpus.home, retro_id)["csession_id"] == CSID1
    error_of(resume(capsys, gw, retro_id), 20, "not_resumable")


def test_a_start_failure_without_a_session_id_stays_resumable(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``claude_session_error`` is also what a failed ``start`` reports; with no id recorded the
    model never ran (``exec`` needs the id), so the retro stays resumable."""
    freeze_resume(monkeypatch, tmp_path)
    retro_id = first_attempt(capsys, gw, corpus, cs, tmp_path, "failed")
    set_row(
        corpus.home,
        retro_id,
        state="failed",
        reason="claude_session_error",
        sandbox=None,
        outcome=None,
        csession_id=None,
    )
    assert resume(capsys, gw, retro_id, "--dry-run").code == 0


def test_claude_session_error_with_a_recorded_session_id_is_not_resumable(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freeze_resume(monkeypatch, tmp_path)
    retro_id = first_attempt(capsys, gw, corpus, cs, tmp_path, "failed")
    set_row(
        corpus.home,
        retro_id,
        state="failed",
        reason="claude_session_error",
        sandbox=None,
        outcome=None,
    )
    assert retro_row(corpus.home, retro_id)["csession_id"] == CSID1
    error_of(resume(capsys, gw, retro_id), 20, "not_resumable")
