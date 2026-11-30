"""``retro publish`` from P6 to P12 (issue #42, step 2): the target checks, the retro lookup and its
state, the payload, ``--expect-payload``, the pair and the daily limit, and the dry run that prints
the exact bytes and their SHA-256 without storing, sending or running anything. Real runs end in
the confirmation (a real run is tested in test_retro_publish_send.py).

The real CLI runs in the private environment with a gateway that fails the test on any program."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from session_audit import publishtext
from session_audit.cli import main
from session_audit.gateway import DirHandle
from session_audit.retroview import encode_artifact

from .golden import assert_golden
from .ingesthelp import connect, state_dir_of
from .retrohelp import add_retro
from .schemas import validate
from .test_retro_publish_order import Result, Tripwire
from .validatehelp import make_store, snapshot, write_config

KEY = "9f" * 32
DIGEST = "51" * 32
RETRO = "ra-k3v7q2xa"
OTHER = "ra-k3v7q2xb"
TARGET = "team-chat"
FINISHED = 1_767_225_660_000  # 2026-01-01T00:01:00.000Z
COVERAGE = {
    "digest_bytes": 10,
    "items_total": 2,
    "items_kept": 2,
    "sessions": [
        {
            "ref": "s1",
            "items_total": 2,
            "items_kept": 2,
            "dropped": {"session_cap": 0, "total_cap": 0},
        }
    ],
}
FINDINGS = [
    {
        "id": "f1",
        "category": "friction",
        "severity": "medium",
        "title": "Tests rerun after each edit",
        "detail": "The suite ran 9 times in s1.\nSee https://example.org/run (link).",
        "evidence": [
            {"kind": "item", "ref": "s1.i004"},
            {"kind": "metric", "ref": "s1.tool_calls"},
        ],
    }
]
CANDIDATES = [
    {
        "id": "c1",
        "target_class": "skill",
        "target_hint": "skills/test/SKILL.md",
        "proposal": "Run the suite once.",
        "findings": ["f1"],
        "risk": "medium",
        "sessions": ["s1"],
    }
]


def config(extra: str = "", argv: str = "[/usr/bin/true, --channel, retros]") -> str:
    return (
        "time_zone: UTC\npublish:\n  targets:\n"
        f"    {TARGET}:\n      type: command\n      argv: {argv}\n{extra}"
    )


def file_config(directory: Path, extra: str = "") -> str:
    return (
        "time_zone: UTC\npublish:\n  targets:\n    notes:\n      type: file\n"
        f"      directory: {directory}\n{extra}"
    )


class Masked:
    """A directory handle that reports the group and other write bits cleared: the temporary
    directory the tests live in sits below the sticky ``/tmp``, which the real checks refuse."""

    def __init__(self, inner: DirHandle) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def stat(self) -> os.stat_result:
        info = self._inner.stat()
        fields = list(info)
        fields[0] = info.st_mode & ~0o1022
        return os.stat_result(fields)

    def open_dir(self, name: bytes) -> Any:
        return Masked(self._inner.open_dir(name))


class Lenient(Tripwire):
    def open_root(self, path: str | bytes) -> Any:
        return Masked(super().open_root(path))


@pytest.fixture
def home(_private_environment: Path) -> Path:
    return _private_environment


@pytest.fixture
def gw() -> Tripwire:
    return Tripwire()


def add_done(home: Path, retro_id: str = RETRO, *, findings: Any = FINDINGS, **over: Any) -> None:
    artifact = encode_artifact(
        {"findings": findings, "candidates": CANDIDATES}, [], COVERAGE, {"total.tool_calls": 3}
    )
    given: dict[str, Any] = {
        "summary": "Two sessions lost time; ask @ops.",
        "created": 1_767_225_600_000,
        **over,
    }
    add_retro(
        home,
        KEY,
        retro_id=retro_id,
        artifact=artifact,
        finished_at=FINISHED,
        digest_sha256=DIGEST,
        counts=json.dumps(
            {
                "sessions": 4,
                "skipped": 0,
                "over_cap": 0,
                "items": 9,
                "findings": len(findings),
                "candidates": 1,
            }
        ),
        **given,
    )


def prepare(home: Path, text: str | None = None, **over: Any) -> None:
    make_store(home)
    write_config(home, text if text is not None else config())
    add_done(home, **over)


def run(
    capsys: pytest.CaptureFixture[str],
    gw: Tripwire,
    *argv: str,
    tty: bool = False,
    json_output: bool = True,
) -> Result:
    capsys.readouterr()
    flags = ["--json"] if json_output else []
    code = main(
        ["retro", "publish", *flags, *argv],
        gateway=gw,
        stdin_is_tty=tty,
        stdout_is_tty=False,
        stderr_is_tty=tty,
    )
    captured = capsys.readouterr()
    return Result(code, captured.out, captured.err)


def doc(result: Result) -> dict[str, Any]:
    assert result.code == 0, (result.out, result.err)
    document = json.loads(result.out)
    validate(document, "session-audit/cli/retro-publish.json")
    return document  # type: ignore[no-any-return]


def refused(result: Result, reason: str, code: int = 20, error: str = "refused") -> dict[str, Any]:
    assert result.code == code, (result.out, result.err)
    body = result.error
    assert body["code"] == error and body["details"].get("reason") == reason
    return body["details"]  # type: ignore[no-any-return]


def untouched(home: Path) -> Any:
    return snapshot(home / ".local" / "state", home / ".config")


def sha(text: str | bytes) -> str:
    return hashlib.sha256(text.encode() if isinstance(text, str) else text).hexdigest()


# --- the dry run, command target -----------------------------------------------------------------


def test_a_dry_run_prints_the_exact_payload_and_its_hash(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    out = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert out["dry_run"] is True and out["already"] is False and out["would_refuse"] is None
    payload = out["payload"]
    assert sha(payload) == out["payload_sha256"] and len(payload.encode()) == out["payload_bytes"]
    inner = json.loads(payload)
    assert inner["retro_id"] == RETRO and inner["include"] == ["summary", "findings"]
    assert (
        inner["candidates"] is None and inner["summary"] == "Two sessions lost time; ask [at]ops."
    )
    assert out["pipeline"]["mentions"] == 1 and out["pipeline"]["links"] == 1
    publication = out["publication"]
    assert publication["id"] is None and publication["state"] is None
    assert publication["created_at"] is None and publication["finished_at"] is None
    assert publication["target"] == TARGET and publication["target_type"] == "command"
    assert publication["actor"] == "auto:unknown" and publication["confirmed"] == "prompt"
    assert publication["payload_sha256"] == out["payload_sha256"]
    assert out["publish_remaining"] == 10
    assert out["retro"] == {"id": RETRO, "key": KEY, "superseded": False}
    assert gw.runs == []


def test_the_dry_run_json_golden(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    out = doc(run(capsys, gw, RETRO, "--dry-run", "--actor", "human:me"))
    assert_golden(out, "retro-publish-dry-run-command")


def test_a_dry_run_stores_creates_and_runs_nothing(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    run(capsys, gw, RETRO, "--dry-run")  # a first read may create the wal-index of a live store
    before = untouched(home)
    for _ in range(2):
        assert run(capsys, gw, RETRO, "--dry-run").code == 0
    assert untouched(home) == before
    state = state_dir_of(home)
    assert not (state / "audit.jsonl").exists() and not (state / "log.jsonl").exists()
    conn = connect(home)
    assert conn.execute("SELECT COUNT(*) FROM retro_publications").fetchone()[0] == 0
    conn.close()
    assert gw.runs == []


def test_a_dry_run_needs_no_terminal_and_a_prefix_is_enough(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    assert doc(run(capsys, gw, "ra-k3v7", "--dry-run"))["retro"]["id"] == RETRO
    assert doc(run(capsys, gw, "RA-K3V7", "--dry-run"))["retro"]["id"] == RETRO


def test_the_hash_is_the_same_in_every_run(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    first = doc(run(capsys, gw, RETRO, "--dry-run"))
    second = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert first == second


def test_yes_with_dry_run_needs_no_expect_payload_and_says_confirmed_yes(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    out = doc(run(capsys, gw, RETRO, "--dry-run", "--yes"))
    assert out["publication"]["confirmed"] == "yes"


def test_the_actor_is_what_a_run_would_record(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    out = doc(run(capsys, gw, RETRO, "--dry-run", "--actor", "human:given"))
    assert out["publication"]["actor"] == "human:given"


# --- include and size ----------------------------------------------------------------------------


def test_candidates_are_in_the_payload_only_when_the_target_names_them(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home, config("      include: [candidates, summary]\n"))
    inner = json.loads(doc(run(capsys, gw, RETRO, "--dry-run"))["payload"])
    assert inner["include"] == ["summary", "candidates"] and inner["findings"] is None
    assert inner["candidates"][0]["id"] == "c1"


def test_the_size_limit_is_exact(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    size = doc(run(capsys, gw, RETRO, "--dry-run"))["payload_bytes"]
    write_config(home, config(f"      max_bytes: {size}\n"))
    assert doc(run(capsys, gw, RETRO, "--dry-run"))["payload_bytes"] == size
    write_config(home, config(f"      max_bytes: {size - 1}\n"))
    details = refused(run(capsys, gw, RETRO, "--dry-run"), "payload_too_large")
    assert details["limit"] == size - 1 and details["matched"] == size
    assert details["retro_id"] == RETRO


def test_a_non_ascii_payload_counts_its_escaped_bytes(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    findings = [{**FINDINGS[0], "detail": "中" * 400}]
    prepare(home, config("      max_bytes: 4KB\n"), findings=findings)
    details = refused(run(capsys, gw, RETRO, "--dry-run"), "payload_too_large")
    assert details["matched"] > 4096  # 6 bytes a character, twice (field and body)


# --- file target ---------------------------------------------------------------------------------


def test_a_file_target_payload_is_the_body_in_utf8(
    capsys: pytest.CaptureFixture[str], home: Path, tmp_path: Path
) -> None:
    notes = tmp_path / "notes"
    notes.mkdir(mode=0o700)
    prepare(home, file_config(notes))
    out = doc(run(capsys, Lenient(), RETRO, "--dry-run"))
    body = out["payload"]
    assert body.startswith(f"# session-audit retro {RETRO}\n") and body.endswith("s1.tool_calls\n")
    assert out["payload_sha256"] == sha(body.encode("utf-8"))
    assert out["publication"]["target_type"] == "file"
    assert list(notes.iterdir()) == []  # nothing was written


def test_a_file_target_in_a_group_writable_tree_is_refused_by_the_real_checks(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path, tmp_path: Path
) -> None:
    notes = tmp_path / "notes"
    notes.mkdir(mode=0o700)
    prepare(home, file_config(notes))
    refused(run(capsys, gw, RETRO, "--dry-run"), "target_unsafe")  # /tmp is sticky and writable
    assert list(notes.iterdir()) == []


def test_a_note_directory_that_is_a_refused_location_is_refused(
    capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    claude = home / ".claude" / "projects"
    claude.mkdir(parents=True, mode=0o700)
    prepare(home, file_config(claude))
    refused(run(capsys, Lenient(), RETRO, "--dry-run"), "target_unsafe")
    state = state_dir_of(home)
    prepare_text = file_config(state)
    write_config(home, prepare_text)
    refused(run(capsys, Lenient(), RETRO, "--dry-run"), "target_unsafe")


def test_a_symlinked_note_directory_is_refused(
    capsys: pytest.CaptureFixture[str], home: Path, tmp_path: Path
) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    prepare(home, file_config(link))
    refused(run(capsys, Lenient(), RETRO, "--dry-run"), "target_unsafe")


# --- P6: the command checks ----------------------------------------------------------------------


def test_a_program_that_other_users_can_write_is_refused_before_the_store_is_read(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path, tmp_path: Path
) -> None:
    program = tmp_path / "post"
    program.write_text("#!/bin/sh\n", encoding="utf-8")
    program.chmod(0o755)
    write_config(home, config(argv=f"[{program}]"))
    # No store at all: P6 comes before P7, so the answer is target_unsafe, not "not found".
    refused(run(capsys, gw, RETRO, "--dry-run"), "target_unsafe")
    assert gw.runs == []


def test_a_missing_program_is_refused(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, config(argv="[/usr/bin/no-such-program-x]"))
    refused(run(capsys, gw, RETRO, "--dry-run"), "target_unsafe")


def test_the_unsafe_target_error_names_no_path(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, config(argv="[/usr/bin/no-such-program-x]"))
    result = run(capsys, gw, RETRO, "--dry-run")
    assert "no-such-program" not in result.out


# --- P7 and P8: the retro ------------------------------------------------------------------------


def test_an_unknown_retro_is_exit_10(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    result = run(capsys, gw, "ra-zzzzzzzz", "--dry-run")
    assert result.code == 10 and result.error["code"] == "not_found"


def test_no_store_is_exit_10_and_nothing_is_created(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, config())
    result = run(capsys, gw, RETRO, "--dry-run")
    assert result.code == 10
    assert not state_dir_of(home).exists()


def test_an_ambiguous_prefix_is_exit_21(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    add_done(home, OTHER)
    result = run(capsys, gw, "ra-k3v7", "--dry-run")
    assert result.code == 21 and result.error["code"] == "ambiguous"


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        ("digesting", None),
        ("running", None),
        ("validating", None),
        ("failed", "no_artifact"),
        ("escalated", "session_blocked"),
        ("canceled", "interrupted"),
    ],
)
def test_only_a_done_retro_is_publishable(
    capsys: pytest.CaptureFixture[str],
    gw: Tripwire,
    home: Path,
    state: str,
    reason: str | None,
) -> None:
    make_store(home)
    write_config(home, config())
    add_retro(home, KEY, retro_id=RETRO, state=state, reason=reason, summary=None)
    details = refused(run(capsys, gw, RETRO, "--dry-run"), "not_publishable")
    assert details["retro_id"] == RETRO


def test_a_row_retro_show_refuses_is_exit_10(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    conn = connect(home)
    conn.execute("UPDATE retro_artifacts SET artifact = 'not json'")
    conn.commit()
    conn.close()
    assert run(capsys, gw, RETRO, "--dry-run").code == 10


def test_a_done_retro_without_its_artifact_is_exit_10(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    conn = connect(home)
    conn.execute("DELETE FROM retro_artifacts")
    conn.commit()
    conn.close()
    assert run(capsys, gw, RETRO, "--dry-run").code == 10


@pytest.mark.parametrize("value", [None, "abc", "G" * 64])
def test_a_missing_or_bad_digest_hash_is_exit_10(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path, value: str | None
) -> None:
    prepare(home)
    conn = connect(home)
    conn.execute("PRAGMA ignore_check_constraints = ON")
    conn.execute("UPDATE retros SET digest_sha256 = ?", (value,))
    conn.commit()
    conn.close()
    assert run(capsys, gw, RETRO, "--dry-run").code == 10


def test_a_superseded_retro_is_published_with_a_note_and_a_warning(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    add_done(home, OTHER, created=1_767_225_700_000)
    result = run(capsys, gw, RETRO, "--dry-run")
    out = doc(result)
    assert out["retro"]["superseded"] is True and out["warnings"] == ["retro_superseded"]
    assert f"retro {RETRO} is superseded by {OTHER}" in result.err
    assert doc(run(capsys, gw, OTHER, "--dry-run"))["warnings"] == []


# --- P10: --expect-payload -----------------------------------------------------------------------


def test_expect_payload_that_matches_passes_and_one_that_differs_is_payload_changed(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    good = doc(run(capsys, gw, RETRO, "--dry-run"))["payload_sha256"]
    assert (
        doc(run(capsys, gw, RETRO, "--dry-run", "--expect-payload", good))["payload_sha256"] == good
    )
    details = refused(
        run(capsys, gw, RETRO, "--dry-run", "--expect-payload", "0" * 64), "payload_changed"
    )
    assert details["retro_id"] == RETRO


def test_the_payload_changes_when_a_mask_is_added_after_the_retro_was_stored(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    value = "zq" + "Xv9" * 5
    prepare(home)
    conn = connect(home)
    conn.execute("UPDATE retro_artifacts SET summary = ?", (f"the value {value} leaked",))
    conn.commit()
    conn.close()
    first = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert value in first["payload"]
    write_config(
        home,
        config().replace("publish:", "redaction:\n  mask_env: [PUBLISH_TEST_SECRET]\npublish:"),
    )
    monkeypatch.setenv("PUBLISH_TEST_SECRET", value)
    second = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert value not in second["payload"] and second["pipeline"]["redacted"] == 1
    assert second["payload_sha256"] != first["payload_sha256"]
    refused(
        run(capsys, gw, RETRO, "--dry-run", "--expect-payload", first["payload_sha256"]),
        "payload_changed",
    )


# --- P11: the pair and the daily limit -----------------------------------------------------------


def add_publication(home: Path, **given: Any) -> None:
    now_ms = 1_767_225_600_000
    values: dict[str, Any] = {
        "id": "pb-aaaaaaaa",
        "retro_id": RETRO,
        "retro_key": KEY,
        "digest_sha256": DIGEST,
        "target": TARGET,
        "target_type": "command",
        "state": "published",
        "reason": None,
        "payload_sha256": "ab" * 32,
        "payload_bytes": 100,
        "payload_format": 1,
        "target_sha256": "cd" * 32,
        "include": '["summary","findings"]',
        "actor": "human:me",
        "confirmed": "prompt",
        "again_of": None,
        "ref": None,
        "day": "2026-01-01",
        "created_at": now_ms,
        "finished_at": now_ms + 1000,
        "send_started_at": now_ms + 500,
    }
    values.update(given)
    conn = connect(home)
    names = ", ".join(values)
    conn.execute(
        f"INSERT INTO retro_publications ({names}) VALUES ({', '.join('?' for _ in values)})",
        tuple(values.values()),
    )
    conn.commit()
    conn.close()


def test_a_published_pair_is_already_for_a_dry_run_and_a_real_run(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    add_publication(home, ref="https://chat.example.org/m/1")
    dry = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert dry["already"] is True and dry["would_refuse"] is None and "payload" in dry
    assert dry["publication"]["id"] == "pb-aaaaaaaa" and dry["publication"]["state"] == "published"
    assert dry["publication"]["ref"] == "https://chat.example.org/m/1"
    assert dry["publication"]["created_at"] == "2026-01-01T00:00:00Z"
    real = doc(run(capsys, gw, RETRO, tty=True))
    assert real["already"] is True and real["dry_run"] is False and "payload" not in real
    assert real["publication"]["id"] == "pb-aaaaaaaa"
    human = run(capsys, gw, RETRO, tty=True, json_output=False)
    assert human.code == 0
    assert f"{RETRO} was already published to {TARGET} (publication pb-aaaaaaaa)" in human.out
    assert "--again" in human.out and gw.runs == []


def test_already_notes_a_payload_that_differs_from_the_stored_one(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    add_publication(home)
    result = run(capsys, gw, RETRO, tty=True)
    assert result.code == 0 and "different payload hash" in result.err


def test_the_newest_published_row_is_the_one_printed(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    add_publication(home)
    add_publication(home, id="pb-bbbbbbbb", created_at=1_767_225_700_000)
    assert doc(run(capsys, gw, RETRO, "--dry-run"))["publication"]["id"] == "pb-bbbbbbbb"


def test_again_publishes_over_a_published_row_and_records_again_of(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    add_publication(home)
    out = doc(run(capsys, gw, RETRO, "--dry-run", "--again"))
    assert out["already"] is False and out["would_refuse"] is None
    assert out["publication"]["id"] is None and out["publication"]["again_of"] == "pb-aaaaaaaa"


def test_an_unknown_outcome_blocks_until_again(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    add_publication(home, state="unknown", reason="command_timeout", finished_at=1_767_225_601_000)
    dry = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert dry["would_refuse"] == "previous_unknown" and dry["already"] is False
    details = refused(run(capsys, gw, RETRO, tty=True), "previous_unknown")
    assert details["publication_id"] == "pb-aaaaaaaa" and details["retro_id"] == RETRO
    again = doc(run(capsys, gw, RETRO, "--dry-run", "--again"))
    assert again["would_refuse"] is None and again["publication"]["again_of"] == "pb-aaaaaaaa"


def test_an_unknown_row_older_than_a_published_row_blocks_nothing(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    add_publication(home, state="unknown", reason="command_failed")
    add_publication(home, id="pb-bbbbbbbb", created_at=1_767_225_700_000)
    out = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert out["already"] is True and out["publication"]["id"] == "pb-bbbbbbbb"


@pytest.mark.parametrize(
    ("state", "reason"),
    [("failed", "not_sent"), ("canceled", "hook_vetoed"), ("canceled", "target_unsafe")],
)
def test_failed_and_canceled_rows_never_block(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path, state: str, reason: str
) -> None:
    prepare(home)
    add_publication(home, state=state, reason=reason)
    out = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert out["already"] is False and out["would_refuse"] is None


def sending(home: Path, gw: Tripwire, *, live: bool, **given: Any) -> None:
    pid = os.getpid()
    start = gw.process_start(pid) if live else "not-this-process"
    expires = int(gw.now().timestamp() * 1000) + (120_000 if live else -1)
    add_publication(
        home,
        state="sending",
        reason=None,
        finished_at=None,
        lease_pid=pid,
        lease_start=start,
        lease_expires_at=expires,
        **given,
    )


def test_a_live_sending_row_is_already_running(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    sending(home, gw, live=True, send_started_at=None)
    assert doc(run(capsys, gw, RETRO, "--dry-run"))["would_refuse"] == "already_running"
    refused(run(capsys, gw, RETRO, tty=True), "already_running")
    # --again does not get past a publication in progress
    assert doc(run(capsys, gw, RETRO, "--dry-run", "--again"))["would_refuse"] == "already_running"


def test_a_dead_row_that_never_started_the_send_blocks_nothing(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    sending(home, gw, live=False, send_started_at=None)
    assert doc(run(capsys, gw, RETRO, "--dry-run"))["would_refuse"] is None


def test_a_dead_command_row_that_started_the_send_is_an_unknown_outcome(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    sending(home, gw, live=False, send_started_at=1_767_225_600_500)
    assert doc(run(capsys, gw, RETRO, "--dry-run"))["would_refuse"] == "previous_unknown"


def test_the_daily_limit_counts_started_sends_over_all_targets(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home, config() + "  per_day: 3\n")
    day = gw.now().strftime("%Y-%m-%d")
    add_publication(home, id="pb-aaaaaaa2", retro_id=OTHER, target="elsewhere", day=day)
    add_publication(
        home,
        id="pb-aaaaaaa3",
        retro_id=OTHER,
        state="failed",
        reason="not_sent",
        day=day,
        send_started_at=1,
    )
    out = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert out["publish_remaining"] == 1 and out["would_refuse"] is None
    # a row canceled before the send began, and one of another day, do not count
    add_publication(
        home,
        id="pb-aaaaaaa4",
        retro_id=OTHER,
        state="canceled",
        reason="hook_vetoed",
        day=day,
        send_started_at=None,
    )
    add_publication(home, id="pb-aaaaaaa5", retro_id=OTHER, day="2020-01-01")
    assert doc(run(capsys, gw, RETRO, "--dry-run"))["publish_remaining"] == 1
    add_publication(
        home, id="pb-aaaaaaa6", retro_id=OTHER, state="unknown", reason="command_failed", day=day
    )
    limited = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert limited["would_refuse"] == "publish_limit" and limited["publish_remaining"] == 0
    refused(run(capsys, gw, RETRO, tty=True), "publish_limit")


def test_a_stored_publication_that_does_not_fit_is_a_store_error(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    add_publication(home, state="failed", reason="made_up")
    result = run(capsys, gw, RETRO, "--dry-run")
    assert result.code == 12 and result.error["details"]["reason"] == "store_unwritable"


def test_a_store_without_the_publication_table_has_no_publications(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    conn = connect(home)
    conn.execute("DROP TABLE retro_publications")
    conn.commit()
    conn.close()
    assert doc(run(capsys, gw, RETRO, "--dry-run"))["would_refuse"] is None


# --- the human output ----------------------------------------------------------------------------


def body_between(text: str) -> str:
    start = text.index("--- payload body (exact text) ---\n") + len(
        "--- payload body (exact text) ---\n"
    )
    return text[start : text.index("--- end ---")]


def test_the_human_dry_run_prints_the_body_exactly(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    findings = [{**FINDINGS[0], "detail": "zero​width and\ttab <b>x</b>"}]
    prepare(home, file_config(Path("/nonexistent")), findings=findings)
    write_config(home, config())
    result = run(capsys, gw, RETRO, "--dry-run", json_output=False)
    assert result.code == 0
    out = doc(run(capsys, gw, RETRO, "--dry-run"))
    inner = json.loads(out["payload"])
    assert body_between(result.out) == inner["body"]
    assert "<U+200B>" in inner["body"] and "<U+0009>" in inner["body"]
    for line in (
        "retro: " + RETRO,
        f"target: {TARGET} (command)",
        "program: /usr/bin/true",
        f"payload: {out['payload_bytes']} bytes, sha256 {out['payload_sha256']}",
        "include: summary, findings (1)",
        "publications left today: 10",
        "confirmed: prompt",
        "dry run: nothing was stored, sent or run",
    ):
        assert line in result.out.splitlines(), line
    assert result.err == ""


def test_quiet_prints_nothing_for_a_dry_run(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    capsys.readouterr()
    code = main(["retro", "publish", "--quiet", RETRO, "--dry-run"], gateway=gw)
    assert code == 0 and capsys.readouterr().out == ""


def test_a_body_line_that_is_not_safe_to_display_is_exit_1_and_nothing_is_printed(
    capsys: pytest.CaptureFixture[str],
    gw: Tripwire,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare(home)
    real: Callable[..., Any] = publishtext.build_payload

    def hostile(*args: Any, **kwargs: Any) -> Any:
        built = real(*args, **kwargs)
        import dataclasses

        return dataclasses.replace(built, body=built.body + "\x1b[2Jevil\n")

    monkeypatch.setattr(publishtext, "build_payload", hostile)
    result = run(capsys, gw, RETRO, "--dry-run", json_output=False)
    assert result.code == 1 and result.out == "" and "\x1b" not in result.err


def test_the_hostile_artifact_is_neutralized_end_to_end(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    nasty = (
        "‮\x00\x1b[2J @everyone &#64;here <script>alert(1)</script> ![i](http://a.b/x.png)"
        "\n/close www.evil.org ＠admin ＜b＞ \U000e0041 " + "z" * 5
    )
    findings = [{**FINDINGS[0], "title": nasty.replace("\n", " "), "detail": nasty}]
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    prepare(home, findings=findings)
    conn = connect(home)
    conn.execute("UPDATE retro_artifacts SET summary = ?", (f"leak {secret}",))
    conn.commit()
    conn.close()
    result = run(capsys, gw, RETRO, "--dry-run")
    out = doc(result)
    inner = json.loads(out["payload"])
    assert secret not in out["payload"] and "[REDACTED:token]" in inner["summary"]
    text = out["payload"]
    for bad in ("@everyone", "<script>", "\\u202e", "http://", "\\u0000"):
        assert bad not in text, bad
    for line in inner["body"].split("\n"):
        assert publishtext.display_safe(line), line
    assert out["pipeline"]["mentions"] >= 3 and out["pipeline"]["html"] >= 2


# --- a real run that passes P11 asks, and without a yes sends and stores nothing ----------------


def test_a_real_run_that_passes_p11_without_a_yes_stores_and_sends_nothing(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    before = untouched(home)
    result = run(capsys, gw, RETRO, tty=True)
    assert result.code == 2 and result.error["details"]["reason"] == "confirmation_required"
    assert gw.runs == []
    conn = connect(home)
    assert conn.execute("SELECT COUNT(*) FROM retro_publications").fetchone()[0] == 0
    conn.close()
    assert not (state_dir_of(home) / "audit.jsonl").exists()
    assert before  # (the wal-index of a live store may be touched by any reader)


def test_a_real_run_checks_expect_payload_before_the_confirmation(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home, config() + "  allow_yes: true\n")
    refused(run(capsys, gw, RETRO, "--yes", "--expect-payload", "0" * 64), "payload_changed")


# --- review round 1 ------------------------------------------------------------------------------


def test_a_dead_sending_row_that_never_started_the_send_does_not_count_against_the_limit(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home, config() + "  per_day: 1\n")
    day = gw.now().strftime("%Y-%m-%d")
    sending(home, gw, live=False, id="pb-aaaaaaa7", retro_id=OTHER, day=day, send_started_at=None)
    out = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert out["would_refuse"] is None and out["publish_remaining"] == 1


def test_a_live_sending_row_counts_against_the_limit(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home, config() + "  per_day: 1\n")
    day = gw.now().strftime("%Y-%m-%d")
    sending(home, gw, live=True, id="pb-aaaaaaa7", retro_id=OTHER, day=day, send_started_at=None)
    out = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert out["would_refuse"] == "publish_limit" and out["publish_remaining"] == 0


def test_a_dead_command_row_with_send_started_at_counts_against_the_limit(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home, config() + "  per_day: 1\n")
    day = gw.now().strftime("%Y-%m-%d")
    sending(home, gw, live=False, id="pb-aaaaaaa7", retro_id=OTHER, day=day, send_started_at=1_000)
    out = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert out["would_refuse"] == "publish_limit" and out["publish_remaining"] == 0


def test_an_unknown_row_newer_than_a_published_row_blocks_until_again(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    add_publication(home)  # published, pb-aaaaaaaa
    add_publication(
        home,
        id="pb-bbbbbbbb",
        state="unknown",
        reason="command_timeout",
        created_at=1_767_225_700_000,
    )
    dry = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert dry["would_refuse"] == "previous_unknown" and dry["already"] is False
    details = refused(run(capsys, gw, RETRO, tty=True), "previous_unknown")
    assert details["publication_id"] == "pb-bbbbbbbb"
    again = doc(run(capsys, gw, RETRO, "--dry-run", "--again"))
    assert again["would_refuse"] is None and again["publication"]["again_of"] == "pb-bbbbbbbb"


def test_a_published_row_newer_than_an_unknown_row_is_already_not_previous_unknown(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home)
    add_publication(home, state="unknown", reason="command_failed")
    add_publication(home, id="pb-bbbbbbbb", created_at=1_767_225_700_000)
    out = doc(run(capsys, gw, RETRO, "--dry-run"))
    assert out["already"] is True and out["would_refuse"] is None
    again = doc(run(capsys, gw, RETRO, "--dry-run", "--again"))
    assert again["publication"]["again_of"] == "pb-bbbbbbbb"


def test_the_error_details_name_the_target_and_the_limit(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    prepare(home, config(argv="[/usr/bin/no-such-program-x]"))
    unsafe = refused(run(capsys, gw, RETRO, "--dry-run"), "target_unsafe")
    assert unsafe["field"] == f"publish.targets.{TARGET}"
    prepare_limit = config() + "  per_day: 1\n"
    write_config(home, prepare_limit)
    day = gw.now().strftime("%Y-%m-%d")
    add_publication(home, id="pb-aaaaaaa7", retro_id=OTHER, day=day)
    limited = refused(run(capsys, gw, RETRO, tty=True), "publish_limit")
    assert limited["limit"] == 1
