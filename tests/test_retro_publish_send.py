"""``retro publish``, the sending step of issue #42: the confirmation of the exact bytes, the claim,
the ``attempted`` record, the command and file senders, the outcome mapping, idempotency, crash
resolution and the daily limit, through the real CLI in the private environment.

The command is the fake ``tests/fakebin/publish-command`` run by the real gateway; the clock is the
fake one, the file system is real. A ``Crash`` (a ``BaseException``) raised from a hook of the test
gateway stands for a process that died at that point: the row stays ``sending`` and the next run
must resolve it."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat as statmod
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from session_audit import publish, publishtext
from session_audit.cli import main
from session_audit.commands import retro_publish
from session_audit.gateway import CallResult, CallStatus, SystemGateway
from session_audit.interrupt import Interrupted
from session_audit.store import STAMP_MARGIN_SECONDS

from .ingesthelp import connect, state_dir_of
from .retrohelp import add_retro  # noqa: F401 - re-exported for readers
from .schemas import validate
from .storehelp import ClockedGateway
from .test_retro_publish_dry_run import (
    OTHER,
    RETRO,
    TARGET,
    Masked,
    add_done,
    add_publication,
    sha,
)
from .test_retro_publish_order import Result
from .validatehelp import make_store, write_config

FAKE = Path(__file__).resolve().parent / "fakebin" / "publish-command"
NAMES = (
    "PATH, HOME, LANG, FAKE_PUBLISH_MODE, FAKE_PUBLISH_RECORD, FAKE_PUBLISH_PIDS, "
    "FAKE_PUBLISH_AUDIT"
)


class Crash(BaseException):
    """The process died here."""


class SendGateway(ClockedGateway):
    """The real file system and processes, the fake clock; scripted answers; hooks at the points
    where a test makes something happen between two steps of a run."""

    def __init__(self, script: Path = FAKE) -> None:
        super().__init__()
        self.script = str(script)
        self.answers: list[str] = []
        self.prompts: list[str] = []
        self.ran: list[dict[str, Any]] = []
        self.scripted: CallResult | None = None
        self.on_ask: Callable[[], None] | None = None
        self.on_fsync: Callable[[], None] | None = None
        self.fsyncs = 0
        self.on_fsync_at: dict[int, Callable[[], None]] = {}  # the nth fsync_file call (1-based)
        self.on_script_lstat: Callable[[], None] | None = None
        self.before_run: Callable[[], None] | None = None
        self.after_run: Callable[[], None] | None = None
        self.poison_script = False

    def sleep(self, seconds: float) -> None:
        # The store's racy-stamp wait compares a real ctime with the fake clock, so it always runs
        # its four looks; skipping the real wait changes nothing in what a run does.
        if seconds != STAMP_MARGIN_SECONDS:
            super().sleep(seconds)

    def ask(self, prompt: str, *, limit: int = 64) -> str:
        self.prompts.append(prompt)
        if self.on_ask is not None:
            self.on_ask()
        return self.answers.pop(0) if self.answers else ""

    def lstat(self, path: Any) -> os.stat_result:
        info = super().lstat(path)
        if os.fsdecode(path) == self.script:
            if self.on_script_lstat is not None:
                hook, self.on_script_lstat = self.on_script_lstat, None
                hook()
            if self.poison_script:
                info = _with_mode(info, info.st_mode | 0o020)
                return info
        return _with_mode(info, info.st_mode & ~0o022)

    def open_root(self, path: Any) -> Any:
        return Masked(super().open_root(path))

    def fsync_file(self, handle: Any) -> None:
        self.fsyncs += 1
        if self.fsyncs in self.on_fsync_at:
            self.on_fsync_at.pop(self.fsyncs)()
        if self.on_fsync is not None:
            hook, self.on_fsync = self.on_fsync, None
            hook()
        super().fsync_file(handle)

    def run(self, argv: Any, **kwargs: Any) -> CallResult:
        self.ran.append({"argv": list(argv), **kwargs})
        if self.before_run is not None:
            self.before_run()
        result = (
            self.scripted if self.scripted is not None else SystemGateway.run(self, argv, **kwargs)
        )
        if self.after_run is not None:
            self.after_run()
        return result


def _with_mode(info: os.stat_result, mode: int) -> os.stat_result:
    fields = [*tuple(info)[:10], info.st_atime, info.st_mtime, info.st_ctime]
    fields += [info.st_atime_ns, info.st_mtime_ns, info.st_ctime_ns]
    fields[0] = mode
    return os.stat_result(fields)


@pytest.fixture
def home(_private_environment: Path) -> Path:
    return _private_environment


@pytest.fixture
def gw() -> SendGateway:
    return SendGateway()


@pytest.fixture(autouse=True)
def fake_env(tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_PUBLISH_RECORD", str(tmp_path / "record.json"))
    monkeypatch.setenv("FAKE_PUBLISH_PIDS", str(tmp_path / "pids"))
    monkeypatch.setenv("FAKE_PUBLISH_AUDIT", str(state_dir_of(home) / "audit.jsonl"))
    monkeypatch.setenv("INHERITED_SECRET", "must-not-reach-the-command")


def cfg(extra: str = "", timeout: str = "30s", script: Path = FAKE) -> str:
    return (
        "time_zone: UTC\npublish:\n  targets:\n"
        f"    {TARGET}:\n      type: command\n      argv: [{script}, --channel, retros]\n"
        f"      timeout: {timeout}\n      env_allowlist: [{NAMES}]\n{extra}"
    )


def file_cfg(directory: Path, extra: str = "") -> str:
    return (
        "time_zone: UTC\npublish:\n  targets:\n    notes:\n      type: file\n"
        f"      directory: {directory}\n{extra}"
    )


def prepare(home: Path, text: str | None = None, **over: Any) -> None:
    make_store(home)
    write_config(home, text if text is not None else cfg())
    add_done(home, **over)


def run(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    *argv: str,
    tty: bool = True,
    json_output: bool = True,
    answer: str | None = "yes",
) -> Result:
    capsys.readouterr()
    if answer is not None:
        gw.answers.append(answer)
    flags = ["--json"] if json_output else []
    if os.environ.get("PUBDEBUG"):
        flags.append("--verbose")
    code = main(
        ["retro", "publish", *flags, *argv],
        gateway=gw,
        stdin_is_tty=tty,
        stdout_is_tty=False,
        stderr_is_tty=tty,
    )
    captured = capsys.readouterr()
    return Result(code, captured.out, captured.err)


def done(result: Result) -> dict[str, Any]:
    assert result.code == 0, (result.out, result.err)
    document = json.loads(result.out)
    validate(document, "session-audit/cli/retro-publish.json")
    return document  # type: ignore[no-any-return]


def error(result: Result, code: int, reason: str) -> dict[str, Any]:
    assert result.code == code, (result.out, result.err)
    details = result.error["details"]
    assert details.get("reason") == reason
    return details  # type: ignore[no-any-return]


def rows(home: Path) -> list[dict[str, Any]]:
    conn = connect(home)
    conn.row_factory = sqlite3.Row
    try:
        found = conn.execute("SELECT * FROM retro_publications ORDER BY rowid")
        return [dict(r) for r in found]
    finally:
        conn.close()


def audit(home: Path) -> list[dict[str, Any]]:
    path = state_dir_of(home) / "audit.jsonl"
    if not path.exists():
        return []
    records = [json.loads(line) for line in path.read_text(encoding="ascii").splitlines()]
    for record in records:
        validate(record, "session-audit/audit.json")
    return records


def recorded(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / "record.json").read_text())  # type: ignore[no-any-return]


def steal_lease(home: Path) -> None:
    conn = connect(home)
    conn.execute("UPDATE retro_publications SET lease_pid = 1, lease_start = 'elsewhere'")
    conn.commit()
    conn.close()


def kill_lease(home: Path) -> None:
    """What the death of the process does to its row: the lease is no longer live."""
    conn = connect(home)
    conn.execute("UPDATE retro_publications SET lease_start = 'dead' WHERE state = 'sending'")
    conn.commit()
    conn.close()


def dry_hash(capsys: pytest.CaptureFixture[str], gw: SendGateway) -> str:
    return done(run(capsys, gw, RETRO, "--dry-run", answer=None))["payload_sha256"]  # type: ignore[no-any-return]


# --- the happy path, command target ---------------------------------------------------------------


def test_a_confirmed_run_sends_the_exact_previewed_bytes_and_records_everything(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path, tmp_path: Path
) -> None:
    prepare(home)
    preview = done(run(capsys, gw, RETRO, "--dry-run", answer=None))
    out = done(run(capsys, gw, RETRO, "--actor", "human:me"))
    assert out["dry_run"] is False and out["already"] is False and out["would_refuse"] is None
    publication = out["publication"]
    assert publication["state"] == "published" and publication["reason"] is None
    assert (
        publication["ref"] == "https://chat.example.org/m/1" and publication["actor"] == "human:me"
    )
    assert publication["confirmed"] == "prompt" and publication["id"].startswith("pb-")
    assert out["payload_sha256"] == preview["payload_sha256"] and "payload" not in out
    seen = recorded(tmp_path)
    assert seen["stdin"] == preview["payload"]  # exactly the bytes of the preview
    assert sha(seen["stdin"]) == out["payload_sha256"]
    assert seen["env"]["SESSION_AUDIT_PAYLOAD_SHA256"] == out["payload_sha256"]
    assert seen["env"]["SESSION_AUDIT_PUBLICATION_ID"] == publication["id"]
    assert seen["env"]["SESSION_AUDIT_RETRO_ID"] == RETRO
    assert seen["env"]["SESSION_AUDIT_TARGET"] == TARGET
    assert "INHERITED_SECRET" not in seen["env"] and seen["cwd"] == "/" and seen["umask"] == 0o077
    assert seen["argv"][1:] == ["--channel", "retros"]
    # the attempted record was on disk before the command started
    assert seen["audit_size"] and seen["audit_size"] > 0
    (row,) = rows(home)
    assert row["state"] == "published" and row["send_started_at"] is not None
    assert row["lease_pid"] is None and row["finished_at"] is not None
    assert row["payload_sha256"] == out["payload_sha256"] and row["again_of"] is None
    attempted, ok = audit(home)
    assert (attempted["result"], ok["result"]) == ("attempted", "ok")
    assert attempted["attempt_id"] == ok["attempt_id"] == row["id"]
    assert (attempted["seq"], ok["seq"]) == (1, 2)
    assert ok["changed"] is True and ok["actor"] == "human:me"
    assert ok["actor_source"] == "flag" and ok["stdin_tty"] is True
    assert ok["inputs"]["payload_sha256"] == out["payload_sha256"]
    assert ok["inputs"]["confirmed"] == "prompt" and ok["inputs"]["expect_payload"] is False
    assert ok["inputs"]["pipeline"] == out["pipeline"]
    assert len(gw.ran) == 1


def test_the_confirmation_shows_the_exact_body_and_asks_the_fixed_question(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)
    preview = done(run(capsys, gw, RETRO, "--dry-run", answer=None))
    result = run(capsys, gw, RETRO)
    assert result.code == 0
    body = json.loads(preview["payload"])["body"]
    between = result.err.split("--- payload body (exact text) ---\n")[1].split("--- end ---")[0]
    assert between == body
    assert f"retro: {RETRO}" in result.err and preview["payload_sha256"] in result.err
    assert gw.prompts == ["This cannot be undone by session-audit. Type yes to publish: "]


def test_quiet_does_not_hide_the_confirmation(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)
    result = run(capsys, gw, RETRO, "--quiet", json_output=False)
    assert result.code == 0 and "--- payload body (exact text) ---" in result.err
    assert result.out == ""


def test_the_human_output(capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path) -> None:
    prepare(home)
    result = run(capsys, gw, RETRO, json_output=False)
    pid = rows(home)[0]["id"]
    assert result.code == 0
    assert f"published {RETRO} to {TARGET} (publication {pid}, " in result.out
    assert "ref: https://chat.example.org/m/1" in result.out


@pytest.mark.parametrize("answer", ["yes", " YES ", "Yes\n", "yEs"])
def test_yes_in_any_case_publishes(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path, answer: str
) -> None:
    prepare(home)
    assert run(capsys, gw, RETRO, answer=answer).code == 0
    assert len(gw.ran) == 1


@pytest.mark.parametrize(
    "answer", ["y", "no", "", "yes please", "ye", "yeſ", "yes​", "ｙｅｓ", "\x1b[Ayes", None]
)
def test_anything_but_yes_stores_and_sends_nothing(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path, answer: str | None
) -> None:
    prepare(home)
    result = run(capsys, gw, RETRO, answer=answer)
    error(result, 2, "confirmation_required")
    assert gw.ran == [] and rows(home) == [] and audit(home) == []


def test_a_body_line_that_cannot_be_shown_is_exit_1_with_nothing_sent(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home)
    monkeypatch.setattr(retro_publish.publishtext, "display_safe", lambda line: False)
    result = run(capsys, gw, RETRO)
    assert result.code == 1 and gw.ran == [] and rows(home) == [] and gw.prompts == []
    assert "--- payload body" not in result.err


def test_a_broken_stderr_refuses_before_the_claim(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)

    def broken(text: str) -> None:
        raise BrokenPipeError

    gw.write_stderr = broken  # type: ignore[method-assign]
    result = run(capsys, gw, RETRO)
    assert result.code == 1 and gw.ran == [] and rows(home) == [] and gw.prompts == []


# --- unattended ----------------------------------------------------------------------------------


def test_yes_with_the_opt_in_and_the_previewed_hash_skips_the_prompt(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home, cfg("  allow_yes: true\n"))
    digest = dry_hash(capsys, gw)
    out = done(run(capsys, gw, RETRO, "--yes", "--expect-payload", digest, tty=False, answer=None))
    assert out["publication"]["confirmed"] == "yes" and gw.prompts == []
    (_, ok) = audit(home)
    assert ok["inputs"]["confirmed"] == "yes" and ok["inputs"]["expect_payload"] is True
    assert ok["stdin_tty"] is False and ok["actor_source"] == "default"


def test_yes_without_the_opt_in_is_refused_before_anything(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)
    result = run(capsys, gw, RETRO, "--yes", "--expect-payload", "a" * 64, answer=None)
    error(result, 20, "unattended_disabled")
    assert gw.ran == [] and rows(home) == []


def test_yes_with_a_different_hash_is_payload_changed_and_sends_nothing(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home, cfg("  allow_yes: true\n"))
    result = run(capsys, gw, RETRO, "--yes", "--expect-payload", "0" * 64, tty=False, answer=None)
    error(result, 20, "payload_changed")
    assert gw.ran == [] and rows(home) == []


def test_decision_ids_reach_both_audit_records(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)
    done(run(capsys, gw, RETRO, "--decision-id", "gate:1", "--decision-id", "d2"))
    assert [r["decision_id"] for r in audit(home)] == [["gate:1", "d2"]] * 2


# --- TOCTOU --------------------------------------------------------------------------------------


def test_an_artifact_altered_after_the_confirmation_is_payload_changed_and_nothing_is_sent(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)

    def alter() -> None:
        conn = connect(home)
        conn.execute("UPDATE retro_artifacts SET summary = 'something else entirely'")
        conn.commit()
        conn.close()

    gw.on_ask = alter
    result = run(capsys, gw, RETRO)
    error(result, 20, "payload_changed")
    assert gw.ran == [] and rows(home) == [] and audit(home) == []


def test_a_retro_deleted_after_the_confirmation_is_exit_10_with_nothing_sent(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)

    def delete() -> None:
        conn = connect(home)
        conn.execute("DELETE FROM retro_artifacts")
        conn.execute("DELETE FROM retros")
        conn.commit()
        conn.close()

    gw.on_ask = delete
    result = run(capsys, gw, RETRO)
    assert result.code == 10 and gw.ran == [] and rows(home) == []


def test_a_mask_added_between_the_builds_is_payload_changed(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = "zq" + "Xv9" * 5
    prepare(
        home, cfg().replace("publish:", "redaction:\n  mask_env: [PUBLISH_TEST_SECRET]\npublish:")
    )
    conn = connect(home)
    conn.execute("UPDATE retro_artifacts SET summary = ?", (f"the value {value} leaked",))
    conn.commit()
    conn.close()
    gw.on_ask = lambda: monkeypatch.setenv("PUBLISH_TEST_SECRET", value)
    result = run(capsys, gw, RETRO)
    error(result, 20, "payload_changed")
    assert gw.ran == [] and rows(home) == []


def test_a_pair_published_meanwhile_is_already_and_nothing_is_sent(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)
    gw.on_ask = lambda: add_publication(home)
    out = done(run(capsys, gw, RETRO))
    assert out["already"] is True and out["publication"]["id"] == "pb-aaaaaaaa"
    assert gw.ran == [] and len(rows(home)) == 1 and audit(home) == []


def test_a_live_publication_started_meanwhile_is_already_running(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)

    def start() -> None:
        pid = os.getpid()
        add_publication(
            home,
            state="sending",
            reason=None,
            finished_at=None,
            lease_pid=pid,
            lease_start=gw.process_start(pid),
            lease_expires_at=int(gw.now().timestamp() * 1000) + 120_000,
            send_started_at=None,
        )

    gw.on_ask = start
    details = error(run(capsys, gw, RETRO), 20, "already_running")
    assert details["publication_id"] == "pb-aaaaaaaa"
    assert gw.ran == [] and len(rows(home)) == 1


def test_the_store_locked_for_five_seconds_is_store_unwritable_with_nothing_stored(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(publish, "CLAIM_BUSY_MS", 200)  # the 5 s wait, scaled down
    prepare(home)
    holder = connect(home)
    holder.isolation_level = None

    def lock() -> None:
        holder.execute("BEGIN IMMEDIATE")

    gw.on_ask = lock
    try:
        result = run(capsys, gw, RETRO)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    details = error(result, 12, "store_unwritable")
    assert details["retryable"] is True and gw.ran == [] and rows(home) == []


# --- outcomes ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "state", "reason", "exit_reason", "retryable"),
    [
        ("exit:75", "failed", "not_sent", "publish_failed", True),
        ("exit:1", "unknown", "command_failed", "publish_unknown", False),
        ("signal", "unknown", "command_signaled", "publish_unknown", False),
        ("flood", "unknown", "output_limit", "publish_unknown", False),
    ],
)
def test_a_command_outcome_maps_to_a_row_an_exit_and_a_pair_of_records(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    state: str,
    reason: str,
    exit_reason: str,
    retryable: bool,
) -> None:
    prepare(home)
    monkeypatch.setenv("FAKE_PUBLISH_MODE", mode)
    details = error(run(capsys, gw, RETRO), 12, exit_reason)
    assert details["retryable"] is retryable and details["publication_id"].startswith("pb-")
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == (state, reason)
    assert row["id"] == details["publication_id"] and row["send_started_at"] is not None
    attempted, outcome = audit(home)
    assert attempted["result"] == "attempted"
    assert outcome["result"] == {"failed": "failed", "unknown": "unknown"}[state]
    assert outcome["reason"] == reason and outcome["changed"] is (
        False if state == "failed" else None
    )


def test_a_timeout_is_unknown_and_the_group_is_ended(
    capsys: pytest.CaptureFixture[str],
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    gw = SendGateway()
    prepare(home, cfg(timeout="1s"))
    monkeypatch.setenv("FAKE_PUBLISH_MODE", "sleep")
    error(run(capsys, gw, RETRO), 12, "publish_unknown")
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("unknown", "command_timeout")
    from .procs import wait_until_gone

    assert wait_until_gone(int((tmp_path / "pids").read_text().split()[0]))


@pytest.mark.parametrize(
    ("scripted", "state", "reason"),
    [
        (CallResult(CallStatus.SPAWN_FAILED), "failed", "spawn_failed"),
        (CallResult(CallStatus.EXITED, 0, stdin_complete=False), "unknown", "stdin_incomplete"),
        (CallResult(CallStatus.EXITED, 75, stdin_complete=False), "failed", "not_sent"),
    ],
)
def test_scripted_command_results(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    scripted: CallResult,
    state: str,
    reason: str,
) -> None:
    prepare(home)
    gw.scripted = scripted
    error(
        run(capsys, gw, RETRO),
        12,
        "publish_failed" if state == "failed" else "publish_unknown",
    )
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == (state, reason)


def test_a_failed_publication_does_not_block_a_new_one_and_an_unknown_one_needs_again(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home)
    monkeypatch.setenv("FAKE_PUBLISH_MODE", "exit:75")
    error(run(capsys, gw, RETRO), 12, "publish_failed")
    gw.clock.advance(5)  # rows are ordered by (created_at, id)
    monkeypatch.setenv("FAKE_PUBLISH_MODE", "exit:1")
    error(run(capsys, gw, RETRO), 12, "publish_unknown")
    gw.clock.advance(5)
    ran = len(gw.ran)
    details = error(run(capsys, gw, RETRO), 20, "previous_unknown")
    assert len(gw.ran) == ran  # nothing was sent
    unknown_id = details["publication_id"]
    monkeypatch.setenv("FAKE_PUBLISH_MODE", "ok")
    out = done(run(capsys, gw, RETRO, "--again"))
    gw.clock.advance(5)
    assert out["publication"]["again_of"] == unknown_id
    found = rows(home)
    assert [r["state"] for r in found] == ["failed", "unknown", "published"]
    assert found[2]["again_of"] == unknown_id
    assert done(run(capsys, gw, RETRO))["already"] is True
    assert len(gw.ran) == ran + 1


def test_a_published_pair_is_not_sent_again_without_again(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)
    done(run(capsys, gw, RETRO))
    again = done(run(capsys, gw, RETRO, answer=None))
    assert again["already"] is True and len(gw.ran) == 1 and len(audit(home)) == 2
    second = done(run(capsys, gw, RETRO, "--again"))
    first = rows(home)[0]["id"]
    assert second["publication"]["again_of"] == first and len(gw.ran) == 2


def test_a_hostile_ref_keeps_it_published_and_warns(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home)
    monkeypatch.setenv("FAKE_PUBLISH_MODE", 'out:{"ref": "\x1b[2Jbad ref"}')
    out = done(run(capsys, gw, RETRO))
    assert out["warnings"] == ["publish_ref_ignored"] and out["publication"]["ref"] is None
    assert rows(home)[0]["ref"] is None


def test_command_stderr_is_never_printed_unless_verbose_and_then_sanitized(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home)
    monkeypatch.setenv("FAKE_PUBLISH_MODE", "err:\x1b[2Jevil text")
    quiet = run(capsys, gw, RETRO)
    assert quiet.code == 12 and "evil text" not in quiet.err and "\x1b" not in quiet.err
    loud = run(capsys, gw, RETRO, "--again", "--verbose")
    assert "command stderr (untrusted):" in loud.err and "evil text" in loud.err
    assert "\x1b" not in loud.err and "<U+001B>" in loud.err


def test_a_member_left_in_the_group_is_ended_with_a_note_and_stays_published(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    prepare(home)
    monkeypatch.setenv("FAKE_PUBLISH_MODE", "child")
    result = run(capsys, gw, RETRO)
    from .procs import gone, wait_until_gone

    child = int((tmp_path / "pids").read_text().split()[1])
    try:
        assert result.code == 0 and "ended" in result.err
        assert wait_until_gone(child)
    finally:
        if not gone(child):
            os.kill(child, 9)  # the exact pid the fake command wrote


def test_the_signal_during_a_send_leaves_unknown_interrupted_and_exits_128_plus_n(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)

    def interrupt() -> None:
        raise Interrupted(15)

    gw.before_run = interrupt
    result = run(capsys, gw, RETRO)
    assert result.code == 143
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("unknown", "interrupted")
    assert [r["result"] for r in audit(home)] == ["attempted", "unknown"]


def test_a_stdout_failure_after_the_send_changes_neither_state_nor_exit_code(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from session_audit.command import StdoutFailed

    prepare(home)

    def broken(*args: Any, **kwargs: Any) -> None:
        raise StdoutFailed("EPIPE")

    monkeypatch.setattr(retro_publish, "print_result", broken)
    assert run(capsys, gw, RETRO).code == 0
    assert rows(home)[0]["state"] == "published" and len(audit(home)) == 2


# --- cancelled before the send -------------------------------------------------------------------


def test_an_attempted_record_that_cannot_be_written_sends_nothing(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path, tmp_path: Path
) -> None:
    prepare(home)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    os.symlink(victim, state_dir_of(home) / "audit.jsonl")
    details = error(run(capsys, gw, RETRO), 12, "store_unwritable")
    assert details["retryable"] is True and details["publication_id"].startswith("pb-")
    (row,) = rows(home)
    assert (row["state"], row["reason"], row["send_started_at"]) == (
        "canceled",
        "audit_failed",
        None,
    )
    assert gw.ran == [] and victim.read_text() == "keep"


def test_a_lease_stolen_before_the_send_is_canceled_lease_lost_and_nothing_is_sent(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)
    gw.on_fsync = lambda: steal_lease(home)  # inside the attempted record: before the renewal
    details = error(run(capsys, gw, RETRO), 12, "publish_failed")
    assert details["retryable"] is True and gw.ran == []
    (row,) = rows(home)
    assert row["send_started_at"] is None and row["state"] == "sending"  # another holder's now


def test_a_lease_stolen_between_the_checks_and_the_send_start_sends_nothing(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)
    gw.on_script_lstat = lambda: steal_lease(home)  # the first lstat of the program is P17's
    gw.on_ask = lambda: setattr(gw, "on_script_lstat", lambda: steal_lease(home))
    # P6 looks at the program before the prompt; the hook above re-arms for P17.
    error(run(capsys, gw, RETRO), 12, "publish_failed")
    assert gw.ran == [] and rows(home)[0]["send_started_at"] is None


def test_a_program_made_unsafe_after_the_confirmation_is_canceled_target_unsafe(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)
    gw.on_ask = lambda: setattr(gw, "poison_script", True)
    details = error(run(capsys, gw, RETRO), 20, "target_unsafe")
    assert details["publication_id"].startswith("pb-") and gw.ran == []
    (row,) = rows(home)
    assert (row["state"], row["reason"], row["send_started_at"]) == (
        "canceled",
        "target_unsafe",
        None,
    )
    attempted, outcome = audit(home)
    assert (outcome["result"], outcome["reason"], outcome["changed"]) == (
        "failed",
        "target_unsafe",
        False,
    )
    assert attempted["result"] == "attempted"


# --- crash points --------------------------------------------------------------------------------


def crash_then_rerun(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    arm: Callable[[SendGateway], None],
) -> None:
    arm(gw)
    capsys.readouterr()
    gw.answers.append("yes")
    # ``main`` turns any BaseException (the Crash) into exit 1 ``internal``: the row stays as it was
    code = main(
        ["retro", "publish", "--json", RETRO],
        gateway=gw,
        stdin_is_tty=True,
        stdout_is_tty=False,
        stderr_is_tty=True,
    )
    assert code == 1
    capsys.readouterr()
    kill_lease(home)


def arm_fsync(gw: SendGateway) -> None:
    def die() -> None:
        raise Crash

    gw.on_fsync = die


def arm_p17(gw: SendGateway) -> None:
    def die() -> None:
        raise Crash

    gw.on_ask = lambda: setattr(gw, "on_script_lstat", die)


def arm_before_run(gw: SendGateway) -> None:
    def die() -> None:
        raise Crash

    gw.before_run = die


def arm_after_run(gw: SendGateway) -> None:
    def die() -> None:
        raise Crash

    gw.after_run = die


@pytest.mark.parametrize("arm", [arm_fsync, arm_p17])
def test_a_crash_before_the_send_began_is_canceled_runner_lost_and_the_rerun_sends_once(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path, arm: Callable[[Any], None]
) -> None:
    prepare(home)
    crash_then_rerun(capsys, gw, home, arm)
    assert gw.ran == []
    (dead,) = rows(home)
    assert dead["state"] == "sending" and dead["send_started_at"] is None
    gw.on_fsync = gw.on_ask = gw.on_script_lstat = None
    out = done(run(capsys, gw, RETRO))
    assert out["publication"]["state"] == "published" and len(gw.ran) == 1
    old, new = rows(home)
    assert (old["state"], old["reason"]) == ("canceled", "runner_lost")
    assert new["state"] == "published" and new["again_of"] is None
    recovery = [r for r in audit(home) if r["actor"] == "auto:recover"]
    assert [(r["attempt_id"], r["result"], r["reason"]) for r in recovery] == [
        (old["id"], "failed", "runner_lost")
    ]
    assert recovery[0]["actor_source"] is None and recovery[0]["inputs"]["pipeline"] is None
    assert recovery[0]["decision_id"] == [] and recovery[0]["stdin_tty"] is None


@pytest.mark.parametrize("arm", [arm_before_run, arm_after_run])
def test_a_crash_during_or_after_a_command_send_is_unknown_and_never_sent_twice(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path, arm: Callable[[Any], None]
) -> None:
    prepare(home)
    crash_then_rerun(capsys, gw, home, arm)
    sent = len(gw.ran)
    gw.before_run = gw.after_run = None
    details = error(run(capsys, gw, RETRO), 20, "previous_unknown")
    assert len(gw.ran) == sent  # the rerun sent nothing
    first = rows(home)[0]
    # the refusal commits the resolution of the dead row and appends its recovery record
    assert (first["state"], first["reason"]) == ("unknown", "runner_lost")
    recovery = [r for r in audit(home) if r["actor"] == "auto:recover"]
    assert [(r["result"], r["reason"]) for r in recovery] == [("unknown", "runner_lost")]
    out = done(run(capsys, gw, RETRO, "--again"))
    old, new = rows(home)
    assert (old["state"], old["reason"]) == ("unknown", "runner_lost")
    assert new["again_of"] == old["id"] == details["publication_id"]
    assert out["publication"]["state"] == "published"
    recovery = [r for r in audit(home) if r["actor"] == "auto:recover"]
    assert [(r["result"], r["reason"]) for r in recovery] == [("unknown", "runner_lost")]


def test_the_daily_limit_counts_started_and_live_rows_and_not_canceled_ones(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home, cfg("  per_day: 2\n"))
    add_done(home, OTHER)
    # a canceled row that never began its send does not count
    add_publication(
        home,
        id="pb-aaaaaaa7",
        retro_id=OTHER,
        state="canceled",
        reason="hook_vetoed",
        send_started_at=None,
        day="2026-01-01",
    )
    done(run(capsys, gw, RETRO))
    monkeypatch.setenv("FAKE_PUBLISH_MODE", "exit:75")
    error(run(capsys, gw, OTHER), 12, "publish_failed")  # a failed send that began counts
    details = error(run(capsys, gw, OTHER, "--again"), 20, "publish_limit")
    assert details["limit"] == 2 and len(gw.ran) == 2


# --- the file target -----------------------------------------------------------------------------


def notes_dir(home: Path) -> Path:
    path = home / "notes"
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def test_a_file_target_writes_the_exact_body_with_mode_0600(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    notes = notes_dir(home)
    prepare(home, file_cfg(notes))
    preview = done(run(capsys, gw, RETRO, "--dry-run", answer=None))
    out = done(run(capsys, gw, RETRO))
    pid = out["publication"]["id"]
    note = notes / f"{RETRO}-{pid}.md"
    assert note.read_bytes() == preview["payload"].encode()
    assert statmod.S_IMODE(note.stat().st_mode) == 0o600 and note.stat().st_nlink == 1
    assert [p.name for p in notes.iterdir()] == [note.name]
    assert out["publication"]["target_type"] == "file" and out["publication"]["ref"] is None
    assert gw.ran == []
    (row,) = rows(home)
    assert row["state"] == "published" and row["send_started_at"] is not None
    attempted, ok = audit(home)
    assert ok["target"] == {"name": "notes", "type": "file"} and attempted["result"] == "attempted"
    assert str(notes) not in (state_dir_of(home) / "audit.jsonl").read_text()


def test_a_file_umask_of_zero_still_gives_0600(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    notes = notes_dir(home)
    prepare(home, file_cfg(notes))
    before = os.umask(0)
    try:
        done(run(capsys, gw, RETRO))
    finally:
        os.umask(before)
    (note,) = notes.iterdir()
    assert statmod.S_IMODE(note.stat().st_mode) == 0o600


def test_a_hard_link_refusal_is_link_unsupported_and_not_retryable(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = notes_dir(home)
    prepare(home, file_cfg(notes))

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise PermissionError(1, "operation not permitted")

    monkeypatch.setattr(os, "link", refuse)
    details = error(run(capsys, gw, RETRO), 12, "publish_failed")
    assert details["retryable"] is False
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("failed", "link_unsupported")
    assert list(notes.iterdir()) == []


def test_a_directory_made_unsafe_after_the_confirmation_is_canceled_target_unsafe(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    notes = notes_dir(home)
    prepare(home, file_cfg(notes))

    def swap() -> None:
        shutil.rmtree(notes)
        elsewhere = home / "elsewhere"
        elsewhere.mkdir()
        os.symlink(elsewhere, notes)

    gw.on_ask = swap
    error(run(capsys, gw, RETRO), 20, "target_unsafe")
    (row,) = rows(home)
    assert (row["state"], row["reason"], row["send_started_at"]) == (
        "canceled",
        "target_unsafe",
        None,
    )
    assert list((home / "elsewhere").iterdir()) == []


def keep_temp_names(patch: pytest.MonkeyPatch) -> None:
    """A process that dies leaves its temporary note name behind; the cleanup of a signal that is
    caught does not run. Make every removal of a temporary name fail while this patch is active."""
    real_unlink = os.unlink

    def unlink(path: Any, *args: Any, **kwargs: Any) -> None:
        if os.fsdecode(path).startswith(".pb-"):
            raise PermissionError(1, "operation not permitted")
        real_unlink(path, *args, **kwargs)

    patch.setattr(os, "unlink", unlink)


def test_a_file_crash_before_the_link_resolves_failed_runner_lost_and_clears_the_temp(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = notes_dir(home)
    prepare(home, file_cfg(notes))

    def die(*args: Any, **kwargs: Any) -> None:
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", die)
        keep_temp_names(patch)
        crash_then_rerun(capsys, gw, home, lambda g: None)
    (stale,) = notes.iterdir()
    assert stale.name.startswith(".pb-") and stale.name.endswith(".tmp")
    out = done(run(capsys, gw, RETRO))
    old, new = rows(home)
    assert (old["state"], old["reason"]) == ("failed", "runner_lost")
    assert new["state"] == "published" and new["again_of"] is None
    names = sorted(p.name for p in notes.iterdir())
    assert names == [f"{RETRO}-{out['publication']['id']}.md"]  # the stale temp was removed
    recovery = [r for r in audit(home) if r["actor"] == "auto:recover"]
    assert [(r["result"], r["reason"]) for r in recovery] == [("failed", "runner_lost")]


def test_a_file_crash_after_the_link_resolves_published_by_the_exact_note(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = notes_dir(home)
    prepare(home, file_cfg(notes))
    real_link = os.link

    def link_then_die(*args: Any, **kwargs: Any) -> None:
        real_link(*args, **kwargs)
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", link_then_die)
        keep_temp_names(patch)
        crash_then_rerun(capsys, gw, home, lambda g: None)
    first = sorted(p.name for p in notes.iterdir())
    assert len(first) == 2  # the note and its temp name
    # no --again: the pair is published (resolved by the note), nothing is written
    out = done(run(capsys, gw, RETRO, answer=None))
    assert out["already"] is True
    assert sorted(p.name for p in notes.iterdir()) == [n for n in first if not n.startswith(".")]
    (resolved,) = rows(home)  # the resolution is committed although nothing was claimed
    assert (resolved["state"], resolved["reason"], resolved["lease_pid"]) == (
        "published",
        None,
        None,
    )
    assert [(r["result"], r["reason"]) for r in audit(home) if r["actor"] == "auto:recover"] == [
        ("ok", None)
    ]
    again = done(run(capsys, gw, RETRO, "--again"))
    old, new = rows(home)
    assert (old["state"], old["reason"]) == ("published", None)
    assert new["again_of"] == old["id"] == again["publication"]["again_of"]
    assert len(list(notes.iterdir())) == 2  # the first note, the second note; the temp is gone
    recovery = [r for r in audit(home) if r["actor"] == "auto:recover"]
    assert [(r["result"], r["reason"]) for r in recovery] == [("ok", None)]


def test_a_file_crash_with_a_tampered_note_resolves_unknown(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = notes_dir(home)
    prepare(home, file_cfg(notes))
    real_link = os.link

    def link_then_die(*args: Any, **kwargs: Any) -> None:
        real_link(*args, **kwargs)
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", link_then_die)
        crash_then_rerun(capsys, gw, home, lambda g: None)
    (note,) = [p for p in notes.iterdir() if not p.name.startswith(".")]
    note.write_text("edited by someone")
    error(run(capsys, gw, RETRO, answer=None), 20, "previous_unknown")
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("unknown", "runner_lost")
    assert [(r["result"], r["reason"]) for r in audit(home) if r["actor"] == "auto:recover"] == [
        ("unknown", "runner_lost")
    ]


def test_a_file_row_of_a_changed_target_is_unknown_without_touching_the_directory(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = notes_dir(home)
    prepare(home, file_cfg(notes))
    real_link = os.link

    def link_then_die(*args: Any, **kwargs: Any) -> None:
        real_link(*args, **kwargs)
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", link_then_die)
        crash_then_rerun(capsys, gw, home, lambda g: None)
    other = home / "other-notes"
    other.mkdir(mode=0o700)
    write_config(home, file_cfg(other))
    before = sorted(p.name for p in notes.iterdir())
    error(run(capsys, gw, RETRO, answer=None), 20, "previous_unknown")
    assert sorted(p.name for p in notes.iterdir()) == before and list(other.iterdir()) == []


# --- R1: the resolutions of dead rows are committed whatever the decision ------------------------


def test_a_dry_run_resolves_and_stores_nothing(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)
    crash_then_rerun(capsys, gw, home, arm_fsync)
    gw.on_fsync = None
    done(run(capsys, gw, RETRO, "--dry-run", answer=None))
    assert rows(home)[0]["state"] == "sending" and audit(home)[-1]["result"] == "attempted"


def test_the_daily_limit_still_resolves_a_dead_row_and_records_it(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home, cfg("  per_day: 1\n"))
    add_done(home, OTHER)
    crash_then_rerun(capsys, gw, home, arm_fsync)  # RETRO: a dead row that never began its send
    gw.on_fsync = None
    done(run(capsys, gw, OTHER))  # the one publication of the day
    error(run(capsys, gw, RETRO), 20, "publish_limit")
    dead = rows(home)[0]
    assert (dead["state"], dead["reason"], dead["lease_pid"]) == ("canceled", "runner_lost", None)
    recovery = [r for r in audit(home) if r["actor"] == "auto:recover"]
    assert [(r["attempt_id"], r["result"], r["reason"]) for r in recovery] == [
        (dead["id"], "failed", "runner_lost")
    ]


def test_a_refusal_for_a_live_row_resolves_nothing(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)
    pid = os.getpid()
    add_publication(
        home, state="sending", reason=None, finished_at=None, lease_pid=pid,
        lease_start=gw.process_start(pid), send_started_at=None,
        lease_expires_at=int(gw.now().timestamp() * 1000) + 120_000,
    )  # fmt: skip
    error(run(capsys, gw, RETRO, answer=None), 20, "already_running")
    assert rows(home)[0]["state"] == "sending" and audit(home) == []


def test_a_note_linked_after_the_inspection_ends_the_run_already_and_sends_nothing(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = notes_dir(home)
    prepare(home, file_cfg(notes))
    payload = done(run(capsys, gw, RETRO, "--dry-run", answer=None))["payload"].encode()
    real_link = os.link

    def die(*args: Any, **kwargs: Any) -> None:
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(os, "link", die)
        crash_then_rerun(capsys, gw, home, lambda g: None)
    (dead,) = rows(home)

    def holder_links_its_note() -> None:  # the holder, past its lease, finishes after P11
        note = notes / f"{RETRO}-{dead['id']}.md"
        note.write_bytes(payload)
        note.chmod(0o600)

    gw.on_ask = holder_links_its_note
    out = done(run(capsys, gw, RETRO))
    assert out["already"] is True and out["publication"]["id"] == dead["id"]
    assert len(rows(home)) == 1 and rows(home)[0]["state"] == "published"
    assert [p.name for p in notes.iterdir()] == [f"{RETRO}-{dead['id']}.md"]  # one note, no second
    assert [(r["result"], r["reason"]) for r in audit(home) if r["actor"] == "auto:recover"] == [
        ("ok", None)
    ]
    assert real_link is os.link


def test_the_decision_before_the_claim_is_made_again_and_wins_over_the_confirmed_one(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)
    crash_then_rerun(capsys, gw, home, arm_before_run)  # a dead command row that began its send
    gw.before_run = None
    ran = len(gw.ran)
    # the human confirms a run that P11 saw as blocked by nothing: with --again it goes on
    out = done(run(capsys, gw, RETRO, "--again"))
    assert out["publication"]["state"] == "published" and len(gw.ran) == ran + 1


# --- R2, R3, R16, R15, R5, R13 --------------------------------------------------------------------


def break_final_write(monkeypatch: pytest.MonkeyPatch, times: int) -> list[str]:
    """Make the P18 write fail ``times`` times with the store error, then work."""
    from session_audit import errors as err

    calls: list[str] = []
    real = retro_publish.publish.finish

    def finish(held: Any, state: str, reason: str | None, ref: str | None) -> bool:
        if state in ("published", "failed", "unknown") and len(calls) < times:
            calls.append(state)
            raise err.CliError(
                "failed", "store busy", details={"reason": "store_unwritable", "retryable": True}
            )
        return real(held, state, reason, ref)

    monkeypatch.setattr(retro_publish.publish, "finish", finish)
    monkeypatch.setattr(retro_publish, "FINISH_RETRY_SECONDS", 0.0)
    return calls


def test_a_final_write_that_fails_once_is_retried_and_the_run_succeeds(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home)
    calls = break_final_write(monkeypatch, 1)
    out = done(run(capsys, gw, RETRO))
    assert out["publication"]["state"] == "published" and calls == ["published"]
    assert rows(home)[0]["state"] == "published" and len(audit(home)) == 2


def test_a_final_write_that_keeps_failing_is_publish_unknown_not_a_retryable_store_error(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home)
    calls = break_final_write(monkeypatch, 99)
    result = run(capsys, gw, RETRO)
    details = error(result, 12, "publish_unknown")
    assert details["retryable"] is False and details["publication_id"].startswith("pb-")
    assert len(calls) == retro_publish.FINISH_ATTEMPTS and len(gw.ran) == 1
    assert "lease_lost" not in result.err + result.out
    (row,) = rows(home)
    assert row["state"] == "sending"  # the lease expires and the next run resolves it
    attempted, outcome = audit(home)
    assert (attempted["result"], outcome["result"], outcome["reason"]) == (
        "attempted",
        "unknown",
        "runner_lost",
    )


def test_a_final_write_on_a_locked_store_gives_up_within_seconds_not_minutes(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    monkeypatch.setattr(retro_publish, "FINISH_BUSY_MS", 100)  # 1 s per try, scaled down
    prepare(home)
    holder = connect(home)
    holder.isolation_level = None

    def lock() -> None:  # the send is done; the store is locked
        holder.execute("BEGIN IMMEDIATE")

    gw.after_run = lock
    started = time.monotonic()
    try:
        result = run(capsys, gw, RETRO)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    elapsed = time.monotonic() - started
    error(result, 12, "publish_unknown")
    assert elapsed < 5, elapsed  # three tries at the default 30 s busy timeout took about 91 s


def test_a_final_write_that_keeps_failing_names_the_note_of_a_file_target(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = notes_dir(home)
    prepare(home, file_cfg(notes))
    break_final_write(monkeypatch, 99)
    result = run(capsys, gw, RETRO)
    details = error(result, 12, "publish_unknown")
    assert f"{notes}/{RETRO}-{details['publication_id']}.md" in result.err
    assert str(notes) not in result.out and str(notes) not in json.dumps(rows(home))
    assert str(notes) not in (state_dir_of(home) / "audit.jsonl").read_text()


def test_the_unknown_error_of_a_lost_row_names_a_reason_of_the_closed_set() -> None:
    from session_audit.publishdefs import REASONS_BY_STATE

    error_ = retro_publish.failure_error("unknown", "runner_lost", "pb-m4rq7c2d")
    assert error_.hint is not None and "unknown/runner_lost" in error_.hint
    assert "runner_lost" in REASONS_BY_STATE["unknown"]
    assert "lease_lost" not in REASONS_BY_STATE["unknown"]


def test_a_lost_lease_at_the_final_write_of_a_command_is_publish_unknown_without_an_outcome(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)
    gw.after_run = lambda: steal_lease(home)
    result = run(capsys, gw, RETRO)
    details = error(result, 12, "publish_unknown")
    assert details["retryable"] is False and "lease_lost" not in result.err + result.out
    assert [r["result"] for r in audit(home)] == ["attempted"]  # no outcome record
    assert rows(home)[0]["state"] == "sending" and len(gw.ran) == 1


def test_a_lost_lease_at_the_final_write_of_a_file_names_the_note_and_has_no_outcome(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    notes = notes_dir(home)
    prepare(home, file_cfg(notes))
    gw.on_fsync_at[2] = lambda: steal_lease(
        home
    )  # the 1st fsync is the audit record, the 2nd the note
    result = run(capsys, gw, RETRO)
    details = error(result, 12, "publish_unknown")
    assert f"{notes}/{RETRO}-{details['publication_id']}.md" in result.err
    assert [r["result"] for r in audit(home)] == ["attempted"]
    assert len(list(notes.iterdir())) == 1  # the note was written


def test_a_lease_that_is_held_but_too_short_for_the_send_is_canceled_lease_lost(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home)
    monkeypatch.setattr(retro_publish, "SEND_MARGIN_SECONDS", 10_000.0)  # more than any lease
    details = error(run(capsys, gw, RETRO), 12, "publish_failed")
    assert details["retryable"] is True and gw.ran == []
    (row,) = rows(home)
    assert (row["state"], row["reason"], row["send_started_at"]) == ("canceled", "lease_lost", None)
    attempted, outcome = audit(home)
    assert (outcome["result"], outcome["reason"]) == ("failed", "lease_lost")
    assert attempted["result"] == "attempted"


def test_an_attempted_record_whose_sync_fails_gets_a_failed_outcome(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)

    def fail() -> None:
        raise OSError(5, "I/O error")

    gw.on_fsync = fail  # the line is written, then its sync fails
    details = error(run(capsys, gw, RETRO), 12, "store_unwritable")
    assert details["retryable"] is True and gw.ran == []
    attempted, outcome = audit(home)
    assert (attempted["result"], outcome["result"], outcome["reason"]) == (
        "attempted",
        "failed",
        "audit_failed",
    )
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("canceled", "audit_failed")


def test_a_hostile_ref_is_noted_on_stderr_in_human_mode(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home)
    monkeypatch.setenv("FAKE_PUBLISH_MODE", 'out:{"ref": "\x1b[2Jbad ref"}')
    result = run(capsys, gw, RETRO, json_output=False)
    assert result.code == 0 and "publish_ref_ignored" in result.err
    assert "\x1b" not in result.err and "bad ref" not in result.err


def test_a_failed_outcome_record_warns_on_stderr_even_with_quiet(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from session_audit import audit as audit_module

    prepare(home)
    real = audit_module.AuditWriter._next_seq
    calls: list[int] = []

    def seq(self: Any, log: Any) -> int:
        calls.append(1)
        if len(calls) > 1:  # the second append is the outcome record
            raise OSError(5, "I/O error")
        return real(self, log)  # type: ignore[no-any-return]

    monkeypatch.setattr(audit_module.AuditWriter, "_next_seq", seq)
    result = run(capsys, gw, RETRO, "--quiet", json_output=False)
    assert result.code == 0 and "audit_incomplete" in result.err
    assert [r["result"] for r in audit(home)] == ["attempted"] and len(gw.ran) == 1
    assert rows(home)[0]["state"] == "published"


def test_audit_incomplete_is_in_the_json_warnings_and_on_stderr(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from session_audit import audit as audit_module

    prepare(home)
    real = audit_module.AuditWriter._next_seq
    calls: list[int] = []

    def seq(self: Any, log: Any) -> int:
        calls.append(1)
        if len(calls) > 1:
            raise RecursionError("deep")  # not an OSError: it must still end as audit_incomplete
        return real(self, log)  # type: ignore[no-any-return]

    monkeypatch.setattr(audit_module.AuditWriter, "_next_seq", seq)
    result = run(capsys, gw, RETRO)
    out = done(result)
    assert out["warnings"] == ["audit_incomplete"] and "audit_incomplete" in result.err
    assert out["publication"]["state"] == "published"


def test_an_unexpected_error_of_the_attempted_record_sends_nothing(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from session_audit import audit as audit_module

    prepare(home)

    def seq(self: Any, log: Any) -> int:
        raise RecursionError("deep")

    monkeypatch.setattr(audit_module.AuditWriter, "_next_seq", seq)
    details = error(run(capsys, gw, RETRO), 12, "store_unwritable")
    assert details["retryable"] is True and gw.ran == []
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("canceled", "audit_failed")


def test_a_tampered_audit_tail_of_deep_json_does_not_break_a_run(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home)
    path = state_dir_of(home) / "audit.jsonl"
    path.write_text("[" * 50000 + "\n", encoding="ascii")
    path.chmod(0o600)
    out = done(run(capsys, gw, RETRO))
    assert out["publication"]["state"] == "published" and out["warnings"] == []
    assert [r["result"] for r in audit_after_garbage(path)] == ["attempted", "ok"]


def audit_after_garbage(path: Path) -> list[dict[str, Any]]:
    lines = path.read_text(encoding="ascii").splitlines()[1:]
    return [json.loads(line) for line in lines]


def test_a_signal_during_a_file_send_names_the_note_and_ends_unknown(
    capsys: pytest.CaptureFixture[str],
    gw: SendGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notes = notes_dir(home)
    prepare(home, file_cfg(notes))

    def signal_during_write(*args: Any, **kwargs: Any) -> None:
        raise Interrupted(15)

    gw.on_fsync_at[2] = signal_during_write  # the note's sync: after the attempted record's
    result = run(capsys, gw, RETRO)
    assert result.code == 143
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("unknown", "interrupted")
    assert list(notes.iterdir()) == []  # the temporary note was removed on the way out
    assert str(notes) in result.err


# --- what the records may hold -------------------------------------------------------------------


def test_no_payload_text_argv_path_or_ref_reaches_the_audit_log_or_the_store(
    capsys: pytest.CaptureFixture[str], gw: SendGateway, home: Path
) -> None:
    prepare(home, cfg(), summary="Sentinel summary TOPSECRETWORD only")
    done(run(capsys, gw, RETRO))
    text = (state_dir_of(home) / "audit.jsonl").read_text()
    stored = json.dumps(rows(home))
    for blob in (text, stored):
        for needle in ("TOPSECRETWORD", "--channel", str(FAKE), "retros"):
            assert needle not in blob, needle
    assert "chat.example.org" not in text  # the ref is kept in the row, never in the audit log
    assert publishtext is not None and sys.version_info >= (3, 12)
