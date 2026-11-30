"""``browsemodel`` for the retros views (#41, PR 4): the store's freshness comes with the retro
reads, ``--focus`` parses in one place, and the retro view has a line cursor so ``enter`` on a
session ref opens that session."""

from __future__ import annotations

from pathlib import Path

import pytest

from session_audit import readdocs
from session_audit.browsemodel import Model
from session_audit.command import Context
from session_audit.errors import CliError

from .digesthelp import make_ctx
from .ingesthelp import S1, S2, TickGateway
from .retrohelp import rid
from .test_browsemodel_store import answer
from .test_readdocs_human import seeded
from .test_sessions_show import Corpus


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


def test_the_retros_view_as_the_first_read_fills_the_store(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    model = Model(ctx)
    model.switch("retros")
    assert model.store is None and model.last_ingest_text() is None
    answer(model, ctx)
    assert model.store is not None and model.last_ingest_text() not in (None, "(none)")


def test_a_retro_detail_read_asks_for_the_store_too(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    model = Model(ctx)
    model.switch("retros")
    ticket = model.poll()
    assert ticket is not None and ticket.want_store
    model.cancel()


def test_focus_on_a_retro_fills_the_store_in_its_one_read(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    model = Model.focused(ctx, rid(1))
    assert model.view == "retro" and model.store is not None
    assert model.last_ingest_text() not in (None, "(none)")


def test_focus_on_a_session_has_the_store_from_show(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    assert Model.focused(ctx, S2[:8]).last_ingest_text() not in (None, "(none)")


def test_parse_focus_builds_the_request_and_names_the_flag(ctx: Context) -> None:
    assert Model.parse_focus("RA-ABCDEFGH") == readdocs.RetroShowRequest("ra-abcdefgh")
    assert Model.parse_focus(S1[:8]) == readdocs.ShowRequest(S1[:8])
    for value in ("ra-abc", "1234567", ""):
        with pytest.raises(CliError) as caught:
            Model.parse_focus(value)
        assert caught.value.exit_code == 2 and caught.value.details["field"] == "--focus"


def test_enter_on_a_session_ref_line_of_a_retro_opens_that_session(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    model = Model.focused(ctx, rid(1))
    lines = model.detail_lines()
    refs = [i for i, line in enumerate(lines) if line.session_id]
    assert refs and model.line() == 0
    assert model.activate().kind == "shown"  # line 0 is not a session ref
    assert model.note and "session" in model.note
    model.move_line(refs[0])
    assert model.line() == refs[0]
    outcome = model.activate()
    assert outcome.kind == "session" and model.view == "session"
    assert model.current.ident == S1
    assert model.back() and model.view == "retro"


def test_the_line_cursor_is_clamped_and_per_view(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    model = Model.focused(ctx, rid(1))
    count = len(model.detail_lines())
    model.move_line(10_000)
    assert model.line() == count - 1
    model.move_line(-5)
    assert model.line() == 0


def test_a_retro_view_shows_no_breadcrumb_not_the_usage_window_below_it(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    model = Model.focused(ctx, rid(1))
    assert model.breadcrumb() == ""
