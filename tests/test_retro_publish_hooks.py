"""``retro publish``, the hooks and signals step of issue #42 (PR 4): ``pre-publish`` (P15) and
``post-publish`` (P19), their closed payloads, the deferred handling of the first signal from P14
on, and the second signal.

The hooks are scripted at ``Gateway.run_hook`` (no shell runs); the command is the fake
``tests/fakebin/publish-command`` run by the real gateway. Signals are real ones sent to this very
process (``os.kill`` of its own pid) at an exact point of the flow, with the CLI's own handler
installed by ``cli.main``; the only child process a test starts is the fake command, whose recorded
pid is the only one ever ended."""

from __future__ import annotations

import json
import os
import signal
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from jsonschema import ValidationError

from session_audit import publish
from session_audit.command import StdoutFailed
from session_audit.commands import retro_publish
from session_audit.gateway import CallResult, CallStatus
from session_audit.interrupt import Signals

from .ingesthelp import state_dir_of
from .procs import gone
from .schemas import validate
from .test_retro_publish_dry_run import RETRO, TARGET, add_publication
from .test_retro_publish_send import (
    FAKE,
    SendGateway,
    audit,
    cfg,
    done,
    error,
    fake_env,  # noqa: F401 - autouse fixture
    file_cfg,
    kill_lease,
    notes_dir,
    prepare,
    recorded,
    rows,
    run,
    steal_lease,
)

PRE = "session-audit/hooks/pre-publish.json"
POST = "session-audit/hooks/post-publish.json"
HOOKS = (
    "hooks:\n  pre-publish:\n    - cmd: gate\n      timeout: 5s\n"
    "  post-publish:\n    - cmd: after\n      timeout: 5s\n"
)
OK = CallResult(CallStatus.EXITED, 0)


class HookGateway(SendGateway):
    """``run_hook`` scripted by command text; every call is recorded with the payload, the extra
    environment, the state of the row and the audit file at the time of the call."""

    def __init__(self) -> None:
        super().__init__()
        self.hook_calls: list[dict[str, Any]] = []
        self.hook_results: dict[str, CallResult] = {}
        self.on_hook: Callable[[str], None] | None = None
        self.snapshot: Callable[[], dict[str, Any]] = dict

    def run_hook(self, command: str, **kwargs: Any) -> CallResult:
        cancel = kwargs.get("cancel")
        if cancel is not None and cancel.is_set():
            return CallResult(CallStatus.TIMEOUT, detail="cancelled before it started")
        call = {
            "cmd": command,
            "payload": json.loads(kwargs["stdin"]),
            "env": dict(kwargs["env_extra"]),
            "timeout": kwargs["timeout"],
            "cancel": cancel,
            "ran": len(self.ran),
            "prompts": len(self.prompts),
            **self.snapshot(),
        }
        self.hook_calls.append(call)
        if self.on_hook is not None:
            self.on_hook(command)
        if cancel is not None and cancel.is_set():
            return CallResult(CallStatus.TIMEOUT, detail="ended by a signal")
        return self.hook_results.get(command, OK)

    def named(self, command: str) -> list[dict[str, Any]]:
        return [c for c in self.hook_calls if c["cmd"] == command]


@pytest.fixture
def gw(home: Path) -> HookGateway:
    gateway = HookGateway()

    def snapshot() -> dict[str, Any]:
        found = rows(home)
        path = state_dir_of(home) / "audit.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        return {
            "row": found[-1] if found else None,
            "audit_lines": len(lines),
        }

    gateway.snapshot = snapshot
    return gateway


@pytest.fixture
def home(_private_environment: Path) -> Path:
    return _private_environment


def fire(number: int = signal.SIGTERM) -> None:
    os.kill(os.getpid(), number)  # this process: the handler runs in the main thread


def with_hooks(extra: str = "", base: str | None = None) -> str:
    return (base if base is not None else cfg(extra)) + HOOKS


# --- the payloads --------------------------------------------------------------------------------


def test_pre_publish_runs_after_the_confirmation_and_the_claim_before_audit_and_send(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    out = done(run(capsys, gw, RETRO, "--actor", "human:me"))
    (call,) = gw.named("gate")
    assert call["prompts"] == 1  # after the human said yes
    assert call["ran"] == 0  # before the command started
    assert call["audit_lines"] == 0  # before the attempted record
    row = call["row"]
    assert row["state"] == "sending" and row["send_started_at"] is None
    assert row["id"] == out["publication"]["id"]
    payload = call["payload"]
    validate(payload, PRE)
    assert payload["object_type"] == "publication" and payload["object_id"] == row["id"]
    assert payload["hook"] == "pre-publish" and payload["labels"] == []
    assert payload["retro_id"] == RETRO and payload["target"] == TARGET
    assert payload["target_type"] == "command" and payload["actor"] == "human:me"
    assert payload["confirmed"] == "prompt" and payload["again_of"] is None
    assert payload["payload_sha256"] == out["payload_sha256"]
    assert payload["payload_bytes"] == out["payload_bytes"]
    assert payload["include"] == ["summary", "findings"] and payload["pipeline"] == out["pipeline"]
    assert call["env"] == {
        "SESSION_AUDIT_HOOK": "pre-publish",
        "SESSION_AUDIT_ID": row["id"],
        "SESSION_AUDIT_OBJECT_TYPE": "publication",
    }


def test_post_publish_runs_after_the_final_write_and_the_outcome_record(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    out = done(run(capsys, gw, RETRO))
    (call,) = gw.named("after")
    assert call["row"]["state"] == "published" and call["row"]["finished_at"] is not None
    assert call["audit_lines"] == 2 and call["ran"] == 1
    payload = call["payload"]
    validate(payload, POST)
    assert (payload["state"], payload["reason"]) == ("published", None)
    assert payload["object_id"] == out["publication"]["id"]
    assert call["env"]["SESSION_AUDIT_HOOK"] == "post-publish"


def test_no_hook_is_configured_nothing_is_run(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home)
    done(run(capsys, gw, RETRO))
    assert gw.hook_calls == []


def test_the_payloads_hold_no_text_argument_path_or_ref(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks(), summary="Sentinel summary TOPSECRETWORD only")
    done(run(capsys, gw, RETRO))
    blob = json.dumps([[c["payload"], c["env"]] for c in gw.hook_calls])
    for needle in ("TOPSECRETWORD", "--channel", str(FAKE), "retros", "chat.example.org"):
        assert needle not in blob, needle


def test_the_payload_counts_findings_and_candidates_of_the_included_parts(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks("      include: [summary]\n"))
    done(run(capsys, gw, RETRO))
    (call,) = gw.named("gate")
    assert call["payload"]["include"] == ["summary"]
    assert (call["payload"]["findings"], call["payload"]["candidates"]) == (0, 0)


# --- the decision of pre-publish ----------------------------------------------------------------


def test_a_veto_cancels_with_exit_11_and_never_starts_the_send(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    gw.hook_results["gate"] = CallResult(CallStatus.EXITED, 1)
    result = run(capsys, gw, RETRO)
    details = error(result, 11, "hook_vetoed")
    assert result.error["code"] == "vetoed" and details["hook"] == "pre-publish"
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("canceled", "hook_vetoed")
    assert row["send_started_at"] is None and row["lease_pid"] is None
    assert details["publication_id"] == row["id"]
    assert gw.ran == [] and audit(home) == []  # nothing sent, no attempted record
    (post,) = gw.named("after")
    validate(post["payload"], POST)
    assert (post["payload"]["state"], post["payload"]["reason"]) == ("canceled", "hook_vetoed")
    assert post["row"]["state"] == "canceled"


@pytest.mark.parametrize(
    "outcome",
    [
        CallResult(CallStatus.EXITED, 2),
        CallResult(CallStatus.EXITED, 255),
        CallResult(CallStatus.TIMEOUT),
        CallResult(CallStatus.SIGNALED, signal=9),
        CallResult(CallStatus.SPAWN_FAILED),
    ],
)
def test_every_failure_of_the_pre_hook_is_a_veto(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path, outcome: CallResult
) -> None:
    prepare(home, with_hooks())
    gw.hook_results["gate"] = outcome
    error(run(capsys, gw, RETRO), 11, "hook_vetoed")
    assert gw.ran == [] and rows(home)[0]["send_started_at"] is None


def test_an_escalation_is_exit_13_and_cancels(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    gw.hook_results["gate"] = CallResult(CallStatus.EXITED, 13)
    result = run(capsys, gw, RETRO)
    details = error(result, 13, "hook_escalated")
    assert result.error["code"] == "needs_human" and details["hook"] == "pre-publish"
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("canceled", "hook_escalated")
    assert gw.ran == [] and audit(home) == []
    (post,) = gw.named("after")
    assert (post["payload"]["state"], post["payload"]["reason"]) == ("canceled", "hook_escalated")


def test_a_veto_leaves_the_pair_free_for_the_next_run(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    gw.hook_results["gate"] = CallResult(CallStatus.EXITED, 1)
    error(run(capsys, gw, RETRO), 11, "hook_vetoed")
    gw.hook_results["gate"] = OK
    assert done(run(capsys, gw, RETRO))["publication"]["state"] == "published"


def test_decision_ids_are_recorded_in_both_audit_records_flags_first(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    gw.hook_results["gate"] = CallResult(CallStatus.EXITED, 0, stdout='{"decision_id": ["g-2"]}')
    done(run(capsys, gw, RETRO, "--decision-id", "flag-1"))
    attempted, ok = audit(home)
    assert attempted["decision_id"] == ok["decision_id"] == ["flag-1", "g-2"]


def test_a_hook_output_that_does_not_parse_is_ignored_with_a_warning(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    gw.hook_results["gate"] = CallResult(CallStatus.EXITED, 0, stdout="not json")
    result = run(capsys, gw, RETRO, "--decision-id", "flag-1")
    done(result)
    assert "hook_output_ignored" in result.err
    assert audit(home)[0]["decision_id"] == ["flag-1"]


def test_the_lease_renewal_outlives_the_pre_hooks(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home, with_hooks())
    seen: list[float] = []
    real = publish.claim

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["renew_until"] - gw.monotonic())
        return real(*args, **kwargs)

    monkeypatch.setattr(publish, "claim", spy)
    done(run(capsys, gw, RETRO))
    base = 30.0 + retro_publish.RENEW_BOUND_SECONDS
    assert seen == [pytest.approx(base + 5.0)]  # the 5 s timeout of the one pre-publish entry


# --- which runs fire which hook ------------------------------------------------------------------


def test_no_hook_for_a_dry_run_an_already_and_the_refusals_before_the_claim(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks("      max_bytes: 100KB\n"))
    done(run(capsys, gw, RETRO, "--dry-run", answer=None))
    assert gw.hook_calls == []
    add_publication(home, id="pb-unknowna", state="unknown", reason="command_failed")
    error(run(capsys, gw, RETRO), 20, "previous_unknown")
    assert gw.hook_calls == []
    conn_rows = rows(home)
    assert [r["id"] for r in conn_rows] == ["pb-unknowna"]


def test_no_hook_for_an_already_published_pair(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    add_publication(home)
    assert done(run(capsys, gw, RETRO))["already"] is True
    assert gw.hook_calls == [] and audit(home) == []


def test_a_row_resolved_by_recovery_fires_no_post_hook(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    add_publication(
        home,
        id="pb-deadsend",
        state="sending",
        reason=None,
        finished_at=None,
        send_started_at=None,
        lease_pid=os.getpid(),
        lease_start="no-such-start",
        lease_expires_at=1,
    )
    out = done(run(capsys, gw, RETRO))
    assert out["publication"]["state"] == "published"
    assert [c["payload"]["object_id"] for c in gw.named("after")] == [out["publication"]["id"]]
    assert {r["id"]: r["state"] for r in rows(home)}["pb-deadsend"] == "canceled"


FINALS = [
    ("ok", "published", None),
    ("exit:75", "failed", "not_sent"),
    ("exit:1", "unknown", "command_failed"),
]


@pytest.mark.parametrize(("mode", "state", "reason"), FINALS)
def test_post_publish_runs_for_every_final_state_of_a_send(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    state: str,
    reason: str | None,
) -> None:
    prepare(home, with_hooks())
    monkeypatch.setenv("FAKE_PUBLISH_MODE", mode)
    result = run(capsys, gw, RETRO)
    assert result.code == (0 if state == "published" else 12)
    (call,) = gw.named("after")
    validate(call["payload"], POST)
    assert (call["payload"]["state"], call["payload"]["reason"]) == (state, reason)
    assert call["row"]["state"] == state and call["audit_lines"] == 2


def test_post_publish_runs_for_a_canceled_row_after_its_outcome_record(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())

    def fail_sync() -> None:
        raise OSError("sync failed")

    gw.on_fsync_at[1] = fail_sync  # the attempted record cannot be synced
    error(run(capsys, gw, RETRO), 12, "store_unwritable")
    (call,) = gw.named("after")
    validate(call["payload"], POST)
    assert (call["payload"]["state"], call["payload"]["reason"]) == ("canceled", "audit_failed")
    assert call["row"]["state"] == "canceled" and gw.ran == []


def test_a_lost_lease_is_not_this_runs_row_to_finish_and_fires_no_post_hook(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    gw.on_fsync_at[1] = lambda: steal_lease(home)  # taken after the attempted record
    error(run(capsys, gw, RETRO), 12, "publish_failed")
    assert gw.named("after") == [] and gw.ran == []


def test_a_post_hook_failure_is_a_warning_and_changes_nothing(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    gw.hook_results["after"] = CallResult(CallStatus.EXITED, 3)
    result = run(capsys, gw, RETRO)
    document = done(result)
    assert document["publication"]["state"] == "published"
    assert "post-publish hook entry 1 failed" in result.err
    assert rows(home)[0]["state"] == "published"


def test_a_post_hook_that_cannot_start_is_a_warning(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    gw.hook_results["after"] = CallResult(CallStatus.SPAWN_FAILED)
    assert run(capsys, gw, RETRO).code == 0


def test_the_post_hook_does_not_run_when_the_final_write_did_not_happen(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    gw.after_run = lambda: steal_lease(home)  # the lease is taken during the send
    error(run(capsys, gw, RETRO), 12, "publish_unknown")
    assert gw.named("after") == []
    assert rows(home)[0]["state"] == "sending"


# --- the first signal ----------------------------------------------------------------------------


def test_a_signal_before_the_claim_raises_at_once_and_stores_nothing(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    gw.on_ask = lambda: fire(signal.SIGINT)
    result = run(capsys, gw, RETRO)
    assert result.code == 130 and result.out == ""
    assert rows(home) == [] and audit(home) == [] and gw.hook_calls == []


def test_a_signal_while_the_claim_commits_cancels_before_any_hook(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home, with_hooks())
    real = publish.claim

    def claim_then_signal(*args: Any, **kwargs: Any) -> Any:
        claimed = real(*args, **kwargs)
        fire()
        return claimed

    monkeypatch.setattr(publish, "claim", claim_then_signal)
    result = run(capsys, gw, RETRO)
    assert result.code == 143 and result.out == ""
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("canceled", "interrupted")
    assert row["send_started_at"] is None and gw.named("gate") == []
    assert gw.ran == [] and audit(home) == []
    (post,) = gw.named("after")
    assert (post["payload"]["state"], post["payload"]["reason"]) == ("canceled", "interrupted")


@pytest.mark.parametrize(("number", "code"), [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_a_signal_during_the_pre_hook_ends_it_and_cancels(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path, number: int, code: int
) -> None:
    prepare(home, with_hooks())
    gw.on_hook = lambda cmd: fire(number) if cmd == "gate" else None
    result = run(capsys, gw, RETRO)
    assert result.code == code and result.out == ""  # no envelope
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("canceled", "interrupted")
    assert row["send_started_at"] is None and gw.ran == [] and audit(home) == []
    (post,) = gw.named("after")  # the post hook still runs once for the final row
    assert post["row"]["state"] == "canceled"


def test_a_signal_already_pending_starts_no_pre_hook(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home, with_hooks())
    real = retro_publish.hooks.pre_publish_payload

    def signal_first(*args: Any, **kwargs: Any) -> Any:
        fire()
        return real(*args, **kwargs)

    monkeypatch.setattr(retro_publish.hooks, "pre_publish_payload", signal_first)
    assert run(capsys, gw, RETRO).code == 143
    assert gw.named("gate") == [] and rows(home)[0]["reason"] == "interrupted"


def test_a_signal_during_the_attempted_record_closes_the_pair_and_sends_nothing(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    gw.on_fsync_at[1] = fire
    result = run(capsys, gw, RETRO)
    assert result.code == 143 and result.out == ""
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("canceled", "interrupted")
    assert row["send_started_at"] is None and gw.ran == []
    attempted, closed = audit(home)
    assert (attempted["result"], closed["result"], closed["reason"]) == (
        "attempted",
        "failed",
        "interrupted",
    )
    (post,) = gw.named("after")
    assert (post["payload"]["state"], post["payload"]["reason"]) == ("canceled", "interrupted")


def test_a_signal_before_the_send_starts_is_acted_on_at_the_target_check(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    gw.on_fsync_at[1] = lambda: setattr(gw, "on_script_lstat", fire)  # armed for the P17 check
    result = run(capsys, gw, RETRO)
    assert result.code == 143
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("canceled", "interrupted")
    assert row["send_started_at"] is None and gw.ran == []
    assert [r["result"] for r in audit(home)] == ["attempted", "failed"]


def test_a_signal_after_the_send_started_is_acted_on_after_it(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home, with_hooks())
    real = publish.start_send

    def started_then_signal(held: Any) -> bool:
        started = real(held)
        fire()
        return started

    monkeypatch.setattr(publish, "start_send", started_then_signal)
    result = run(capsys, gw, RETRO)
    assert result.code == 143 and result.out == ""
    (row,) = rows(home)
    # the row says the send began, so it is unknown; the command was not spawned at all
    assert (row["state"], row["reason"]) == ("unknown", "interrupted")
    assert row["send_started_at"] is not None
    assert not (tmp_path / "record.json").exists()
    assert [(r["result"], r.get("reason")) for r in audit(home)][-1] == ("unknown", "interrupted")
    (post,) = gw.named("after")
    assert (post["payload"]["state"], post["payload"]["reason"]) == ("unknown", "interrupted")


def test_a_signal_during_a_command_send_ends_its_group_and_records_unknown(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home, with_hooks())
    monkeypatch.setenv("FAKE_PUBLISH_MODE", "sleep")
    pids = tmp_path / "pids"
    started = threading.Event()
    sender: list[threading.Thread] = []

    def wait_then_signal() -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if pids.exists() and pids.read_text().strip():
                started.set()
                fire()  # never signal after the run could have ended
                return
            time.sleep(0.05)

    def start_watcher() -> None:
        thread = threading.Thread(target=wait_then_signal, daemon=True)
        sender.append(thread)
        thread.start()

    gw.before_run = start_watcher
    try:
        result = run(capsys, gw, RETRO)
    finally:
        for thread in sender:
            thread.join(timeout=35)
        child = int(pids.read_text().split()[0]) if pids.exists() else None
        if child is not None and not gone(child):
            os.kill(child, 9)  # the exact pid the fake command wrote
    assert started.is_set() and result.code == 143 and result.out == ""
    assert child is not None and gone(child)
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("unknown", "interrupted")
    assert [r["result"] for r in audit(home)] == ["attempted", "unknown"]
    (post,) = gw.named("after")
    assert (post["payload"]["state"], post["payload"]["reason"]) == ("unknown", "interrupted")


def test_a_signal_during_a_file_send_lets_the_write_finish_and_records_published(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    notes = notes_dir(home)
    prepare(home, with_hooks(base=file_cfg(notes)))
    gw.on_fsync_at[2] = fire  # the note's own sync, after the attempted record's
    result = run(capsys, gw, RETRO)
    assert result.code == 143 and result.out == ""  # exit by the signal, no envelope
    (row,) = rows(home)
    assert (row["state"], row["reason"]) == ("published", None)
    (note,) = list(notes.iterdir())
    assert note.name == f"{RETRO}-{row['id']}.md" and note.stat().st_size > 0
    assert [r["result"] for r in audit(home)] == ["attempted", "ok"]
    (post,) = gw.named("after")
    assert post["payload"]["state"] == "published" and post["payload"]["target_type"] == "file"


def test_a_signal_during_the_post_hook_lets_it_finish_and_exits_by_the_signal(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    gw.on_hook = lambda cmd: fire() if cmd == "after" else None
    result = run(capsys, gw, RETRO)
    assert result.code == 143 and result.out == ""
    assert rows(home)[0]["state"] == "published" and len(audit(home)) == 2
    # the post hook is bounded by 30 s from the signal, not ended by it
    (post,) = gw.named("after")
    assert post["cancel"] is not None and not post["cancel"].is_set()


def test_a_signal_after_a_failed_send_still_exits_by_the_signal(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home, with_hooks())
    monkeypatch.setenv("FAKE_PUBLISH_MODE", "exit:1")
    gw.after_run = fire
    result = run(capsys, gw, RETRO)
    assert result.code == 143 and result.out == ""
    assert (rows(home)[0]["state"], rows(home)[0]["reason"]) == ("unknown", "command_failed")


def test_sigtstp_is_ignored_from_the_claim_on_and_restored_after(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    stops: list[int] = []
    previous = signal.signal(signal.SIGTSTP, lambda number, _frame: stops.append(number))
    mine = signal.getsignal(signal.SIGTSTP)
    gw.on_hook = lambda cmd: fire(signal.SIGTSTP) if cmd == "gate" else None
    try:
        result = run(capsys, gw, RETRO)
        assert result.code == 0 and stops == []  # the stop did nothing
        assert signal.getsignal(signal.SIGTSTP) is mine  # and the handler is back
    finally:
        signal.signal(signal.SIGTSTP, previous)
    assert rows(home)[0]["state"] == "published"


def test_a_sigtstp_before_the_claim_is_not_ignored(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    stops: list[int] = []
    previous = signal.signal(signal.SIGTSTP, lambda number, _frame: stops.append(number))
    gw.on_ask = lambda: fire(signal.SIGTSTP)
    try:
        assert run(capsys, gw, RETRO).code == 0
    finally:
        signal.signal(signal.SIGTSTP, previous)
    assert stops == [signal.SIGTSTP]


# --- the second signal ---------------------------------------------------------------------------


def test_a_second_signal_exits_at_once_and_leaves_a_row_the_next_run_resolves(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())

    def twice(cmd: str) -> None:
        if cmd == "gate":
            fire()
            fire()  # the second one raises out of the handler, here

    gw.on_hook = twice
    result = run(capsys, gw, RETRO)
    assert result.code == 143 and result.out == ""
    (row,) = rows(home)
    assert row["state"] == "sending" and row["lease_pid"] is not None
    assert gw.named("after") == [] and audit(home) == [] and gw.ran == []
    # the next run of the pair resolves it once its lease is no longer live, then publishes
    kill_lease(home)
    gw.on_hook = None
    out = done(run(capsys, gw, RETRO))
    states = {r["id"]: (r["state"], r["reason"]) for r in rows(home)}
    assert states[row["id"]] == ("canceled", "runner_lost")
    assert out["publication"]["state"] == "published"
    assert [r["actor"] for r in audit(home)][0] == "auto:recover"


def test_a_second_signal_during_a_command_send_leaves_the_row_sending_after_the_group_ended(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home, with_hooks())
    monkeypatch.setenv("FAKE_PUBLISH_MODE", "sleep")
    pids = tmp_path / "pids"
    threads: list[threading.Thread] = []

    def watcher() -> None:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and not (pids.exists() and pids.read_text().strip()):
            time.sleep(0.05)
        if pids.exists():  # never signal after the run could have ended
            fire(signal.SIGINT)  # two different signals: the kernel does not queue equal ones
            fire(signal.SIGTERM)

    def start() -> None:
        thread = threading.Thread(target=watcher, daemon=True)
        threads.append(thread)
        thread.start()

    gw.before_run = start
    try:
        result = run(capsys, gw, RETRO)
    finally:
        for thread in threads:
            thread.join(timeout=35)
        child = int(pids.read_text().split()[0]) if pids.exists() else None
        if child is not None and not gone(child):
            os.kill(child, 9)  # the exact pid the fake command wrote
    assert result.code == 130  # the code of the FIRST signal
    assert rows(home)[0]["state"] == "sending" and audit(home)[-1]["result"] == "attempted"
    assert child is not None and gone(child)


# --- the output after the send -------------------------------------------------------------------


def test_a_broken_stderr_after_the_final_write_changes_neither_state_nor_exit(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    prepare(home, with_hooks())
    gw.hook_results["after"] = CallResult(CallStatus.EXITED, 4)  # a warning to print
    broken = {"on": False}
    real = gw.write_stderr

    def write_stderr(text: str) -> None:
        if broken["on"]:
            raise BrokenPipeError("EPIPE")
        real(text)

    gw.write_stderr = write_stderr  # type: ignore[method-assign]
    gw.after_run = lambda: broken.update(on=True)
    assert run(capsys, gw, RETRO).code == 0
    assert rows(home)[0]["state"] == "published" and len(audit(home)) == 2


def test_a_broken_stdout_after_the_final_write_changes_neither_state_nor_exit(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home, with_hooks())

    def broken(*args: Any, **kwargs: Any) -> None:
        raise StdoutFailed("EPIPE")

    monkeypatch.setattr(retro_publish, "print_result", broken)
    assert run(capsys, gw, RETRO).code == 0
    assert len(gw.named("after")) == 1


def test_a_real_shell_hook_gets_the_payload_on_stdin(
    capsys: pytest.CaptureFixture[str], home: Path, tmp_path: Path
) -> None:
    """One test through the real ``run_hook`` (a shell that runs and exits)."""
    out_file = tmp_path / "post.json"
    text = cfg() + f"hooks:\n  post-publish:\n    - cmd: 'cat > {out_file}'\n      timeout: 20s\n"
    gateway = SendGateway()
    prepare(home, text)
    done(run(capsys, gateway, RETRO))
    payload = json.loads(out_file.read_text())
    validate(payload, POST)
    assert payload["state"] == "published" and recorded(tmp_path)["argv"][1:] == [
        "--channel",
        "retros",
    ]


# --- the schemas and the helpers -----------------------------------------------------------------


def good_post(**over: Any) -> dict[str, Any]:
    from session_audit import hooks as hooks_module

    payload = hooks_module.post_publish_payload(
        SendGateway(),
        publication_id="pb-aaaaaaaa",
        state="published",
        reason=None,
        retro_id=RETRO,
        key="9f" * 32,
        target=TARGET,
        target_type="command",
        include=["summary"],
        payload_sha256="ab" * 32,
        payload_bytes=10,
        findings=0,
        candidates=0,
        again_of=None,
        actor="human:me",
        confirmed="yes",
        pipeline=dict.fromkeys(
            ("redacted", "mentions", "html", "images", "links", "slash_lines", "markers"), 0
        ),
    ).document
    return {**payload, **over}


def test_the_post_publish_schema_couples_the_reason_to_the_state() -> None:
    validate(good_post(), POST)
    validate(good_post(state="canceled", reason="hook_vetoed"), POST)
    validate(good_post(state="unknown", reason="interrupted"), POST)
    for state, reason in (
        ("published", "hook_vetoed"),
        ("canceled", "command_failed"),
        ("canceled", None),
        ("failed", "interrupted"),
        ("sending", None),
    ):
        with pytest.raises(ValidationError):
            validate(good_post(state=state, reason=reason), POST)


def test_the_publish_hook_schemas_are_closed() -> None:
    with pytest.raises(ValidationError):
        validate({**good_post(), "payload": "text"}, POST)
    with pytest.raises(ValidationError):
        validate(good_post(labels=["a=b"]), POST)
    with pytest.raises(ValidationError):
        validate(good_post(object_id="ra-aaaaaaaa"), POST)
    pre = {k: v for k, v in good_post().items() if k not in ("state", "reason")}
    pre["hook"] = "pre-publish"
    validate(pre, PRE)
    with pytest.raises(ValidationError):
        validate({**pre, "state": "published"}, PRE)


def test_ignoring_stop_changes_nothing_outside_the_main_thread() -> None:
    errors_seen: list[BaseException] = []
    before = signal.getsignal(signal.SIGTSTP)

    def work() -> None:
        try:
            with Signals().ignoring_stop():
                pass
        except BaseException as exc:  # noqa: BLE001
            errors_seen.append(exc)

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    assert errors_seen == [] and signal.getsignal(signal.SIGTSTP) == before


# --- review round 1 ------------------------------------------------------------------------------


def sentinel_script(tmp_path: Path) -> tuple[Path, Path]:
    """A publish command that writes a sentinel before it reads stdin (it proves it was spawned)."""
    sentinel = tmp_path / "spawned"
    script = tmp_path / "sentinel-command"
    script.write_text(f"#!/bin/sh\n: > '{sentinel}'\ncat > /dev/null\n", encoding="ascii")
    script.chmod(0o700)
    return script, sentinel


def test_a_command_not_yet_spawned_when_the_signal_comes_is_never_spawned(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    script, sentinel = sentinel_script(tmp_path)
    gw.script = str(script)
    prepare(home, with_hooks(base=cfg(script=script)))
    real = publish.start_send

    def started_then_signal(held: Any) -> bool:
        started = real(held)
        fire()
        return started

    monkeypatch.setattr(publish, "start_send", started_then_signal)
    assert run(capsys, gw, RETRO).code == 143
    assert not sentinel.exists()
    assert rows(home)[0]["reason"] == "interrupted"


def publish_meanwhile(
    monkeypatch: pytest.MonkeyPatch, home: Path, before: Callable[[], None] | None = None
) -> None:
    """The pair is published by another run right before this run's claim transaction (after the
    last decision), so the claim itself raises ``AlreadyPublished``."""
    real = publish.claim

    def claim(*args: Any, **kwargs: Any) -> Any:
        if before is not None:
            before()
        add_publication(home)
        return real(*args, **kwargs)

    monkeypatch.setattr(publish, "claim", claim)


def test_the_already_published_race_fires_no_hook(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home, with_hooks())
    publish_meanwhile(monkeypatch, home)
    out = done(run(capsys, gw, RETRO))
    assert out["already"] is True and gw.hook_calls == [] and gw.ran == []
    assert audit(home) == []


def test_the_already_published_race_with_a_pending_signal_exits_by_the_signal(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home, with_hooks())
    publish_meanwhile(monkeypatch, home, before=fire)
    result = run(capsys, gw, RETRO)
    assert result.code == 143 and gw.hook_calls == [] and gw.ran == []


def interrupt_once(monkeypatch: pytest.MonkeyPatch, result_name: str) -> None:
    """The second signal lands in the first ``AuditWriter.outcome`` call of ``result_name``."""
    from session_audit.audit import AuditWriter
    from session_audit.interrupt import Interrupted

    real = AuditWriter.outcome
    pending = [True]

    def outcome(self: Any, fields: Any, result: str, reason: Any, **kwargs: Any) -> Any:
        if result == result_name and pending:
            pending.clear()
            raise Interrupted(15)
        return real(self, fields, result, reason, **kwargs)

    monkeypatch.setattr(AuditWriter, "outcome", outcome)


def test_a_second_signal_after_the_final_write_still_records_the_outcome_and_posts(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home, with_hooks())
    interrupt_once(monkeypatch, "ok")
    result = run(capsys, gw, RETRO)
    assert result.code == 143 and result.out == ""
    assert rows(home)[0]["state"] == "published"
    assert [r["result"] for r in audit(home)] == ["attempted", "ok"]
    (post,) = gw.named("after")
    assert post["payload"]["state"] == "published"


def test_a_second_signal_in_the_notes_between_the_outcome_and_the_post_still_posts_once(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dataclasses import replace

    from session_audit.command import Context
    from session_audit.interrupt import Interrupted

    prepare(home, with_hooks())
    pending = [True]

    def warn(real: Any) -> Any:
        def send(*args: Any, **kwargs: Any) -> Any:
            return replace(real(*args, **kwargs), warnings=("publish_ref_ignored",))

        return send

    for sender in ("send_file", "send_command"):
        monkeypatch.setattr(
            retro_publish.publishtarget, sender, warn(getattr(retro_publish.publishtarget, sender))
        )
    original = Context.note

    def note(self: Any, text: str) -> None:
        if pending and "publish_ref_ignored" in text:
            pending.clear()
            raise Interrupted(15)
        original(self, text)

    monkeypatch.setattr(Context, "note", note)
    result = run(capsys, gw, RETRO, json_output=False)
    assert result.code == 143
    assert len(gw.named("after")) == 1
    assert [r["result"] for r in audit(home)] == ["attempted", "ok"]


def test_a_second_signal_after_the_outcome_append_writes_one_outcome_record(
    capsys: pytest.CaptureFixture[str],
    gw: HookGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from session_audit.audit import AuditWriter
    from session_audit.interrupt import Interrupted

    prepare(home, with_hooks())
    real = AuditWriter._append
    pending = [True]

    def append(self: Any, fields: Any, **kwargs: Any) -> None:
        real(self, fields, **kwargs)
        if fields["result"] == "ok" and pending:
            pending.clear()
            raise Interrupted(15)

    monkeypatch.setattr(AuditWriter, "_append", append)
    result = run(capsys, gw, RETRO)
    assert result.code == 143
    assert [r["result"] for r in audit(home)] == ["attempted", "ok"]
    assert len(gw.named("after")) == 1


def test_a_second_signal_inside_the_post_hook_exits_by_the_signal_after_one_firing(
    capsys: pytest.CaptureFixture[str], gw: HookGateway, home: Path
) -> None:
    from session_audit.interrupt import Interrupted

    prepare(home, with_hooks())

    def second_signal(command: str) -> None:
        if command == "after":
            raise Interrupted(15)

    gw.on_hook = second_signal
    result = run(capsys, gw, RETRO)
    assert result.code == 143 and len(gw.named("after")) == 1
    assert [r["result"] for r in audit(home)] == ["attempted", "ok"]


DRIVER = """
import sys
from session_audit.cli import main
from tests.test_retro_publish_send import SendGateway
from tests.test_retro_publish_dry_run import RETRO
gateway = SendGateway()
gateway.answers.append("yes")
code = main(
    ["retro", "publish", "--json", RETRO],
    gateway=gateway, stdin_is_tty=True, stdout_is_tty=False, stderr_is_tty=True,
)
sys.exit(code)
"""


def run_with_closed_stdout(tmp_path: Path) -> int:
    """The CLI in its own process, its standard output a pipe whose reader is gone."""
    import subprocess
    import sys

    read_end, write_end = os.pipe()
    os.close(read_end)
    root = Path(__file__).resolve().parent.parent
    try:
        completed = subprocess.run(  # noqa: S603
            [sys.executable, "-c", DRIVER],
            cwd=root,
            stdin=subprocess.DEVNULL,
            stdout=write_end,
            stderr=subprocess.PIPE,
            timeout=120,
            check=False,
        )
    finally:
        os.close(write_end)
    assert b"Traceback" not in completed.stderr, completed.stderr
    return completed.returncode


def test_a_closed_stdout_after_a_published_send_still_exits_0(home: Path, tmp_path: Path) -> None:
    prepare(home)
    assert run_with_closed_stdout(tmp_path) == 0
    assert rows(home)[0]["state"] == "published"


def test_a_closed_stdout_after_a_nonzero_send_still_exits_with_the_errors_own_code(
    home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepare(home)
    monkeypatch.setenv("FAKE_PUBLISH_MODE", "exit:1")
    assert run_with_closed_stdout(tmp_path) == 12
    assert rows(home)[0]["state"] in {"failed", "unknown"}  # a nonzero exit is unknown (12)
