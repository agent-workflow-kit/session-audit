"""``retro publish``, the foundations of issue #42: its flags, the checks P1 to P5 of the order of
checks (interface, Retro publish) and the exits they give. With the default config the only new
behavior is exit 20 ``publish_disabled``; with a target configured the command still cannot send,
store, run a hook or start a program (the later steps are not implemented yet).

Every test runs the real CLI in the private environment with a gateway that fails the test on any
program: a tripwire for "no command started"."""

from __future__ import annotations

import argparse
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from session_audit.cli import main
from session_audit.command import Context
from session_audit.commands import COMMANDS, retro_publish

from .fake_gateway import FakeGateway
from .ingesthelp import state_dir_of
from .schemas import validate
from .validatehelp import (
    ValidateGateway,
    install,
    make_newer,
    make_store,
    snapshot,
    write_config,
)
from .validatehelp import validate as run_validate

RETRO = "ra-abcdefgh"
HASH = "a" * 64
TARGET = "team-chat"
ONE_TARGET = f"""
publish:
  targets:
    {TARGET}:
      type: command
      argv: [/usr/bin/true, --channel, retros]
"""
TWO_TARGETS = (
    ONE_TARGET
    + """    notes:
      type: file
      directory: /tmp/notes
"""
)


class Tripwire(ValidateGateway):
    """No program may start, no hook may run, nothing may be spawned."""

    def run(self, argv: Any, **kwargs: Any) -> Any:
        # Recorded before it raises: the raise alone ends as exit 1 ``internal``, which is the
        # same as the not-implemented seam, so only the record can prove that nothing ran.
        self.runs.append([str(a) for a in argv])
        raise AssertionError(f"retro publish must not run {list(argv)!r}")


class Result:
    def __init__(self, code: int, out: str, err: str) -> None:
        self.code, self.out, self.err = code, out, err

    @property
    def error(self) -> dict[str, Any]:
        document = json.loads(self.out)
        validate(document, "session-audit/cli/error.json")
        assert set(document) == {"error"}
        return document["error"]  # type: ignore[no-any-return]


@pytest.fixture
def home(_private_environment: Path) -> Path:
    return _private_environment


@pytest.fixture
def gw() -> Tripwire:
    return Tripwire()


def publish(
    capsys: pytest.CaptureFixture[str],
    gw: Tripwire,
    *argv: str,
    stdin: bool = False,
    stderr: bool = False,
    json_output: bool = True,
) -> Result:
    capsys.readouterr()
    flags = ["--json"] if json_output else []
    code = main(
        ["retro", "publish", *flags, *argv],
        gateway=gw,
        stdin_is_tty=stdin,
        stdout_is_tty=False,
        stderr_is_tty=stderr,
    )
    captured = capsys.readouterr()
    return Result(code, captured.out, captured.err)


def expect(
    result: Result,
    code: int,
    *,
    error: str,
    reason: str | None = None,
    field: str | None = None,
) -> None:
    assert result.code == code, (result.out, result.err)
    body = result.error
    assert body["code"] == error
    if reason is not None:
        assert body["details"].get("reason") == reason
    if field is not None:
        assert body["details"].get("field") == field


NOT_IMPLEMENTED = "this command is not implemented yet"


def expect_not_implemented(result: Result, gw: Tripwire) -> None:
    """Past P5, at the seam of the later steps: exit 1 with exactly the not-implemented error
    (not an ``internal`` error from something that raised), and no program was started."""
    assert result.code == 1, (result.out, result.err)
    assert result.error == {"code": "internal", "message": NOT_IMPLEMENTED, "details": {}}
    assert gw.runs == []


def untouched(home: Path) -> dict[str, Any]:
    """The state and config directories, to prove nothing was created or changed."""
    return snapshot(home / ".local" / "state", home / ".config")


# --- the command is registered with its flags ----------------------------------------------------


def test_the_command_is_listed_with_its_flags(
    capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    capsys.readouterr()
    assert main(["retro", "publish", "--help"], stdin_is_tty=False) == 0
    text = capsys.readouterr().out
    for flag in (
        "RETRO_ID",
        "--target",
        "--again",
        "--expect-payload",
        "--decision-id",
        "--dry-run",
        "--yes",
        "--actor",
        "--json",
    ):
        assert flag in text


def test_the_command_accepts_an_actor_and_refuses_an_unsafe_config() -> None:
    command = next(c for c in COMMANDS if c.path == ("retro", "publish"))
    assert command.accepts_actor and command.refuses_unsafe_config and command.requires_config


def test_the_actor_is_checked_and_defaults_like_other_commands(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    expect(publish(capsys, gw, RETRO, "--actor", "nobody"), 2, error="usage", field="--actor")
    seen: list[Context] = []
    original = retro_publish.run

    def spy(ctx: Context, args: Any) -> int:
        seen.append(ctx)
        return original(ctx, args)

    stubbed = (dataclasses.replace(retro_publish.COMMANDS[0], run=spy),)
    code = main(["retro", "publish", RETRO], commands=stubbed, gateway=gw, stdin_is_tty=False)
    assert code == 20 and seen[0].actor == "auto:unknown"
    seen.clear()
    main(
        ["retro", "publish", RETRO, "--actor", "human:given"],
        commands=stubbed,
        gateway=gw,
        stdin_is_tty=True,
    )
    assert seen[0].actor == "human:given"


# --- P1: the flags -------------------------------------------------------------------------------


def test_p1_the_retro_id_is_required(capsys: pytest.CaptureFixture[str], gw: Tripwire) -> None:
    result = publish(capsys, gw)
    expect(result, 2, error="usage")


@pytest.mark.parametrize(
    "bad", ["", "ra-abc", "abcd", "ra-abcd1", "ra-abcdefghi", "ra-abcd\n", "cs-abcdefgh", "é"]
)
def test_p1_a_bad_retro_id_is_refused(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, bad: str
) -> None:
    expect(publish(capsys, gw, bad), 2, error="usage", field="RETRO_ID")


@pytest.mark.parametrize("good", ["ra-abcd", "RA-ABCD", "ra-abcdefgh"])
def test_p1_a_retro_id_prefix_passes(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, good: str
) -> None:
    expect(publish(capsys, gw, good), 20, error="refused", reason="publish_disabled")


@pytest.mark.parametrize(
    "bad", ["", "Chat", "-a", "_a", "a" * 33, "a b", "a.b", "a/b", "é", "a\n", "$(x)"]
)
def test_p1_a_bad_target_name_is_refused(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, bad: str
) -> None:
    expect(publish(capsys, gw, RETRO, "--target", bad), 2, error="usage", field="--target")


@pytest.mark.parametrize("bad", ["", "a" * 63, "a" * 65, "A" * 64, "g" * 64, "a" * 63 + " "])
def test_p1_a_bad_expected_hash_is_refused(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, bad: str
) -> None:
    expect(
        publish(capsys, gw, RETRO, "--expect-payload", bad),
        2,
        error="usage",
        field="--expect-payload",
    )


@pytest.mark.parametrize("bad", ["", "a b", "d" * 129, "a#b", "é"])
def test_p1_a_bad_decision_id_is_refused(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, bad: str
) -> None:
    expect(
        publish(capsys, gw, RETRO, "--decision-id", bad), 2, error="usage", field="--decision-id"
    )


def test_p1_at_most_32_decision_ids(capsys: pytest.CaptureFixture[str], gw: Tripwire) -> None:
    ok = [x for i in range(32) for x in ("--decision-id", f"d{i}")]
    expect(publish(capsys, gw, RETRO, *ok), 20, error="refused", reason="publish_disabled")
    result = publish(capsys, gw, RETRO, *ok, "--decision-id", "d32")
    expect(result, 2, error="usage", field="--decision-id")
    assert result.error["details"]["limit"] == 32 and result.error["details"]["matched"] == 33


def test_p1_yes_needs_expect_payload_unless_dry_run(
    capsys: pytest.CaptureFixture[str], gw: Tripwire
) -> None:
    result = publish(capsys, gw, RETRO, "--yes")
    expect(result, 2, error="usage", field="--expect-payload")
    assert result.error["message"] == "--yes needs a hash bound to a preview"
    expect(
        publish(capsys, gw, RETRO, "--yes", "--expect-payload", HASH),
        20,
        error="refused",
        reason="publish_disabled",
    )
    # With --dry-run it needs neither, and it is accepted with --yes.
    expect(
        publish(capsys, gw, RETRO, "--yes", "--dry-run"),
        20,
        error="refused",
        reason="publish_disabled",
    )


def test_p1_the_yes_refusal_names_the_flag_once_on_stderr(
    capsys: pytest.CaptureFixture[str], gw: Tripwire
) -> None:
    result = publish(capsys, gw, RETRO, "--yes", json_output=False)
    assert result.code == 2
    assert "--yes needs a hash bound to a preview (--expect-payload)" in result.err
    assert result.err.splitlines()[0].count("--expect-payload") == 1


def test_p1_expect_payload_alone_is_allowed(
    capsys: pytest.CaptureFixture[str], gw: Tripwire
) -> None:
    expect(
        publish(capsys, gw, RETRO, "--expect-payload", HASH),
        20,
        error="refused",
        reason="publish_disabled",
    )


def test_p1_comes_before_the_config_and_the_store(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, "publish: [not a mapping\n")  # an invalid config
    make_newer(home)  # and a newer store
    expect(publish(capsys, gw, "ra-abc"), 2, error="usage", field="RETRO_ID")
    expect(publish(capsys, gw, RETRO, "--yes"), 2, error="usage", field="--expect-payload")


def test_p1_normalizes_the_flags_for_the_next_steps() -> None:
    args = argparse.Namespace(
        retro_id="RA-ABCD",
        target="chat",
        expect_payload=HASH,
        decision_id=["a"],
        yes=False,
        dry_run=False,
        again=False,
    )
    retro_publish.check(Context(gateway=FakeGateway(), out=None), args)  # type: ignore[arg-type]
    assert args.retro_id == "ra-abcd" and args.expect_payload == HASH


# --- P2: the config and the store ----------------------------------------------------------------


def test_p2_an_unsafe_config_is_config_unsafe_even_with_nothing_configured(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, ONE_TARGET, mode=0o666)
    expect(publish(capsys, gw, RETRO), 20, error="refused", reason="config_unsafe")
    write_config(home, "", mode=0o666)
    expect(publish(capsys, gw, RETRO), 20, error="refused", reason="config_unsafe")


def test_p2_an_invalid_config_is_exit_2_naming_the_key(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, "publish:\n  per_day: 0\n")
    expect(publish(capsys, gw, RETRO), 2, error="config_invalid", field="publish.per_day")
    write_config(home, "publish:\n  targets:\n    chat:\n      type: command\n      argv: [x]\n")
    expect(publish(capsys, gw, RETRO), 2, error="config_invalid", field="publish.targets.chat.argv")


def test_p2_a_newer_store_is_store_newer_even_when_publishing_is_off(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    make_newer(home)
    before = untouched(home)
    expect(publish(capsys, gw, RETRO), 20, error="refused", reason="store_newer")
    assert untouched(home) == before


def test_p2_a_zero_byte_state_db_does_not_hide_publish_disabled(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    state = state_dir_of(home)
    state.mkdir(parents=True)
    (state / "state.db").write_bytes(b"")
    expect(publish(capsys, gw, RETRO), 20, error="refused", reason="publish_disabled")


def test_p2_a_corrupt_state_db_does_not_hide_publish_disabled(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    state = state_dir_of(home)
    state.mkdir(parents=True)
    (state / "state.db").write_bytes(b"this is not a database" * 100)
    expect(publish(capsys, gw, RETRO), 20, error="refused", reason="publish_disabled")


def test_p2_store_newer_still_wins_over_publish_disabled(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    make_newer(home)
    expect(publish(capsys, gw, RETRO), 20, error="refused", reason="store_newer")


def test_p2_a_broken_store_is_deferred_not_ignored_with_a_target_configured(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    # Only store_newer aborts at P2; any other store error surfaces where the store is first
    # used (a later step), so the foundations go on to the not-implemented seam.
    write_config(home, ONE_TARGET)
    state = state_dir_of(home)
    state.mkdir(parents=True)
    (state / "state.db").write_bytes(b"")
    expect_not_implemented(publish(capsys, gw, RETRO, stdin=True, stderr=True), gw)


def test_p2_no_store_is_not_created(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    assert not state_dir_of(home).exists()
    expect(publish(capsys, gw, RETRO), 20, error="refused", reason="publish_disabled")
    assert not state_dir_of(home).exists()


# --- P3: publishing is off by default, the target ------------------------------------------------


def test_p3_the_default_config_is_publish_disabled_and_changes_nothing(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    make_store(home)
    before = untouched(home)
    result = publish(capsys, gw, RETRO)
    expect(result, 20, error="refused", reason="publish_disabled")
    assert result.error["message"] == "retro publish is off: no publish target is configured"
    assert untouched(home) == before
    assert gw.runs == []
    assert not (state_dir_of(home) / "audit.jsonl").exists()
    assert not (state_dir_of(home) / "log.jsonl").exists()


def test_p3_the_human_output_is_the_error_on_stderr_and_nothing_on_stdout(
    capsys: pytest.CaptureFixture[str], gw: Tripwire
) -> None:
    result = publish(capsys, gw, RETRO, json_output=False)
    assert result.code == 20 and result.out == ""
    assert "retro publish is off" in result.err and "publish.targets" in result.err


def test_p3_an_empty_target_map_is_the_same_even_with_allow_yes(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, "publish:\n  targets: {}\n  allow_yes: true\n")
    expect(
        publish(capsys, gw, RETRO, "--yes", "--expect-payload", HASH),
        20,
        error="refused",
        reason="publish_disabled",
    )


def test_p3_disabled_comes_before_the_target_name_the_yes_and_the_terminal_checks(
    capsys: pytest.CaptureFixture[str], gw: Tripwire
) -> None:
    for argv in (
        ["--target", "anything"],
        ["--yes", "--expect-payload", HASH],
        ["--dry-run"],
    ):
        expect(publish(capsys, gw, RETRO, *argv), 20, error="refused", reason="publish_disabled")


def test_p3_an_unknown_target_name_is_a_usage_error_naming_the_flag(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, TWO_TARGETS)
    for name in ("other", "team-chat2", "0"):
        result = publish(capsys, gw, RETRO, "--target", name)
        expect(result, 2, error="usage", field="--target")
        assert name not in result.out  # the input is never echoed


def test_p3_no_target_with_more_than_one_configured_is_a_usage_error(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, TWO_TARGETS)
    expect(publish(capsys, gw, RETRO), 2, error="usage", field="--target")


def test_p3_the_one_configured_target_needs_no_flag(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, ONE_TARGET)
    # No terminal: it gets as far as P5 (a name was chosen).
    expect(publish(capsys, gw, RETRO), 2, error="usage", reason="confirmation_required")


def test_p3_the_target_checks_run_before_the_unattended_and_terminal_checks(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, TWO_TARGETS)
    expect(
        publish(capsys, gw, RETRO, "--yes", "--expect-payload", HASH),
        2,
        error="usage",
        field="--target",
    )


# --- P4: unattended publishing is opt-in ---------------------------------------------------------


def test_p4_yes_needs_allow_yes_whatever_the_terminal(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, ONE_TARGET)
    argv = [RETRO, "--yes", "--expect-payload", HASH]
    for stdin, stderr in ((False, False), (True, True), (True, False)):
        result = publish(capsys, gw, *argv, stdin=stdin, stderr=stderr)
        expect(result, 20, error="refused", reason="unattended_disabled")


def test_p4_allow_yes_false_written_out_is_the_same(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, ONE_TARGET + "  allow_yes: false\n")
    result = publish(capsys, gw, RETRO, "--yes", "--expect-payload", HASH)
    expect(result, 20, error="refused", reason="unattended_disabled")


def test_p4_a_dry_run_is_exempt_even_with_yes(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, ONE_TARGET)
    for argv in (["--dry-run"], ["--dry-run", "--yes"]):
        result = publish(capsys, gw, RETRO, *argv)
        expect_not_implemented(result, gw)  # past P4 and P5: the later steps are not implemented


def test_p4_with_allow_yes_the_call_goes_on_without_a_terminal(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, "publish:\n  allow_yes: true\n" + ONE_TARGET.split("publish:\n", 1)[1])
    result = publish(capsys, gw, RETRO, "--yes", "--expect-payload", HASH)
    expect_not_implemented(result, gw)


# --- P5: a human must be able to answer ----------------------------------------------------------


@pytest.mark.parametrize(
    ("stdin", "stderr"), [(False, False), (True, False), (False, True)], ids=["none", "in", "err"]
)
def test_p5_without_yes_both_stdin_and_stderr_must_be_terminals(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path, stdin: bool, stderr: bool
) -> None:
    write_config(home, ONE_TARGET)
    result = publish(capsys, gw, RETRO, stdin=stdin, stderr=stderr)
    expect(result, 2, error="usage", reason="confirmation_required")


def test_p5_both_terminals_pass_the_foundations(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, ONE_TARGET)
    result = publish(capsys, gw, RETRO, stdin=True, stderr=True)
    expect_not_implemented(result, gw)


def test_p5_quiet_does_not_skip_it(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path
) -> None:
    write_config(home, ONE_TARGET)
    expect(publish(capsys, gw, RETRO, "--quiet"), 2, error="usage", reason="confirmation_required")


# --- nothing can be sent -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--again"],
        ["--dry-run"],
        ["--yes", "--expect-payload", HASH],
        ["--target", TARGET, "--decision-id", "d1"],
    ],
)
def test_with_a_target_configured_nothing_is_stored_run_or_written(
    capsys: pytest.CaptureFixture[str], gw: Tripwire, home: Path, argv: list[str]
) -> None:
    write_config(home, "publish:\n  allow_yes: true\n" + ONE_TARGET.split("publish:\n", 1)[1])
    make_store(home)
    before = untouched(home)
    expect_not_implemented(publish(capsys, gw, RETRO, *argv, stdin=True, stderr=True), gw)
    assert untouched(home) == before
    assert gw.runs == []
    assert not (state_dir_of(home) / "audit.jsonl").exists()


# --- validate never runs a target ----------------------------------------------------------------


def test_validate_does_not_run_a_publish_target(
    capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    install(home)
    write_config(home, ONE_TARGET)
    gw = ValidateGateway()
    result = run_validate(capsys, gw)
    assert result.code in (0, 12)
    assert all("/usr/bin/true" not in words for words in gw.runs)
    unsafe = ValidateGateway()
    write_config(home, ONE_TARGET, mode=0o666)
    run_validate(capsys, unsafe, "--probe")
    assert all("/usr/bin/true" not in words for words in unsafe.runs)
