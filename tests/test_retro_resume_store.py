"""Retro resume, PR 1 of #44 (store and run path, no new command): the run files written at step 14
before the ``pre-retro`` hook with the identity columns, the digest retention rules, the artifact
check's context as values, the daily limit over ``retro_resume_starts`` with the attempt-aware
refund, and ``attempt`` and ``attempts`` in the outputs, the hooks and the log."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from session_audit import cli, retro, retrofiles, retrokey, retrolaunch, retrostate, retroview
from session_audit.fencing import SectionHash
from session_audit.retroartifact import (
    ArtifactContext,
    digest_metrics,
    digest_skipped,
    validate_and_store_artifact,
)
from session_audit.retrocontext import CONTEXT_NAME, KEYS
from session_audit.retrooutcome import Collected
from session_audit.retroview import load_retro

from .fake_claude_session import FakeClaudeSession, start_doc, step
from .ingesthelp import Corpus, connect, state_dir_of
from .recoveryhelp import ensure_store
from .retrohelp import RetroGateway, add_retro, retro_ctx
from .schemas import validate
from .signalhelp import corpus_fixture, cs_fixture, gw_fixture
from .test_plugins import make_plugin
from .test_retro_artifact import Harness, artifact
from .test_retro_artifact_flow import freeze
from .test_retro_launch import (
    CSID,
    error_of,
    keys,
    launch,
    log_entries,
    prepared_corpus,
    rows,
    session_run,
    the_retro,
    write_config,
)
from .test_retro_launch_flow import hook_config, payloads, recorder

# context.json is a stored file, not a command output: no schema, so a plain golden file
GOLDEN = Path(__file__).resolve().parent / "golden" / "retro-context-run.json"


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> RetroGateway:
    return gw_fixture(monkeypatch)


@pytest.fixture
def corpus(_private_environment: Path) -> Corpus:
    return corpus_fixture(_private_environment)


@pytest.fixture
def cs(gw: RetroGateway, tmp_path: Path) -> FakeClaudeSession:
    return cs_fixture(gw, tmp_path)


def digest_dir(corpus: Corpus, retro_id: str) -> Path:
    return state_dir_of(corpus.home) / "digests" / retro_id


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --- step 14: the files and the identity columns before the hook -------------------------------


def probe_script(tmp_path: Path, database: Path, directory: Path, out: Path) -> Path:
    """A hook that records what a ``pre-retro`` entry can see: the files of the retro's digest
    directory and the identity columns of its row."""
    script = tmp_path / "probe.py"
    script.write_text(
        "import hashlib, json, os, sqlite3\n"
        f"c = sqlite3.connect({str(database)!r}, timeout=0.5)\n"
        "row = c.execute('SELECT id, state, run_token, digest_sha256, context_sha256 FROM retros')"
        ".fetchall()\n"
        f"d = os.path.join({str(directory)!r}, row[0][0])\n"
        "names = sorted(os.listdir(d)) if os.path.isdir(d) else []\n"
        "ctx = open(os.path.join(d, 'context.json'), 'rb').read() if names else b''\n"
        f"open({str(out)!r}, 'w').write(json.dumps({{'row': row, 'names': names,"
        " 'context_sha': hashlib.sha256(ctx).hexdigest()}))\n"
    )
    return script


def test_the_files_and_the_identity_columns_exist_before_the_first_pre_retro_hook(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs)
    state = state_dir_of(corpus.home)
    seen = tmp_path / "seen.json"
    script = probe_script(tmp_path, state / "state.db", state / "digests", seen)
    write_config(corpus.home, hook_config(tmp_path, pre_retro=f"python3 {script}; exit 13"))
    error_of(launch(capsys, gw), 13, "hook_escalated")
    found = json.loads(seen.read_text())
    [[retro_id, state_name, token, digest_sha, context_sha]] = found["row"]
    assert state_name == "digesting"  # the state is unchanged: the hook has not run its verdict
    assert found["names"] == ["context.json", "digest.md", "manifest.json"]
    assert len(token) == 32 and len(digest_sha) == 64
    assert context_sha == found["context_sha"]  # the row anchors context.json
    row = the_retro(corpus.home)
    assert (row["run_token"], row["digest_sha256"], row["context_sha256"]) == (
        token,
        digest_sha,
        context_sha,
    )


def test_context_json_is_closed_ascii_one_line_and_proves_the_key(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs)
    write_config(corpus.home, hook_config(tmp_path, pre_retro="exit 13"))
    error_of(launch(capsys, gw), 13)
    row = the_retro(corpus.home)
    directory = digest_dir(corpus, row["id"])
    raw = (directory / CONTEXT_NAME).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == row["context_sha256"]
    assert raw.isascii() and raw.endswith(b"\n") and raw.count(b"\n") == 1
    context = json.loads(raw)
    assert tuple(context) == KEYS  # closed, in the documented order
    assert context["v"] == 1 and context["retro_id"] == row["id"]
    assert context["digest_sha256"] == row["digest_sha256"] == sha(directory / "digest.md")
    assert context["digest_bytes"] == (directory / "digest.md").stat().st_size
    assert context["manifest_sha256"] == sha(directory / "manifest.json")
    assert context["manifest_bytes"] == (directory / "manifest.json").stat().st_size
    manifest = json.loads((directory / "manifest.json").read_text())
    assert context["digest_format"] == manifest["digest_format"]
    assert [s["ref"] for s in context["sections"]] == [s["ref"] for s in manifest["sessions"]]
    assert all(set(s) == {"ref", "session_id", "sha256"} for s in context["sections"])
    # the stored section hashes recompute the key: a resume proves format, skill and model
    sections = [SectionHash(s["ref"], s["session_id"], s["sha256"]) for s in context["sections"]]
    assert retrokey.retro_key(sections, row["skill"], row["model"], row["mode"]) == row["key"]
    # the bundled skill's marker is expected: its hash is stored (null would mean none expected)
    assert len(context["marker_sha256"]) == 64
    for mode in (0o700,):
        assert directory.stat().st_mode & 0o7777 == mode
    for name in ("context.json", "digest.md", "manifest.json"):
        assert (directory / name).stat().st_mode & 0o7777 == 0o600


def test_a_custom_skill_without_a_marker_stores_a_null_marker_hash(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs)
    plugin = make_plugin(tmp_path / "plug", name="mine", skill="audit")
    write_config(
        corpus.home,
        hook_config(tmp_path, pre_retro="exit 13") + f"retro:\n  plugin_dirs: ['{plugin}']\n",
    )
    error_of(launch(capsys, gw, "--skill", "mine:audit"), 13)
    row = the_retro(corpus.home)
    context = json.loads((digest_dir(corpus, row["id"]) / CONTEXT_NAME).read_bytes())
    assert context["marker_sha256"] is None


def normalize(context: dict[str, Any]) -> dict[str, Any]:
    """Volatile values (the retro id, the nonce-dependent digest and manifest hashes and sizes)
    replaced; the metrics, the skipped rows, the session ids and the marker hash stay."""
    out = dict(context)
    for name in ("retro_id", "digest_sha256", "manifest_sha256"):
        out[name] = f"<{name}>"
    for name in ("digest_bytes", "manifest_bytes"):
        out[name] = 0
    # the section hashes follow the running Python's Unicode database (textsafe): the key test
    # above recomputes them, the golden file only pins their shape
    out["sections"] = [{**s, "sha256": "<sha256>"} for s in context["sections"]]
    return out


def test_the_context_of_a_done_run_equals_its_retro_object_and_the_golden_file(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from .test_retro_artifact_flow import MARKER

    prepared_corpus(gw, corpus, capsys)
    session_run(cs, "done", artifact=True)
    freeze(monkeypatch, tmp_path)
    result = launch(capsys, gw)
    assert result.code == 0, result.err
    document = json.loads(result.out)
    row = the_retro(corpus.home)
    context = json.loads((digest_dir(corpus, row["id"]) / CONTEXT_NAME).read_bytes())
    assert context["metrics"] == document["metrics"] and context["metrics"]
    assert context["skipped"] == document["skipped"]
    assert context["marker_sha256"] == hashlib.sha256(MARKER.encode()).hexdigest()
    shown = normalize(context)
    if os.environ.get("UPDATE_GOLDEN") == "1":
        GOLDEN.write_text(json.dumps(shown, indent=2, sort_keys=True) + "\n")
    assert shown == json.loads(GOLDEN.read_text())


def test_a_digest_file_that_cannot_be_written_ends_failed_exit_12_with_no_hook_and_no_start(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs)
    marks = tmp_path / "marks"
    write_config(corpus.home, hook_config(tmp_path, pre_retro=recorder(marks)))

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise retrofiles.FilesError("scripted", retryable=True)

    monkeypatch.setattr(retrolaunch.retrofiles, "write_digest_files", refuse)
    error = error_of(launch(capsys, gw), 12, "store_unwritable")
    assert error["details"]["retryable"] is True
    row = the_retro(corpus.home)
    assert (row["state"], row["reason"]) == ("failed", "session_not_started")
    assert row["run_token"] is None and row["context_sha256"] is None
    assert rows(corpus.home, "retro_starts") == [] and payloads(marks) == []
    assert keys(cs) == []


def test_a_prompt_file_that_cannot_be_written_refunds_the_start_and_keeps_the_digest(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs)

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise retrofiles.FilesError("scripted")

    monkeypatch.setattr(retrolaunch.retrofiles, "write_prompt_file", refuse)
    error_of(launch(capsys, gw), 12, "store_unwritable")
    row = the_retro(corpus.home)
    assert (row["state"], row["reason"]) == ("failed", "session_not_started")
    assert rows(corpus.home, "retro_starts") == []  # refunded
    directory = digest_dir(corpus, row["id"])
    assert sorted(p.name for p in directory.iterdir()) == [
        "context.json",
        "digest.md",
        "manifest.json",
    ]
    assert row["context_sha256"] == sha(directory / CONTEXT_NAME)  # still anchors the kept files
    assert keys(cs) == []


# --- digest retention --------------------------------------------------------------------------


def test_a_veto_removes_the_digest_and_an_escalation_keeps_it(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs)
    write_config(corpus.home, hook_config(tmp_path, pre_retro="exit 1"))
    error_of(launch(capsys, gw), 11, "hook_vetoed")
    assert not digest_dir(corpus, the_retro(corpus.home)["id"]).exists()
    write_config(corpus.home, hook_config(tmp_path, pre_retro="exit 13"))
    error_of(launch(capsys, gw, "--again"), 13, "hook_escalated")
    [vetoed, escalated] = sorted(rows(corpus.home), key=lambda r: r["created_at"])
    assert not digest_dir(corpus, vetoed["id"]).exists()
    assert (digest_dir(corpus, escalated["id"]) / "digest.md").is_file()


def test_retro_show_prints_the_digest_of_a_hook_escalated_retro(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs)
    write_config(corpus.home, hook_config(tmp_path, pre_retro="exit 13"))
    error_of(launch(capsys, gw), 13)
    row = the_retro(corpus.home)
    capsys.readouterr()
    code = cli.main(["retro", "show", row["id"], "--digest", "--json"], gateway=gw)
    shown = json.loads(capsys.readouterr().out)
    assert code == 0 and shown["state"] == "escalated"
    assert shown["digest"] == (digest_dir(corpus, row["id"]) / "digest.md").read_text()
    assert shown["digest"] and "untrusted" in shown["digest"]


@pytest.mark.parametrize("outcome", ["failed", "killed", "timeout", "lost", "exited-unreported"])
def test_a_failed_exec_keeps_the_digest(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    outcome: str,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs, outcome)
    result = launch(capsys, gw)
    assert result.code != 0
    row = the_retro(corpus.home)
    assert row["state"] == "failed"
    assert (digest_dir(corpus, row["id"]) / CONTEXT_NAME).is_file()


def test_the_decision_ids_of_a_hook_are_logged_once_whichever_state_the_retro_ends_in(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs, "failed")
    pre = 'echo \'{"decision_id": ["d-1"]}\''
    write_config(corpus.home, hook_config(tmp_path, pre_retro=pre))
    launch(capsys, gw, "--decision-id", "f-1")
    entries = log_entries(corpus.home)
    carrying = [e["state"] for e in entries if e["decision_ids"]]
    assert carrying == ["running"]  # logged when the retro started, not again at its end
    assert [e["decision_ids"] for e in entries if e["decision_ids"]] == [["f-1", "d-1"]]
    # a retro that ends AT the hook (an escalation prints decision ids; a veto prints none) logs
    # them once, at its end: the proxy no longer reads the digest hash, which step 14 now stores
    write_config(corpus.home, hook_config(tmp_path, pre_retro=f"{pre}; exit 13"))
    launch(capsys, gw, "--again", "--decision-id", "f-2")
    ending = [e for e in log_entries(corpus.home) if e["state"] == "escalated"]
    assert [e["decision_ids"] for e in ending] == [["f-2", "d-1"]]
    assert [e["state"] for e in log_entries(corpus.home) if "f-2" in e["decision_ids"]] == [
        "escalated"
    ]


def test_every_log_entry_between_step_14_and_running_carries_the_hash_the_row_holds(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs)
    write_config(corpus.home, hook_config(tmp_path, pre_retro="exit 13"))
    error_of(launch(capsys, gw), 13)
    row = the_retro(corpus.home)
    escalated = [e for e in log_entries(corpus.home) if e["state"] == "escalated"]
    assert [e["digest_sha256"] for e in escalated] == [row["digest_sha256"]]
    assert [e["attempt"] for e in log_entries(corpus.home)] == [1, 1]  # digesting, escalated


# --- the artifact check takes values -----------------------------------------------------------


def test_a_context_read_back_from_context_json_stores_the_envelope_of_the_in_memory_digest(
    tmp_path: Path,
) -> None:
    from .test_retro_artifact import digest_result

    harness = Harness(tmp_path)
    in_memory = harness.run(artifact())
    assert in_memory.artifact is not None
    # what step 14 writes and a resume reads back: the same two values through JSON
    stored = json.loads(
        json.dumps(
            {"metrics": digest_metrics(digest_result()), "skipped": digest_skipped(digest_result())}
        )
    )
    context = harness.context()
    resumed = ArtifactContext(**{**context.__dict__, **stored})
    collected = Collected(0.5, 3, True, "done", harness.report(json.dumps(artifact()).encode()))
    again = validate_and_store_artifact(collected, resumed)
    assert again.artifact is not None
    assert again.artifact.envelope == in_memory.artifact.envelope


# --- the daily limit and the refund ------------------------------------------------------------


def test_reserved_counts_the_resume_starts_of_the_day_beside_the_first_starts(
    corpus: Corpus, gw: RetroGateway
) -> None:
    ctx = retro_ctx(gw, corpus)
    conn = ctx.store().conn
    day = retro.local_day(ctx)
    assert retro.reserved(ctx, conn, day) == 0
    conn.execute("INSERT INTO retro_starts (day, retro_id) VALUES (?, 'ra-aaaaaaaa')", (day,))
    conn.execute(
        "INSERT INTO retro_resume_starts (day, retro_id, attempt) VALUES (?, 'ra-aaaaaaaa', 2)",
        (day,),  # the same day and retro as the first start: no key conflict
    )
    conn.execute(
        "INSERT INTO retro_resume_starts (day, retro_id, attempt) "
        "VALUES ('2000-01-01', 'ra-bbbbbbbb', 2)"
    )
    assert retro.reserved(ctx, conn, day) == 2
    assert retro.reserved(ctx, conn, "2000-01-01") == 1
    ctx.close()


def test_a_day_spent_by_resume_starts_alone_refuses_a_new_run(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs)
    write_config(corpus.home, "limits:\n  retros_per_day: 1\n")
    conn = connect(corpus.home)
    conn.execute(
        "INSERT INTO retro_resume_starts (day, retro_id, attempt) VALUES (?, 'ra-aaaaaaaa', 2)",
        (gw.now().strftime("%Y-%m-%d"),),
    )
    conn.commit()
    conn.close()
    error_of(launch(capsys, gw), 20, "daily_limit")
    assert rows(corpus.home) == [] and keys(cs) == []


def refuse_start(cs: FakeClaudeSession) -> None:
    """A ``start`` whose document names a directory that is not the session's: nothing is
    recorded, the retro ends ``claude_session_error`` and the start is refunded."""
    document = {**start_doc(CSID), "csession_dir": ""}
    cs.script("start", step(document, exit=0, unvalidated=True))


def as_attempt(monkeypatch: pytest.MonkeyPatch, home: Path, number: int, day: str) -> None:
    """Make the next inserted retro attempt ``number`` of a retro that already has its first
    start row today (what ``retro resume`` will do in PR 2)."""
    real = retrostate.insert_retro

    def inserted(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        assert isinstance(found, retrostate.Inserted)
        row = found.retro
        row.attempt = number
        conn = connect(home)
        conn.execute("UPDATE retros SET attempt = ? WHERE id = ?", (number, row.id))
        conn.execute("INSERT INTO retro_starts (day, retro_id) VALUES (?, ?)", (day, row.id))
        conn.commit()
        conn.close()
        return found

    monkeypatch.setattr(retrolaunch, "insert_retro", inserted)


def test_a_later_attempt_counts_in_resume_starts_and_its_refund_removes_only_its_row(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs, "failed")
    day = gw.now().strftime("%Y-%m-%d")
    as_attempt(monkeypatch, corpus.home, 2, day)
    launch(capsys, gw)
    row = the_retro(corpus.home)
    # it reached the model (a failed session): no refund, and its start sits in its own table
    assert [
        (r["day"], r["retro_id"], r["attempt"]) for r in rows(corpus.home, "retro_resume_starts")
    ] == [(day, row["id"], 2)]
    assert len(rows(corpus.home, "retro_starts")) == 1  # attempt 1's row is untouched


def test_the_refund_of_a_later_attempt_never_removes_the_first_attempts_start(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    refuse_start(cs)
    day = gw.now().strftime("%Y-%m-%d")
    as_attempt(monkeypatch, corpus.home, 2, day)
    launch(capsys, gw)
    row = the_retro(corpus.home)
    assert row["reason"] == "claude_session_error"
    assert rows(corpus.home, "retro_resume_starts") == []  # the refund
    assert [r["retro_id"] for r in rows(corpus.home, "retro_starts")] == [row["id"]]  # kept


def test_the_refund_of_attempt_three_keeps_the_start_of_attempt_two_and_of_attempt_one(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    refuse_start(cs)
    day = gw.now().strftime("%Y-%m-%d")
    as_attempt(monkeypatch, corpus.home, 3, day)  # also seeds the retro_starts row
    seeding: Any = retrolaunch.insert_retro

    def inserted(*args: Any, **kwargs: Any) -> Any:
        found = seeding(*args, **kwargs)
        conn = connect(corpus.home)
        conn.execute(
            "INSERT INTO retro_resume_starts (day, retro_id, attempt) VALUES (?, ?, 2)",
            (day, found.retro.id),
        )
        conn.commit()
        conn.close()
        return found

    monkeypatch.setattr(retrolaunch, "insert_retro", inserted)
    launch(capsys, gw)
    row = the_retro(corpus.home)
    assert row["reason"] == "claude_session_error"
    # only attempt 3's own row is refunded
    assert [r["attempt"] for r in rows(corpus.home, "retro_resume_starts")] == [2]
    assert [r["retro_id"] for r in rows(corpus.home, "retro_starts")] == [row["id"]]


def test_the_refund_of_a_first_attempt_never_removes_a_resume_start_row(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    refuse_start(cs)
    day = gw.now().strftime("%Y-%m-%d")
    real = retrostate.insert_retro

    def inserted(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        assert isinstance(found, retrostate.Inserted)
        conn = connect(corpus.home)
        conn.execute(
            "INSERT INTO retro_resume_starts (day, retro_id, attempt) VALUES (?, ?, 2)",
            (day, found.retro.id),
        )
        conn.commit()
        conn.close()
        return found

    monkeypatch.setattr(retrolaunch, "insert_retro", inserted)
    launch(capsys, gw)
    assert rows(corpus.home, "retro_starts") == []  # the first attempt's start, refunded
    assert len(rows(corpus.home, "retro_resume_starts")) == 1


# --- deletion and retention --------------------------------------------------------------------


def archive(home: Path, retro_id: str, attempt: int = 1, **over: Any) -> None:
    values: dict[str, Any] = {
        "retro_id": retro_id,
        "attempt": attempt,
        "state": "failed",
        "reason": "session_failed",
        "csession_id": "cs-aaaaaaab",
        "outcome": "timeout",
        "cost_usd": 0.0412,
        "turns": 12,
        "sandbox": 1,
        "started_at": 1_000,
        "finished_at": 2_000,
        "archived_at": 3_000,
        **over,
    }
    conn = connect(home)
    names = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    conn.execute(f"INSERT INTO retro_attempts ({names}) VALUES ({marks})", list(values.values()))
    conn.commit()
    conn.close()


def test_retro_delete_removes_the_archive_and_keeps_both_start_tables(
    corpus: Corpus, gw: RetroGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    ensure_store(corpus.home)
    add_retro(
        corpus.home, "a" * 64, retro_id="ra-aaaaaaaa", state="failed", reason="session_failed"
    )
    archive(corpus.home, "ra-aaaaaaaa")
    conn = connect(corpus.home)
    conn.execute("INSERT INTO retro_starts (day, retro_id) VALUES ('2026-01-01', 'ra-aaaaaaaa')")
    conn.execute(
        "INSERT INTO retro_resume_starts (day, retro_id, attempt) "
        "VALUES ('2026-01-01', 'ra-aaaaaaaa', 2)"
    )
    conn.commit()
    conn.close()
    capsys.readouterr()
    assert cli.main(["retro", "delete", "ra-aaaaaaaa", "--yes", "--json"], gateway=gw) == 0
    after = connect(corpus.home)
    try:
        assert after.execute("SELECT COUNT(*) FROM retros").fetchone()[0] == 0
        assert after.execute("SELECT COUNT(*) FROM retro_attempts").fetchone()[0] == 0
        assert after.execute("SELECT COUNT(*) FROM retro_starts").fetchone()[0] == 1
        assert after.execute("SELECT COUNT(*) FROM retro_resume_starts").fetchone()[0] == 1
    finally:
        after.close()


# --- attempt and attempts in the outputs -------------------------------------------------------


def test_a_retro_with_one_attempt_prints_attempt_1_and_no_archive(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs, "done", artifact=True)
    freeze(monkeypatch, tmp_path)
    document = json.loads(launch(capsys, gw).out)
    assert (document["attempt"], document["attempts"]) == (1, [])
    validate(document, "session-audit/cli/retro-run.json")
    capsys.readouterr()
    assert cli.main(["retro", "show", document["id"], "--json"], gateway=gw) == 0
    shown = json.loads(capsys.readouterr().out)
    assert (shown["attempt"], shown["attempts"]) == (1, [])
    validate(shown, "session-audit/cli/retro-show.json")
    assert cli.main(["retro", "list", "--json"], gateway=gw) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [r["attempt"] for r in listed["retros"]] == [1]
    validate(listed, "session-audit/cli/retro-list.json")
    assert cli.main(["export", "retros", "--json"], gateway=gw) == 0
    exported = capsys.readouterr().out
    assert '"attempts": []' in exported or '"attempts":[]' in exported


def test_a_resumed_retro_prints_its_attempt_and_the_archive_oldest_first(
    corpus: Corpus, gw: RetroGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    ensure_store(corpus.home)
    add_retro(
        corpus.home,
        "a" * 64,
        retro_id="ra-aaaaaaaa",
        state="done",
        attempt=3,
        csession_id="cs-aaaaaaac",
    )
    archive(corpus.home, "ra-aaaaaaaa", 2, state="escalated", reason="session_blocked", turns=None)
    archive(corpus.home, "ra-aaaaaaaa", 1, csession_id=None, outcome=None, cost_usd=None)
    capsys.readouterr()
    assert cli.main(["retro", "show", "ra-aaaaaaaa", "--json"], gateway=gw) == 0
    shown = json.loads(capsys.readouterr().out)
    validate(shown, "session-audit/cli/retro-show.json")
    assert shown["attempt"] == 3
    assert [a["attempt"] for a in shown["attempts"]] == [1, 2]
    assert shown["attempts"][0] == {
        "attempt": 1,
        "state": "failed",
        "reason": "session_failed",
        "csession_id": None,
        "outcome": None,
        "cost_usd": None,
        "num_turns": 12,
        "sandbox_active": True,
        "finished_at": "1970-01-01T00:00:02Z",
    }
    assert (shown["attempts"][1]["state"], shown["attempts"][1]["num_turns"]) == ("escalated", None)
    conn = connect(corpus.home)
    try:
        loaded = load_retro(conn, "ra-aaaaaaaa")
    finally:
        conn.close()
    assert loaded is not None and loaded["attempt"] == 3
    capsys.readouterr()
    assert cli.main(["retro", "list", "--json"], gateway=gw) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [r["attempt"] for r in listed["retros"]] == [3]
    validate(listed, "session-audit/cli/retro-list.json")


@pytest.mark.parametrize(
    "change",
    [
        {"state": "done"},
        {"reason": "hook_vetoed"},  # a canceled reason on a failed attempt
        {"state": "escalated"},  # reason session_failed is not an escalation reason
        {"csession_id": "cs-../x"},
        {"outcome": "Not A Token"},
        {"cost_usd": -1.0},
        {"sandbox": 2},
    ],
)
def test_a_retro_with_an_archive_row_that_does_not_fit_does_not_fit(
    corpus: Corpus, change: dict[str, Any]
) -> None:
    ensure_store(corpus.home)
    add_retro(corpus.home, "a" * 64, retro_id="ra-aaaaaaaa", state="done", attempt=2)
    try:
        archive(corpus.home, "ra-aaaaaaaa", **change)
    except sqlite3.IntegrityError:  # a value the CHECKs refuse never reaches the reader
        return
    conn = connect(corpus.home)
    try:
        assert load_retro(conn, "ra-aaaaaaaa") is None
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("attempt", "archived"),
    [
        (2, [2]),  # an archive row at the row's own attempt
        (2, [1, 2]),  # one above the row's attempt
        (3, [2]),  # a gap: attempt 1 is missing
        (3, [1]),  # a gap: attempt 2 is missing
        (1, [1]),  # a first attempt has no archive
    ],
)
def test_a_retro_whose_archive_is_not_the_attempts_before_it_does_not_fit(
    corpus: Corpus, attempt: int, archived: list[int]
) -> None:
    ensure_store(corpus.home)
    add_retro(corpus.home, "a" * 64, retro_id="ra-aaaaaaaa", state="done", attempt=attempt)
    for number in archived:
        archive(corpus.home, "ra-aaaaaaaa", number)
    conn = connect(corpus.home)
    try:
        assert load_retro(conn, "ra-aaaaaaaa") is None
    finally:
        conn.close()


# --- the hooks and the log ---------------------------------------------------------------------


def test_the_hook_payloads_and_the_log_carry_the_attempt(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs, "lost")
    pre, post, attention = tmp_path / "pre", tmp_path / "post", tmp_path / "attention"
    write_config(
        corpus.home,
        hook_config(
            tmp_path,
            pre_retro=recorder(pre),
            post_retro=recorder(post),
            post_attention=recorder(attention),
        ),
    )
    launch(capsys, gw)
    [seen] = payloads(pre)
    validate(seen, "session-audit/hooks/pre-retro.json")
    assert seen["attempt"] == 1
    [after] = payloads(post)
    validate(after, "session-audit/hooks/post-retro.json")
    assert after["attempt"] == 1
    [alert] = payloads(attention)
    validate(alert, "session-audit/hooks/post-attention.json")
    assert alert["details"]["attempt"] == 1
    entries = log_entries(corpus.home)
    assert entries and {e["attempt"] for e in entries} == {1}


def test_a_later_attempts_payloads_and_log_entries_carry_its_number(
    corpus: Corpus,
    gw: RetroGateway,
    cs: FakeClaudeSession,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    prepared_corpus(gw, corpus, capsys)
    session_run(cs, "lost")
    pre, post, attention = tmp_path / "pre", tmp_path / "post", tmp_path / "attention"
    write_config(
        corpus.home,
        hook_config(
            tmp_path,
            pre_retro=recorder(pre),
            post_retro=recorder(post),
            post_attention=recorder(attention),
        ),
    )
    real = retrolaunch.Launcher._pre_retro

    def numbered(self: Any, fenced: Any) -> Any:
        self.row.attempt = 4  # what a resumed attempt's row will say (PR 2)
        return real(self, fenced)

    monkeypatch.setattr(retrolaunch.Launcher, "_pre_retro", numbered)
    launch(capsys, gw)
    assert [p["attempt"] for p in payloads(pre)] == [4]
    assert [p["attempt"] for p in payloads(post)] == [4]
    assert [p["details"]["attempt"] for p in payloads(attention)] == [4]
    assert {e["attempt"] for e in log_entries(corpus.home) if e["state"] != "digesting"} == {4}


# --- the schemas follow the code ---------------------------------------------------------------

SCHEMAS = Path(__file__).resolve().parent.parent / "schemas"


def schema(name: str) -> dict[str, Any]:
    return json.loads((SCHEMAS / name).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def test_the_archive_object_of_the_schema_has_exactly_the_keys_the_reader_prints(
    corpus: Corpus,
) -> None:
    ensure_store(corpus.home)
    add_retro(corpus.home, "a" * 64, retro_id="ra-aaaaaaaa", state="done", attempt=2)
    archive(corpus.home, "ra-aaaaaaaa")
    conn = connect(corpus.home)
    try:
        loaded = load_retro(conn, "ra-aaaaaaaa")
    finally:
        conn.close()
    assert loaded is not None
    [printed] = loaded["attempts"]
    node = schema("defs.json")["$defs"]["retro_attempt"]
    assert set(printed) == set(node["properties"]) == set(node["required"])
    arms = {
        arm["if"]["properties"]["state"]["const"]: arm["then"]["properties"]["reason"]["enum"]
        for arm in node["allOf"]
    }
    assert arms == {s: list(r) for s, r in retroview._REASONS.items() if s != "canceled"}


def test_every_retro_copy_of_the_schemas_names_attempt_and_the_archive() -> None:
    defs = schema("defs.json")["$defs"]
    assert "attempt" in defs["retro"]["properties"] and "attempts" in defs["retro"]["properties"]
    assert "attempt" in defs["retro_row"]["properties"]
    assert "attempts" not in defs["retro_row"]["properties"]
    run = schema("cli/retro-run.json")["oneOf"][0]["properties"]
    show = schema("cli/retro-show.json")["properties"]
    for inline in (run, show):  # the inline copies do not follow $defs/retro
        assert {"attempt", "attempts"} <= set(inline)
        assert inline["attempts"]["items"] == {"$ref": "../defs.json#/$defs/retro_attempt"}
    assert set(run) - {"reused"} == set(defs["retro"]["properties"])
    assert set(show) - {"digest"} == set(defs["retro"]["properties"])


def test_the_hook_and_log_schemas_carry_the_attempt() -> None:
    for name in ("hooks/pre-retro.json", "hooks/post-retro.json"):
        assert schema(name)["properties"]["attempt"]["maximum"] == 20
        assert "attempt" not in schema(name)["required"]  # absent in older payloads
    arm = schema("hooks/post-attention.json")["properties"]["details"]["oneOf"][0]
    assert "attempt" in arm["properties"] and "attempt" not in arm["required"]
    entry = schema("log.json")["oneOf"][1]
    assert entry["properties"]["attempt"]["maximum"] == 20
    assert "attempt" not in entry["required"]


def test_the_prune_tables_of_the_schema_and_the_log_model_cover_the_pruned_tables() -> None:
    from session_audit import log, retention

    properties = schema("defs.json")["$defs"]["prune_tables"]["properties"]
    assert set(retention.PRUNE_TABLES) <= set(properties)
    assert set(retention.PRUNE_TABLES) <= set(log.PruneTables.model_fields)
    required = schema("defs.json")["$defs"]["prune_tables"]["required"]
    assert not {"retro_attempts", "retro_resume_starts"} & set(required)  # additive


def test_the_state_hook_and_log_attempt_bounds_equal_the_columns() -> None:
    from session_audit.migrations import MIGRATIONS

    statements = " ".join(next(m for m in MIGRATIONS if m.number == 4400).statements)
    assert "attempt BETWEEN 1 AND 20" in statements  # the schema maximum of the Retro object
    assert retroview.MAX_ATTEMPT == 20


def test_the_largest_context_stays_far_below_the_resume_reader_cap() -> None:
    """500 sections with every metric and 1000 skipped rows: the cap the run files check will read
    (8 MiB, PR 2) is never near, so a writer never produces a context its reader refuses."""
    from session_audit.fencing import FencedDigest
    from session_audit.retrocontext import build_context

    digest = b"x" * 1000
    sha = hashlib.sha256(digest).hexdigest()
    sections = tuple(
        SectionHash(f"s{n}", f"{n:08x}-1111-4111-8111-111111111111", sha) for n in range(1, 501)
    )
    fenced = FencedDigest(digest, sha, {}, b"{}\n", sections, "n", "15", 4)
    names = ("tool_calls", "tool_errors", "denials", "interruptions", "compactions", "agents")
    names += ("active_seconds", "input_tokens", "output_tokens", "cache_read_tokens")
    names += ("cache_write_tokens", "estimated_usd")
    metrics = {f"s{n}.{m}": 123456789.1234 for n in range(1, 501) for m in names}
    skipped = [
        {"session_id": f"{n:08x}-2222-4222-8222-222222222222", "reason": "transcript_changed"}
        for n in range(1000)
    ]
    context = build_context(
        "ra-abcdefgh", fenced, marker="m" * 64, metrics=metrics, skipped=skipped
    )
    assert len(context.data) < 1024 * 1024 and context.data.endswith(b"\n")


def test_a_prune_plan_on_a_store_before_migration_4400_counts_zero_for_the_new_tables(
    corpus: Corpus, gw: RetroGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    """A read-only plan applies no migration: it must not query a table the store never took."""
    from session_audit.migrations import MIGRATIONS
    from session_audit.store import open_store

    old = [m for m in MIGRATIONS if m.number < 4400]
    open_store(gw, str(state_dir_of(corpus.home)), migrations=old).close()
    conn = connect(corpus.home)
    conn.execute(
        "INSERT INTO retros (id, key, state, created_at) VALUES (?, ?, 'failed', 0)",
        ("ra-aaaaaaaa", "k" * 64),
    )
    conn.commit()
    conn.close()
    capsys.readouterr()
    assert cli.main(["prune", "--dry-run", "--json"], gateway=gw) == 0
    tables = json.loads(capsys.readouterr().out)["tables"]
    assert (tables["retros"], tables["retro_attempts"], tables["retro_resume_starts"]) == (1, 0, 0)
    after = connect(corpus.home)
    try:
        names = {r[0] for r in after.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        after.close()
    assert "retro_attempts" not in names  # the plan migrated nothing


def test_a_store_before_migration_4400_is_read_as_attempt_one_with_no_archive(
    corpus: Corpus, gw: RetroGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    """A read applies no migration (``store.open_read_only``): after an upgrade ``retro list``,
    ``retro show`` and ``export retros`` work before the first writer migrates the store."""
    from session_audit.migrations import MIGRATIONS
    from session_audit.store import open_store

    old = [m for m in MIGRATIONS if m.number < 4400]
    open_store(gw, str(state_dir_of(corpus.home)), migrations=old).close()
    add_retro(corpus.home, "a" * 64, retro_id="ra-aaaaaaaa", state="done")
    for argv, member in (
        (["retro", "list", "--json"], lambda d: d["retros"][0]),
        (["retro", "show", "ra-aaaaaaaa", "--json"], lambda d: d),
    ):
        capsys.readouterr()
        assert cli.main(argv, gateway=gw) == 0
        found = member(json.loads(capsys.readouterr().out))
        assert found["attempt"] == 1 and found.get("attempts", []) == []
    capsys.readouterr()
    assert cli.main(["export", "retros", "--json"], gateway=gw) == 0
    assert '"attempt": 1' in capsys.readouterr().out.replace('"attempt":1', '"attempt": 1')
    conn = connect(corpus.home)  # the daily limit counts only the tables the store has
    try:
        ctx_conn = conn
        ctx = retro_ctx(gw, corpus)
        assert retro.reserved(ctx, ctx_conn, retro.local_day(ctx)) == 0
        ctx.close()
    finally:
        conn.close()
    after = connect(corpus.home)
    try:
        names = {r[0] for r in after.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        after.close()
    assert "retro_attempts" not in names  # nothing was migrated
