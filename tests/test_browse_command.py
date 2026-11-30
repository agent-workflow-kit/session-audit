"""The ``browse`` command (#41, PR 3): the order of checks, the exit codes and what runs before the
screen opens. The checks run in ``check`` (before the config is loaded): flags, the extra, standard
input and error being terminals, ``TERM`` and the encoding; then the config; then, in ``run``, the
environment drop, the import, the toolkit check and the first read. Nothing of the store is read
before them. In-process tests use ``FakeGateway`` (no store) or ``BrowseGateway`` (a real store,
no terminal); the fresh-interpreter tests are at the bottom."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
import textual.app

from session_audit import cli, readdocs
from session_audit.errors import CliError
from session_audit.gateway import TerminalInfo

from .browsehelp import BrowseGateway
from .fake_gateway import FakeGateway
from .ingesthelp import state_dir_of
from .schemas import validate
from .test_readdocs_human import seeded
from .validatehelp import make_newer, snapshot

ERROR_SCHEMA = "session-audit/cli/error.json"
HINT_WORDS = "session-audit[tui]"


def browse(
    capsys: pytest.CaptureFixture[str],
    gateway: Any,
    *argv: str,
    stdin_tty: bool = True,
    stderr_tty: bool = True,
    stdout_tty: bool = False,
) -> tuple[int, str, str]:
    capsys.readouterr()
    code = cli.main(
        ["browse", *argv],
        gateway=gateway,
        stdin_is_tty=stdin_tty,
        stdout_is_tty=stdout_tty,
        stderr_is_tty=stderr_tty,
    )
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def envelope_of(
    capsys: pytest.CaptureFixture[str],
    gateway: Any,
    *argv: str,
    stdout_is_tty: bool = False,
    stderr_is_tty: bool = True,
) -> dict[str, Any]:
    """The envelope of ``browse --json`` (it is refused, which is how the envelope is printed)."""
    capsys.readouterr()
    code = cli.main(
        ["browse", *argv, "--json"],
        gateway=gateway,
        stdin_is_tty=True,
        stdout_is_tty=stdout_is_tty,
        stderr_is_tty=stderr_is_tty,
    )
    out = capsys.readouterr().out
    assert code == 2
    document = json.loads(out)
    validate(document, ERROR_SCHEMA)
    return document["error"]  # type: ignore[no-any-return]


def check_error(gateway: Any, *, stdin: bool = True, stderr: bool = True) -> CliError:
    """What ``Command.check`` raises (the envelope's content), without printing."""
    from session_audit.command import Context, Output
    from session_audit.commands import browse as command
    from session_audit.interrupt import Signals

    ctx = Context(
        gateway=gateway,
        out=Output(lambda: None),
        stdin_is_tty=stdin,
        stderr_is_tty=stderr,
        interrupts=Signals(),
    )
    args = command.COMMANDS[0]
    namespace = _namespace(args)
    with pytest.raises(CliError) as raised:
        args.check(ctx, namespace)
    return raised.value


def _namespace(command: Any) -> Any:
    import argparse

    parser = argparse.ArgumentParser()
    command.add_arguments(parser)
    return parser.parse_args([])


@pytest.fixture
def fake() -> FakeGateway:
    return FakeGateway()


# -- the order of the four argument checks ---------------------------------------------------------


def test_json_is_refused_with_its_field_before_anything_else(
    capsys: pytest.CaptureFixture[str], fake: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("session_audit.commands.browse.find_spec", lambda name: None)
    error = envelope_of(capsys, fake, stdout_is_tty=False, stderr_is_tty=False)
    assert error["code"] == "usage" and error["details"] == {"field": "--json"}


def test_a_missing_extra_is_tui_missing_and_names_the_install_command(
    capsys: pytest.CaptureFixture[str], fake: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("session_audit.commands.browse.find_spec", lambda name: None)
    error = check_error(fake, stdin=False, stderr=False)  # also no terminal: the extra comes first
    assert error.exit_code == 2 and error.details == {"reason": "tui_missing"}
    assert error.hint is not None and HINT_WORDS in error.hint
    code, out, err = browse(capsys, fake, stdin_tty=False)
    assert (code, out) == (2, "")
    assert HINT_WORDS in err


@pytest.mark.parametrize(("stdin", "stderr"), [(False, True), (True, False), (False, False)])
def test_stdin_and_stderr_must_be_terminals(
    capsys: pytest.CaptureFixture[str], fake: FakeGateway, stdin: bool, stderr: bool
) -> None:
    error = check_error(fake, stdin=stdin, stderr=stderr)
    assert error.exit_code == 2 and error.details == {"reason": "no_terminal"}
    assert fake.dropped_prefixes == []  # nothing ran past the checks


def test_a_redirected_stdout_is_fine(capsys: pytest.CaptureFixture[str], fake: FakeGateway) -> None:
    code, _, err = browse(capsys, fake, stdout_tty=False)
    assert code != 2, err


@pytest.mark.parametrize("term", [None, "", "dumb"])
def test_term_unset_or_dumb_is_terminal_unsupported(fake: FakeGateway, term: str | None) -> None:
    fake.terminal_info = TerminalInfo(term, "utf-8")
    error = check_error(fake)
    assert error.exit_code == 2 and error.details == {"reason": "terminal_unsupported"}


@pytest.mark.parametrize("encoding", [None, "", "latin-1", "ascii", "cp1252", "utf-16"])
def test_an_encoding_that_is_not_utf8_is_terminal_unsupported(
    fake: FakeGateway, encoding: str | None
) -> None:
    fake.terminal_info = TerminalInfo("xterm-256color", encoding)
    error = check_error(fake)
    assert error.exit_code == 2 and error.details == {"reason": "terminal_unsupported"}


@pytest.mark.parametrize("encoding", ["utf-8", "UTF-8", "utf8", "UTF_8"])
def test_utf8_in_any_spelling_passes(
    capsys: pytest.CaptureFixture[str], fake: FakeGateway, encoding: str
) -> None:
    fake.terminal_info = TerminalInfo("xterm-256color", encoding)
    code, _, err = browse(capsys, fake)
    assert code != 2, err


def test_the_checks_come_before_the_config_and_the_config_before_the_import(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broken = tmp_path / "config.yaml"
    broken.write_text("retro: [unclosed\n", encoding="utf-8")
    os.chmod(broken, 0o600)
    gateway = BrowseGateway()
    capsys.readouterr()
    code = cli.main(
        ["--config", str(broken), "browse"],
        gateway=gateway,
        stdin_is_tty=False,  # no terminal: the terminal check is first
        stderr_is_tty=True,
    )
    assert code == 2
    assert "needs a terminal" in capsys.readouterr().err
    # with a terminal the invalid config is exit 2 and nothing was dropped or imported
    code = cli.main(
        ["--config", str(broken), "browse"],
        gateway=gateway,
        stdin_is_tty=True,
        stderr_is_tty=True,
    )
    assert code == 2
    assert "needs a terminal" not in capsys.readouterr().err
    assert gateway.events == []


def test_quiet_with_verbose_is_exit_2(
    capsys: pytest.CaptureFixture[str], fake: FakeGateway
) -> None:
    code, _, _ = browse(capsys, fake, "--quiet", "--verbose")
    assert code == 2


def test_a_bad_time_zone_is_exit_2_with_its_field_and_is_checked_with_the_flags(
    capsys: pytest.CaptureFixture[str], fake: FakeGateway
) -> None:
    code, _, err = browse(capsys, fake, "--tz", "Not/AZone", stdin_tty=False)
    assert code == 2 and "--tz" in err and "needs a terminal" not in err


def test_the_flags_are_focus_tz_and_include_self_improve_only(
    capsys: pytest.CaptureFixture[str], fake: FakeGateway
) -> None:
    for flag in ("--dry-run", "--yes", "--actor", "--limit"):
        code, _, _ = browse(capsys, fake, flag, "x")
        assert code == 2, flag


# -- run: the order of what happens ----------------------------------------------------------------


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> BrowseGateway:
    gateway = BrowseGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    monkeypatch.setattr(gateway, "sleep", lambda seconds: None)
    return gateway


@pytest.fixture
def home(_private_environment: Path) -> Path:
    return _private_environment


def test_the_environment_is_dropped_before_the_app_exists_and_the_first_read_is_made_once(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = readdocs.usage_document

    def spy(*args: Any, **kwargs: Any) -> Any:
        gw.events.append("read")
        return original(*args, **kwargs)

    monkeypatch.setattr(readdocs, "usage_document", spy)
    code, out, err = browse(capsys, gw)
    assert (code, out, err) == (0, "", "")
    assert gw.events == ["drop TEXTUAL", "read", "run_app"]
    assert len(gw.apps) == 1


def test_a_missing_store_opens_the_empty_state_and_creates_nothing(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, home: Path
) -> None:
    before = snapshot(state_dir_of(home))
    code, _, err = browse(capsys, gw)
    assert (code, err) == (0, "")
    assert snapshot(state_dir_of(home)) == before
    assert not state_dir_of(home).exists()
    assert gw.apps[0].model.store_missing()


def test_a_newer_store_is_exit_20_before_the_screen_opens(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, home: Path
) -> None:
    make_newer(home)
    before = snapshot(state_dir_of(home))
    code, _, err = browse(capsys, gw)
    assert code == 20, err
    assert gw.apps == []
    assert snapshot(state_dir_of(home)) == before


def test_an_unreadable_store_is_exit_12(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, home: Path
) -> None:
    directory = state_dir_of(home)
    directory.mkdir(parents=True, mode=0o700)
    (directory / "state.db").write_bytes(b"SQLite format 3\x00" + b"\xff" * 200)
    os.chmod(directory / "state.db", 0o600)
    code, _, err = browse(capsys, gw)
    assert code == 12, err
    assert gw.apps == []


def test_the_app_gets_the_flags(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, home: Path
) -> None:
    code, _, _ = browse(capsys, gw, "--tz", "Asia/Kolkata", "--include-self-improve")
    assert code == 0
    model = gw.apps[0].model
    assert getattr(model.zone, "key", None) == "Asia/Kolkata"
    assert model.filters.include_self_improve is True


def test_a_failing_import_is_tui_missing_before_any_store_read(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "session_audit.tui.app", None)  # the import raises ImportError
    monkeypatch.setattr(readdocs, "usage_document", _forbidden)
    code, out, err = browse(capsys, gw)
    assert (code, out) == (2, "")
    assert HINT_WORDS in err
    assert gw.events == ["drop TEXTUAL"] and gw.apps == []


def _owner(name: str) -> type:
    """The class of ``App``'s MRO that defines ``name``."""
    return next(cls for cls in textual.app.App.__mro__ if name in vars(cls))


@pytest.mark.parametrize(
    "name", ["_print_error_renderables", "_handle_exception", "_close_messages_no_wait"]
)
def test_an_incompatible_toolkit_is_exit_1_with_the_fixed_line_and_no_read(
    capsys: pytest.CaptureFixture[str],
    gw: BrowseGateway,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    monkeypatch.delattr(_owner(name), name)
    monkeypatch.setattr(readdocs, "usage_document", _forbidden)
    code, out, err = browse(capsys, gw)
    assert (code, out, err) == (1, "", "internal error (incompatible textual)\n")
    assert gw.apps == []


def test_compatible_is_false_when_any_private_attribute_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from session_audit.tui import app as appmodule

    assert appmodule.compatible() is True
    for name in appmodule.PRIVATE_HOOKS:
        with monkeypatch.context() as scope:
            scope.delattr(_owner(name), name)
            assert appmodule.compatible() is False, name
    assert "_close_messages_no_wait" in appmodule.PRIVATE_HOOKS


def test_the_terminal_size_variables_are_dropped_with_the_textual_ones(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway
) -> None:
    assert browse(capsys, gw)[0] == 0
    assert gw.dropped_exact == [("COLUMNS", "LINES")]


def test_the_terminal_size_variables_are_dropped_before_the_toolkit_check_and_any_read(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr(_owner("_handle_exception"), "_handle_exception")
    monkeypatch.setattr(readdocs, "usage_document", _forbidden)
    assert browse(capsys, gw)[0] == 1
    assert gw.dropped_exact == [("COLUMNS", "LINES")]


def _forbidden(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("the store was read")


# -- run: the exits after the app ends -------------------------------------------------------------


def test_the_exit_code_is_the_apps_and_a_plain_exit_is_zero(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway
) -> None:
    gw.app_code = None
    assert browse(capsys, gw)[0] == 0
    gw.app_code = 0
    assert browse(capsys, gw)[0] == 0


@pytest.mark.parametrize(
    ("number", "code"), [(signal.SIGHUP, 129), (signal.SIGINT, 130), (signal.SIGTERM, 143)]
)
def test_a_signal_during_the_app_exits_128_plus_the_number_in_deferred_mode(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, number: int, code: int
) -> None:
    seen: list[bool] = []

    def hook(app: Any) -> None:
        signals = app.ctx.interrupts
        signals.handle(number)  # deferred: records and returns, nothing is raised
        seen.append(signals.pending)

    gw.app_hook = hook
    gw.app_code = code
    result, out, err = browse(capsys, gw)
    assert (result, out, err) == (code, "", "")
    assert seen == [True]


def test_a_signal_discards_both_streams_and_a_normal_exit_discards_none(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    discarded: list[object] = []
    monkeypatch.setattr(
        "session_audit.commands.browse.discard_stream", lambda stream: discarded.append(stream)
    )
    assert browse(capsys, gw)[0] == 0
    assert discarded == []
    gw.app_hook = lambda app: app.ctx.interrupts.handle(signal.SIGHUP)
    assert browse(capsys, gw)[0] == 129
    assert len(discarded) == 2
    assert discarded[0] is sys.stdout and discarded[1] is sys.stderr


def test_an_internal_error_writes_one_line_after_the_app_returns(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway
) -> None:
    def hook(app: Any) -> None:
        app.crash_type = "ValueError"

    gw.app_hook = hook
    gw.app_code = 1
    assert browse(capsys, gw) == (1, "", "internal error (ValueError)\n")


def test_an_unwritable_stderr_does_not_change_the_exit_after_a_hangup(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    def hook(app: Any) -> None:
        app.ctx.interrupts.handle(signal.SIGHUP)
        app.crash_type = "OSError"

    def broken(text: str) -> None:
        raise OSError("hangup")

    monkeypatch.setattr("session_audit.command.write_stderr", broken)
    gw.app_hook = hook
    assert browse(capsys, gw)[0] == 129


def test_the_worker_is_stopped_when_the_app_ends(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway
) -> None:
    assert browse(capsys, gw)[0] == 0
    assert gw.apps[0]._thread is None  # noqa: SLF001 - nothing was started for an unchanged store


def test_nothing_is_written_to_stdout(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, home: Path
) -> None:
    code, out, err = browse(capsys, gw)
    assert (code, out) == (0, "")


def test_a_populated_store_reads_once_and_opens_the_usage_view(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, home: Path
) -> None:
    seeded(capsys, gw, home)
    code, _, err = browse(capsys, gw)
    assert (code, err) == (0, "")
    model = gw.apps[0].model
    assert model.view == "usage" and model.has_data() and not model.loading()


# -- fresh interpreters ----------------------------------------------------------------------------


def run_python(code: str, tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    script = tmp_path / "probe.py"
    script.write_text(textwrap.dedent(code), encoding="utf-8")
    full = dict(os.environ)
    full.update(env)
    return subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(script)],
        env=full,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_importing_the_cli_and_running_other_commands_never_imports_the_toolkit(
    tmp_path: Path,
) -> None:
    result = run_python(
        """
        import sys
        from session_audit import cli
        assert cli.main(["--version"]) == 0
        assert cli.main(["validate", "--json"]) in (0, 2, 12, 20)
        bad = sorted(m for m in sys.modules if m.split(".")[0] in ("textual", "rich")
                     or m == "session_audit.tui" or m.startswith("session_audit.tui."))
        print("IMPORTED", bad)
        """,
        tmp_path,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("IMPORTED []"), result.stdout


def test_every_textual_variable_is_gone_before_the_toolkit_is_imported(tmp_path: Path) -> None:
    log = tmp_path / "textual.log"
    probe = """
        import os, sys
        from session_audit import cli
        from session_audit.gateway import SystemGateway, TerminalInfo
        seen = {}

        class Spy(SystemGateway):
            def terminal(self):
                return TerminalInfo("xterm-256color", "utf-8")

            def drop_env_prefix(self, prefix):
                seen["loaded_at_drop"] = sorted(
                    m for m in sys.modules if m.split(".")[0] == "textual"
                )
                return super().drop_env_prefix(prefix)

            def run_app(self, app):
                import textual.constants as c
                seen["env"] = sorted(k for k in os.environ if k.startswith("TEXTUAL"))
                seen["log_file"] = c.LOG_FILE
                seen["devtools"] = [f for f in app.features]
                return 0

        code = cli.main(["browse"], gateway=Spy(), stdin_is_tty=True, stderr_is_tty=True)
        print("RESULT", code, seen)
        """
    result = run_python(
        probe,
        tmp_path,
        TEXTUAL_LOG=str(log),
        TEXTUAL="debug,devtools",
        TEXTUAL_SCREENSHOT="1",
        TEXTUAL_PRESS="q",
        TEXTUAL_DRIVER="no.such.module",
        TEXTUAL_ALLOW_SIGNALS="1",
    )
    assert result.returncode == 0, result.stderr
    line = next(ln for ln in result.stdout.splitlines() if ln.startswith("RESULT"))
    assert line == (
        "RESULT 0 {'loaded_at_drop': [], 'env': [], 'log_file': None, 'devtools': []}"
    ), line
    assert not log.exists()


# -- the envelopes ---------------------------------------------------------------------------------


def test_the_three_new_reasons_have_valid_envelopes(
    fake: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.golden import assert_golden

    with monkeypatch.context() as scope:
        scope.setattr("session_audit.commands.browse.find_spec", lambda name: None)
        missing = check_error(fake)
    no_terminal = check_error(fake, stdin=False)
    fake.terminal_info = TerminalInfo("dumb", "utf-8")
    unsupported = check_error(fake)
    for name, error in (
        ("tui-missing", missing),
        ("no-terminal", no_terminal),
        ("terminal-unsupported", unsupported),
    ):
        document = error.envelope()
        document["error"].pop("hint", None)
        assert_golden(document, f"error-usage-{name}")


# -- --focus (PR 4) --------------------------------------------------------------------------------


def test_a_malformed_focus_is_exit_2_with_its_field_and_is_checked_with_the_flags(
    capsys: pytest.CaptureFixture[str], fake: FakeGateway
) -> None:
    for value in ("ra-abc", "1234567", "ra-", ""):
        code, _, err = browse(capsys, fake, "--focus", value, stdin_tty=False)
        assert code == 2 and "--focus" in err and "needs a terminal" not in err, value


def test_focus_on_a_retro_and_a_session_opens_that_detail_view_after_one_read(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, home: Path
) -> None:
    from .ingesthelp import S2
    from .retrohelp import rid

    seeded(capsys, gw, home)
    code, out, err = browse(capsys, gw, "--focus", rid(1)[:7].upper())
    assert (code, out, err) == (0, "", "")
    model = gw.apps[0].model
    assert model.view == "retro" and model.current.ident == rid(1)
    code, _, err = browse(capsys, gw, "--focus", S2[:8])
    assert code == 0, err
    assert gw.apps[1].model.view == "session"


def test_focus_reads_once_not_the_usage_view_too(
    capsys: pytest.CaptureFixture[str],
    gw: BrowseGateway,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from .retrohelp import rid

    seeded(capsys, gw, home)
    reads: list[str] = []
    for name in ("usage_document", "retro_show_document", "show_document"):
        original = getattr(readdocs, name)

        def spy(*args: Any, _o: Any = original, _n: str = name, **kwargs: Any) -> Any:
            reads.append(_n)
            return _o(*args, **kwargs)

        monkeypatch.setattr(readdocs, name, spy)
    code, _, _ = browse(capsys, gw, "--focus", rid(1))
    assert code == 0 and reads == ["retro_show_document"]
    assert gw.events == ["drop TEXTUAL", "run_app"]


@pytest.mark.parametrize("value", ["ra-zzzz", "RA-ZZZZ", "99999999"])
def test_focus_on_nothing_is_exit_10_before_the_screen_opens(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, home: Path, value: str
) -> None:
    seeded(capsys, gw, home)
    code, _, err = browse(capsys, gw, "--focus", value)
    assert code == 10, err
    assert gw.apps == []


def test_focus_on_an_ambiguous_prefix_is_exit_21(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, home: Path
) -> None:
    from .ingesthelp import S1
    from .retrohelp import add_retro

    seeded(capsys, gw, home)
    add_retro(home, "c" * 64, retro_id="ra-aaaaaaab", session=S1)
    add_retro(home, "d" * 64, retro_id="ra-aaaaaaac", session=S1)
    code, _, err = browse(capsys, gw, "--focus", "ra-aaaa")
    assert code == 21, err
    assert gw.apps == []


def test_focus_with_no_store_is_exit_10_and_creates_nothing(
    capsys: pytest.CaptureFixture[str], gw: BrowseGateway, home: Path
) -> None:
    code, _, _ = browse(capsys, gw, "--focus", "ra-abcd")
    assert code == 10
    assert not state_dir_of(home).exists()
