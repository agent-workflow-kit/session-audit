"""``validate``: the ``publish`` check and the ``publish_unknown`` warning (issue #42, interface,
``validate``). The check looks at each configured target and never starts a command; a ``file``
target's directory is probed with one temporary file and a link, both removed."""

from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Any

import pytest

from session_audit.gateway import DirHandle

from .ingesthelp import connect
from .schemas import validate as validate_schema
from .test_retro_publish_dry_run import Masked
from .validatehelp import (
    ValidateGateway,
    check_of,
    install,
    make_store,
    reasons,
    snapshot,
    write_config,
)
from .validatehelp import validate as run_validate

SCHEMA = "session-audit/cli/validate.json"


class Lenient(ValidateGateway):
    """The real file system, with every directory reported free of group and other write bits (the
    temporary directory sits below the sticky ``/tmp``, which the real checks refuse)."""

    def open_root(self, path: str | bytes) -> Any:
        return Masked(super().open_root(path))


@pytest.fixture
def gw() -> ValidateGateway:
    return ValidateGateway()


@pytest.fixture
def home(_private_environment: Path) -> Path:
    install(_private_environment)
    return _private_environment


def targets(**named: str) -> str:
    out = "publish:\n  targets:\n"
    for name, body in named.items():
        out += f"    {name}:\n" + "".join(f"      {line}\n" for line in body.split("\n"))
    return out


COMMAND = "type: command\nargv: [/usr/bin/true]"


def publish_reason(capsys: pytest.CaptureFixture[str], gw: ValidateGateway) -> Any:
    run = run_validate(capsys, gw)
    validate_schema(run.doc, SCHEMA)
    return check_of(run.doc, "publish")["reason"], run


def test_nothing_configured_is_ok(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path
) -> None:
    reason, run = publish_reason(capsys, gw)
    assert reason is None and run.code == 0


def test_a_safe_command_target_is_ok_and_is_never_started(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path
) -> None:
    write_config(home, targets(chat=COMMAND))
    reason, run = publish_reason(capsys, gw)
    assert reason is None and run.code == 0
    assert all("/usr/bin/true" not in words for words in gw.runs)


def test_a_missing_or_writable_program_is_target_unsafe_with_exit_12(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path, tmp_path: Path
) -> None:
    write_config(home, targets(chat="type: command\nargv: [/usr/bin/no-such-program-x]"))
    reason, run = publish_reason(capsys, gw)
    assert reason == "target_unsafe" and run.code == 12 and run.doc["ok"] is False
    program = tmp_path / "post"
    program.write_text("#!/bin/sh\n", encoding="utf-8")
    program.chmod(0o755)  # below the sticky, world-writable /tmp
    write_config(home, targets(chat=f"type: command\nargv: [{program}]"))
    assert publish_reason(capsys, gw)[0] == "target_unsafe"
    assert all(str(program) not in words for words in gw.runs)


def test_one_unsafe_target_fails_the_check_whatever_the_others_are(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path
) -> None:
    write_config(
        home,
        targets(good=COMMAND, bad="type: command\nargv: [/usr/bin/no-such-program-x]"),
    )
    assert publish_reason(capsys, gw)[0] == "target_unsafe"


def file_target(directory: Path) -> str:
    return targets(notes=f"type: file\ndirectory: {directory}")


def test_a_safe_directory_is_ok_and_the_probe_leaves_nothing_behind(
    capsys: pytest.CaptureFixture[str], home: Path, tmp_path: Path
) -> None:
    notes = tmp_path / "notes"
    notes.mkdir(mode=0o700)
    write_config(home, file_target(notes))
    gateway = Lenient()
    run = run_validate(capsys, gateway)
    validate_schema(run.doc, SCHEMA)
    assert check_of(run.doc, "publish")["reason"] is None and run.code == 0
    assert list(notes.iterdir()) == []


def test_a_directory_the_real_checks_refuse_is_target_unsafe_and_untouched(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path, tmp_path: Path
) -> None:
    notes = tmp_path / "notes"
    notes.mkdir(mode=0o700)
    write_config(home, file_target(notes))  # /tmp is sticky and world writable
    reason, _run = publish_reason(capsys, gw)
    assert reason == "target_unsafe"
    assert list(notes.iterdir()) == []


@pytest.mark.parametrize("code", [errno.EPERM, errno.ENOTSUP, errno.ENOSYS, errno.EXDEV])
def test_a_file_system_that_refuses_links_is_link_unsupported(
    capsys: pytest.CaptureFixture[str], home: Path, tmp_path: Path, code: int
) -> None:
    notes = tmp_path / "notes"
    notes.mkdir(mode=0o700)
    write_config(home, file_target(notes))

    class NoLinks(Masked):
        def link(self, src: bytes, dst: bytes) -> None:
            raise OSError(code, os.strerror(code))

        def open_dir(self, name: bytes) -> Any:
            return NoLinks(self._inner.open_dir(name))

    class Refusing(ValidateGateway):
        def open_root(self, path: str | bytes) -> DirHandle:
            return NoLinks(super().open_root(path))  # type: ignore[return-value]

    run = run_validate(capsys, Refusing())
    validate_schema(run.doc, SCHEMA)
    assert check_of(run.doc, "publish")["reason"] == "link_unsupported" and run.code == 12
    assert list(notes.iterdir()) == []  # the temporary file was removed


def test_an_invalid_config_fails_the_check_as_config_invalid(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path
) -> None:
    write_config(home, "publish: [not a mapping\n")
    run = run_validate(capsys, gw)
    assert run.code == 2 and reasons(run.doc)["publish"] == "config_invalid"


def test_an_unsafe_config_checks_no_target(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path
) -> None:
    write_config(home, targets(chat=COMMAND), mode=0o666)
    reason, run = publish_reason(capsys, gw)
    assert reason == "config_unsafe" and run.code == 12
    # with nothing configured there is nothing to refuse
    write_config(home, "", mode=0o666)
    assert publish_reason(capsys, gw)[0] is None


def test_the_check_is_in_the_list_after_claude_session(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path
) -> None:
    run = run_validate(capsys, gw)
    names = [c["name"] for c in run.doc["checks"]]
    assert names.index("publish") == names.index("claude_session") + 1


def test_the_check_runs_nothing_without_probe_and_with_it_only_the_probes(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path
) -> None:
    write_config(home, targets(chat=COMMAND))
    run_validate(capsys, gw)
    assert gw.runs == [["claude-session", "--version"]]


# --- the warning ---------------------------------------------------------------------------------


def publication(home: Path, **given: Any) -> None:
    values: dict[str, Any] = {
        "id": "pb-aaaaaaaa",
        "retro_id": "ra-abcdefgh",
        "retro_key": "9f" * 32,
        "digest_sha256": "51" * 32,
        "target": "chat",
        "target_type": "command",
        "state": "unknown",
        "reason": "command_failed",
        "payload_sha256": "ab" * 32,
        "payload_bytes": 100,
        "payload_format": 1,
        "target_sha256": "cd" * 32,
        "include": '["summary"]',
        "actor": "human:me",
        "confirmed": "prompt",
        "day": "2026-01-01",
        "created_at": 1_000,
        "finished_at": 2_000,
        "send_started_at": 1_500,
    }
    values.update(given)
    conn = connect(home)
    conn.execute(
        f"INSERT INTO retro_publications ({', '.join(values)}) "
        f"VALUES ({', '.join('?' for _ in values)})",
        tuple(values.values()),
    )
    conn.commit()
    conn.close()


def warnings(capsys: pytest.CaptureFixture[str], gw: ValidateGateway) -> list[str]:
    run = run_validate(capsys, gw)
    validate_schema(run.doc, SCHEMA)
    return list(run.doc["warnings"])


def test_an_unknown_row_warns(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path
) -> None:
    make_store(home)
    assert "publish_unknown" not in warnings(capsys, gw)
    publication(home)
    assert "publish_unknown" in warnings(capsys, gw)


def test_an_unknown_row_older_than_a_published_row_of_its_pair_does_not_warn(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path
) -> None:
    make_store(home)
    publication(home)
    publication(home, id="pb-bbbbbbbb", state="published", reason=None, created_at=3_000)
    assert "publish_unknown" not in warnings(capsys, gw)
    publication(home, id="pb-cccccccc", target="other")  # another pair: still unknown
    assert "publish_unknown" in warnings(capsys, gw)


def test_failed_canceled_and_published_rows_do_not_warn(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path
) -> None:
    make_store(home)
    publication(home, state="failed", reason="not_sent")
    publication(home, id="pb-bbbbbbbb", state="canceled", reason="hook_vetoed")
    publication(home, id="pb-cccccccc", state="published", reason=None)
    assert "publish_unknown" not in warnings(capsys, gw)


def sending(home: Path, gw: ValidateGateway, *, live: bool) -> None:
    pid = os.getpid()
    start = gw.process_start(pid) if live else "not-this-process"
    expires = int(gw.now().timestamp() * 1000) + (120_000 if live else -1)
    publication(
        home,
        state="sending",
        reason=None,
        finished_at=None,
        lease_pid=pid,
        lease_start=start,
        lease_expires_at=expires,
    )


def test_a_dead_sending_row_warns_and_a_live_one_does_not(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path
) -> None:
    make_store(home)
    sending(home, gw, live=True)
    assert "publish_unknown" not in warnings(capsys, gw)
    conn = connect(home)
    conn.execute("DELETE FROM retro_publications")
    conn.commit()
    conn.close()
    sending(home, gw, live=False)
    assert "publish_unknown" in warnings(capsys, gw)


def test_a_dead_row_that_a_run_resolved_is_a_final_row_for_the_rule(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path
) -> None:
    """``retro publish`` resolves a dead ``sending`` row to a final state (the lease columns are
    cleared): ``canceled`` and a newer ``published`` row do not warn, an ``unknown`` one does until
    a newer ``published`` row of its pair exists."""
    make_store(home)
    sending(home, gw, live=False)
    assert "publish_unknown" in warnings(capsys, gw)
    clear = (
        "UPDATE retro_publications SET state = ?, reason = ?, finished_at = 2000, "
        "lease_pid = NULL, lease_start = NULL, lease_expires_at = NULL"
    )
    for state, reason, warns in (
        ("canceled", "runner_lost", False),
        ("unknown", "runner_lost", True),
    ):
        conn = connect(home)
        conn.execute(clear, (state, reason))
        conn.commit()
        conn.close()
        assert ("publish_unknown" in warnings(capsys, gw)) is warns
    publication(home, id="pb-bbbbbbbb", state="published", reason=None, created_at=5_000)
    assert "publish_unknown" not in warnings(capsys, gw)


def test_a_store_without_the_publication_table_has_no_warning(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path
) -> None:
    make_store(home)
    conn = connect(home)
    conn.execute("DROP TABLE retro_publications")
    conn.commit()
    conn.close()
    run = run_validate(capsys, gw)
    assert "publish_unknown" not in run.doc["warnings"] and run.code == 0


def test_validate_changes_nothing_with_a_publish_target(
    capsys: pytest.CaptureFixture[str], gw: ValidateGateway, home: Path
) -> None:
    make_store(home)
    publication(home)
    write_config(home, targets(chat=COMMAND))
    run_validate(capsys, gw)  # a first read may create the wal-index of a live store
    before = snapshot(home / ".local" / "state", home / ".config")
    run_validate(capsys, gw)
    assert snapshot(home / ".local" / "state", home / ".config") == before
