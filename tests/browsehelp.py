"""Helpers for the ``browse`` app tests: a headless Textual driver, the screen as plain text and a
store seeded like the read commands' golden tests.

``drive`` runs a scenario against ``BrowseApp`` in Textual's headless test driver at a fixed size
with the automatic refresh off (``refresh_seconds`` is large), so nothing waits on real time.
``frame`` is the rendered screen as plain text, one line per row of the terminal, with trailing
spaces cut: the golden files are made of it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from textual.pilot import Pilot

from session_audit.browsemodel import Model
from session_audit.command import Context
from session_audit.gateway import TerminalInfo
from session_audit.tui.app import BrowseApp

from .ingesthelp import TickGateway

T = TypeVar("T")
SIZE = (100, 30)


def frame(app: BrowseApp) -> str:
    """The screen as plain text (what the terminal would show), trailing blanks cut."""
    strips = app.screen._compositor.render_strips()  # noqa: SLF001 - the rendered lines
    lines = [strip.text.rstrip() for strip in strips]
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
    return model, BrowseApp(model, ctx, refresh_seconds=options.pop("refresh_seconds", 3600.0), **options)


async def settle(app: BrowseApp, pilot: Pilot[None]) -> None:
    """Wait until the worker thread's answer has been handled and the screen redrawn."""
    for _ in range(200):
        await pilot.pause()
        thread = app._thread  # noqa: SLF001
        if (thread is None or not thread.is_alive()) and not app.model.loading():
            await pilot.pause()
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the read did not finish")


def drive(
    app: BrowseApp,
    scenario: Callable[[BrowseApp, Pilot[None]], Awaitable[T]],
    *,
    size: tuple[int, int] = SIZE,
) -> T:
    async def go() -> T:
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            return await scenario(app, pilot)

    return asyncio.run(go())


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

    def terminal(self) -> TerminalInfo:
        return self.terminal_info

    def drop_env_prefix(self, prefix: str) -> list[str]:
        self.events.append(f"drop {prefix}")
        return []

    def run_app(self, app: Any) -> int | None:
        self.events.append("run_app")
        self.apps.append(app)
        if self.app_hook is not None:
            self.app_hook(app)
        return self.app_code
