"""Helpers for the ``retro resume`` tests (#44, PR 2): a first attempt that ends ``failed`` through
the real ``retro run`` path with the fake claude-session, the second attempt scripted over it, the
frozen artifact of a resume (built from the launcher's identity, so the run token is the stored
one), and direct rewrites of the stored run files."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from session_audit import cli, retroartifact, retrolaunch
from session_audit.retrocontext import CONTEXT_NAME

from .fake_claude_session import (
    FakeClaudeSession,
    exec_doc,
    forget_doc,
    plan_doc,
    start_doc,
    status_doc,
    step,
    stop_doc,
    version_step,
)
from .ingesthelp import Corpus, Run, connect, state_dir_of
from .retrohelp import RetroGateway
from .test_retro_launch import EXIT_OF, error_of, launch, prepared_corpus, rows, write_config
from .test_retro_launch_flow import hook_config, payloads, recorder

CSID1 = "cs-aaaaaaab"
CSID2 = "cs-aaaaaaac"
CSID3 = "cs-aaaaaaad"
MARKER = "resume-marker-" + "c" * 8


def sessions_root(tmp_path: Path) -> Path:
    return tmp_path / "state" / "sessions"


def fake_cs(gw: RetroGateway, tmp_path: Path) -> FakeClaudeSession:
    """The fake with a launch plan whose session directory lies under ``tmp_path`` (a resume
    reads the staged inputs from the session directory ``start`` printed)."""
    (tmp_path / "fake").mkdir()
    fake = FakeClaudeSession(tmp_path / "fake")
    fake.script("--version", version_step())
    fake.script(
        "start --dry-run", step(plan_doc({"cwd": f"{sessions_root(tmp_path)}/cs-aaaaaaaa/work"}))
    )
    gw.fake = fake
    return fake


def script_attempt(
    fake: FakeClaudeSession,
    tmp_path: Path,
    csid: str,
    outcome: str = "failed",
    *,
    sandbox: bool | None = True,
    artifact: bool = False,
    exec_exit: int | None = None,
) -> None:
    """Script a whole launch of session ``csid`` that ends with ``outcome`` (the rows of
    ``test_retro_launch.session_run``, with the session directory under ``tmp_path``)."""
    code = EXIT_OF[outcome] if exec_exit is None else exec_exit
    directory = f"{sessions_root(tmp_path)}/{csid}"
    fake.script("start", step({**start_doc(csid), "csession_dir": directory}))
    fake.script("exec", step(exec_doc(csid, outcome, artifact=artifact), exit=code))
    fake.script(
        "status",
        step(
            status_doc(csid, outcome=outcome, sandbox_active=sandbox, artifact=artifact),
            unvalidated=sandbox is None,
        ),
    )
    private = sessions_root(tmp_path).parent / "private" / csid
    fake.script("forget", step(forget_doc(csid), remove_paths=[directory, private]))
    fake.script("stop", step(stop_doc(csid)))


def first_attempt(
    capsys: pytest.CaptureFixture[str],
    gw: RetroGateway,
    corpus: Corpus,
    fake: FakeClaudeSession,
    tmp_path: Path,
    outcome: str = "failed",
    **script: Any,
) -> str:
    """A ``retro run`` that ends ``failed`` (or ``escalated``) on session ``CSID1``; returns the
    retro id."""
    prepared_corpus(gw, corpus, capsys)
    script_attempt(fake, tmp_path, CSID1, outcome, **script)
    launch(capsys, gw)
    [row] = rows(corpus.home)
    return str(row["id"])


def resume(capsys: pytest.CaptureFixture[str], gw: RetroGateway, *argv: str) -> Run:
    capsys.readouterr()
    code = cli.main(["retro", "resume", "--json", *argv], gateway=gw, stdin_is_tty=False)
    captured = capsys.readouterr()
    return Run(code, captured.out, captured.err)


def freeze_resume(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    token: str | None = None,
    summary: str = "The retry went fine",
) -> list[Any]:
    """Make ``collect`` return a report whose frozen file is a valid artifact of the launcher's
    stored identity (``token`` replaces the run token). Returns the list the launchers are
    appended to."""
    real = retrolaunch.Launcher._collect
    seen: list[Any] = []

    def collect(self: Any, csid: str) -> Any:
        collected = real(self, csid)
        assert collected is not None
        if collected.report is None or collected.report.get("artifact") is None:
            return collected  # a run that reported no artifact stays without one
        seen.append(self)
        item = self.identity.manifest["sessions"][0]["items"][0]
        document = {
            "retro_id": self.row.id,
            "run_token": token or self.identity.run_token,
            "digest_sha256": self.identity.digest_sha256,
            "marker": MARKER,
            "summary": summary,
            "findings": [
                {
                    "id": "f1",
                    "category": "friction",
                    "severity": "low",
                    "title": "Slow start",
                    "detail": "It took a while",
                    "evidence": [{"kind": "item", "ref": item}],
                }
            ],
            "candidates": [],
        }
        data = json.dumps(document).encode()
        path = tmp_path / "frozen-audit.json"
        path.write_bytes(data)
        info = {
            "name": "audit.json",
            "path": str(path),
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }
        report = {"status": "done", "implicit": False, "artifact": info}
        return dataclasses.replace(collected, report=report)

    monkeypatch.setattr(retrolaunch.Launcher, "_collect", collect)
    monkeypatch.setattr(retroartifact, "bundled_marker", lambda _gw, _dir: MARKER)
    return seen


def retro_row(home: Path, retro_id: str) -> sqlite3.Row:
    conn = connect(home)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM retros WHERE id = ?", (retro_id,)).fetchone()
        assert row is not None
        return row  # type: ignore[no-any-return]
    finally:
        conn.close()


def digest_dir(home: Path, retro_id: str) -> Path:
    return state_dir_of(home) / "digests" / retro_id


def set_row(home: Path, retro_id: str, **columns: Any) -> None:
    conn = connect(home)
    try:
        names = ", ".join(f"{name} = ?" for name in columns)
        conn.execute(f"UPDATE retros SET {names} WHERE id = ?", (*columns.values(), retro_id))  # noqa: S608
        conn.commit()
    finally:
        conn.close()


def stage_inputs(
    tmp_path: Path, home: Path, retro_id: str, csid: str, *, tamper: str = "", flip: str = ""
) -> None:
    """What claude-session stages into the new session: copies of the stored digest and manifest
    under ``inputs/1/`` of the session directory (``tamper`` names a file that gets extra bytes,
    ``flip`` one whose first byte changes: the same size)."""
    target = sessions_root(tmp_path) / csid / "inputs" / "1"
    target.mkdir(parents=True, exist_ok=True)
    for name in ("digest.md", "manifest.json"):
        data = (digest_dir(home, retro_id) / name).read_bytes()
        if name == tamper:
            data += b"x"
        if name == flip:
            data = bytes([data[0] ^ 1]) + data[1:]
        (target / name).write_bytes(data)


def reanchor(home: Path, retro_id: str, context: dict[str, Any]) -> None:
    """Write ``context`` as the stored ``context.json`` and anchor the row on it (a hostile file
    whose hashes are consistent, so the check has to find the fault by content)."""
    data = (json.dumps(context, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    path = digest_dir(home, retro_id) / CONTEXT_NAME
    path.write_bytes(data)
    set_row(home, retro_id, context_sha256=hashlib.sha256(data).hexdigest())


def context_of(home: Path, retro_id: str) -> dict[str, Any]:
    return json.loads((digest_dir(home, retro_id) / CONTEXT_NAME).read_text("ascii"))  # type: ignore[no-any-return]


TABLES = ("retros", "retro_attempts", "retro_resume_starts", "retro_starts", "retro_sessions")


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
        self.err = ""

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
        self.err = result.err  # the hint is on stderr, not in the envelope
        assert dump(self.corpus.home) == before
        assert payloads(self.pre) == []
        new = [c["key"] for c in self.cs.calls()[self.calls :]]
        assert set(new) <= {"--version", *allowed}, new
        assert "start" not in new and "exec" not in new
        return envelope
