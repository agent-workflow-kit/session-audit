"""``retro resume`` refusals (#44, PR 2): usage, config and install checks (R1 to R3), every
eligibility refusal of R6 in its order, the interactive seam (R7). Every refusal stores nothing,
runs no hook and never calls ``claude-session start``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from session_audit import retroresume
from session_audit.retroview import encode_artifact

from .fake_claude_session import FakeClaudeSession, error_doc, step
from .ingesthelp import Corpus, Run, connect
from .resumehelp import (
    CSID2,
    CSID3,
    fake_cs,
    first_attempt,
    freeze_resume,
    resume,
    retro_row,
    script_attempt,
    set_row,
    stage_inputs,
)
from .retrohelp import KEY_A, RetroGateway, add_retro, live_lease, retro_ctx
from .schemas import validate
from .test_retro_launch import error_of, rows, write_config
from .test_retro_launch_flow import hook_config, payloads, recorder

TABLES = ("retros", "retro_attempts", "retro_resume_starts", "retro_starts", "retro_sessions")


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


def dump(home: Path) -> list[list[tuple[Any, ...]]]:
    """Every row of the tables a resume could write."""
    out = []
    conn = connect(home)
    try:
        for table in TABLES:
            out.append([tuple(r) for r in conn.execute(f"SELECT * FROM {table}")])  # noqa: S608
    finally:
        conn.close()
    return out


class Failed:
    """A first attempt that ended failed, a pre-retro recorder, and the call count of the fake."""

    def __init__(
        self,
        corpus: Corpus,
        gw: RetroGateway,
        cs: FakeClaudeSession,
        capsys: pytest.CaptureFixture[str],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        outcome: str = "failed",
        **script: Any,
    ) -> None:
        self.corpus, self.gw, self.cs, self.capsys, self.tmp = corpus, gw, cs, capsys, tmp_path
        freeze_resume(monkeypatch, tmp_path)
        self.pre = tmp_path / "pre-retro.jsonl"
        write_config(corpus.home, hook_config(tmp_path, pre_retro=recorder(self.pre)))
        self.id = first_attempt(capsys, gw, corpus, cs, tmp_path, outcome, **script)
        self.pre.unlink(missing_ok=True)  # the first attempt's own hook entry
        self.calls = len(cs.calls())

    def refused(
        self,
        *argv: str,
        code: int = 20,
        reason: str | None = None,
        dry: bool = False,
        allowed: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Resume, expect the refusal, and check nothing was stored, no hook ran and no
        claude-session call but ``--version`` was made."""
        before = dump(self.corpus.home)
        flags = ("--dry-run",) if dry else ()
        result = resume(self.capsys, self.gw, *flags, *(argv or (self.id,)))
        envelope = error_of(result, code, reason)
        assert dump(self.corpus.home) == before
        assert payloads(self.pre) == []
        new = [c["key"] for c in self.cs.calls()[self.calls :]]
        assert set(new) <= {"--version", *allowed}, new
        assert "start" not in new and "exec" not in new
        return envelope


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


# --- R1: usage ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["ra-abcdefgh", "ra-abcdefgi"],
        ["ra-"],
        ["ra-abc"],
        ["ra-abcdefgh1"],
        ["../etc/passwd"],
        ["ra-abcd/../x"],
        ["ra-ab\ncd"],
        ["--again", "ra-abcdefgh"],
        ["--skill", "a:b", "ra-abcdefgh"],
        ["--model", "x", "ra-abcdefgh"],
        ["--mode", "headless", "ra-abcdefgh"],
        ["--session", "x", "ra-abcdefgh"],
        ["--timeout", "0s", "ra-abcdefgh"],
        ["--timeout", "3h", "ra-abcdefgh"],
        ["--max-turns", "0", "ra-abcdefgh"],
        ["--max-turns", "1001", "ra-abcdefgh"],
        ["--decision-id", "bad id", "ra-abcdefgh"],
    ],
)
def test_usage_errors_are_exit_2_and_touch_nothing(
    gw: RetroGateway, cs: FakeClaudeSession, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    result = resume(capsys, gw, *argv)
    assert result.code == 2, result.err
    assert [c["key"] for c in cs.calls()] == []  # not even --version


def test_the_timeout_and_turn_bounds_name_the_flag(
    gw: RetroGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    for flag, value in (("--timeout", "3h"), ("--max-turns", "1001")):
        document = json.loads(resume(capsys, gw, flag, value, "ra-abcdefgh").out)
        assert document["error"]["details"]["field"] == flag


# --- R2 and R3 ---------------------------------------------------------------------------------


def test_no_store_means_the_retro_is_unknown(
    gw: RetroGateway, cs: FakeClaudeSession, capsys: pytest.CaptureFixture[str]
) -> None:
    result = resume(capsys, gw, "ra-abcdefgh")
    error_of(result, 10)


def test_an_unknown_retro_is_exit_10_and_an_ambiguous_prefix_exit_21(failed: Failed) -> None:
    other = failed.id[:7] + ("a" if failed.id[7] != "a" else "b") + "aaa"
    add_retro(
        failed.corpus.home,
        KEY_A,
        retro_id=other,
        state="failed",
        reason="session_failed",
        summary=None,
    )
    failed.refused("ra-zzzzzzzz", code=10)
    ambiguous = failed.refused(failed.id[:7], code=21)
    assert sorted(ambiguous["details"]["matches"]) == sorted([failed.id, other])


def test_a_retro_row_that_does_not_fit_is_exit_10(failed: Failed) -> None:
    set_row(failed.corpus.home, failed.id, counts="{}")
    failed.refused(failed.id, code=10)


def test_claude_session_missing_or_too_old_is_exit_12_before_anything(failed: Failed) -> None:
    failed.gw.fake = None
    failed.gw.version = None
    failed.refused(code=12, reason="claude_session_missing")
    failed.gw.version = "claude-session 0.1.0\n"
    failed.refused(code=12, reason="claude_session_too_old")


def test_an_unsafe_permission_profile_config_is_refused(failed: Failed) -> None:
    write_config(failed.corpus.home, 'retro: {sandbox: "off"}\n')
    # no terminal: the sandbox rule of R2
    failed.refused(code=20, reason="config_unsafe")


# --- R6: eligibility, in order -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("canceled", "hook_vetoed"),
        ("canceled", "interrupted"),
        ("digesting", None),
        ("running", None),
        ("validating", None),
    ],
)
def test_every_other_state_is_not_resumable(failed: Failed, state: str, reason: str | None) -> None:
    set_row(failed.corpus.home, failed.id, state=state, reason=reason)
    # a real run first recovers a non-final retro whose holder is dead (R4); a dry run does not
    failed.refused(reason="not_resumable", dry=True)


def test_a_done_retro_is_not_resumable(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done = Failed(corpus, gw, cs, capsys, tmp_path, monkeypatch, "done", artifact=True)
    assert retro_row(corpus.home, done.id)["state"] == "done"
    envelope = done.refused(reason="not_resumable")
    assert envelope["details"]["retro_id"] == done.id


def test_every_eligible_failure_reason_and_escalation_reason_passes_r6(failed: Failed) -> None:
    reasons = {
        "failed": (
            "runner_lost session_not_started claude_session_error agent_spawn_error "
            "session_failed no_artifact artifact_invalid identity_mismatch marker_mismatch "
            "no_valid_findings"
        ).split(),
        "escalated": ["hook_escalated", "session_blocked", "session_needs_input"],
    }
    ctx = retro_ctx(failed.gw, failed.corpus)
    for state, names in reasons.items():
        for reason in names:
            set_row(failed.corpus.home, failed.id, state=state, reason=reason)
            conn = connect(failed.corpus.home)
            try:
                found = retroresume.read_snapshot(ctx, conn, failed.id)  # raises on a refusal
            finally:
                conn.close()
            assert (found.retro["state"], found.retro["reason"]) == (state, reason)


def test_a_live_lease_is_in_use(failed: Failed) -> None:
    pid, start, expires = live_lease(failed.gw)
    set_row(
        failed.corpus.home, failed.id, lease_pid=pid, lease_start=start, lease_expires_at=expires
    )
    failed.refused(reason="in_use")


def test_an_expired_or_foreign_dead_lease_is_not_in_use(failed: Failed) -> None:
    set_row(
        failed.corpus.home,
        failed.id,
        lease_pid=999_999_999,
        lease_start="never",
        lease_expires_at=10**15,
    )
    result = resume(failed.capsys, failed.gw, failed.id, "--dry-run")
    assert result.code == 0, result.err


def test_max_attempts_one_turns_resume_off_with_the_limit_in_the_details(failed: Failed) -> None:
    write_config(failed.corpus.home, "retro: {max_attempts: 1}\n")
    envelope = failed.refused(reason="resume_limit")
    assert envelope["details"]["limit"] == 1 and envelope["details"]["retro_id"] == failed.id


def test_the_third_attempt_is_the_last_with_the_default_limit(
    failed: Failed, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number, csid in ((2, CSID2), (3, CSID3)):
        script_attempt(failed.cs, failed.tmp, csid, "failed")
        stage_inputs(failed.tmp, failed.corpus.home, failed.id, csid)
        result = resume(failed.capsys, failed.gw, failed.id)
        error_of(result, 18)  # session_ended
        assert retro_row(failed.corpus.home, failed.id)["attempt"] == number
    failed.calls = len(failed.cs.calls())
    failed.pre.unlink(missing_ok=True)  # the hook entries of the two attempts
    envelope = failed.refused(reason="resume_limit")
    assert envelope["details"]["limit"] == 3
    assert [r["attempt"] for r in rows(failed.corpus.home, "retro_attempts")] == [1, 2]


@pytest.mark.parametrize(
    ("sandbox", "outcome", "resumable"),
    [
        (0, "failed", False),
        (None, "failed", False),
        (0, None, False),
        (1, "failed", True),
        (None, None, True),
    ],
)
def test_the_sandbox_rule_of_the_current_attempt(
    failed: Failed, sandbox: int | None, outcome: str | None, resumable: bool
) -> None:
    set_row(failed.corpus.home, failed.id, sandbox=sandbox, outcome=outcome)
    if resumable:
        assert resume(failed.capsys, failed.gw, failed.id, "--dry-run").code == 0
    else:
        envelope = failed.refused(reason="not_resumable")
        assert envelope["details"]["retro_id"] == failed.id


@pytest.mark.parametrize(
    ("sandbox", "outcome", "resumable"),
    [(0, "failed", False), (None, "failed", False), (1, "failed", True), (None, None, True)],
)
def test_the_sandbox_rule_reads_every_archived_attempt(
    failed: Failed, sandbox: int | None, outcome: str | None, resumable: bool
) -> None:
    script_attempt(failed.cs, failed.tmp, CSID2, "failed")
    stage_inputs(failed.tmp, failed.corpus.home, failed.id, CSID2)
    error_of(resume(failed.capsys, failed.gw, failed.id), 18)
    conn = connect(failed.corpus.home)
    try:
        conn.execute(
            "UPDATE retro_attempts SET sandbox = ?, outcome = ? WHERE attempt = 1",
            (sandbox, outcome),
        )
        conn.commit()
    finally:
        conn.close()
    failed.calls = len(failed.cs.calls())
    failed.pre.unlink(missing_ok=True)  # the hook entry of attempt 2
    if resumable:
        assert resume(failed.capsys, failed.gw, failed.id, "--dry-run").code == 0
    else:
        failed.refused(reason="not_resumable")


def test_a_failed_retro_with_a_stored_artifact_is_not_resumable(failed: Failed) -> None:
    conn = connect(failed.corpus.home)
    try:
        envelope = encode_artifact(
            {"findings": [], "candidates": []},
            [],
            {"digest_bytes": 0, "items_total": 0, "items_kept": 0, "sessions": []},
            {},
        )
        conn.execute(
            "INSERT INTO retro_artifacts (retro_id, artifact, summary) VALUES (?, ?, 'x')",
            (failed.id, envelope),
        )
        conn.commit()
    finally:
        conn.close()
    failed.refused(reason="not_resumable")


def test_an_unforgotten_session_row_is_cleanup_pending(failed: Failed) -> None:
    conn = connect(failed.corpus.home)
    try:
        conn.execute(
            "UPDATE retro_sessions SET forgotten_at = NULL, cleanup_state = 'pending' "
            "WHERE retro_id = ?",
            (failed.id,),
        )
        conn.commit()
    finally:
        conn.close()
    failed.refused(reason="cleanup_pending", dry=True)


def test_housekeeping_retries_the_cleanup_first_so_a_failing_status_leaves_the_refusal(
    failed: Failed,
) -> None:
    conn = connect(failed.corpus.home)
    try:
        conn.execute(
            "UPDATE retro_sessions SET forgotten_at = NULL, cleanup_state = 'pending' "
            "WHERE retro_id = ?",
            (failed.id,),
        )
        conn.commit()
    finally:
        conn.close()
    failed.cs.script("status", step(error_doc("failed", "scripted"), exit=12))
    failed.refused(reason="cleanup_pending", allowed=("status", "forget", "list", "stop"))


@pytest.mark.parametrize(
    ("state", "forgotten", "pending"),
    [
        ("incomplete", 1, False),
        ("skipped", None, False),
        ("done", 1, False),
        ("incomplete", None, True),
    ],
)
def test_only_an_unforgotten_session_that_is_not_skipped_blocks(
    failed: Failed, state: str, forgotten: int | None, pending: bool
) -> None:
    conn = connect(failed.corpus.home)
    try:
        conn.execute(
            "UPDATE retro_sessions SET forgotten_at = ?, cleanup_state = ? WHERE retro_id = ?",
            (forgotten, state, failed.id),
        )
        conn.commit()
    finally:
        conn.close()
    if pending:
        failed.refused(reason="cleanup_pending", dry=True)
    else:
        assert resume(failed.capsys, failed.gw, failed.id, "--dry-run").code == 0


def key_of(failed: Failed) -> str:
    return str(retro_row(failed.corpus.home, failed.id)["key"])


def test_a_live_retro_of_the_key_is_already_running_and_names_it(failed: Failed) -> None:
    add_retro(
        failed.corpus.home,
        key_of(failed),
        retro_id="ra-bbbbbbbb",
        state="running",
        summary=None,
        lease=live_lease(failed.gw),
    )
    envelope = failed.refused(reason="already_running")
    assert envelope["details"]["retro_id"] == "ra-bbbbbbbb"


def test_a_done_retro_of_the_key_is_key_answered_and_names_the_newest(failed: Failed) -> None:
    for retro_id, created in (("ra-bbbbbbbb", 5_000), ("ra-cccccccc", 6_000)):
        add_retro(failed.corpus.home, key_of(failed), retro_id=retro_id, created=created)
    envelope = failed.refused(reason="key_answered")
    assert envelope["details"]["retro_id"] == "ra-cccccccc"


def test_a_done_row_that_does_not_fit_is_not_counted(failed: Failed) -> None:
    add_retro(failed.corpus.home, key_of(failed), retro_id="ra-bbbbbbbb", summary=None)
    assert resume(failed.capsys, failed.gw, failed.id, "--dry-run").code == 0


def test_the_refusals_come_in_the_documented_order(failed: Failed) -> None:
    """Everything wrong at once: the first row of R6 that applies wins."""
    home = failed.corpus.home
    add_retro(home, key_of(failed), retro_id="ra-bbbbbbbb")  # key_answered
    conn = connect(home)
    try:
        conn.execute("UPDATE retro_sessions SET forgotten_at = NULL, cleanup_state = 'pending'")
        conn.commit()
    finally:
        conn.close()
    failed.refused(reason="cleanup_pending", dry=True)
    set_row(home, failed.id, sandbox=0)
    failed.refused(reason="not_resumable", dry=True)
    write_config(home, "retro: {max_attempts: 1}\n")
    failed.refused(reason="resume_limit", dry=True)
    pid, start, expires = live_lease(failed.gw)
    set_row(home, failed.id, lease_pid=pid, lease_start=start, lease_expires_at=expires)
    failed.refused(reason="in_use", dry=True)
    set_row(home, failed.id, state="canceled", reason="interrupted")
    failed.refused(reason="not_resumable", dry=True)


# --- R7 ----------------------------------------------------------------------------------------


def test_a_stored_interactive_retro_is_refused_until_the_interactive_resume_lands(
    failed: Failed,
) -> None:
    set_row(failed.corpus.home, failed.id, mode="interactive")
    envelope = failed.refused(code=2, reason="mode_unsupported")
    assert envelope["code"] == "usage"


# --- the envelope of each refusal validates ----------------------------------------------------


def test_every_refusal_envelope_validates_and_names_the_retro(failed: Failed) -> None:
    set_row(failed.corpus.home, failed.id, state="canceled", reason="interrupted")
    result: Run = resume(failed.capsys, failed.gw, failed.id)
    validate(json.loads(result.out), "session-audit/cli/error.json")
