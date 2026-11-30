"""The Textual app of ``browse`` (design.md, Browse TUI, D29). The only module that imports
``textual`` and ``rich`` (``tests/test_boundary.py`` checks it).

Every string reaches a widget as a ``rich.text.Text`` object, never as a ``str`` that could parse
as markup: the model hands out display strings (each stored string went through ``one_line`` once)
and this module only wraps them. The raw identifiers of the model (``Row.key``, ``Row.raw``,
``DetailLine.session_id``, ``Model.store``, ``Model.filters``, ``Model.retro_session`` and
``Model.current``) are never shown and never given to a widget. The app starts no program, writes
no file, opens no browser and writes no clipboard.

Reads run in one worker thread at a time: ``Model.poll`` says what to read, the thread runs
``Model.run`` (one ``readdocs`` call, one ``read_store``) and posts the result back as a message;
a new thread starts only after the previous one has ended.
"""

from __future__ import annotations

import threading
from typing import Any

import textual.app
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.geometry import Size
from textual.message import Message
from textual.widgets import DataTable, Static

from ..browsemodel import Model, Ticket
from ..command import Context
from ..readdocs import Extras
from ..sessionquery import one_line

MIN_WIDTH = 60
MIN_HEIGHT = 16
TOO_SMALL = f"terminal too small ({MIN_WIDTH}x{MIN_HEIGHT} needed)"
MAX_CELL = 40  # a table cell is cut here with an ellipsis; the detail pane shows it whole
JOIN_SECONDS = 5.0
ROUNDED_NOTE = "note: rolled-up totals were windowed by 15-minute slot at a --since/--until bound"
NO_STORE = "no store yet: run session-audit ingest"
THEME = "ansi-dark"

# The private attributes of ``App`` that ``BrowseApp`` overrides or calls to keep Textual's crash
# printer (a traceback with local variables) off the terminal. ``uv tool install`` ignores the
# lock, so an installed Textual can lack them: ``compatible`` is checked before anything is read.
PRIVATE_HOOKS = ("_print_error_renderables", "_handle_exception", "_close_messages_no_wait")

# Every line is at most 60 columns (the smallest supported terminal) so none wraps.
KEYS = (
    "q quit  ctrl+c quit  ? close help",
    "1 usage  2 sessions  3 retros  tab shift+tab switch view",
    "enter open or drill (a retro's session ref: open it)",
    "escape backspace back  c clear the drill filters",
    "j k arrows move  g G first last  / filter  r refresh now",
    "b choose the --by dimensions  t cycle the window",
    "s sessions sort or retros state  R a session's retros",
)
HINTS = "q quit  ? help  / filter  enter open  esc back  1-3 views"  # at most 60 columns
CURSOR = "> "  # the marker of the selected line of a retro view (plain text, so a frame shows it)
BLANK = "  "


def compatible() -> bool:
    """Whether the installed Textual still has the private methods ``BrowseApp`` relies on."""
    return all(callable(getattr(textual.app.App, name, None)) for name in PRIVATE_HOOKS)


def plain(value: str) -> Text:
    """One line of display text, cut at the pane's edge, never markup."""
    return Text(value, no_wrap=True, overflow="ellipsis")


def cell(value: str) -> Text:
    text = Text(value, no_wrap=True, overflow="ellipsis")
    text.truncate(MAX_CELL, overflow="ellipsis")
    return text


class ReadDone(Message):
    """The worker thread's answer: ``ticket`` is what it read."""

    def __init__(self, ticket: Ticket, document: dict[str, Any], extras: Extras) -> None:
        super().__init__()
        self.ticket = ticket
        self.document = document
        self.extras = extras


class ReadFailed(Message):
    def __init__(self, ticket: Ticket, error: BaseException) -> None:
        super().__init__()
        self.ticket = ticket
        self.error = error


class ListTable(DataTable[Text], can_focus=False):
    """The rows of a list view; keys are handled by the app, never by the table."""


class Pane(VerticalScroll, can_focus=False):
    """The detail pane: scrolled by the app's keys and by the mouse wheel."""

    def on_resize(self, event: events.Resize) -> None:
        """The pane has its new size (the lines inside wrap after it): tell the app."""
        app = self.app
        if isinstance(app, BrowseApp):
            app.pane_resized()


class BrowseApp(App[None]):
    """The ``browse`` app: header, one table, a detail pane, a status line and key hints."""

    TITLE = "session-audit browse"
    ENABLE_COMMAND_PALETTE = False
    ALLOW_SELECT = False
    AUTO_FOCUS = ""
    BINDINGS = [Binding("ctrl+c", "quit", "Quit", show=False, priority=True)]
    CSS = """
    Screen { layout: vertical; }
    #header { height: 1; text-style: bold; }
    #body { height: 1fr; }
    #table { height: 2fr; }
    #pane { height: 1fr; border-top: solid $primary; }
    #pane.whole { height: 1fr; border-top: none; }
    #help { height: 1fr; }
    #notice { height: 1fr; }
    #lines { height: auto; }
    #lines Static { height: auto; }
    #status { height: auto; max-height: 3; }
    #footer { height: 1; }
    """

    def __init__(
        self,
        model: Model,
        ctx: Context,
        *,
        refresh_seconds: float = 5.0,
        signal_seconds: float = 0.2,
    ) -> None:
        super().__init__()
        self.model = model
        self.ctx = ctx
        self.refresh_seconds = refresh_seconds
        self.signal_seconds = signal_seconds
        self.crash_type: str | None = None  # the exception type of an internal error
        self.theme = THEME
        self._thread: threading.Thread | None = None
        self._mode: str | None = None  # None, "filter" or "by": the line being typed
        self._buffer = ""
        self._help = False
        self._shown: tuple[Any, ...] | None = None  # what the table was last built from
        self._interrupted = False
        self._built: tuple[Any, ...] | None = None  # the lines the retro Statics were made from
        self._line_widgets: list[Static] = []
        self._marked = 0  # the line that shows the cursor marker

    # -- the toolkit's own features that must not run ---------------------------------------------

    def open_url(self, url: str, *, new_tab: bool = True) -> None:
        """No browser, no child process."""

    def copy_to_clipboard(self, text: str) -> None:
        """No clipboard write (no OSC 52)."""

    def _handle_exception(self, error: Exception) -> None:
        """An unhandled exception ends the app with exit 1; only its type is kept, and nothing is
        printed (the command writes ``internal error (<type>)`` after the terminal is restored)."""
        if self.crash_type is None:
            self.crash_type = type(error).__name__
        self._return_code = 1
        self._close_messages_no_wait()

    def _fatal_error(self) -> None:
        """Textual's traceback printer (with local variables): never."""

    def _print_error_renderables(self) -> None:
        self._exit_renderables.clear()

    # -- layout -----------------------------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(plain(""), id="header", markup=False)
        yield Static(plain(TOO_SMALL), id="notice", markup=False)
        yield Static(Text(""), id="help", markup=False)
        with Vertical(id="body"):
            yield ListTable(id="table", cursor_type="row", zebra_stripes=False)
            yield Pane(
                Static(Text(""), id="detail", markup=False),
                Vertical(id="lines"),  # a retro view: one Static per line, laid out by Textual
                id="pane",
            )
        yield Static(plain(""), id="status", markup=False)
        yield Static(plain(HINTS), id="footer", markup=False)

    def on_mount(self) -> None:
        self.set_interval(self.refresh_seconds, self._tick)
        self.set_interval(self.signal_seconds, self._check_signals)
        self._layout()
        self._render()

    def on_resize(self, event: events.Resize) -> None:
        self._layout(event.size)  # this runs before the toolkit updates ``self.size``

    def pane_resized(self) -> None:
        """The pane changed size: the retro lines wrap anew, so look at the cursor line again once
        they have laid themselves out."""
        if self.model.view == "retro":
            self.call_after_refresh(self._scroll_to_line)

    def _too_small(self, size: Size | None = None) -> bool:
        size = self.size if size is None else size
        return size.width < MIN_WIDTH or size.height < MIN_HEIGHT

    def _layout(self, size: Size | None = None) -> None:
        small = self._too_small(size)
        detail_view = self.model.view in ("session", "retro")
        self.query_one("#notice").display = small
        for name in ("#header", "#status", "#footer"):
            self.query_one(name).display = not small
        self.query_one("#help").display = self._help and not small
        self.query_one("#body").display = not self._help and not small
        self.query_one("#table").display = not detail_view
        self.query_one("#pane").set_class(detail_view, "whole")

    # -- reads ------------------------------------------------------------------------------------

    def _tick(self) -> None:
        """The timer and every change of the view: start the read the model asks for, if any.
        Once the toolkit began to shut down its widgets are going away: a timer tick or a read's
        answer that lands then must not draw (it would raise ``NoMatches``, an exit 1 after a
        ``q``)."""
        if not self.is_running:
            return
        ticket = self.model.poll()
        if ticket is not None:
            self._start(ticket)
        self._render()

    def _start(self, ticket: Ticket) -> None:
        previous = self._thread
        if previous is not None:
            previous.join(JOIN_SECONDS)  # the previous read posted its answer: it is ending
        thread = threading.Thread(
            target=self._read, args=(ticket,), name="browse-read", daemon=True
        )
        self._thread = thread
        thread.start()

    def _read(self, ticket: Ticket) -> None:
        try:
            document, extras = Model.run(self.ctx, ticket)
        except BaseException as error:  # noqa: BLE001 - every failure is the view's STALE mark
            self.post_message(ReadFailed(ticket, error))
            return
        self.post_message(ReadDone(ticket, document, extras))

    def on_read_done(self, message: ReadDone) -> None:
        self.model.load(message.ticket, message.document, message.extras)
        self._tick()

    def on_read_failed(self, message: ReadFailed) -> None:
        self.model.fail(message.ticket, message.error)
        self._tick()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """A click moved the cursor (the keys already told the model): the selection is the row."""
        if event.cursor_row != self.model.cursor() and self.model.visible():
            self.model.move(event.cursor_row)
            self._render_detail()
            self._render_status()

    def finish(self) -> None:
        """After the app ended: stop the read that may still run and wait for it."""
        self.model.cancel()
        thread = self._thread
        if thread is not None:
            thread.join(JOIN_SECONDS)

    def _check_signals(self) -> None:
        signals = self.ctx.interrupts
        if signals is not None and signals.pending and not self._interrupted:
            self._interrupted = True
            self.exit(return_code=signals.exit_code())

    # -- keys -------------------------------------------------------------------------------------

    def on_key(self, event: events.Key) -> None:
        event.stop()
        event.prevent_default()
        key, char = event.key, event.character
        if self._mode is not None:
            self._typed(key, char)
            return
        if self._help:
            if key in ("escape", "question_mark", "backspace", "enter") or char == "q":
                self._help = False
                self._layout()
                self._render()
                if char == "q":
                    self.exit()
            return
        if self._too_small():
            if char == "q":
                self.exit()
            return
        self._command(key, char)

    def _command(self, key: str, char: str | None) -> None:
        model = self.model
        detail = model.view in ("session", "retro")
        if char == "q":
            self.exit()
        elif char == "?":
            self._help = True
            self._layout()
            self._render()
        elif char == "/" and not detail:
            self._begin("filter")
        elif char == "b" and model.view == "usage":
            self._begin("by")
        elif key == "enter":
            model.activate()
            self._changed()
        elif key in ("escape", "backspace"):
            model.back()
            self._changed()
        elif char == "r":
            model.force()
            self._tick()
        elif char in ("1", "2", "3"):
            model.switch(("usage", "sessions", "retros")[int(char) - 1])
            self._changed()
        elif key in ("tab", "shift+tab"):
            model.next_view(1 if key == "tab" else -1)
            self._changed()
        elif char == "R" and model.view == "session":
            model.retros_of_session()
            self._changed()
        elif char == "t" and model.view == "usage":
            model.cycle_window()
            self._changed()
        elif char == "s" and model.view in ("sessions", "retros"):
            model.cycle_option()
            self._changed()
        elif char == "c":
            model.clear()
            self._changed()
        elif key in ("down", "j"):
            self._go(1, detail)
        elif key in ("up", "k"):
            self._go(-1, detail)
        elif key == "pagedown":
            self._go(self._page(), detail)
        elif key == "pageup":
            self._go(-self._page(), detail)
        elif key == "home" or char == "g":
            self._go(None, detail, first=True)
        elif key == "end" or char == "G":
            self._go(None, detail, first=False)

    def _page(self) -> int:
        if self.model.view == "retro":  # the table is hidden: page by the pane
            return max(1, self.query_one("#pane").size.height - 1)
        return max(1, self.query_one("#table").size.height - 2)

    def _go(self, delta: int | None, detail: bool, *, first: bool = True) -> None:
        if self.model.view == "retro":  # a line cursor: enter acts on the line it is on
            at = self.model.line()
            last = len(self.model.detail_lines()) - 1
            target = (0 if first else last) if delta is None else at + delta
            self.model.move_line(target)
            self._render_detail()
            self._render_status()  # the note about the old line goes
            self.call_after_refresh(self._scroll_to_line)
            return
        if detail:
            pane = self.query_one("#pane", Pane)
            if delta is not None:
                pane.scroll_relative(y=delta, animate=False)
            elif first:
                pane.scroll_home(animate=False)
            else:
                pane.scroll_end(animate=False)
            return
        rows = self.model.visible()
        if not rows:
            return
        at = self.model.cursor()
        target = (0 if first else len(rows) - 1) if delta is None else at + delta
        target = min(max(target, 0), len(rows) - 1)
        self.model.move(target)
        self.query_one("#table", ListTable).move_cursor(row=target)
        self._render_detail()
        self._render_status()

    def _changed(self) -> None:
        """The view or its query changed: show it at once, then read what it asks for."""
        self._layout()
        self._tick()

    # -- the line being typed (the filter and the dimensions) -------------------------------------

    def _begin(self, mode: str) -> None:
        self._mode = mode
        self._buffer = self.model.text if mode == "filter" else ""
        self._render_status()

    def _typed(self, key: str, char: str | None) -> None:
        mode = self._mode
        if key == "escape":
            if mode == "filter":
                self.model.set_text_filter("")
            self._mode = None
            self._changed()
            return
        if key == "enter":
            self._mode = None
            if mode == "by":
                parts = [p.strip() for p in self._buffer.split(",") if p.strip()]
                note = self.model.set_by(parts)
                self.model.note = note
            self._changed()
            return
        if key == "backspace":
            self._buffer = self._buffer[:-1]
        elif char is not None and char.isprintable():
            self._buffer += char
        else:
            return
        if mode == "filter":
            self.model.set_text_filter(self._buffer)
            self._render()
        else:
            self._render_status()

    # -- showing the model ------------------------------------------------------------------------

    def _render(self) -> None:
        self._render_header()
        self._render_table()
        self._render_detail()
        self._render_status()
        self._render_help()

    def _render_header(self) -> None:
        model = self.model
        words = ["session-audit browse", model.view]
        crumb = model.breadcrumb()
        if crumb:
            words.append(crumb)
        if model.stale_text() is not None:
            words.append("STALE")
        elif model.loading():
            words.append("loading")
        self.query_one("#header", Static).update(plain(" | ".join(words)))

    def _render_table(self) -> None:
        model = self.model
        if model.view in ("session", "retro"):
            return
        columns, rows = model.columns(), model.visible()
        token = (model.view, columns, rows)
        table = self.query_one("#table", ListTable)
        if (
            self._shown is not None
            and self._shown[0] == token[0]
            and (self._shown[1] == columns and self._shown[2] is rows)
        ):
            return
        self._shown = token
        table.clear(columns=True)
        table.add_columns(*[plain(c) for c in columns])
        for row in rows:
            table.add_row(*[cell(c) for c in row.cells])
        if rows:
            table.move_cursor(row=model.cursor(), animate=False)

    def _empty_message(self) -> str | None:
        model = self.model
        if model.view in ("session", "retro"):
            return None if model.has_data() else self._missing_detail()
        if model.rows() and model.visible():
            return None
        if model.store_missing():
            return NO_STORE
        if not model.has_data():
            return "loading..." if model.stale_text() is None else "no data"
        if model.rows():
            return "no rows match the filter"
        return "no rows"

    def _missing_detail(self) -> str:
        return "loading..." if self.model.stale_text() is None else "no data"

    def _render_detail(self) -> None:
        model = self.model
        message = self._empty_message()
        detail = self.query_one("#detail", Static)
        box = self.query_one("#lines", Vertical)
        retro = model.view == "retro" and message is None
        detail.display = not retro
        box.display = retro
        if retro:
            self._render_retro_lines(box)
            return
        if message is not None:
            body = Text(message)
        else:
            body = Text("\n").join([Text(line.text) for line in model.detail_lines()])
        detail.update(body)

    def _render_retro_lines(self, box: Vertical) -> None:
        """One ``Static`` per line (``Text`` only): Textual wraps and measures each, so the cursor
        line can be scrolled into view exactly. A move only rewrites the two lines it touches."""
        model = self.model
        lines = model.detail_lines()
        at = model.line()
        if self._built is None or self._built is not lines:
            self._built = lines  # keep it: the identity says which document the Statics show
            box.remove_children()
            self._line_widgets = [
                Static(Text((CURSOR if i == at else BLANK) + x.text), markup=False)
                for i, x in enumerate(lines)
            ]
            box.mount(*self._line_widgets)
            self.query_one("#pane", Pane).scroll_home(animate=False)
            self._marked = at
            self.call_after_refresh(self._scroll_to_line)
            return
        if at != self._marked:
            for i in (self._marked, at):
                prefix = CURSOR if i == at else BLANK
                self._line_widgets[i].update(Text(prefix + lines[i].text))
            self._marked = at

    def _scroll_to_line(self) -> None:
        """Keep the retro view's line cursor on screen: the real layout of its Static decides."""
        if self.model.view != "retro" or not self._line_widgets:
            return
        pane = self.query_one("#pane", Pane)
        widget = self._line_widgets[min(self.model.line(), len(self._line_widgets) - 1)]
        top = widget.virtual_region.y + self.query_one("#lines").virtual_region.y
        bottom = top + widget.virtual_region.height
        height = pane.size.height
        if top < pane.scroll_y:
            pane.scroll_to(y=top, animate=False)
        elif bottom > pane.scroll_y + height:
            pane.scroll_to(y=min(top, bottom - height), animate=False)

    def _render_status(self) -> None:
        model = self.model
        if self._mode == "filter":
            line = f"/{model.filter_text()}_"
        elif self._mode == "by":
            line = f"by (one or two, comma separated): {one_line(self._buffer)}_"
        else:
            parts: list[str] = []
            stale = model.stale_text()
            if stale is not None:
                parts.append(stale)
            elif model.loading():
                parts.append("loading...")
            age = model.age_text()
            if age is not None:
                parts.append(age)
            ingest = model.last_ingest_text()
            if ingest is not None:
                parts.append(f"last ingest: {ingest}")
            if model.text:
                parts.append(f"filter: {model.filter_text()}")
            if model.truncated():
                parts.append("more matched: narrow the filter")
            if model.window_rounded():
                parts.append(ROUNDED_NOTE)
            if model.note:
                parts.append(model.note)
            line = " | ".join(parts)
        self.query_one("#status", Static).update(Text(line))

    def _render_help(self) -> None:
        if not self._help:
            return
        model = self.model
        lines = [Text(line) for line in KEYS]
        lines.append(Text(""))
        dims = ", ".join(model.dimensions()) + ", label=<key>"
        lines.append(Text(f"dimensions: {dims}"))
        lines.append(Text(""))
        lines.append(Text("the command line of this view:"))
        lines.append(Text(model.cli_line()))
        if not model.cli_exact():
            lines.append(Text("(approximate: a value was changed for display)"))
        self.query_one("#help", Static).update(Text("\n").join(lines))
