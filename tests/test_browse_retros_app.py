"""The ``browse`` retros views in Textual's headless driver (#41, PR 4): the ``3``, ``R``, ``s`` and
``enter`` keys, the retro view with its line cursor (``enter`` on a session ref opens that
session), ``--focus`` starts, frames as golden files, and hostile retro fields.

A real store seeded like the read commands' golden tests (plus one retro with a finding and a
candidate) and canned documents (``Canned`` stands in for ``Model.run``) for hostile values."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

from session_audit import browsemodel, readdocs
from session_audit.args import RETRO_STATES
from session_audit.browsemodel import Model
from session_audit.command import Context
from session_audit.errors import CliError
from session_audit.tui.app import BrowseApp, ListTable

from .browsehelp import assert_frame, drive, frame, start
from .digesthelp import make_ctx
from .ingesthelp import S1, S2, TickGateway
from .retrohelp import KEY_A, add_retro, rid
from .test_browse_app import HOSTILE, canned_app, press, show_doc, str_contents
from .test_browsemodel import RID, SID, rrow, usage_doc
from .test_readdocs_human import seeded
from .test_retro_cmds import artifact
from .test_sessions_show import Corpus

FULL = rid(4)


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


@pytest.fixture
def seeded_ctx(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> Context:
    seeded(capsys, gw, home)
    counts = {"sessions": 1, "skipped": 0, "over_cap": 0, "items": 2}
    counts |= {"findings": 1, "candidates": 1}
    add_retro(
        home,
        KEY_A,
        retro_id=FULL,
        session=S1,
        created=4_000,
        artifact=artifact(),
        counts=json.dumps(counts),
    )
    return ctx


def usage_app(ctx: Context) -> BrowseApp:
    return start(ctx)[1]


def focused_app(ctx: Context, value: str) -> BrowseApp:
    return BrowseApp(Model.focused(ctx, value), ctx, refresh_seconds=3600.0)


# -- frames ----------------------------------------------------------------------------------------


def test_the_retros_view_and_its_state_filter_as_frames(seeded_ctx: Context) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "3")
        assert app.model.view == "retros"
        text = assert_frame(app, "retros")
        assert FULL in text and rid(2) in text and rid(3) not in text  # rid(3) does not fit
        while app.model.retro_state != "failed":
            await press(app, pilot, "s")
        assert "--state failed" in app.model.cli_line()
        text = assert_frame(app, "retros-state")
        assert rid(2) in text and FULL not in text
        for _ in range(len(RETRO_STATES)):  # at most one more turn is back to all
            if app.model.retro_state is None:
                break
            await press(app, pilot, "s")
        assert app.model.retro_state is None

    drive(usage_app(seeded_ctx), scenario)


def test_a_retro_view_with_findings_and_a_session_ref_as_frames(seeded_ctx: Context) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "3")
        await press(app, pilot, "enter")  # the newest retro is first
        assert app.model.view == "retro" and app.model.current.ident == FULL
        assert_frame(app, "retro-view")
        await press(app, pilot, "G", wait=False)
        text = assert_frame(app, "retro-view-end")
        assert "findings[0]" in text or "candidates[0]" in text
        await press(app, pilot, "g", wait=False)
        refs = [i for i, line in enumerate(app.model.detail_lines()) if line.session_id]
        assert refs
        for _ in range(refs[0]):
            await press(app, pilot, "j", wait=False)
        assert app.model.line() == refs[0]
        assert_frame(app, "retro-view-on-ref")
        await press(app, pilot, "enter")
        assert app.model.view == "session" and app.model.current.ident == S1
        await press(app, pilot, "escape")
        assert app.model.view == "retro"
        await press(app, pilot, "escape")
        assert app.model.view == "retros"

    drive(usage_app(seeded_ctx), scenario)


def test_enter_off_a_session_ref_says_so_and_opens_nothing(seeded_ctx: Context) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "enter")
        assert app.model.view == "retro"
        assert "no session ref on this line" in frame(app)

    drive(focused_app(seeded_ctx, FULL), scenario)


def test_g_and_G_move_the_line_cursor_in_a_retro_view(seeded_ctx: Context) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        count = len(app.model.detail_lines())
        await press(app, pilot, "G", wait=False)
        assert app.model.line() == count - 1
        await press(app, pilot, "g", wait=False)
        assert app.model.line() == 0
        await press(app, pilot, "pagedown", wait=False)
        page = app.query_one("#pane").size.height - 1
        assert page > 1 and app.model.line() == min(page, count - 1)
        await press(app, pilot, "pageup", wait=False)
        assert app.model.line() == 0

    drive(focused_app(seeded_ctx, FULL), scenario)


def test_R_in_a_session_view_lists_that_sessions_retros(seeded_ctx: Context) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "2")
        await press(app, pilot, "j", wait=False)
        await press(app, pilot, "j", wait=False)
        await press(app, pilot, "enter")
        assert app.model.view == "session" and app.model.current.ident == S1
        await press(app, pilot, "R")
        assert app.model.view == "retros" and app.model.retro_session == S1
        assert "--session=" in app.model.cli_line()
        ids = [row.key for row in app.model.visible()]
        assert FULL in ids and rid(2) not in ids
        assert_frame(app, "retros-of-session")
        await press(app, pilot, "escape", wait=False)
        assert app.model.view == "retros"  # R replaced the stack: back does not return

    drive(usage_app(seeded_ctx), scenario)


def test_tab_and_shift_tab_cycle_the_three_views_and_the_digit_keys_pick(
    seeded_ctx: Context,
) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        seen = []
        for _ in range(3):
            await press(app, pilot, "tab")
            seen.append(app.model.view)
        assert seen == ["sessions", "retros", "usage"]
        await press(app, pilot, "shift+tab")
        assert app.model.view == "retros"
        await press(app, pilot, "1")
        assert app.model.view == "usage"
        await press(app, pilot, "s", wait=False)  # no sort or state in the usage view
        assert app.model.retro_state is None and app.model.sort == "start"

    drive(usage_app(seeded_ctx), scenario)


def test_the_text_filter_works_in_the_retros_view_and_never_queries(seeded_ctx: Context) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "3")
        before = list(app.model.visible())
        await pilot.press("slash", *rid(2)[3:])
        await pilot.pause()
        assert [r.key for r in app.model.visible()] == [rid(2)] and len(before) > 1
        await pilot.press("escape")

    drive(usage_app(seeded_ctx), scenario)


# -- --focus ---------------------------------------------------------------------------------------


def test_a_focus_on_a_retro_starts_in_its_view_with_the_data_age_and_last_ingest(
    seeded_ctx: Context,
) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        text = assert_frame(app, "retro-focus")
        assert "last ingest:" in text and "data " in text and "old" in text
        await press(app, pilot, "escape")
        assert app.model.view == "usage"

    drive(focused_app(seeded_ctx, FULL), scenario)


def test_a_focus_on_a_session_starts_in_its_view_and_R_works_from_it(seeded_ctx: Context) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        assert app.model.view == "session"
        await press(app, pilot, "R")
        assert app.model.view == "retros" and app.model.retro_session == S2

    drive(focused_app(seeded_ctx, S2[:8]), scenario)


# -- hostile text ----------------------------------------------------------------------------------


def hostile_documents() -> dict[type, dict[str, Any]]:
    rows = [
        {**rrow(rid(n)), "state": text, "reason": text, "key": text, "created_at": text}
        for n, text in enumerate(HOSTILE, 10)
    ]
    detail: dict[str, Any] = {
        "id": RID,
        "state": "[b",
        "summary": "[@click=app.quit]x[/]\x1b]0;title\x07",
        "sessions": [{"ref": text, "session_id": SID} for text in HOSTILE],
        "findings": [{"title": text, "detail": text} for text in HOSTILE],
        "candidates": [{"proposal": text, "target_hint": text} for text in HOSTILE],
        "warnings": list(HOSTILE),
    }
    return {
        readdocs.UsageRequest: usage_doc(("project",)),
        readdocs.RetroListRequest: {"retros": rows, "truncated": False},
        readdocs.RetroShowRequest: detail,
        readdocs.ShowRequest: show_doc(),
    }


def test_hostile_retro_fields_show_as_typed_and_never_reach_a_widget_as_a_str(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("notify was called")

    monkeypatch.setattr(BrowseApp, "notify", boom)
    app, canned = canned_app(monkeypatch, hostile_documents())

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "3")
        text = frame(app)
        assert "\x1b" not in text and "\x07" not in text and "‮" not in text
        assert str_contents(app) == []
        assert "[@click=app.quit]x[/]" in text and "[/x]" in text
        assert "<U+001B>[31mred<U+001B>[0m" in text
        await press(app, pilot, "s")  # a state filter: the canned answer keeps the hostile rows
        await press(app, pilot, "enter")
        assert app.model.view == "retro" and app.is_running
        for keys in (("G",), ("j",), ("g",), ("question_mark",), ("question_mark",)):
            await press(app, pilot, *keys, wait=False)
            text = frame(app)
            assert "\x1b" not in text and "\x07" not in text
            assert str_contents(app) == []
        assert "[@click=app.quit]x[/]" in frame(app) or "[b" in frame(app)
        svg = app.export_screenshot()
        assert "\x1b" not in svg
        refs = [i for i, line in enumerate(app.model.detail_lines()) if line.session_id]
        app.model.move_line(refs[0])
        await press(app, pilot, "enter")  # a hostile ref label still opens its session
        assert app.model.view == "session" and app.model.current.ident == SID
        assert "\x1b" not in frame(app)
        assert "ShowRequest" in canned.calls

    drive(app, scenario)


def test_a_click_on_a_hostile_retro_cell_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    documents = hostile_documents()
    documents[readdocs.RetroListRequest] = {
        "retros": [{**rrow(), "id": "[@click=app.quit]x[/]", "key": "k"}],
        "truncated": False,
    }
    app, canned = canned_app(monkeypatch, documents)

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "3")
        reads = len(canned.calls)
        await pilot.click(ListTable, offset=(4, 1))
        await pilot.pause()
        assert app.return_code is None and app.is_running
        assert app.model.view == "retros" and len(canned.calls) == reads

    drive(app, scenario)


# -- review round 1 --------------------------------------------------------------------------------


def long_documents(count: int = 15, **fields: Any) -> dict[type, dict[str, Any]]:
    documents = hostile_documents()
    findings = [{"title": "x" * 300, "detail": "界" * 120 + " y" * 40} for _ in range(count)]
    documents[readdocs.RetroShowRequest] = {"id": RID, "state": "ok", "findings": findings} | fields
    return documents


def cursor_row_visible(app: BrowseApp) -> bool:
    text = app.model.detail_lines()[app.model.line()].text
    return any(row.startswith("> " + text[:15]) for row in frame(app).splitlines())


@pytest.mark.parametrize("size", [(60, 16), (100, 30)])
def test_the_cursor_line_stays_on_screen_with_long_wrapped_lines(
    monkeypatch: pytest.MonkeyPatch, size: tuple[int, int]
) -> None:
    app, _ = canned_app(monkeypatch, long_documents())

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "3")
        await press(app, pilot, "enter")
        assert app.model.view == "retro" and cursor_row_visible(app)
        count = len(app.model.detail_lines())
        await press(app, pilot, "G", wait=False)
        await pilot.pause()
        assert app.model.line() == count - 1 and cursor_row_visible(app)
        await press(app, pilot, "g", wait=False)
        await pilot.pause()
        for _ in range(count - 1):
            await press(app, pilot, "j", wait=False)
            await pilot.pause()
            assert cursor_row_visible(app), app.model.line()
        for _ in range(count - 1):
            await press(app, pilot, "k", wait=False)
            await pilot.pause()
            assert cursor_row_visible(app), app.model.line()

    drive(app, scenario, size=size)


def test_a_resize_keeps_the_cursor_line_on_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = canned_app(monkeypatch, long_documents())

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "3")
        await press(app, pilot, "enter")
        await press(app, pilot, "G", wait=False)
        await pilot.pause()
        for size in ((60, 16), (100, 30), (70, 20), (60, 16)):
            await pilot.resize_terminal(*size)
            await pilot.pause()
            await pilot.pause()
            assert cursor_row_visible(app), size

    drive(app, scenario)


def test_the_footer_fits_the_smallest_terminal(seeded_ctx: Context) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        last = frame(app).splitlines()[-1]
        assert last.endswith("1-3 views") and "esc back" in last

    drive(usage_app(seeded_ctx), scenario, size=(60, 16))


def test_the_help_fits_the_smallest_terminal_with_the_command_line(seeded_ctx: Context) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "question_mark", wait=False)
        text = frame(app)
        assert "the command line of this view:" in text and "session-audit usage" in text
        assert "dimensions:" in text

    drive(usage_app(seeded_ctx), scenario, size=(60, 16))


def test_a_huge_retro_field_is_cut_and_a_key_press_stays_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = canned_app(monkeypatch, long_documents(3, summary="z" * 2_000_000))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "3")
        await press(app, pilot, "enter")
        start = time.monotonic()
        await press(app, pilot, "j", wait=False)
        await pilot.pause()
        assert time.monotonic() - start < 2.0
        cut = [x.text for x in app.model.detail_lines() if x.text.startswith("summary: zzz")]
        assert len(cut) == 1 and len(cut[0]) <= browsemodel.MAX_LINE_TEXT
        assert any(line.text.endswith(browsemodel.CUT_MARK) for line in app.model.detail_lines())

    drive(app, scenario)


def test_the_note_does_not_outlive_the_line_it_was_about(seeded_ctx: Context) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "enter")
        assert "no session ref on this line" in frame(app)
        await press(app, pilot, "j", wait=False)
        assert "no session ref on this line" not in frame(app)

    drive(focused_app(seeded_ctx, FULL), scenario)


def test_a_failed_retro_read_keeps_the_document_and_shows_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, canned = canned_app(monkeypatch, hostile_documents())

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "3")
        await press(app, pilot, "enter")
        lines = app.model.detail_lines()
        canned.fail.append(CliError("not_found", "retro not found", details={"id": "x"}))
        await press(app, pilot, "r")
        stale = app.model.stale_text()
        assert stale is not None and stale.startswith("STALE:")
        text = frame(app)
        assert "STALE: read failed (retro not found)" in text and "STALE" in text.splitlines()[0]
        assert app.model.detail_lines() == lines
        assert str_contents(app) == []

    drive(app, scenario)


def test_every_retro_view_widget_update_gets_text_in_every_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, canned = canned_app(monkeypatch, hostile_documents())

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        canned.fail.append(RuntimeError("[bold]boom"))
        await press(app, pilot, "3")  # the first read fails: the "no data" message
        assert "no data" in frame(app) and str_contents(app) == []
        await press(app, pilot, "r")  # loading, then the list
        assert str_contents(app) == []
        await press(app, pilot, "enter")
        await press(app, pilot, "enter", wait=False)  # the note
        assert "no session ref" in frame(app) and str_contents(app) == []
        canned.fail.append(RuntimeError("[bold]boom"))
        await press(app, pilot, "r")  # the stale status line
        assert "STALE" in frame(app) and str_contents(app) == []
        await press(app, pilot, "question_mark", wait=False)
        assert str_contents(app) == []

    drive(app, scenario)
