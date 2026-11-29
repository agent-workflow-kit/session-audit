"""``retro resume`` end to end (#44, PR 2): the happy path over a failed first attempt, the
transition rows and the outputs. The first attempt is a real ``retro run`` against the fake
claude-session; the second is scripted over it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from .fake_claude_session import FakeClaudeSession
from .ingesthelp import Corpus
from .resumehelp import (
    CSID1,
    CSID2,
    digest_dir,
    fake_cs,
    first_attempt,
    freeze_resume,
    resume,
    retro_row,
    script_attempt,
    stage_inputs,
)
from .retrohelp import RetroGateway
from .schemas import validate
from .test_retro_launch import keys, rows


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


def test_a_failed_retro_resumes_into_a_fresh_session_and_ends_done(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seen = freeze_resume(monkeypatch, tmp_path)
    retro_id = first_attempt(capsys, gw, corpus, cs, tmp_path)
    before = retro_row(corpus.home, retro_id)
    assert (before["state"], before["reason"], before["attempt"]) == ("failed", "session_failed", 1)
    digest_before = (digest_dir(corpus.home, retro_id) / "digest.md").read_bytes()
    script_attempt(cs, tmp_path, CSID2, "done", artifact=True)
    stage_inputs(tmp_path, corpus.home, retro_id, CSID2)
    result = resume(capsys, gw, retro_id)
    assert result.code == 0, result.err
    document = json.loads(result.out)
    validate(document, "session-audit/cli/retro-resume.json")
    assert document["id"] == retro_id and document["state"] == "done"
    assert document["attempt"] == 2 and document["csession_id"] == CSID2
    assert [a["attempt"] for a in document["attempts"]] == [1]
    assert document["attempts"][0]["csession_id"] == CSID1
    assert document["attempts"][0]["reason"] == "session_failed"
    after = retro_row(corpus.home, retro_id)
    for column in ("key", "run_token", "digest_sha256", "context_sha256", "created_at", "skill"):
        assert after[column] == before[column], column
    assert (digest_dir(corpus.home, retro_id) / "digest.md").read_bytes() == digest_before
    assert seen[0].identity.run_token == before["run_token"]
    [archived] = rows(corpus.home, "retro_attempts")
    assert (archived["retro_id"], archived["attempt"], archived["csession_id"]) == (
        retro_id,
        1,
        CSID1,
    )
    assert len(rows(corpus.home, "retro_starts")) == 1
    [start] = rows(corpus.home, "retro_resume_starts")
    assert (start["retro_id"], start["attempt"]) == (retro_id, 2)
    # a fresh session: the second one is never a resume, a fork or an adoption of the first
    started = [c["argv"] for c in cs.calls() if c["key"] == "start"]
    assert len(started) == 2
    for argv in started:
        assert "--resume" not in argv and "--fork" not in argv
    assert not any(c["argv"][:1] == ["resume"] for c in cs.calls())
    assert keys(cs)[-4:] == ["start", "exec", "status", "forget"]
    cs.assert_outputs_valid()
