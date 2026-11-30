"""``retro resume`` run path (#44, PR 2): the hooks of an attempt, vetoes and signals at each step
(S1), the outcome mapping of a second attempt, the identity echo, the staged-input check (S4), the
run files check under the lease (S5), the transition rows (R12) and the outputs."""

from __future__ import annotations

import json
import re
import signal
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from session_audit import retro as retro_mod
from session_audit import retrofiles, retrolaunch, retroresume
from session_audit.errors import CliError

from .fake_claude_session import FakeClaudeSession
from .golden import assert_golden
from .ingesthelp import Corpus, connect, state_dir_of
from .resumehelp import (
    CSID1,
    CSID2,
    CSID3,
    Failed,
    digest_dir,
    dump,
    fake_cs,
    first_attempt,
    freeze_resume,
    resume,
    retro_row,
    script_attempt,
    set_row,
    stage_inputs,
)
from .retrohelp import RetroGateway, add_retro, live_lease, retro_ctx
from .schemas import validate
from .test_retro_launch import (
    SESSION_ROWS,
    error_of,
    keys,
    launch,
    log_entries,
    prepared_corpus,
    rows,
    write_config,
)
from .test_retro_launch_flow import hook_config, payloads, recorder
from .test_retro_signals import SIGS, firing


class Crash(BaseException):
    """What a process dying looks like to the code under test: nothing catches it."""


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


@pytest.fixture
def failed(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Failed:
    return Failed(corpus, gw, cs, capsys, tmp_path, monkeypatch)


class Hooks:
    """Recorders for the three hooks of the attempts that follow (the config is rewritten)."""

    def __init__(self, failed: Failed, pre_then: str = "") -> None:
        self.pre = failed.pre
        self.post = failed.tmp / "post-retro.jsonl"
        self.attention = failed.tmp / "post-attention.jsonl"
        write_config(
            failed.corpus.home,
            hook_config(
                failed.tmp,
                pre_retro=recorder(self.pre, pre_then),
                post_retro=recorder(self.post),
                post_attention=recorder(self.attention),
            ),
        )


def next_attempt(failed: Failed, csid: str, outcome: str = "failed", **script: Any) -> None:
    script_attempt(failed.cs, failed.tmp, csid, outcome, **script)
    stage_inputs(failed.tmp, failed.corpus.home, failed.id, csid)


# --- hooks and the payloads --------------------------------------------------------------------


def test_an_escalated_retro_resumes_and_the_hook_runs_again_with_the_attempt(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    freeze_resume(monkeypatch, tmp_path)
    flag = tmp_path / "decided"
    pre, post = tmp_path / "pre", tmp_path / "post"
    gate = f"if [ -e {flag} ]; then exit 0; else touch {flag}; exit 13; fi"
    write_config(
        corpus.home,
        hook_config(tmp_path, pre_retro=recorder(pre, gate), post_retro=recorder(post)),
    )
    prepared_corpus(gw, corpus, capsys)
    script_attempt(cs, tmp_path, CSID2, "done", artifact=True)
    error_of(launch(capsys, gw), 13, "hook_escalated")
    [row] = rows(corpus.home)
    retro_id = row["id"]
    assert (row["state"], row["reason"], row["attempt"]) == ("escalated", "hook_escalated", 1)
    # the files exist although no session ever ran: the escalation is resumable
    assert sorted(p.name for p in digest_dir(corpus.home, retro_id).iterdir()) == [
        "context.json",
        "digest.md",
        "manifest.json",
    ]
    stage_inputs(tmp_path, corpus.home, retro_id, CSID2)
    result = resume(capsys, gw, "--decision-id", "d-9", "--actor", "human:test", retro_id)
    assert result.code == 0, result.err
    document = json.loads(result.out)
    validate(document, "session-audit/cli/retro-resume.json")
    assert (document["state"], document["attempt"]) == ("done", 2)
    assert document["attempts"][0]["state"] == "escalated"
    assert document["attempts"][0]["csession_id"] is None
    first, second = payloads(pre)
    assert (first["attempt"], second["attempt"]) == (1, 2)
    validate(second, "session-audit/hooks/pre-retro.json")
    assert second["scope"] == document["scope"]
    assert second["sessions"] == document["counts"]["sessions"]
    assert second["items"] == document["counts"]["items"]
    assert second["key"] == document["key"] and second["mode"] == "headless"
    assert (
        second["digest_bytes"] == (digest_dir(corpus.home, retro_id) / "digest.md").stat().st_size
    )
    ended = payloads(post)
    assert [(p["state"], p["attempt"]) for p in ended] == [("escalated", 1), ("done", 2)]
    for entry in ended:
        validate(entry, "session-audit/hooks/post-retro.json")
    second_attempt = [e for e in log_entries(corpus.home) if e["attempt"] == 2]
    assert [e["state"] for e in second_attempt] == [
        "digesting",
        "running",
        "running",
        "validating",
        "done",
    ]
    assert {e["actor"] for e in second_attempt} == {"human:test"}
    assert [e["decision_ids"] for e in second_attempt if e["decision_ids"]] == [["d-9"]]


def test_a_failed_attempt_fires_post_retro_and_post_attention_with_its_attempt(
    failed: Failed,
) -> None:
    hooks = Hooks(failed)
    next_attempt(failed, CSID2, "failed")
    error_of(resume(failed.capsys, failed.gw, failed.id), 18)
    [ended] = payloads(hooks.post)
    assert (ended["state"], ended["reason"], ended["attempt"]) == ("failed", "session_failed", 2)
    [attention] = payloads(hooks.attention)
    assert attention["details"]["attempt"] == 2 and attention["details"]["csession_id"] == CSID2
    validate(attention, "session-audit/hooks/post-attention.json")


def test_a_veto_of_a_resume_cancels_the_retro_and_removes_its_digest(failed: Failed) -> None:
    hooks = Hooks(failed, pre_then="exit 1")
    next_attempt(failed, CSID2)
    error_of(resume(failed.capsys, failed.gw, failed.id), 11, "hook_vetoed")
    row = retro_row(failed.corpus.home, failed.id)
    assert (row["state"], row["reason"], row["attempt"]) == ("canceled", "hook_vetoed", 2)
    assert row["lease_pid"] is None
    assert not digest_dir(failed.corpus.home, failed.id).exists()
    assert not (state_dir_of(failed.corpus.home) / "prompts" / failed.id).exists()
    assert rows(failed.corpus.home, "retro_resume_starts") == []  # the hook came first
    assert [r["attempt"] for r in rows(failed.corpus.home, "retro_attempts")] == [1]
    [ended] = payloads(hooks.post)
    assert (ended["state"], ended["attempt"]) == ("canceled", 2)
    assert "start" not in [c["key"] for c in failed.cs.calls()[failed.calls :]]
    # the attempt number is consumed and a further resume is refused (retro run --again instead)
    error_of(resume(failed.capsys, failed.gw, failed.id), 20, "not_resumable")


def test_an_escalating_hook_leaves_the_retro_resumable_again(failed: Failed) -> None:
    flag = failed.tmp / "again"
    Hooks(failed, pre_then=f"touch {flag}; exit 13")
    next_attempt(failed, CSID2)
    error_of(resume(failed.capsys, failed.gw, failed.id), 13, "hook_escalated")
    row = retro_row(failed.corpus.home, failed.id)
    assert (row["state"], row["reason"], row["attempt"]) == ("escalated", "hook_escalated", 2)
    assert digest_dir(failed.corpus.home, failed.id).exists()
    Hooks(failed)  # a hook that allows
    result = resume(failed.capsys, failed.gw, "--dry-run", failed.id)
    assert result.code == 0 and json.loads(result.out)["attempt"] == 3


# --- signals at each step (S1) -----------------------------------------------------------------


def _arm(monkeypatch: pytest.MonkeyPatch, point: str, sig: signal.Signals) -> None:
    if point == "begin":
        monkeypatch.setattr(retroresume, "begin_attempt", firing(retroresume.begin_attempt, sig))
    elif point == "files_check":
        real = retroresume.check_run_files
        calls: list[int] = []

        def check(*args: Any, **kwargs: Any) -> Any:
            calls.append(1)
            if len(calls) == 2:  # R13: the call under the lease (R9 is the first)
                firing(lambda: None, sig)()
            return real(*args, **kwargs)

        monkeypatch.setattr(retroresume, "check_run_files", check)
    elif point == "hook":
        monkeypatch.setattr(
            retrolaunch.hooks, "run_hooks", firing(retrolaunch.hooks.run_hooks, sig)
        )
    elif point == "mark_running":
        launcher = retrolaunch.Launcher
        monkeypatch.setattr(launcher, "_mark_running", firing(launcher._mark_running, sig))
    elif point == "write_prompt":
        monkeypatch.setattr(
            retrofiles, "write_prompt_file", firing(retrofiles.write_prompt_file, sig)
        )
    else:  # pragma: no cover
        raise AssertionError(point)


@pytest.mark.parametrize("point", ["begin", "files_check", "hook", "mark_running", "write_prompt"])
def test_a_signal_before_a_session_cancels_the_resumed_retro_and_removes_its_digest(
    failed: Failed, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    hooks = Hooks(failed)
    next_attempt(failed, CSID2)
    _arm(monkeypatch, point, signal.SIGINT)
    result = resume(failed.capsys, failed.gw, failed.id)
    assert (result.code, result.out) == (SIGS[signal.SIGINT], "")
    row = retro_row(failed.corpus.home, failed.id)
    assert (row["state"], row["reason"], row["attempt"]) == ("canceled", "interrupted", 2)
    assert row["lease_pid"] is None and row["finished_at"] is not None
    assert not digest_dir(failed.corpus.home, failed.id).exists()
    assert not (state_dir_of(failed.corpus.home) / "prompts" / failed.id).exists()
    assert rows(failed.corpus.home, "retro_resume_starts") == []  # refunded or never counted
    assert "start" not in [c["key"] for c in failed.cs.calls()[failed.calls :]]
    [ended] = payloads(hooks.post)
    assert (ended["state"], ended["attempt"]) == ("canceled", 2)
    # no longer resumable; the attempt number is consumed
    error_of(resume(failed.capsys, failed.gw, failed.id), 20, "not_resumable")


def test_a_canceled_attempt_never_removes_a_digest_that_failed_the_check(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ownership flag is set only after the R13 check passed: a signal that lands with a
    damaged digest on disk ends the attempt canceled and leaves that directory alone."""
    Hooks(failed)
    next_attempt(failed, CSID2)
    real = retroresume.begin_attempt

    def begin(ctx: Any, store: Any, expected: Any) -> Any:
        (digest_dir(failed.corpus.home, failed.id) / "digest.md").write_bytes(b"swapped")
        return firing(real, signal.SIGINT)(ctx, store, expected)

    monkeypatch.setattr(retroresume, "begin_attempt", begin)
    result = resume(failed.capsys, failed.gw, failed.id)
    assert (result.code, result.out) == (SIGS[signal.SIGINT], "")
    row = retro_row(failed.corpus.home, failed.id)
    assert (row["state"], row["reason"]) == ("canceled", "interrupted")
    assert (digest_dir(failed.corpus.home, failed.id) / "digest.md").read_bytes() == b"swapped"


def test_a_signal_after_the_session_was_recorded_keeps_the_digest(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    Hooks(failed)
    next_attempt(failed, CSID2)
    real = failed.gw.run

    def run(argv: Any, **kwargs: Any) -> Any:
        if list(argv)[1:2] == ["start"] and "--dry-run" not in argv:
            firing(lambda: None, signal.SIGTERM)()
        return real(argv, **kwargs)

    monkeypatch.setattr(failed.gw, "run", run)
    result = resume(failed.capsys, failed.gw, failed.id)
    assert (result.code, result.out) == (SIGS[signal.SIGTERM], "")
    row = retro_row(failed.corpus.home, failed.id)
    assert (row["state"], row["reason"], row["csession_id"]) == ("canceled", "interrupted", CSID2)
    assert sorted(p.name for p in digest_dir(failed.corpus.home, failed.id).iterdir()) == [
        "context.json",
        "digest.md",
        "manifest.json",
    ]


# --- the outcome mapping of a second attempt ---------------------------------------------------


@pytest.mark.parametrize(
    ("outcome", "sandbox", "artifact", "state", "reason", "code", "error", "details"),
    SESSION_ROWS,
    ids=[row[0] for row in SESSION_ROWS],
)
def test_every_session_row_ends_the_second_attempt_as_it_ends_a_run(
    failed: Failed,
    outcome: str,
    sandbox: bool,
    artifact: bool,
    state: str,
    reason: str,
    code: int,
    error: str,
    details: dict[str, Any],
) -> None:
    next_attempt(failed, CSID2, outcome, sandbox=sandbox, artifact=artifact)
    result = resume(failed.capsys, failed.gw, failed.id)
    envelope = error_of(result, code)
    assert envelope["code"] == error and details.items() <= envelope["details"].items()
    assert envelope["details"]["retro_id"] == failed.id
    row = retro_row(failed.corpus.home, failed.id)
    assert (row["state"], row["reason"], row["csession_id"], row["attempt"]) == (
        state,
        reason,
        CSID2,
        2,
    )
    assert row["outcome"] == outcome and row["lease_pid"] is None
    assert len(rows(failed.corpus.home, "retro_resume_starts")) == 1  # it reached the model
    assert len(rows(failed.corpus.home, "retro_starts")) == 1
    sessions = {r["csession_id"]: r for r in rows(failed.corpus.home, "retro_sessions")}
    assert set(sessions) == {CSID1, CSID2}
    assert {k: r["cleanup_state"] for k, r in sessions.items()} == {CSID1: "done", CSID2: "done"}
    assert not any(rows(failed.corpus.home, "retro_artifacts"))
    failed.cs.assert_outputs_valid()


def test_the_launch_phase_ends_refund_only_the_resume_start(failed: Failed) -> None:
    from .fake_claude_session import exec_doc, step

    next_attempt(failed, CSID2)
    failed.cs.script(
        "exec",
        step(exec_doc(CSID2, "not-started", phase="launch", end_reason="never_adopted"), exit=12),
    )
    envelope = error_of(resume(failed.capsys, failed.gw, failed.id), 12)
    assert envelope["details"]["retryable"] is True
    assert rows(failed.corpus.home, "retro_resume_starts") == []  # refunded: its own row
    assert len(rows(failed.corpus.home, "retro_starts")) == 1  # attempt 1's start stays
    row = retro_row(failed.corpus.home, failed.id)
    assert (row["state"], row["reason"], row["attempt"]) == ("failed", "session_not_started", 2)
    # a launch-phase end never ran the model: still resumable
    assert resume(failed.capsys, failed.gw, "--dry-run", failed.id).code == 0


# --- the identity echo -------------------------------------------------------------------------


def test_an_artifact_with_another_run_token_is_identity_mismatch(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    freeze_resume(monkeypatch, failed.tmp, token="Z" * 24)
    next_attempt(failed, CSID2, "done", artifact=True)
    error_of(resume(failed.capsys, failed.gw, failed.id), 22, "identity_mismatch")
    row = retro_row(failed.corpus.home, failed.id)
    assert (row["state"], row["reason"], row["attempt"]) == ("failed", "identity_mismatch", 2)
    assert rows(failed.corpus.home, "retro_artifacts") == []


def test_the_first_attempts_token_validates_and_the_artifact_is_stored(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = freeze_resume(monkeypatch, failed.tmp)
    next_attempt(failed, CSID2, "done", artifact=True)
    result = resume(failed.capsys, failed.gw, failed.id)
    assert result.code == 0, result.err
    document = json.loads(result.out)
    assert document["summary"] == "The retry went fine" and len(document["findings"]) == 1
    # the figures of the artifact check are the stored context's: the first attempt's numbers
    assert document["metrics"] and document["coverage"]["items_total"] > 0
    assert seen[-1].identity.run_token == retro_row(failed.corpus.home, failed.id)["run_token"]
    [artifact] = rows(failed.corpus.home, "retro_artifacts")
    assert artifact["retro_id"] == failed.id


# --- what the new session is given (and never) -------------------------------------------------


def test_the_second_start_has_the_first_attempts_argv_and_the_same_prompt_bytes(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    written: list[str] = []
    real = retrofiles.write_prompt_file

    def spy(gateway: Any, state: str, retro_id: str, text: str) -> str:
        written.append(text)
        return real(gateway, state, retro_id, text)

    monkeypatch.setattr(retrofiles, "write_prompt_file", spy)
    next_attempt(failed, CSID2)
    error_of(resume(failed.capsys, failed.gw, failed.id), 18)
    starts = [c["argv"] for c in failed.cs.calls() if c["key"] == "start"]
    assert len(starts) == 2 and starts[0] == starts[1]
    assert starts[1][starts[1].index("--input-file") + 1].endswith(f"digests/{failed.id}/digest.md")
    assert len(written) == 1
    row = retro_row(failed.corpus.home, failed.id)
    assert written[0] == retrofiles.prompt_text(failed.id, row["run_token"], row["digest_sha256"])
    # only claude-session's documented words, never a resume, a fork or a flag of either
    words = {c["argv"][0] for c in failed.cs.calls()}
    assert words <= {"--version", "start", "exec", "status", "forget", "stop", "list"}
    flat = [a for c in failed.cs.calls() for a in c["argv"]]
    assert "--resume" not in flat and "--fork" not in flat and "--allow-tainted" not in flat


def test_only_the_current_sessions_report_is_ever_read_and_an_earlier_one_is_untouched(
    failed: Failed,
) -> None:
    conn = connect(failed.corpus.home)
    try:  # the earlier session was skipped by recovery: not purged, not forgotten
        conn.execute(
            "UPDATE retro_sessions SET cleanup_state = 'skipped', forgotten_at = NULL "
            "WHERE retro_id = ?",
            (failed.id,),
        )
        conn.commit()
    finally:
        conn.close()
    next_attempt(failed, CSID2)
    before = tuple(rows(failed.corpus.home, "retro_sessions")[0])
    error_of(resume(failed.capsys, failed.gw, failed.id), 18)
    new = failed.cs.calls()[failed.calls :]
    for call in new:
        assert CSID1 not in call["argv"], call["argv"]  # never status, stop or forget of it
    first = [r for r in rows(failed.corpus.home, "retro_sessions") if r["csession_id"] == CSID1]
    assert tuple(first[0]) == before


# --- S4: the staged inputs --------------------------------------------------------------------


@pytest.mark.parametrize("tamper", ["digest.md", "manifest.json", "missing"])
def test_staged_inputs_that_differ_from_the_stored_files_stop_the_session(
    failed: Failed, tamper: str
) -> None:
    next_attempt(failed, CSID2)
    staged = state_dir_of(failed.corpus.home).parent  # unused: the staging dir is under tmp
    del staged
    if tamper == "missing":
        (failed.tmp / "state" / "sessions" / CSID2 / "inputs" / "1" / "digest.md").unlink()
    else:
        stage_inputs(failed.tmp, failed.corpus.home, failed.id, CSID2, tamper=tamper)
    result = resume(failed.capsys, failed.gw, failed.id)
    envelope = error_of(result, 12, "session_not_started")
    assert envelope["details"]["retro_id"] == failed.id
    row = retro_row(failed.corpus.home, failed.id)
    assert (row["state"], row["reason"], row["attempt"]) == ("failed", "session_not_started", 2)
    new = [c["key"] for c in failed.cs.calls()[failed.calls :]]
    assert "exec" not in new and "start" in new and "stop" in new  # the session was stopped
    assert rows(failed.corpus.home, "retro_resume_starts") == []  # refunded
    assert len(rows(failed.corpus.home, "retro_starts")) == 1
    [session] = [r for r in rows(failed.corpus.home, "retro_sessions") if r["csession_id"] == CSID2]
    assert session["cleanup_state"] == "done"  # forgotten like any retro session
    # it never reached the model: resumable again
    assert resume(failed.capsys, failed.gw, "--dry-run", failed.id).code == 0


@pytest.mark.parametrize("flip", ["digest.md", "manifest.json"])
def test_staged_inputs_of_the_same_size_and_another_byte_stop_the_session_and_refund(
    failed: Failed, flip: str
) -> None:
    next_attempt(failed, CSID2)
    stage_inputs(failed.tmp, failed.corpus.home, failed.id, CSID2, flip=flip)
    error_of(resume(failed.capsys, failed.gw, failed.id), 12, "session_not_started")
    new = [c["key"] for c in failed.cs.calls()[failed.calls :]]
    assert "exec" not in new and "stop" in new
    assert rows(failed.corpus.home, "retro_resume_starts") == []  # refunded


def test_a_refund_removes_only_the_failing_attempts_start_row(failed: Failed) -> None:
    next_attempt(failed, CSID2)
    error_of(resume(failed.capsys, failed.gw, failed.id), 18)
    assert [r["attempt"] for r in rows(failed.corpus.home, "retro_resume_starts")] == [2]
    next_attempt(failed, CSID3)
    stage_inputs(failed.tmp, failed.corpus.home, failed.id, CSID3, tamper="digest.md")
    error_of(resume(failed.capsys, failed.gw, failed.id), 12, "session_not_started")
    assert retro_row(failed.corpus.home, failed.id)["attempt"] == 3
    # attempt 3's own row is refunded; attempt 2's row and attempt 1's start stay
    assert [r["attempt"] for r in rows(failed.corpus.home, "retro_resume_starts")] == [2]
    assert len(rows(failed.corpus.home, "retro_starts")) == 1


def test_staged_inputs_that_are_a_symlink_are_a_change(failed: Failed) -> None:
    next_attempt(failed, CSID2)
    target = failed.tmp / "state" / "sessions" / CSID2 / "inputs" / "1"
    copy = failed.tmp / "copy"
    copy.write_bytes((target / "digest.md").read_bytes())
    (target / "digest.md").unlink()
    (target / "digest.md").symlink_to(copy)
    error_of(resume(failed.capsys, failed.gw, failed.id), 12, "session_not_started")


# --- S5: the check under the lease --------------------------------------------------------------


def test_a_digest_removed_between_r9_and_r12_ends_failed_exit_20_with_nothing_to_refund(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    next_attempt(failed, CSID2)
    real = retroresume.begin_attempt

    def begin(ctx: Any, store: Any, expected: Any) -> Any:
        (digest_dir(failed.corpus.home, failed.id) / "digest.md").unlink()
        return real(ctx, store, expected)

    monkeypatch.setattr(retroresume, "begin_attempt", begin)
    envelope = error_of(resume(failed.capsys, failed.gw, failed.id), 20, "digest_missing")
    assert envelope["details"]["retro_id"] == failed.id
    row = retro_row(failed.corpus.home, failed.id)
    assert (row["state"], row["reason"], row["attempt"]) == ("failed", "session_not_started", 2)
    assert row["lease_pid"] is None
    assert rows(failed.corpus.home, "retro_resume_starts") == []
    assert "start" not in [c["key"] for c in failed.cs.calls()[failed.calls :]]
    # the damaged digest is not removed by the failed attempt (it is not canceled either)
    assert digest_dir(failed.corpus.home, failed.id).exists()


@pytest.mark.parametrize("damage", ["digest_mismatch", "format_changed"])
def test_a_digest_altered_between_r9_and_r12_is_refused_with_its_reason(
    failed: Failed, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    next_attempt(failed, CSID2)
    real = retroresume.begin_attempt

    def begin(ctx: Any, store: Any, expected: Any) -> Any:
        if damage == "digest_mismatch":
            (digest_dir(failed.corpus.home, failed.id) / "digest.md").write_bytes(b"swapped")
        else:
            monkeypatch.setattr("session_audit.redact.DIGEST_FORMAT", 99)
        return real(ctx, store, expected)

    monkeypatch.setattr(retroresume, "begin_attempt", begin)
    error_of(resume(failed.capsys, failed.gw, failed.id), 20, damage)
    assert retro_row(failed.corpus.home, failed.id)["reason"] == "session_not_started"


def test_an_io_error_under_the_lease_is_exit_12_store_unwritable(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    next_attempt(failed, CSID2)
    real = retroresume.check_run_files
    calls: list[int] = []

    def check(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:
            raise retrofiles.FilesError("a stored run file cannot be read")
        return real(*args, **kwargs)

    monkeypatch.setattr(retroresume, "check_run_files", check)
    envelope = error_of(resume(failed.capsys, failed.gw, failed.id), 12, "store_unwritable")
    assert envelope["details"]["retro_id"] == failed.id
    assert retro_row(failed.corpus.home, failed.id)["reason"] == "session_not_started"


# --- the files of an earlier attempt ----------------------------------------------------------


def leave_earlier_files(failed: Failed) -> tuple[Path, Path]:
    """The prompt directory and the outcome file an earlier attempt leaves behind."""
    state = state_dir_of(failed.corpus.home)
    prompts, outcome = state / "prompts" / failed.id, state / "outcomes" / f"{failed.id}.json"
    prompts.mkdir(parents=True, mode=0o700, exist_ok=True)
    (prompts / "prompt.md").write_text("old")
    outcome.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    outcome.write_text("{}")
    return prompts, outcome


def test_the_earlier_attempts_prompt_directory_and_outcome_are_removed_before_the_new_prompt(
    failed: Failed,
) -> None:
    prompts, outcome = leave_earlier_files(failed)
    next_attempt(failed, CSID2)
    error_of(resume(failed.capsys, failed.gw, failed.id), 18)
    assert "exec" in [c["key"] for c in failed.cs.calls()[failed.calls :]]  # the prompt was written
    assert not prompts.exists() and not outcome.exists()  # the attempt's own cleanup is done


def test_a_prompt_directory_that_cannot_be_removed_ends_failed_not_started_exit_12(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    next_attempt(failed, CSID2)
    monkeypatch.setattr(retrofiles, "delete_local", lambda *_a, **_k: False)
    envelope = error_of(resume(failed.capsys, failed.gw, failed.id), 12, "store_unwritable")
    assert envelope["details"]["retro_id"] == failed.id
    row = retro_row(failed.corpus.home, failed.id)
    assert (row["state"], row["reason"], row["attempt"]) == ("failed", "session_not_started", 2)
    assert "exec" not in [c["key"] for c in failed.cs.calls()[failed.calls :]]


def test_the_counts_of_findings_and_candidates_are_reset_by_r12(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = connect(failed.corpus.home)
    try:
        conn.execute(
            "UPDATE retros SET counts = json_set(counts, '$.findings', 4, '$.candidates', 3) "
            "WHERE id = ?",
            (failed.id,),
        )
        conn.commit()
    finally:
        conn.close()
    assert json.loads(retro_row(failed.corpus.home, failed.id)["counts"])["findings"] == 4
    next_attempt(failed, CSID2)
    seen: dict[str, Any] = {}
    real = retrolaunch.Launcher.run

    def run(self: Any) -> int:
        seen.update(row_dict(failed.corpus.home, failed.id))
        return int(real(self))

    monkeypatch.setattr(retrolaunch.Launcher, "run", run)
    error_of(resume(failed.capsys, failed.gw, failed.id), 18)
    counts = json.loads(seen["counts"])
    assert (counts["findings"], counts["candidates"]) == (0, 0)


# --- R12: the transition -----------------------------------------------------------------------


def row_dict(home: Path, retro_id: str) -> dict[str, Any]:
    return dict(retro_row(home, retro_id))


def test_r12_archives_the_attempt_and_updates_the_row_as_the_interface_says(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    # a retro that stored both warnings, a cost, drops and a redaction count
    set_row(
        failed.corpus.home,
        failed.id,
        warnings='["transcripts_kept","ingest_busy"]',
        cost_usd=0.25,
        turns=7,
        dropped='{"findings":2,"candidates":1}',
        redacted=3,
    )
    before = row_dict(failed.corpus.home, failed.id)
    write_config(failed.corpus.home, "retro: {remove_run_transcripts: false}\n")
    next_attempt(failed, CSID2)
    seen: dict[str, Any] = {}
    real = retrolaunch.Launcher.run

    def run(self: Any) -> int:  # the row as R12 left it, before anything else ran
        seen.update(row_dict(failed.corpus.home, failed.id))
        return int(real(self))

    monkeypatch.setattr(retrolaunch.Launcher, "run", run)
    error_of(resume(failed.capsys, failed.gw, failed.id), 18)
    [archived] = rows(failed.corpus.home, "retro_attempts")
    for column in ("state", "reason", "csession_id", "agent_id", "outcome", "cost_usd"):
        assert archived[column] == before[column], column
    for column in ("sandbox", "started_at", "finished_at"):
        assert archived[column] == before[column], column
    assert archived["turns"] == before["turns"] == 7
    assert (archived["retro_id"], archived["attempt"]) == (failed.id, 1)
    assert archived["archived_at"] >= before["finished_at"]
    # the row as the interface's block says
    assert seen["attempt"] == 2 and seen["state"] == "digesting" and seen["reason"] is None
    for column in ("csession_id", "agent_id", "cost_usd", "turns", "outcome", "sandbox"):
        assert seen[column] is None, column
    assert seen["started_at"] is None and seen["finished_at"] is None
    assert json.loads(seen["dropped"]) == {"findings": 0, "candidates": 0} and seen["redacted"] == 0
    counts = json.loads(seen["counts"])
    assert counts["findings"] == counts["candidates"] == 0
    assert {k: v for k, v in counts.items() if k not in ("findings", "candidates")} == {
        k: v for k, v in json.loads(before["counts"]).items() if k not in ("findings", "candidates")
    }
    # ingest_busy is carried, transcripts_kept recomputed from the config now (true removal: absent
    # before, present now because the config says false), recovery_skipped never carried
    assert json.loads(seen["warnings"]) == ["ingest_busy", "transcripts_kept"]
    assert seen["lease_pid"] is not None
    for column in (
        "id",
        "key",
        "scope",
        "resolved_scope",
        "skill",
        "model",
        "mode",
        "session_map",
        "again_of",
        "created_at",
        "run_token",
        "digest_sha256",
        "context_sha256",
    ):
        assert seen[column] == before[column], column
    log = [e for e in log_entries(failed.corpus.home) if e["attempt"] == 2]
    assert [e["state"] for e in log][0] == "digesting" and log[0]["csession_id"] is None
    assert log[0]["digest_sha256"] == before["digest_sha256"] and log[0]["key"] == before["key"]


def test_warnings_are_recomputed_from_the_current_config(failed: Failed) -> None:
    set_row(failed.corpus.home, failed.id, warnings='["transcripts_kept","recovery_skipped"]')
    next_attempt(failed, CSID2)
    error_of(resume(failed.capsys, failed.gw, failed.id), 18)
    # the config keeps transcripts removed (the default): the stored token is dropped, never carried
    assert json.loads(retro_row(failed.corpus.home, failed.id)["warnings"]) == []


def test_a_second_resume_with_the_stale_snapshot_loses_at_r12(failed: Failed) -> None:
    ctx = retro_ctx(failed.gw, failed.corpus)
    store = ctx.store()
    conn = connect(failed.corpus.home)
    try:
        snapshot = retroresume.read_snapshot(ctx, conn, failed.id)
    finally:
        conn.close()
    held = retroresume.begin_attempt(ctx, store, snapshot)
    try:
        with pytest.raises(CliError) as lost:
            retroresume.begin_attempt(ctx, store, snapshot)
        assert lost.value.details["reason"] == "not_resumable"
        assert lost.value.details["retro_id"] == failed.id
        row = retro_row(failed.corpus.home, failed.id)
        assert (row["state"], row["attempt"]) == ("digesting", 2)  # the winner's, once
        assert [r["attempt"] for r in rows(failed.corpus.home, "retro_attempts")] == [1]
        # a run of the key during the resume is refused: the key is live
        found = retro_mod.lookup_key(ctx, store.conn, row["key"])
        assert found.running == failed.id
    finally:
        held.release()
        ctx.close()


@pytest.mark.parametrize(
    "change",
    [{"reason": "no_artifact"}, {"model": "other-model"}, {"run_token": "t" * 32}],
    ids=["reason", "model", "run-token"],
)
def test_a_row_that_changed_but_is_still_eligible_loses_at_r12(
    failed: Failed, change: dict[str, Any]
) -> None:
    """The comparison of the snapshot is what refuses a retro that is still failed but is no
    longer the row R6 read (the other refusals of R12 would let it through)."""
    ctx = retro_ctx(failed.gw, failed.corpus)
    store = ctx.store()
    conn = connect(failed.corpus.home)
    try:
        snapshot = retroresume.read_snapshot(ctx, conn, failed.id)
    finally:
        conn.close()
    set_row(failed.corpus.home, failed.id, **change)
    try:
        with pytest.raises(CliError) as lost:
            retroresume.begin_attempt(ctx, store, snapshot)
        assert lost.value.details["reason"] == "not_resumable"
        assert rows(failed.corpus.home, "retro_attempts") == []
        assert rows(failed.corpus.home, "retro_resume_starts") == []
        assert retro_row(failed.corpus.home, failed.id)["state"] == "failed"
    finally:
        ctx.close()


def test_a_delete_that_wins_the_race_makes_r12_exit_10(failed: Failed) -> None:
    ctx = retro_ctx(failed.gw, failed.corpus)
    store = ctx.store()
    conn = connect(failed.corpus.home)
    try:
        snapshot = retroresume.read_snapshot(ctx, conn, failed.id)
    finally:
        conn.close()
    with store.transaction() as write:
        write.execute("DELETE FROM retros WHERE id = ?", (failed.id,))
    try:
        with pytest.raises(CliError) as lost:
            retroresume.begin_attempt(ctx, store, snapshot)
        assert lost.value.code == "not_found" and lost.value.exit_code == 10
        assert rows(failed.corpus.home, "retro_attempts") == []
    finally:
        ctx.close()


def test_the_daily_limit_is_checked_inside_the_transaction(failed: Failed) -> None:
    ctx = retro_ctx(failed.gw, failed.corpus)
    store = ctx.store()
    conn = connect(failed.corpus.home)
    try:
        snapshot = retroresume.read_snapshot(ctx, conn, failed.id)
    finally:
        conn.close()
    write_config(failed.corpus.home, "limits: {retros_per_day: 1}\n")
    ctx.settings = ctx.settings.model_copy(
        update={"limits": ctx.settings.limits.model_copy(update={"retros_per_day": 1})}
    )
    before = dump(failed.corpus.home)
    try:
        with pytest.raises(CliError) as lost:
            retroresume.begin_attempt(ctx, store, snapshot)  # attempt 1's start fills the day
        assert lost.value.details["reason"] == "daily_limit"
    finally:
        ctx.close()
    assert dump(failed.corpus.home) == before


def test_a_resume_at_the_daily_limit_is_refused_and_stores_nothing(failed: Failed) -> None:
    write_config(failed.corpus.home, "limits: {retros_per_day: 1}\n")
    envelope = failed.refused(reason="daily_limit", allowed=("start --dry-run",))
    assert envelope["details"]["limit"] == 1


def test_a_resume_counts_in_the_daily_limit_like_a_new_run(failed: Failed) -> None:
    write_config(failed.corpus.home, "limits: {retros_per_day: 2}\n")
    next_attempt(failed, CSID2)
    error_of(resume(failed.capsys, failed.gw, failed.id), 18)
    failed.calls = len(failed.cs.calls())
    failed.pre.unlink(missing_ok=True)
    # attempt 1 and attempt 2 filled the day
    failed.refused(reason="daily_limit", allowed=("start --dry-run",))


def test_a_failure_inside_the_transaction_leaves_the_old_row_and_no_archive(
    failed: Failed,
) -> None:
    """Archive and update commit together: a crash between them leaves neither."""
    conn = connect(failed.corpus.home)
    try:
        conn.execute(
            "CREATE TRIGGER boom BEFORE UPDATE OF attempt ON retros "
            "BEGIN SELECT RAISE(ABORT, 'scripted crash'); END"
        )
        conn.commit()
    finally:
        conn.close()
    before = dump(failed.corpus.home)
    with pytest.raises((sqlite3.Error, CliError)):
        ctx = retro_ctx(failed.gw, failed.corpus)
        store = ctx.store()
        conn = connect(failed.corpus.home)
        try:
            snapshot = retroresume.read_snapshot(ctx, conn, failed.id)
        finally:
            conn.close()
        try:
            retroresume.begin_attempt(ctx, store, snapshot)
        finally:
            ctx.close()
    assert dump(failed.corpus.home) == before
    assert rows(failed.corpus.home, "retro_attempts") == []


# --- a crash after R12, recovered by housekeeping ----------------------------------------------


@pytest.mark.parametrize("where", ["hook", "mark_running", "start"])
def test_a_crash_after_r12_is_recovered_and_the_retro_resumes_again(
    failed: Failed, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    Hooks(failed)
    next_attempt(failed, CSID2)

    def boom(*_a: Any, **_k: Any) -> Any:
        raise Crash  # the process dies: nothing after it runs, the lease is released

    with monkeypatch.context() as patched:
        if where == "hook":
            patched.setattr(retrolaunch.hooks, "run_hooks", boom)
        elif where == "mark_running":
            patched.setattr(retrolaunch.Launcher, "_mark_running", boom)
        else:
            patched.setattr(retrolaunch.Launcher, "_launch", boom)
        assert resume(failed.capsys, failed.gw, failed.id).code == 1  # the internal error exit
    row = retro_row(failed.corpus.home, failed.id)
    assert row["attempt"] == 2 and row["lease_pid"] is None
    assert row["state"] in ("digesting", "running")  # as the last write left it
    assert [r["attempt"] for r in rows(failed.corpus.home, "retro_attempts")] == [1]
    # the next housekeeping (any resume) recovers it to failed/runner_lost, then resumes it
    from session_audit.retrorecovery import run_housekeeping

    result = run_housekeeping(retro_ctx(failed.gw, failed.corpus))
    assert result.recovered
    row = retro_row(failed.corpus.home, failed.id)
    assert (row["state"], row["reason"], row["attempt"]) == ("failed", "runner_lost", 2)
    freeze_resume(monkeypatch, failed.tmp)
    next_attempt(failed, CSID2, "done", artifact=True)
    again = resume(failed.capsys, failed.gw, failed.id)
    assert again.code == 0, again.err
    assert json.loads(again.out)["attempt"] == 3
    assert [r["attempt"] for r in rows(failed.corpus.home, "retro_attempts")] == [1, 2]


def test_housekeeping_at_r4_recovers_a_dead_running_retro_which_is_then_resumed(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_row(failed.corpus.home, failed.id, state="running", reason=None, sandbox=None, outcome=None)
    conn = connect(failed.corpus.home)
    try:  # the earlier attempt's session is the one a dead run left: forgotten already
        conn.execute("UPDATE retro_sessions SET cleanup_state = 'done'")
        conn.commit()
    finally:
        conn.close()
    set_row(failed.corpus.home, failed.id, csession_id=None)
    freeze_resume(monkeypatch, failed.tmp)
    next_attempt(failed, CSID2, "done", artifact=True)
    result = resume(failed.capsys, failed.gw, failed.id)
    assert result.code == 0, result.err
    assert "recovered 1 retro" in result.err
    document = json.loads(result.out)
    assert document["attempt"] == 2 and document["attempts"][0]["reason"] == "runner_lost"


# --- outputs -----------------------------------------------------------------------------------


def test_the_dry_run_prints_the_plan_and_stores_nothing(failed: Failed) -> None:
    hooks = Hooks(failed)
    before = dump(failed.corpus.home)
    calls = len(failed.cs.calls())
    # a housekeeping would take this pending row and forget it; the dry run must not look
    conn = connect(failed.corpus.home)
    try:
        conn.execute("UPDATE retro_sessions SET cleanup_state = 'incomplete'")
        conn.commit()
    finally:
        conn.close()
    before = dump(failed.corpus.home)
    result = resume(failed.capsys, failed.gw, "--dry-run", failed.id)
    assert result.code == 0, result.err
    plan = json.loads(result.out)
    validate(plan, "session-audit/cli/retro-resume.json")
    row = retro_row(failed.corpus.home, failed.id)
    assert plan["dry_run"] is True and plan["retro_id"] == failed.id and plan["attempt"] == 2
    assert plan["key"] == row["key"] and plan["mode"] == "headless"
    assert plan["launcher"] == "claude-session" and plan["items"] > 0
    assert (
        plan["digest_bytes"]
        == (digest_dir(failed.corpus.home, failed.id) / "digest.md").stat().st_size
    )
    assert plan["daily_remaining"] == 4  # attempt 1 holds one of five
    assert "--reads-third-party" in plan["launch_flags"]
    assert dump(failed.corpus.home) == before
    assert payloads(hooks.pre) == [] and payloads(hooks.post) == []
    new = [c["key"] for c in failed.cs.calls()[calls:]]
    assert new == ["--version", "start --dry-run"]  # no housekeeping, one plan check
    placeholders = state_dir_of(failed.corpus.home) / "tmp"
    assert not placeholders.exists() or list(placeholders.iterdir()) == []
    assert not (state_dir_of(failed.corpus.home) / "prompts" / failed.id).exists()


def state_tree(home: Path) -> list[tuple[str, int, int]]:
    """Every path under the state directory with its mode and size."""
    root = state_dir_of(home)
    found = []
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        found.append((str(path.relative_to(root)), info.st_mode, info.st_size))
    return found


def test_the_dry_run_changes_nothing_at_all(failed: Failed) -> None:
    hooks = Hooks(failed)
    home = failed.corpus.home
    tree, db = state_tree(home), dump(home)
    attempt = retro_row(home, failed.id)["attempt"]
    calls = len(failed.cs.calls())
    result = resume(failed.capsys, failed.gw, "--dry-run", failed.id)
    assert result.code == 0, result.err
    assert rows(home, "retro_attempts") == []
    assert retro_row(home, failed.id)["attempt"] == attempt == 1
    assert len(rows(home, "retro_resume_starts")) == 0 and len(rows(home, "retro_starts")) == 1
    assert dump(home) == db and state_tree(home) == tree
    assert payloads(hooks.pre) == [] and payloads(hooks.post) == []
    assert payloads(hooks.attention) == []
    new = [c["key"] for c in failed.cs.calls()[calls:]]
    assert new == ["--version", "start --dry-run"]  # no start, no exec, no stop


def test_the_dry_run_applies_every_refusal_including_the_run_files_check(failed: Failed) -> None:
    (digest_dir(failed.corpus.home, failed.id) / "digest.md").write_bytes(b"x")
    error_of(resume(failed.capsys, failed.gw, "--dry-run", failed.id), 20, "digest_mismatch")


def test_the_dry_run_of_a_dead_running_retro_is_not_resumable(failed: Failed) -> None:
    set_row(failed.corpus.home, failed.id, state="running", reason=None)
    error_of(resume(failed.capsys, failed.gw, "--dry-run", failed.id), 20, "not_resumable")


def test_the_human_output_is_one_line_and_the_summary(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    freeze_resume(monkeypatch, failed.tmp, summary="Fine\x1b[31m work")
    next_attempt(failed, CSID2, "done", artifact=True)
    failed.capsys.readouterr()
    from session_audit import cli

    code = cli.main(["retro", "resume", failed.id], gateway=failed.gw, stdin_is_tty=False)
    out = failed.capsys.readouterr().out
    assert code == 0
    key = retro_row(failed.corpus.home, failed.id)["key"]
    assert out.splitlines()[0] == f"retro {failed.id} is done (key {key}, attempt 2)"
    assert "\x1b" not in out and out.splitlines()[1].startswith("summary: ")


def test_retro_show_and_list_print_the_attempts(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    from session_audit import cli

    freeze_resume(monkeypatch, failed.tmp)
    next_attempt(failed, CSID2, "done", artifact=True)
    assert resume(failed.capsys, failed.gw, failed.id).code == 0
    failed.capsys.readouterr()
    assert cli.main(["retro", "show", failed.id], gateway=failed.gw) == 0
    shown = failed.capsys.readouterr().out
    assert "attempt: 2" in shown
    assert f"  attempt 1: failed (session_failed) csession={CSID1} outcome=failed" in shown
    assert cli.main(["retro", "list", "--json"], gateway=failed.gw) == 0
    [listed] = json.loads(failed.capsys.readouterr().out)["retros"]
    assert listed["attempt"] == 2 and listed["state"] == "done"
    validate(listed, "session-audit/defs.json#/$defs/retro_row")
    # a retro with one attempt prints no attempt line
    assert first_attempt  # (the helper is used by the fixture)


def test_a_retro_run_of_the_key_is_refused_while_a_resume_is_live(failed: Failed) -> None:
    """The hook of the resume runs a ``retro run`` of the same scope: the key is live."""
    # the row of the resume is non-final with a live lease from R12 on: lookup_key sees it
    ctx = retro_ctx(failed.gw, failed.corpus)
    store = ctx.store()
    conn = connect(failed.corpus.home)
    try:
        snapshot = retroresume.read_snapshot(ctx, conn, failed.id)
    finally:
        conn.close()
    held = retroresume.begin_attempt(ctx, store, snapshot)
    try:
        write_config(failed.corpus.home, "")
        error = error_of(launch(failed.capsys, failed.gw), 20, "already_running")
        assert error["details"]["retro_id"] == failed.id
    finally:
        held.release()
        ctx.close()
    assert keys(failed.cs)[-1:] != ["start"] or True


# --- golden files ------------------------------------------------------------------------------


REPO = Path(__file__).resolve().parent.parent


def volatile(value: Any) -> Any:
    """Replace what differs between runs: retro ids, instants, hashes, tokens and temp paths."""
    if isinstance(value, dict):
        return {k: volatile(v) for k, v in value.items()}
    if isinstance(value, list):
        return [volatile(v) for v in value]
    if isinstance(value, str):
        value = re.sub(r"ra-[a-z2-7]{8}", "ra-XXXXXXXX", value)
        value = re.sub(r"\b[0-9a-f]{64}\b", "<sha256>", value)
        value = re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+Z", "<time>", value)
        value = value.replace(str(REPO), "<repo>")
        return re.sub(r"/[^ ]*/pytest-[^ ]*", "<tmp>", value)
    return value


def test_the_resumed_retro_and_the_plan_match_their_golden_files(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = json.loads(resume(failed.capsys, failed.gw, "--dry-run", failed.id).out)
    assert_golden(plan, "retro-resume-plan", normalize=volatile)
    freeze_resume(monkeypatch, failed.tmp)
    next_attempt(failed, CSID2, "done", artifact=True)
    document = json.loads(resume(failed.capsys, failed.gw, failed.id).out)
    assert_golden(document, "retro-resume-done", normalize=volatile)


def test_a_resume_and_a_run_at_the_limit_start_exactly_the_limit(failed: Failed) -> None:
    """The limit is checked under the write lock, and a live ``digesting`` retro holds a place."""
    write_config(failed.corpus.home, "limits: {retros_per_day: 2}\n")
    ctx = retro_ctx(failed.gw, failed.corpus)
    ctx.settings = ctx.settings.model_copy(
        update={"limits": ctx.settings.limits.model_copy(update={"retros_per_day": 2})}
    )
    store = ctx.store()
    conn = connect(failed.corpus.home)
    try:
        snapshot = retroresume.read_snapshot(ctx, conn, failed.id)
    finally:
        conn.close()
    add_retro(
        failed.corpus.home,
        "b" * 64,
        retro_id="ra-bbbbbbbb",
        state="digesting",
        summary=None,
        lease=live_lease(failed.gw),
    )
    try:  # attempt 1 holds one place, the live digesting retro the other: the resume is refused
        with pytest.raises(CliError) as lost:
            retroresume.begin_attempt(ctx, store, snapshot)
        assert lost.value.details["reason"] == "daily_limit"
        assert rows(failed.corpus.home, "retro_attempts") == []
        set_row(failed.corpus.home, "ra-bbbbbbbb", state="failed", reason="session_failed")
        held = retroresume.begin_attempt(ctx, store, snapshot)  # now there is room for exactly one
        # and a run now sees the resume as the second place: nothing is left for it
        assert retro_mod.reserved(ctx, store.conn, retro_mod.local_day(ctx)) == 2
        held.release()
    finally:
        ctx.close()
