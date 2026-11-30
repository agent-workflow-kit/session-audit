"""The ``browse`` app in Textual's headless driver (#41, PR 3): frames as plain-text golden files
(``tests/golden/browse``), every key of the usage and session views, the view's document being the
read command's, hostile text, and the app's own safety rules (no markup, no browser, no clipboard,
a crash that prints nothing, the deferred signal, one read at a time).

Two kinds of fixture: a real store seeded like the read commands' golden tests (``seeded``; the
views' documents are what ``readdocs`` returns) and canned documents (``Canned`` stands in for
``Model.run``) for states a store cannot easily be put in. The automatic refresh is off
(``refresh_seconds`` is large); nothing waits on real time except the short reads of the worker
thread."""

from __future__ import annotations

import asyncio
import json
import signal
import threading
from pathlib import Path
from typing import Any

import pytest
from rich.text import Text
from textual.widgets import DataTable, Static

from session_audit import readdocs
from session_audit.browsemodel import Model
from session_audit.command import Context
from session_audit.errors import CliError
from session_audit.interrupt import Signals
from session_audit.tui import app as appmodule
from session_audit.tui.app import ROUNDED_NOTE, TOO_SMALL, BrowseApp, ListTable

from .browsehelp import Canned, assert_frame, drive, frame, settle, start
from .digesthelp import make_ctx
from .ingesthelp import TickGateway
from .schemas import validate
from .test_browsemodel import SID, STORE, load, srow, urow, usage_doc
from .test_browsemodel import make_ctx as canned_ctx
from .test_readdocs_human import seeded
from .test_sessions_show import Corpus

SCHEMAS = {
    "usage": "session-audit/cli/usage.json",
    "sessions": "session-audit/cli/sessions.json",
    "session": "session-audit/cli/show.json",
}
HOSTILE = [
    "\x1b[31mred\x1b[0m",
    "\x1b]8;;http://evil.example\x1b\\link\x1b]8;;\x1b\\",
    "bell\x07",
    "bidi‮evil",
    "zero​width",
    "tag\U000e0041",
    "[/x]",
    "[b",
    "[@click=app.quit]x[/]",
    "$x",
    "[b]bold[/b]",
    "a\nb",
]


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
def store(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> BrowseApp:
    seeded(capsys, gw, home)
    return start(ctx)[1]


async def press(app: BrowseApp, pilot: Any, *keys: str, wait: bool = True) -> None:
    await pilot.press(*keys)
    if wait:
        await settle(app, pilot)


def canned_app(
    monkeypatch: pytest.MonkeyPatch,
    documents: dict[type, dict[str, Any]],
    *,
    first: dict[str, Any] | None = None,
    by: tuple[str, ...] = ("project",),
    delay: float = 0.0,
    **kwargs: Any,
) -> tuple[BrowseApp, Canned]:
    ctx = canned_ctx()
    model = Model(ctx)
    assert model.set_by(by) is None
    load(model, first if first is not None else documents[readdocs.UsageRequest])
    canned = Canned(documents, delay=delay)
    monkeypatch.setattr(Model, "run", staticmethod(canned))
    return BrowseApp(model, ctx, refresh_seconds=3600.0, **kwargs), canned


def show_doc(project: str = "/work/app") -> dict[str, Any]:
    return {
        "session": {"session_id": SID, "project": project},
        "agents": [],
        "usage": [],
        "store": STORE,
    }


def sessions_doc(*rows: dict[str, Any], truncated: bool = False) -> dict[str, Any]:
    return {"sessions": list(rows), "truncated": truncated, "store": STORE}


def all_documents(*projects: str, truncated: bool = False) -> dict[type, dict[str, Any]]:
    return {
        readdocs.UsageRequest: usage_doc(
            ("project",), *[urow(p) for p in projects], truncated=truncated
        ),
        readdocs.SessionsRequest: sessions_doc(*[srow(project=p) for p in projects]),
        readdocs.ShowRequest: show_doc(projects[0] if projects else "/work/app"),
    }


# -- frames ----------------------------------------------------------------------------------------


def test_the_usage_view_and_its_drills_as_frames(store: BrowseApp) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await settle(app, pilot)
        assert_frame(
            app, "usage-empty-window"
        )  # the 30 day window holds nothing of the 2021 corpus
        await press(app, pilot, "t", "t")  # 90 days, then all
        assert_frame(app, "usage-day")
        await press(app, pilot, "b")
        await pilot.press(*"project", "enter")
        await settle(app, pilot)
        assert_frame(app, "usage-project")
        await press(app, pilot, "b")
        await pilot.press(*"project,model", "enter")
        await settle(app, pilot)
        assert_frame(app, "usage-two-dimensions")
        await press(app, pilot, "b")
        await pilot.press(*"project", "enter")
        await settle(app, pilot)
        await press(app, pilot, "j", wait=False)
        await press(app, pilot, "enter")
        assert_frame(app, "usage-drilled-project")
        await press(app, pilot, "enter")
        assert_frame(app, "session-view")
        await press(app, pilot, "escape")
        await press(app, pilot, "escape")
        assert app.model.by == ("project",)

    drive(store, scenario)


def test_the_sessions_view_as_frames(store: BrowseApp) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "2")
        assert_frame(app, "sessions")
        await press(app, pilot, "s")
        assert "--sort tokens" in app.model.cli_line()
        assert_frame(app, "sessions-by-tokens")
        await press(app, pilot, "enter")
        assert app.model.view == "session"
        await press(app, pilot, "escape")
        assert app.model.view == "sessions"

    drive(store, scenario)


def test_an_empty_store_has_its_own_message(gw: TickGateway, ctx: Context) -> None:
    app = start(ctx)[1]

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        text = assert_frame(app, "empty-store")
        assert "no store yet: run session-audit ingest" in text

    drive(app, scenario)


def test_a_too_small_terminal_shows_only_the_message_and_never_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, canned = canned_app(monkeypatch, all_documents("/work/app"))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await pilot.resize_terminal(59, 15)
        await pilot.pause()
        text = assert_frame(app, "too-small")
        assert TOO_SMALL in text and "/work/app" not in text
        await pilot.resize_terminal(60, 16)
        await pilot.pause()
        assert "/work/app" in frame(app) and TOO_SMALL not in frame(app)

    drive(app, scenario, size=(100, 30))
    assert canned.calls == []


def test_a_truncated_list_and_the_rounded_window_are_flagged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    documents = all_documents("/work/app", truncated=True)
    documents[readdocs.UsageRequest] = {**documents[readdocs.UsageRequest], "window_rounded": True}
    app, _ = canned_app(monkeypatch, documents)

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        text = assert_frame(app, "truncated-rounded")
        flat = " ".join(text.split())  # the status line wraps
        assert "more matched: narrow the filter" in flat and ROUNDED_NOTE in flat

    drive(app, scenario)


def test_the_rounded_note_is_the_one_usage_prints() -> None:
    source = (Path(appmodule.__file__).parent.parent / "commands" / "usage.py").read_text()
    assert ROUNDED_NOTE.removeprefix("note: ") in source


def test_a_failed_read_after_a_query_change_is_stale_never_fresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, canned = canned_app(monkeypatch, all_documents("/work/app"))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        canned.fail.append(
            CliError(
                "failed",
                "the store could not be read",
                details={"reason": "store_unwritable", "retryable": True},
            )
        )
        await press(app, pilot, "t")
        text = assert_frame(app, "stale")
        header, status = text.splitlines()[0], text.splitlines()[-2]
        assert "STALE" in header and "loading" not in header
        assert "STALE: read failed (the store could not be read)" in status
        assert "/work/app" in text  # the last data stays, marked
        # only r (or a changed store) tries again; a timer tick does not
        before = len(canned.calls)
        app._tick()  # noqa: SLF001
        await pilot.pause()
        assert len(canned.calls) == before
        await press(app, pilot, "r")
        assert "STALE" not in frame(app)

    drive(app, scenario)


def test_the_help_shows_the_keys_and_the_command_line_and_marks_an_approximate_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    documents = all_documents("/a\nb", "/work/app")
    app, _ = canned_app(monkeypatch, documents)

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "question_mark", wait=False)
        text = assert_frame(app, "help-exact")
        assert "session-audit usage --by project --since 30d --limit 1000" in text
        assert "approximate" not in text
        await press(app, pilot, "question_mark", wait=False)
        await press(app, pilot, "enter")  # drills the first row: its project holds a line break
        await press(app, pilot, "question_mark", wait=False)
        text = frame(app)
        assert "--project=" in text and "<U+000A>" in text
        assert "(approximate: a value was changed for display)" in text
        await press(app, pilot, "escape", wait=False)
        assert "keys" not in frame(app) and "1-3 views" in frame(app)

    drive(app, scenario)


def test_the_filter_narrows_the_loaded_rows_and_never_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, canned = canned_app(monkeypatch, all_documents("/work/app", "/work/other", "/srv/x"))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await pilot.press("slash", *"WORK")
        text = assert_frame(app, "filter")
        assert "/srv/x" not in text and "/work/app" in text and "/WORK_" in text
        assert [r.cells[0] for r in app.model.visible()] == ["/work/app", "/work/other"]
        await pilot.press("enter")
        await pilot.pause()
        assert app.model.text == "WORK"
        await press(app, pilot, "escape", wait=False)
        assert app.model.text == "" and len(app.model.visible()) == 3
        await pilot.press("slash", "backspace", *"zz")
        assert app.model.visible() == ()
        assert "no rows match the filter" in frame(app)
        await pilot.press("escape")
        await pilot.resize_terminal(60, 16)
        await pilot.resize_terminal(100, 30)
        await pilot.press("j", "k", "G", "g", "pagedown", "pageup", "end", "home")
        await pilot.pause()

    drive(app, scenario)
    assert canned.calls == []  # scrolling, resizing and the filter never read the store


# -- keys ------------------------------------------------------------------------------------------


def test_the_cursor_keys_move_the_selection_and_the_detail_follows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = canned_app(monkeypatch, all_documents("/p/1", "/p/2", "/p/3"))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        def at() -> str:
            row = app.model.selected()
            assert row is not None
            return row.cells[0]

        assert at() == "/p/1"
        for keys, expected in (
            (("j",), "/p/2"),
            (("down",), "/p/3"),
            (("j",), "/p/3"),
            (("k",), "/p/2"),
            (("up",), "/p/1"),
            (("G",), "/p/3"),
            (("g",), "/p/1"),
            (("end",), "/p/3"),
            (("home",), "/p/1"),
            (("pagedown",), "/p/3"),
            (("pageup",), "/p/1"),
        ):
            await pilot.press(*keys)
            await pilot.pause()
            assert at() == expected, keys
            table = app.query_one(ListTable)
            assert table.cursor_row == app.model.cursor()
            assert f"key[0]: {expected}" in frame(app)

    drive(app, scenario)


def test_q_and_ctrl_c_quit_and_ctrl_z_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    for keys, code in ((("q",), 0), (("ctrl+c",), 0), (("slash", *"abc", "ctrl+c"), 0)):
        app, _ = canned_app(monkeypatch, all_documents("/work/app"))

        async def scenario(app: BrowseApp, pilot: Any, keys: tuple[str, ...] = keys) -> None:
            await pilot.press(*keys)
            await pilot.pause()

        drive(app, scenario)
        assert app.return_code == code, keys

    app, _ = canned_app(monkeypatch, all_documents("/work/app"))

    async def suspend(app: BrowseApp, pilot: Any) -> None:
        await pilot.press("ctrl+z")
        await pilot.pause()
        assert app.return_code is None and app.is_running

    drive(app, suspend)


def test_back_and_clear_undo_a_drill_and_the_t_key_cycles_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, canned = canned_app(monkeypatch, all_documents("/work/app"))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "enter")
        assert app.model.by == ("session",) and "project=/work/app" in frame(app)
        assert "includes subprojects" in frame(app)
        await press(app, pilot, "c")
        assert app.model.by == ("project",) and "project=" not in frame(app).splitlines()[0]
        await press(app, pilot, "enter")
        await press(app, pilot, "backspace")
        assert app.model.by == ("project",)
        await press(app, pilot, "t")
        assert "last 90d" in frame(app).splitlines()[0]
        await press(app, pilot, "tab")
        assert app.model.view == "sessions"
        await press(app, pilot, "shift+tab")
        assert app.model.view == "usage"
        await press(app, pilot, "r")
        assert canned.calls[-1] == "UsageRequest"

    drive(app, scenario)


def test_a_refused_dimension_shows_its_note_and_a_row_that_cannot_narrow_shows_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    documents = all_documents("/work/app")
    app, _ = canned_app(monkeypatch, documents, by=("tool",))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await pilot.press("b", *"nonsense", "enter")
        await pilot.pause()
        assert "--by" in frame(app).splitlines()[-2]
        await press(app, pilot, "enter")
        assert "does not narrow" in frame(app)

    drive(app, scenario)


# -- the view's document is the command's ------------------------------------------------------


def test_each_view_shows_the_document_readdocs_builds_and_validates(
    store: BrowseApp, ctx: Context
) -> None:
    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await settle(app, pilot)
        for key, view in (("2", "sessions"), ("enter", "session"), ("escape", "sessions")):
            await press(app, pilot, key)
            request = app.model.request()
            expected, _ = {
                "sessions": readdocs.sessions_document,
                "session": readdocs.show_document,
            }[view](ctx, request)
            shown = app.model.current.document
            assert json.dumps(shown, sort_keys=True) == json.dumps(expected, sort_keys=True)
            validate(json.loads(json.dumps(shown)), SCHEMAS[view])
        await press(app, pilot, "1")
        request = app.model.request()
        expected, _ = readdocs.usage_document(ctx, request)
        shown = app.model.current.document
        assert json.dumps(shown, sort_keys=True) == json.dumps(expected, sort_keys=True)
        validate(json.loads(json.dumps(shown)), SCHEMAS["usage"])

    drive(store, scenario)


def test_every_view_change_is_one_read_and_scrolling_is_none(
    store: BrowseApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    original = Model.run

    def counting(ctx: Context, ticket: Any) -> Any:
        calls.append(type(ticket.request).__name__)
        return original(ctx, ticket)

    monkeypatch.setattr(Model, "run", staticmethod(counting))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "2")
        await press(app, pilot, "j", "k", "g", "G", wait=False)
        await pilot.resize_terminal(60, 16)
        await pilot.resize_terminal(100, 30)
        await pilot.pause()
        assert calls == ["SessionsRequest"]
        await press(app, pilot, "enter")
        assert calls == ["SessionsRequest", "ShowRequest"]

    drive(store, scenario)


def test_one_read_runs_at_a_time_across_rapid_view_switches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, canned = canned_app(monkeypatch, all_documents("/work/app"), delay=0.05)

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        for key in ("2", "1", "2", "1", "2", "tab", "1"):
            await pilot.press(key)
        await settle(app, pilot)
        assert app.model.view == "usage" and not app.model.loading()
        assert app.model.stale_text() is None  # a read cancelled by a newer view is not a failure

    drive(app, scenario)
    assert canned.most == 1
    assert not [t for t in threading.enumerate() if t.name == "browse-read" and t.is_alive()]


def test_finish_cancels_the_read_that_runs_and_waits_for_its_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, canned = canned_app(monkeypatch, all_documents("/work/app"), delay=1.0)
    seen: list[Any] = []

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "r", wait=False)
        ticket = app.model._inflight  # noqa: SLF001
        assert ticket is not None and not ticket.cancel.is_set()
        seen.append(ticket)
        await press(app, pilot, "q", wait=False)

    drive(app, scenario)
    app.finish()
    assert seen[0].cancel.is_set()
    assert app._thread is not None and not app._thread.is_alive()  # noqa: SLF001
    assert not [t for t in threading.enumerate() if t.name == "browse-read" and t.is_alive()]


def test_a_second_start_waits_for_the_previous_reader_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    documents = all_documents("/work/app")
    app, _ = canned_app(monkeypatch, documents)
    gate = threading.Event()
    lock = threading.Lock()
    state = {"running": 0, "most": 0, "calls": 0}

    def blocked(ctx: Context, ticket: Any) -> Any:
        with lock:
            state["running"] += 1
            state["calls"] += 1
            state["most"] = max(state["most"], state["running"])
        try:
            gate.wait(5)
            return documents[type(ticket.request)], readdocs.Extras()
        finally:
            with lock:
                state["running"] -= 1

    monkeypatch.setattr(Model, "run", staticmethod(blocked))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        app.model.force()
        ticket = app.model.poll()
        assert ticket is not None
        app._start(ticket)  # noqa: SLF001
        first = app._thread  # noqa: SLF001
        assert first is not None and first.is_alive()
        threading.Timer(0.2, gate.set).start()
        app._start(ticket)  # noqa: SLF001 - joins the first reader before it starts the second
        assert not first.is_alive()
        second = app._thread  # noqa: SLF001
        assert second is not None and second is not first
        second.join(5)
        await asyncio.sleep(0.2)  # the answers of both readers are handled while the screen is up
        await pilot.pause()

    drive(app, scenario)
    assert state["calls"] == 2 and state["most"] == 1


# -- hostile text ----------------------------------------------------------------------------------


def hostile_documents() -> dict[type, dict[str, Any]]:
    return all_documents(*HOSTILE)


def str_contents(app: BrowseApp) -> list[str]:
    """Every widget content that is a plain ``str``: it must be none."""
    found: list[str] = []
    for widget in app.screen.walk_children(with_self=True):
        if isinstance(widget, Static) and isinstance(widget.content, str):
            found.append(f"{widget.id}: {widget.content!r}")
        if isinstance(widget, DataTable):
            for column in widget.columns.values():
                if isinstance(column.label, str):
                    found.append(f"column {column.label!r}")
            for index in range(widget.row_count):
                found += [repr(c) for c in widget.get_row_at(index) if isinstance(c, str)]
    return found


def test_hostile_strings_show_as_typed_and_never_reach_a_widget_as_a_str(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("notify was called")

    monkeypatch.setattr(BrowseApp, "notify", boom)
    app, _ = canned_app(monkeypatch, hostile_documents())

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        for view_keys in ((), ("2",), ("enter",), ("escape",), ("1",)):
            await press(app, pilot, *view_keys)
            text = frame(app)
            assert "\x1b" not in text and "\x07" not in text
            assert "‮" not in text and "​" not in text
            assert str_contents(app) == []
        await press(app, pilot, "1")
        await pilot.press("b", "[", "/", "x", "]", "enter")  # a typed dimension is text too
        await pilot.pause()
        await press(app, pilot, "question_mark", wait=False)
        text = frame(app)
        assert "\x1b" not in text
        svg = app.export_screenshot()
        assert "\x1b" not in svg
        await press(app, pilot, "question_mark", wait=False)
        await press(app, pilot, "t")
        rows = [r.cells[0] for r in app.model.visible()]
        assert "[@click=app.quit]x[/]" in rows and "[/x]" in rows and "[b" in rows
        assert "[@click=app.quit]x[/]" in frame(app)
        assert "<U+001B>[31mred<U+001B>[0m" in frame(app)

    drive(app, scenario)


def test_the_help_with_hostile_values_gives_every_widget_only_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates: list[Any] = []
    original = Static.update

    def spy(self: Static, *args: Any, **kwargs: Any) -> Any:
        updates.extend(args)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Static, "update", spy)
    app, _ = canned_app(monkeypatch, hostile_documents())

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "enter")  # drill a hostile row: its value is in the command line
        updates.clear()
        await press(app, pilot, "question_mark", wait=False)
        assert app._help  # noqa: SLF001
        assert "the command line of this view" in frame(app)
        assert updates and all(isinstance(u, Text) for u in updates), updates
        assert str_contents(app) == []
        assert "\x1b" not in frame(app)

    drive(app, scenario)


def test_a_click_on_a_hostile_cell_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    app, canned = canned_app(monkeypatch, all_documents("[@click=app.quit]x[/]", "/work/app"))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        before = frame(app)
        assert "[@click=app.quit]x[/]" in before
        await pilot.click(ListTable, offset=(4, 1))
        await pilot.click(ListTable, offset=(4, 1))
        await pilot.pause()
        assert app.return_code is None and app.is_running
        assert app.model.view == "usage" and app.model.by == ("project",)
        assert canned.calls == []

    drive(app, scenario)


def test_the_text_filter_and_the_dimension_prompt_show_typed_text_as_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = canned_app(monkeypatch, all_documents("/work/app"))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await pilot.press("slash", "[", "b", "]", "[", "@", "c")
        assert "/[b][@c_" in frame(app)
        assert str_contents(app) == []
        await pilot.press("escape", "b", "[", "/", "x")
        assert "[/x_" in frame(app)
        await pilot.press("escape")

    drive(app, scenario)


# -- the toolkit's own features are off ------------------------------------------------------------


def test_open_url_and_the_clipboard_do_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    import webbrowser

    def boom(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("reached the outside")

    monkeypatch.setattr(webbrowser, "open", boom)
    monkeypatch.setattr(webbrowser, "open_new_tab", boom)
    app, _ = canned_app(monkeypatch, all_documents("/work/app"))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        assert app._driver is not None  # noqa: SLF001
        monkeypatch.setattr(app._driver, "write", boom)  # noqa: SLF001 - OSC 52 would be a write
        monkeypatch.setattr(app._driver, "open_url", boom)  # noqa: SLF001
        app.open_url("http://example.invalid")
        app.copy_to_clipboard("secret")
        assert app.clipboard == ""

    drive(app, scenario)


def test_the_palette_and_text_selection_are_off_and_ctrl_p_does_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert BrowseApp.ENABLE_COMMAND_PALETTE is False and BrowseApp.ALLOW_SELECT is False
    app, _ = canned_app(monkeypatch, all_documents("/work/app"))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        assert app.use_command_palette is False
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert len(app.screen_stack) == 1

    drive(app, scenario)


def test_the_theme_is_ansi_and_no_color_makes_it_monochrome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from textual.filter import Monochrome, NoColor

    monkeypatch.delenv("NO_COLOR", raising=False)
    app, _ = canned_app(monkeypatch, all_documents("/work/app"))
    assert app.theme == "ansi-dark" and app.no_color is False
    assert not [f for f in app._filters if isinstance(f, Monochrome | NoColor)]  # noqa: SLF001
    monkeypatch.setenv("NO_COLOR", "1")
    mono, _ = canned_app(monkeypatch, all_documents("/work/app"))
    assert mono.no_color is True
    assert [f for f in mono._filters if isinstance(f, Monochrome | NoColor)]  # noqa: SLF001


# -- failures --------------------------------------------------------------------------------------


def test_an_exception_ends_the_app_with_exit_1_and_prints_nothing(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    app, _ = canned_app(monkeypatch, all_documents("/work/app"))
    app.refresh_seconds = 0.05

    def poisoned() -> None:
        raise RuntimeError("local value: s3cret-token")

    monkeypatch.setattr(app.model, "poll", poisoned)
    app.run(headless=True, size=(100, 30))
    captured = capfd.readouterr()
    assert app.return_code == 1 and app.crash_type == "RuntimeError"
    assert "s3cret-token" not in captured.out + captured.err
    assert "Traceback" not in captured.out + captured.err
    assert (captured.out, captured.err) == ("", "")


def test_the_crash_overrides_replace_every_printer_of_the_toolkit() -> None:
    import textual.app as toolkit

    for name in ("_fatal_error", "_print_error_renderables", "_handle_exception"):
        assert getattr(BrowseApp, name) is not getattr(toolkit.App, name), name
    assert appmodule.compatible() is True


def test_a_pending_signal_exits_with_128_plus_its_number(monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = canned_app(monkeypatch, all_documents("/work/app"), signal_seconds=0.02)
    signals = Signals()
    app.ctx.interrupts = signals

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        with signals.defer():
            signals.handle(signal.SIGHUP)
        for _ in range(100):
            await asyncio.sleep(0.02)
            if app.return_code is not None:
                break

    drive(app, scenario)
    assert app.return_code == 128 + signal.SIGHUP


def test_a_read_that_raises_marks_the_view_stale_with_the_type_and_the_app_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, canned = canned_app(monkeypatch, all_documents("/work/app"))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        canned.fail.append(ValueError("details that are not shown"))
        await press(app, pilot, "r")
        status = frame(app).splitlines()[-2]
        assert "STALE: read failed (ValueError)" in status and "details" not in status
        assert app.is_running

    drive(app, scenario)


def test_the_boundary_walk_finds_no_raw_identifier_in_a_widget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``Row.key``, ``Row.raw`` and ``DetailLine.session_id`` are identifiers: the app never gives
    them to a widget (the sentinel keys differ from every displayed cell)."""
    documents = all_documents("/work/app")
    app, _ = canned_app(monkeypatch, documents)

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "2")
        for widget in app.screen.walk_children(with_self=True):
            if isinstance(widget, DataTable):
                for index in range(widget.row_count):
                    for cell in widget.get_row_at(index):
                        assert isinstance(cell, Text)
        row = app.model.selected()
        assert row is not None and row.key == SID

    drive(app, scenario)


def test_a_click_selects_a_row_and_enter_drills_that_row(monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = canned_app(monkeypatch, all_documents("/p/1", "/p/2", "/p/3"))

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await pilot.click(ListTable, offset=(4, 3))  # the header is row 0
        await pilot.pause()
        row = app.model.selected()
        assert row is not None and row.cells[0] == "/p/3"
        assert "key[0]: /p/3" in frame(app)
        await press(app, pilot, "enter")
        assert app.model.filters.project == "/p/3"

    drive(app, scenario)


def test_a_tick_or_an_answer_on_an_app_that_is_not_running_does_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``is_running`` guard: once the toolkit shut down, a late timer tick or read answer
    must neither start a read nor touch a widget (that raised ``NoMatches``, an exit 1 after
    ``q``). The app here was never run, so every widget lookup would raise."""
    ctx = canned_ctx()
    canned = Canned(all_documents("/work/app"))
    monkeypatch.setattr(Model, "run", staticmethod(canned))
    model = Model(ctx)
    ticket = model.poll()  # the first read is due: an unguarded tick would start it
    assert ticket is not None
    app = BrowseApp(model, ctx, refresh_seconds=3600.0)
    assert not app.is_running
    app._tick()  # noqa: SLF001
    assert app._thread is None and canned.calls == []  # noqa: SLF001
    document, extras = canned(ctx, ticket)
    app.on_read_done(appmodule.ReadDone(ticket, document, extras))
    app.on_read_failed(appmodule.ReadFailed(ticket, RuntimeError("late")))
    assert app._thread is None  # noqa: SLF001


def test_the_app_is_running_during_a_headless_run_and_not_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard's premise: ``is_running`` is True while the run is active and False once it
    has returned, so a Textual change to that flag fails here, loudly."""
    app, _ = canned_app(monkeypatch, all_documents("/work/app"))
    assert not app.is_running
    seen: list[bool] = []

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        seen.append(app.is_running)

    drive(app, scenario)
    assert seen == [True]
    assert not app.is_running
