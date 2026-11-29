"""``audit.jsonl`` of ``retro publish`` (issue #42, step 3): the writer, its closed record shape
(pinned to ``schemas/audit.json``), ``seq``, the hardened open and the sync before a send."""

from __future__ import annotations

import contextlib
import copy
import json
import os
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from jsonschema import ValidationError

from session_audit import audit
from session_audit.audit import AuditFailed, AuditWriter, render

from .schemas import validate
from .storehelp import ClockedGateway

SHA = "a" * 64
PIPELINE = dict.fromkeys(
    ["redacted", "mentions", "html", "images", "links", "slash_lines", "markers"], 0
)
INPUTS: dict[str, Any] = {
    "retro_id": "ra-k3v7q2xa",
    "key": SHA,
    "digest_sha256": SHA,
    "payload_sha256": SHA,
    "payload_bytes": 100,
    "payload_format": 1,
    "include": ["summary", "findings"],
    "confirmed": "prompt",
    "expect_payload": False,
    "again_of": None,
    "target_sha256": SHA,
    "pipeline": PIPELINE,
}
FIELDS: dict[str, Any] = {
    "attempt_id": "pb-m4rq7c2d",
    "actor": "human:me",
    "actor_source": "tty",
    "stdin_tty": True,
    "decision_id": [],
    "target": {"name": "team-chat", "type": "command"},
    "action": "retro_publish",
    "inputs": INPUTS,
}
RECOVERY: dict[str, Any] = {
    **FIELDS,
    "actor": "auto:recover",
    "actor_source": None,
    "stdin_tty": None,
    "inputs": {**INPUTS, "expect_payload": None, "pipeline": None},
}


def fields(**over: Any) -> dict[str, Any]:
    return {**copy.deepcopy(FIELDS), **over}


@pytest.fixture
def state(tmp_path: Path) -> str:
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    return str(directory)


def records(directory: str) -> list[dict[str, Any]]:
    text = (Path(directory) / "audit.jsonl").read_text(encoding="ascii")
    return [json.loads(line) for line in text.splitlines()]


class Recording(ClockedGateway):
    def __init__(self) -> None:
        super().__init__()
        self.synced: list[str] = []
        self.dirs: list[str] = []

    def fsync_file(self, handle: Any) -> None:
        self.synced.append("file")
        super().fsync_file(handle)

    def open_root(self, path: str | bytes) -> Any:
        self.dirs.append(os.fsdecode(path))
        return super().open_root(path)


# --- the pair --------------------------------------------------------------------------------


def test_an_attempted_and_an_ok_record_pair_by_attempt_id(state: str) -> None:
    writer = AuditWriter(ClockedGateway(), state)
    writer.attempted(fields())
    assert writer.outcome(fields(), "ok", None) is None
    first, second = records(state)
    for record in (first, second):
        validate(record, "session-audit/audit.json")
    assert (first["seq"], second["seq"]) == (1, 2)
    assert first["result"] == "attempted" and first["changed"] is None and first["reason"] is None
    assert second["result"] == "ok" and second["changed"] is True
    assert first["attempt_id"] == second["attempt_id"] == "pb-m4rq7c2d"
    assert first["ts"].endswith("Z") and len(first["ts"]) == 24


@pytest.mark.parametrize(
    ("result", "reason", "changed"),
    [
        ("failed", "not_sent", False),
        ("failed", "target_unsafe", False),
        ("failed", "runner_lost", False),
        ("unknown", "command_timeout", None),
        ("unknown", "stdin_incomplete", None),
        ("unknown", "interrupted", None),
    ],
)
def test_every_outcome_validates(
    state: str, result: str, reason: str, changed: bool | None
) -> None:
    AuditWriter(ClockedGateway(), state).outcome(fields(), result, reason)
    (record,) = records(state)
    validate(record, "session-audit/audit.json")
    assert record["changed"] is changed and record["reason"] == reason


def test_the_attempted_record_is_synced_and_an_outcome_is_not_required_to_be(state: str) -> None:
    gateway = Recording()
    writer = AuditWriter(gateway, state)
    writer.attempted(fields())
    assert gateway.synced == ["file"]
    writer.outcome(fields(), "ok", None)
    assert gateway.synced == ["file"]


def test_the_first_creation_syncs_the_state_directory_once(state: str) -> None:
    gateway = Recording()
    writer = AuditWriter(gateway, state)
    writer.attempted(fields())
    writer.outcome(fields(), "ok", None)
    assert gateway.dirs == [state]


def test_the_files_are_private(state: str) -> None:
    AuditWriter(ClockedGateway(), state).attempted(fields())
    for name in ("audit.jsonl", "audit.lock"):
        assert (Path(state) / name).stat().st_mode & 0o777 == 0o600


def test_a_recovery_record_has_null_caller_inputs(state: str) -> None:
    AuditWriter(ClockedGateway(), state).outcome(RECOVERY, "failed", "runner_lost")
    (record,) = records(state)
    validate(record, "session-audit/audit.json")
    assert record["actor"] == "auto:recover" and record["decision_id"] == []
    assert record["stdin_tty"] is None and record["inputs"]["pipeline"] is None


def test_a_human_record_with_null_caller_inputs_is_refused_by_code_and_schema() -> None:
    doc = {"v": 1, "seq": 1, "ts": "2026-01-01T00:00:00.000Z", **copy.deepcopy(RECOVERY)}
    doc.update(actor="human:me", result="attempted", changed=None, reason=None)
    with pytest.raises(ValidationError):
        validate(doc, "session-audit/audit.json")
    with pytest.raises(ValueError):
        render(doc)


# --- seq ---------------------------------------------------------------------------------------


def test_seq_continues_from_the_tail(state: str) -> None:
    writer = AuditWriter(ClockedGateway(), state)
    for _ in range(3):
        writer.outcome(fields(), "ok", None)
    assert [r["seq"] for r in records(state)] == [1, 2, 3]
    assert [r["seq"] for r in records(state)][-1] == 3


def test_seq_is_read_from_the_last_64_kib_only_when_a_record_is_there(state: str) -> None:
    path = Path(state) / "audit.jsonl"
    first = render({"v": 1, "seq": 7, "ts": "2026-01-01T00:00:00.000Z", **RECOVERY,
                    "result": "ok", "changed": True, "reason": None})  # fmt: skip
    # a long run of non-records after a record: the tail holds none, the scan finds seq 7
    path.write_text(first + "\n" + ("garbage\n" * 20000), encoding="ascii")
    path.chmod(0o600)
    AuditWriter(ClockedGateway(), state).outcome(fields(), "ok", None)
    assert records_tail(path)["seq"] == 8


def records_tail(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="ascii").splitlines()[-1])  # type: ignore[no-any-return]


def test_a_file_too_long_without_a_record_is_audit_failed(state: str, monkeypatch: Any) -> None:
    monkeypatch.setattr(audit, "SCAN_LIMIT", 100)
    monkeypatch.setattr(audit, "TAIL_BYTES", 50)
    path = Path(state) / "audit.jsonl"
    path.write_text("x" * 500 + "\n", encoding="ascii")
    path.chmod(0o600)
    with pytest.raises(AuditFailed):
        AuditWriter(ClockedGateway(), state).attempted(fields())


def test_a_torn_last_line_is_ended_before_the_next_record(state: str) -> None:
    writer = AuditWriter(ClockedGateway(), state)
    writer.outcome(fields(), "ok", None)
    path = Path(state) / "audit.jsonl"
    with path.open("ab") as handle:
        handle.write(b'{"v":1,"se')
    writer.outcome(fields(), "ok", None)
    lines = path.read_text(encoding="ascii").splitlines()
    assert lines[1] == '{"v":1,"se' and json.loads(lines[2])["seq"] == 2


def test_concurrent_appends_never_share_a_seq_or_interleave(state: str) -> None:
    errors: list[BaseException] = []

    def work() -> None:
        try:
            writer = AuditWriter(ClockedGateway(), state)
            for _ in range(15):
                writer.outcome(fields(), "ok", None)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not errors
    assert sorted(r["seq"] for r in records(state)) == list(range(1, 91))


# --- the hardened open --------------------------------------------------------------------------


def test_a_symlinked_audit_file_is_audit_failed_and_the_target_untouched(
    state: str, tmp_path: Path
) -> None:
    victim = tmp_path / "victim"
    victim.write_text("keep\n")
    os.symlink(victim, Path(state) / "audit.jsonl")
    with pytest.raises(AuditFailed):
        AuditWriter(ClockedGateway(), state).attempted(fields())
    assert victim.read_text() == "keep\n"


def test_a_hard_linked_audit_file_is_audit_failed(state: str, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.write_text("")
    other.chmod(0o600)
    os.link(other, Path(state) / "audit.jsonl")
    with pytest.raises(AuditFailed):
        AuditWriter(ClockedGateway(), state).attempted(fields())
    assert other.read_text() == ""


def test_a_file_of_another_user_is_audit_failed(state: str) -> None:
    (Path(state) / "audit.jsonl").write_text("")
    (Path(state) / "audit.jsonl").chmod(0o600)
    with pytest.raises(AuditFailed):
        AuditWriter(ClockedGateway(uid=os.geteuid() + 1), state).attempted(fields())


def test_a_missing_directory_is_audit_failed_and_an_outcome_returns_it(tmp_path: Path) -> None:
    writer = AuditWriter(ClockedGateway(), str(tmp_path / "nope"))
    with pytest.raises(AuditFailed):
        writer.attempted(fields())
    assert isinstance(writer.outcome(fields(), "ok", None), AuditFailed)


def test_a_lock_that_is_held_is_audit_failed(state: str, monkeypatch: Any) -> None:
    monkeypatch.setattr(audit, "LOCK_TIMEOUT", 0.05)
    gateway = ClockedGateway()
    held = gateway.open_private(f"{state}/audit.lock", create=True)
    try:
        assert gateway.lock_exclusive(held, 1)
        with pytest.raises(AuditFailed):
            AuditWriter(ClockedGateway(), state).attempted(fields())
    finally:
        held.close()
    assert not (Path(state) / "audit.jsonl").exists() or not records(state)


def test_the_umask_is_held_only_around_the_two_opens_never_across_the_lock_wait(
    state: str,
) -> None:
    class Tracking(ClockedGateway):
        def __init__(self) -> None:
            super().__init__()
            self.depth = 0
            self.opened: list[int] = []
            self.locked: list[int] = []

        @contextlib.contextmanager
        def umask(self, mask: int) -> Iterator[None]:
            self.depth += 1
            try:
                with super().umask(mask):
                    yield
            finally:
                self.depth -= 1

        def open_private(self, *args: Any, **kwargs: Any) -> Any:
            self.opened.append(self.depth)
            return super().open_private(*args, **kwargs)

        def lock_exclusive(self, handle: Any, timeout: float) -> bool:
            self.locked.append(self.depth)
            return super().lock_exclusive(handle, timeout)

    gateway = Tracking()
    AuditWriter(gateway, state).outcome(fields(), "ok", None)
    assert gateway.opened == [1, 1] and gateway.locked == [0]


def deep(state: str, kind: str = "tail") -> None:
    path = Path(state) / "audit.jsonl"
    path.write_text("[" * 50000 + "\n", encoding="ascii")
    path.chmod(0o600)


def test_a_deeply_nested_tail_is_skipped_not_a_crash(state: str) -> None:
    deep(state)
    assert AuditWriter(ClockedGateway(), state).outcome(fields(), "ok", None) is None
    assert records_tail(Path(state) / "audit.jsonl")["seq"] == 1


def test_a_deeply_nested_line_in_the_scan_is_skipped(state: str) -> None:
    path = Path(state) / "audit.jsonl"
    good = render({"v": 1, "seq": 4, "ts": "2026-01-01T00:00:00.000Z", **RECOVERY,
                   "result": "ok", "changed": True, "reason": None})  # fmt: skip
    path.write_text(good + "\n" + ("[" * 50000 + "\n") * 3, encoding="ascii")
    path.chmod(0o600)
    AuditWriter(ClockedGateway(), state).outcome(fields(), "ok", None)
    assert records_tail(path)["seq"] == 5


def test_an_unexpected_error_of_the_append_is_audit_failed_and_an_outcome_returns_it(
    state: str,
) -> None:
    class Broken(ClockedGateway):
        def lock_exclusive(self, handle: Any, timeout: float) -> bool:
            raise RecursionError("boom")

    writer = AuditWriter(Broken(), state)
    with pytest.raises(AuditFailed):
        writer.attempted(fields())
    assert isinstance(writer.outcome(fields(), "ok", None), AuditFailed)


# --- the shape: the code accepts a subset of the schema ------------------------------------------


def both(doc: dict[str, Any]) -> tuple[bool, bool]:
    try:
        validate(doc, "session-audit/audit.json")
        schema_ok = True
    except ValidationError:
        schema_ok = False
    try:
        render(doc)
        code_ok = True
    except ValueError:
        code_ok = False
    return schema_ok, code_ok


def base(**over: Any) -> dict[str, Any]:
    doc = {"v": 1, "seq": 1, "ts": "2026-01-01T00:00:00.000Z", **copy.deepcopy(FIELDS)}
    doc.update(result="attempted", changed=None, reason=None)
    doc.update(over)
    return doc


def test_the_good_record_is_accepted_by_both() -> None:
    assert both(base()) == (True, True)


@pytest.mark.parametrize(
    "doc",
    [
        base(extra=1),
        base(result="ok"),  # changed must be true
        base(result="ok", changed=True, reason="not_sent"),
        base(result="failed", changed=False, reason=None),
        base(result="failed", changed=True, reason="not_sent"),
        base(result="failed", changed=False, reason="command_failed"),
        base(result="unknown", changed=None, reason="not_sent"),
        base(result="unknown", changed=False, reason="command_failed"),
        base(result="attempted", reason="not_sent"),
        base(v=2),
        base(seq=0),
        base(attempt_id="pb-NOPE"),
        base(actor="someone"),
        base(decision_id=["ok"] * 33),
        base(decision_id=["bad id"]),
        base(target={"name": "x", "type": "other"}),
        base(action="other"),
        base(inputs={**INPUTS, "payload_bytes": 0}),
        base(inputs={**INPUTS, "payload_format": 2}),
        base(inputs={**INPUTS, "include": []}),
        base(inputs={**INPUTS, "include": ["secrets"]}),
        base(inputs={**INPUTS, "argv": ["x"]}),
        base(inputs={**INPUTS, "key": "A" * 64}),
        base(inputs={**INPUTS, "pipeline": {**PIPELINE, "markers": -1}}),
        base(inputs={k: v for k, v in INPUTS.items() if k != "target_sha256"}),
        base(actor_source="robot"),
        base(actor_source=None),
        base(stdin_tty=None),
        base(actor="auto:recover", decision_id=["d1"], actor_source=None, stdin_tty=None,
             inputs={**INPUTS, "expect_payload": None, "pipeline": None}),
    ],
)  # fmt: skip
def test_hostile_records_are_refused_by_code_and_schema(doc: dict[str, Any]) -> None:
    assert both(doc) == (False, False)


def test_no_payload_text_argv_path_or_ref_can_be_written(state: str) -> None:
    sentinel = "SENTINEL-" + "x" * 8
    with pytest.raises(ValueError):
        render(base(ref=sentinel))
    with pytest.raises(ValueError):
        render(base(inputs={**INPUTS, "path": sentinel}))
    AuditWriter(ClockedGateway(), state).attempted(fields())
    assert sentinel not in (Path(state) / "audit.jsonl").read_text()
