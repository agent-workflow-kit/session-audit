"""Helpers for the ``browse`` app tests: a headless Textual driver, the screen as plain text and a
store seeded like the read commands' golden tests.

``drive`` runs a scenario against ``BrowseApp`` in Textual's headless test driver at a fixed size
with the automatic refresh off (``refresh_seconds`` is large), so nothing waits on real time.
``frame`` is the rendered screen as plain text, one line per row of the terminal, with trailing
spaces cut, with the cells of every scrollbar blanked: the golden files are made of it.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from textual.pilot import Pilot
from textual.scrollbar import ScrollBar

from session_audit import readdocs
from session_audit.browsemodel import Model
from session_audit.command import Context
from session_audit.gateway import TerminalInfo
from session_audit.tui.app import BrowseApp

from .ingesthelp import TickGateway

SIZE = (100, 30)


def frame(app: BrowseApp) -> str:
    """The screen as plain text (what the terminal would show), trailing blanks cut."""
    strips = app.screen._compositor.render_strips()  # noqa: SLF001 - the rendered lines
    lines = [strip.text for strip in strips]
    # The scrollbars' glyphs depend on the toolkit's version: blank the cells of each bar.
    for bar, (region, _clip) in app.screen._compositor.visible_widgets.items():  # noqa: SLF001
        if not isinstance(bar, ScrollBar):
            continue
        for y in range(region.y, min(region.bottom, len(lines))):
            line = lines[y].ljust(region.right)
            lines[y] = line[: region.x] + " " * region.width + line[region.right :]
    lines = [line.rstrip() for line in lines]
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines) + "\n"


def start(ctx: Context, **kwargs: Any) -> tuple[Model, BrowseApp]:
    """A model with its first read done (as ``browse`` does before the screen opens) and its app."""
    model = Model(ctx, **{k: v for k, v in kwargs.items() if k in ("zone", "include_self_improve")})
    ticket = model.poll()
    assert ticket is not None
    document, extras = Model.run(ctx, ticket)
    model.load(ticket, document, extras)
    options = {k: v for k, v in kwargs.items() if k not in ("zone", "include_self_improve")}
    return model, BrowseApp(
        model, ctx, refresh_seconds=options.pop("refresh_seconds", 3600.0), **options
    )


def _idle(app: BrowseApp) -> bool:
    """No read is in flight or running and the document shown answers the current query (a failed
    read leaves the view marked stale, which also counts: nothing more is coming)."""
    thread = app._thread  # noqa: SLF001
    model = app.model
    return (
        (thread is None or not thread.is_alive())
        and model._inflight is None  # noqa: SLF001
        and (not model.loading() or model.stale_text() is not None)
    )


async def settle(app: BrowseApp, pilot: Pilot[None]) -> None:
    """Wait until the worker thread's answer has been handled (no ticket in flight, the view not
    loading), then until the rendered screen is the same in two consecutive captures (the table
    lays itself out after the data arrives, over more than one message). Both waits are bounded."""
    for _ in range(500):
        await pilot.pause()
        if _idle(app):
            break
        await asyncio.sleep(0.01)
    else:
        raise AssertionError("the read did not finish")
    previous = frame(app)
    for _ in range(100):
        await pilot.pause()
        await asyncio.sleep(0.005)
        current = frame(app)
        if current == previous and _idle(app):
            await pilot.pause()
            if frame(app) == current:
                return
            current = frame(app)
        previous = current
    raise AssertionError("the screen did not settle")


def drive[T](
    app: BrowseApp,
    scenario: Callable[[BrowseApp, Pilot[None]], Awaitable[T]],
    *,
    size: tuple[int, int] = SIZE,
) -> T:
    async def go() -> T:
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            result = await scenario(app, pilot)
        # BrowseApp keeps an unhandled exception's type instead of re-raising it
        assert app.crash_type is None, app.crash_type
        return result

    return asyncio.run(go())


GOLDEN_FRAMES = Path(__file__).resolve().parent / "golden" / "browse"


def assert_frame(app: BrowseApp, name: str) -> str:
    """Compare the screen with ``tests/golden/browse/<name>.txt`` (``UPDATE_GOLDEN=1`` rewrites)."""
    text = frame(app)
    path = GOLDEN_FRAMES / f"{name}.txt"
    if os.environ.get("UPDATE_GOLDEN") == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    assert text == path.read_text(encoding="utf-8"), name
    return text


class BrowseGateway(TickGateway):
    """The real file system with a scripted clock, and a scripted terminal and app runner: the
    ``browse`` command runs against a real store without a terminal. ``run_app`` runs nothing
    (``app_hook`` may act on the app); ``events`` records the order of ``drop_env_prefix``,
    ``run_app`` and the reads."""

    def __init__(self) -> None:
        super().__init__()
        self.terminal_info = TerminalInfo("xterm-256color", "utf-8")
        self.events: list[str] = []
        self.apps: list[Any] = []
        self.app_hook: Callable[[Any], None] | None = None
        self.app_code: int | None = None
        self.dropped_exact: list[tuple[str, ...]] = []

    def terminal(self) -> TerminalInfo:
        return self.terminal_info

    def drop_env_prefix(self, prefix: str) -> list[str]:
        self.events.append(f"drop {prefix}")
        return []

    def drop_env_names(self, names: tuple[str, ...]) -> list[str]:
        self.dropped_exact.append(names)
        return []

    def run_app(self, app: Any) -> int | None:
        self.events.append("run_app")
        self.apps.append(app)
        if self.app_hook is not None:
            self.app_hook(app)
        return self.app_code


class Canned:
    """A stand-in for ``Model.run`` that answers from canned documents (by request type) and
    counts the reads; ``delay`` makes a read last, ``fail`` makes the next reads raise."""

    def __init__(self, documents: dict[type, dict[str, Any]], *, delay: float = 0.0) -> None:
        self.documents = documents
        self.delay = delay
        self.calls: list[str] = []
        self.fail: list[BaseException] = []
        self.running = 0
        self.most = 0
        self._lock = threading.Lock()

    def __call__(self, ctx: Context, ticket: Any) -> tuple[dict[str, Any], Any]:
        with self._lock:
            self.running += 1
            self.most = max(self.most, self.running)
            self.calls.append(type(ticket.request).__name__)
        try:
            if self.delay:
                time.sleep(self.delay)
            if self.fail:
                raise self.fail.pop(0)
            return self.documents[type(ticket.request)], readdocs.Extras()
        finally:
            with self._lock:
                self.running -= 1
