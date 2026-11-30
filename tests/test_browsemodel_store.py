"""``browsemodel`` against a real store (#41, PR 2): the model's tickets run through ``readdocs``,
one ``read_store`` each; a drill builds requests the commands accept; ``--focus`` resolves and reads
in one read; the equivalent command line parses with the real argparse to the same request; the
model never opens a connection of its own."""

from __future__ import annotations

import dataclasses
import json
import shlex
from pathlib import Path
from typing import Any

import pytest

from session_audit import browsemodel, readdocs
from session_audit.browsemodel import Model
from session_audit.cli import main
from session_audit.command import Context
from session_audit.errors import CliError

from .digesthelp import make_ctx
from .ingesthelp import S1, S2, TickGateway
from .retrohelp import KEY_A, add_retro, rid
from .schemas import validate
from .test_browsemodel import load, urow, usage_doc
from .test_readdocs import assert_one_read_and_closed, own_connection_uses, record_opens
from .test_readdocs_human import seeded
from .test_sessions_show import Corpus

SRC = Path(__file__).resolve().parent.parent / "src" / "session_audit"


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> TickGateway:
    gateway = TickGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    monkeypatch.setattr(gateway, "sleep", lambda seconds: None)
    return gateway


@pytest.fixture
def home(_private_environment: Path) -> Path:
    return _private_environment


@pytest.fixture
def ctx(gw: TickGateway, home: Path) -> Context:
    return make_ctx(gw, home, Corpus(home))


def answer(model: Model, ctx: Context) -> tuple[browsemodel.Ticket, dict[str, Any]]:
    """Run the read the model asks for, as the worker thread does, and load it."""
    ticket = model.poll()
    assert ticket is not None
    document, extras = Model.run(ctx, ticket)
    model.load(ticket, document, extras)
    return ticket, document


SCHEMAS = {
    "usage": "session-audit/cli/usage.json",
    "sessions": "session-audit/cli/sessions.json",
    "retros": "session-audit/cli/retro-list.json",
    "session": "session-audit/cli/show.json",
    "retro": "session-audit/cli/retro-show.json",
}


def test_the_model_never_opens_a_connection_of_its_own() -> None:
    assert own_connection_uses((SRC / "browsemodel.py").read_text()) == []


def test_every_view_is_one_read_and_its_document_is_the_commands(
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(capsys, gw, home)
    model = Model(ctx)
    for view in ("usage", "sessions", "retros"):
        model.switch(view)
        opened = record_opens(monkeypatch)
        _, document = answer(model, ctx)
        assert_one_read_and_closed(opened)
        validate(json.loads(json.dumps(document)), SCHEMAS[view])
        assert model.rows() or view == "retros" or document.get("truncated") is not None
        assert model.poll() is None  # loaded; the stamp is unchanged
    model.switch("sessions")
    model.activate(S1)
    opened = record_opens(monkeypatch)
    _, document = answer(model, ctx)
    assert_one_read_and_closed(opened)
    validate(json.loads(json.dumps(document)), SCHEMAS["session"])
    assert document["session"]["session_id"] == S1
    assert any("session_id" in line.text for line in model.detail_lines())
    model.switch("retros")
    model.activate(rid(2))
    _, document = answer(model, ctx)
    validate(json.loads(json.dumps(document)), SCHEMAS["retro"])
    assert [line for line in model.detail_lines() if line.session_id == S2]


def test_a_changed_store_is_seen_by_the_stamp_of_the_real_files(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    model = Model(ctx)
    answer(model, ctx)
    assert model.poll() is None
    gw.clock.advance(60)
    assert model.poll() is None  # reading changed no stamp
    add_retro(home, KEY_A, retro_id=rid(9), session=S1)
    gw.clock.advance(60)
    assert model.poll() is not None


def test_a_drill_builds_requests_the_commands_accept(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    model = Model(ctx)
    assert model.set_by(("project",)) is None
    model.cycle_window()
    model.cycle_window()  # all
    answer(model, ctx)
    assert model.rows()
    project = model.rows()[0].key
    assert model.activate(project).kind == "drilled"
    assert model.by == ("session",)
    _, document = answer(model, ctx)
    validate(json.loads(json.dumps(document)), SCHEMAS["usage"])
    assert document["rows"] and all(len(r["key"]) == 1 for r in document["rows"])
    sid: Any = model.rows()[0].key
    assert model.activate(sid).kind == "session"
    _, shown = answer(model, ctx)
    assert shown["session"]["session_id"] == sid[0]
    model.back()
    model.switch("sessions")
    _, listed = answer(model, ctx)
    validate(json.loads(json.dumps(listed)), SCHEMAS["sessions"])
    assert {s["session_id"] for s in listed["sessions"]} >= {sid[0]}


def test_a_day_drill_reads_the_day_and_the_sessions_view_reads_the_same_window(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    model = Model(ctx)
    model.cycle_window()
    model.cycle_window()  # all
    answer(model, ctx)
    days: list[Any] = [r.key for r in model.rows() if r.raw["key"][0] is not None]
    assert days
    assert model.activate(days[0]).kind == "drilled"
    _, document = answer(model, ctx)
    validate(json.loads(json.dumps(document)), SCHEMAS["usage"])
    total = document["totals"]["sessions"]
    model.switch("sessions")
    _, listed = answer(model, ctx)
    assert len(listed["sessions"]) <= total or total == 0


# --- --focus --------------------------------------------------------------------------------------


def test_focus_on_a_session_and_a_retro_reads_once(
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(capsys, gw, home)
    opened = record_opens(monkeypatch)
    model = Model.focused(ctx, S2[:8])
    assert_one_read_and_closed(opened)
    assert model.view == "session" and model.has_data()
    assert model.request() == readdocs.ShowRequest(S2)
    assert model.poll() is None  # nothing more to read for the first view
    assert model.back() and model.view == "usage"
    assert model.poll() is not None  # the usage view below it is read when it is shown
    opened.clear()
    retro = Model.focused(ctx, rid(1)[:7])
    assert_one_read_and_closed(opened)
    assert retro.view == "retro"
    assert retro.request() == readdocs.RetroShowRequest(rid(1))
    assert retro.cli_line() == f"session-audit retro show {rid(1)}"


def test_focus_that_resolves_nothing_is_exit_10(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    for value in ("99999999", "ra-zzzz"):
        with pytest.raises(CliError) as caught:
            Model.focused(ctx, value)
        assert caught.value.exit_code == 10


def test_focus_on_an_ambiguous_retro_prefix_is_exit_21(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    add_retro(home, "c" * 64, retro_id="ra-aaaaaaab", session=S1)
    add_retro(home, "d" * 64, retro_id="ra-aaaaaaac", session=S1)
    with pytest.raises(CliError) as caught:
        Model.focused(ctx, "ra-aaaa")
    assert caught.value.exit_code == 21


@pytest.mark.parametrize("value", ["ra-abc", "ra-", "1111111", "", "zz", "--"])
def test_a_malformed_focus_is_exit_2_with_the_flag_named(ctx: Context, value: str) -> None:
    with pytest.raises(CliError) as caught:
        Model.focused(ctx, value)
    assert caught.value.exit_code == 2
    assert caught.value.details["field"] == "--focus"


def test_the_retro_prefix_is_recognized_in_any_case(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    seen = []
    for value in ("ra-zzzz", "RA-ZZZZ", "Ra-zzzz"):
        with pytest.raises(CliError) as caught:
            Model.focused(ctx, value)
        seen.append((caught.value.exit_code, caught.value.details))
    assert seen[0][0] == 10 and seen == [seen[0]] * 3
    assert Model.focused(ctx, rid(1)[:7].upper()).view == "retro"


def test_a_focused_model_with_an_unchanged_store_never_reads_again(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    model = Model.focused(ctx, S2[:8])
    for _ in range(3):
        gw.clock.advance(60)
        assert model.poll() is None


def test_focus_with_no_store_is_the_not_found_of_the_command(ctx: Context) -> None:
    with pytest.raises(CliError) as caught:
        Model.focused(ctx, S1[:8])
    assert caught.value.exit_code == 10


# --- the command line parses to the same request --------------------------------------------------


def parsed_request(monkeypatch: pytest.MonkeyPatch, gw: TickGateway, line: str, hook: str) -> Any:
    """What the real command makes of ``line``: the request it hands to its document builder."""
    seen: list[Any] = []
    real = getattr(readdocs, hook)

    def spy(ctx: Context, request: Any, *rest: Any, **more: Any) -> Any:
        seen.append(request)
        return real(ctx, request, *rest, **more)

    for module in ("usage", "sessions", "show", "retro_list", "retro_show"):
        name = f"session_audit.commands.{module}.{hook}"
        try:
            monkeypatch.setattr(name, spy)
        except AttributeError:
            continue
    argv = shlex.split(line)[1:]
    main([*argv, "--json"], gateway=gw, stdin_is_tty=False)
    assert len(seen) == 1
    return seen[0]


def untimed(request: Any) -> Any:
    """A usage request without the time bounds of its filters (``usage`` ignores them: the window
    is ``since``/``until``, and the command also leaves them in its filters)."""
    if isinstance(request, readdocs.UsageRequest):
        stripped = dataclasses.replace(request.filters, since=None, until=None)
        return dataclasses.replace(request, filters=stripped)
    return request


HOSTILE_FILTERS = [
    ("-x", "--help"),
    ("--", "--project"),
    ("$(touch x)", "`id`"),
    (";", "a'b\"c"),
    ("a b", "--model=x"),
]


@pytest.mark.parametrize(("project", "model_name"), HOSTILE_FILTERS)
def test_filter_values_that_look_like_flags_or_shell_syntax_parse_back(
    gw: TickGateway,
    ctx: Context,
    monkeypatch: pytest.MonkeyPatch,
    project: str,
    model_name: str,
) -> None:
    model = Model(ctx)
    assert model.set_by(("project", "model")) is None
    load(model, usage_doc(("project", "model"), urow(project, model_name)))
    assert model.activate((project, model_name)).kind == "drilled"
    line = model.cli_line()
    assert model.cli_exact()
    words = shlex.split(line)
    assert f"--project={project}" in words and f"--model={model_name}" in words
    assert untimed(parsed_request(monkeypatch, gw, line, "usage_document")) == untimed(
        model.request()
    )
    model.switch("sessions")
    request = parsed_request(monkeypatch, gw, model.cli_line(), "sessions_document")
    assert request == model.request()


def test_a_retro_session_is_attached_to_its_flag(ctx: Context) -> None:
    model = Model(ctx)
    model.switch("retros")
    model.retro_session = "-x"
    assert shlex.split(model.cli_line())[3:5] == ["--session=-x", "--limit"]


def drilled_model(ctx: Context) -> Model:
    model = Model(ctx, include_self_improve=True)
    model.set_by(("label=env", "project"))
    model.filters = model.filters.__class__(
        project="/work/my app",
        labels=(("env", "prod"),),
        kind="review",
        entrypoint="headless",
        model="claude-x",
        include_self_improve=True,
    )
    return model


@pytest.mark.parametrize(
    "shape", ["relative", "all", "frozen", "tz", "sessions", "sessions-frozen"]
)
def test_the_usage_and_sessions_lines_parse_to_the_models_request(
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    shape: str,
) -> None:
    seeded(capsys, gw, home)
    model = drilled_model(ctx)
    if shape == "all":
        model.days = None
    if shape in ("frozen", "sessions-frozen"):
        model.by = ("month",)
        model.window = browsemodel.bucket_window("2026-11", "month", ctx.settings.zone())
    if shape == "tz":
        from zoneinfo import ZoneInfo

        model.zone = ZoneInfo("Asia/Kathmandu")
    if shape.startswith("sessions"):
        model.switch("sessions")
        model.sort = "tokens"
    hook = "sessions_document" if shape.startswith("sessions") else "usage_document"
    request = parsed_request(monkeypatch, gw, model.cli_line(), hook)
    assert untimed(request) == untimed(model.request())


@pytest.mark.parametrize(
    ("view", "setup", "hook"),
    [
        ("retros", lambda m: setattr(m, "retro_state", "failed"), "retro_list_document"),
        ("retros", lambda m: setattr(m, "retro_session", S1), "retro_list_document"),
    ],
)
def test_the_retro_lines_parse_to_the_models_request(
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    view: str,
    setup: Any,
    hook: str,
) -> None:
    seeded(capsys, gw, home)
    model = Model(ctx)
    model.switch(view)
    setup(model)
    assert parsed_request(monkeypatch, gw, model.cli_line(), hook) == model.request()


def test_the_detail_lines_parse_to_the_models_request(
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(capsys, gw, home)
    session = Model.focused(ctx, S1[:8])
    assert parsed_request(monkeypatch, gw, session.cli_line(), "show_document") == session.request()
    retro = Model.focused(ctx, rid(1))
    assert (
        parsed_request(monkeypatch, gw, retro.cli_line(), "retro_show_document") == retro.request()
    )
