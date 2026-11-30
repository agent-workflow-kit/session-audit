"""The automatic refresh of ``browse`` through the app (#41, PR 5): the 5 s change check, the stamp,
the dirty flag, the rate limit and the ``STALE`` recovery, against a real store and the fake clock.

The timer runs fast (``refresh_seconds`` 0.1) but the rate limit reads the gateway's monotonic
clock, which only the test moves (``gw.clock.advance``). A store change is a real write
(``add_retro``) that changes the stamp of the real files. Nothing sleeps as synchronization: each
wait polls a condition, bounded; "nothing happened" is asserted after the timer has run a counted
number of ticks. The retros view is used because a change to the store shows in its rows."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from session_audit.browsemodel import Model
from session_audit.command import Context
from session_audit.tui.app import BrowseApp

from .browsehelp import drive, frame, settle, start
from .digesthelp import make_ctx
from .ingesthelp import S1, TickGateway
from .retrohelp import KEY_A, add_retro, rid
from .test_browse_app import press
from .test_readdocs import record_opens
from .test_readdocs_human import seeded
from .test_sessions_show import Corpus

LIMIT = 30.0  # the rate limit's floor, in the fake clock's seconds
TICKS = 3  # timer ticks that count as "a while"
WAIT = 5.0  # the real-time bound of every wait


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


class Watch:
    """Counts the polls (the timer's ticks) and the reads of one app, with a hook per read."""

    def __init__(self, app: BrowseApp, monkeypatch: pytest.MonkeyPatch) -> None:
        self.polls = 0
        self.reads = 0
        self.before: Callable[[int], None] | None = None
        self.after: Callable[[int], None] | None = None
        real_poll = app.model.poll
        real_run = Model.run

        def poll() -> Any:
            self.polls += 1
            return real_poll()

        def run(ctx: Context, ticket: Any) -> Any:
            self.reads += 1
            number = self.reads
            if self.before:
                self.before(number)
            try:
                return real_run(ctx, ticket)
            finally:
                if self.after:
                    self.after(number)

        monkeypatch.setattr(app.model, "poll", poll)
        monkeypatch.setattr(Model, "run", staticmethod(run))


async def until(app: BrowseApp, pilot: Any, condition: Callable[[], bool]) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + WAIT
    while not condition():
        assert loop.time() < end, "the condition never held"
        await pilot.pause()
        await asyncio.sleep(0.01)


async def ticks(app: BrowseApp, pilot: Any, watch: Watch, count: int = TICKS) -> None:
    """Let the timer run ``count`` more times (a bounded wait on the poll counter)."""
    goal = watch.polls + count
    await until(app, pilot, lambda: watch.polls >= goal)


@pytest.fixture
def shown(
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[BrowseApp, Watch]:
    """The retros view of a seeded store, loaded; the clock is at the moment of that read."""
    seeded(capsys, gw, home)
    model, app = start(ctx, refresh_seconds=0.1)
    model.switch("retros")
    ticket = model.poll()
    assert ticket is not None
    document, extras = Model.run(ctx, ticket)
    model.load(ticket, document, extras)
    return app, Watch(app, monkeypatch)


def test_an_unchanged_store_is_never_read_again(
    shown: tuple[BrowseApp, Watch], gw: TickGateway
) -> None:
    app, watch = shown

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        gw.clock.advance(1000)
        await ticks(app, pilot, watch)
        assert watch.reads == 0

    drive(app, scenario)


def test_a_change_inside_the_limit_is_read_when_the_limit_expires(
    shown: tuple[BrowseApp, Watch], gw: TickGateway, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, watch = shown
    opened = record_opens(monkeypatch)

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        await press(app, pilot, "j")  # the selection is the second retro
        keep = app.model.selected()
        assert keep is not None
        add_retro(home, KEY_A, retro_id=rid(9), session=S1, created=9_000)
        gw.clock.advance(LIMIT / 2)
        await ticks(app, pilot, watch)
        assert watch.reads == 0  # the change is seen, the read waits (the dirty flag)
        assert rid(9) not in frame(app)
        gw.clock.advance(LIMIT)
        await until(app, pilot, lambda: watch.reads == 1)
        await settle(app, pilot)
        assert rid(9)[:12] in frame(app) or rid(9) in frame(app)
        now = app.model.selected()
        assert now is not None and now.key == keep.key
        await ticks(app, pilot, watch)
        gw.clock.advance(1000)
        await ticks(app, pilot, watch)
        assert watch.reads == 1  # no change since: no read

    drive(app, scenario)
    assert len(opened) == 1  # one read, one connection (its closing is test_readdocs's)


def test_a_write_during_a_read_is_seen_by_the_next_poll(
    shown: tuple[BrowseApp, Watch], gw: TickGateway, home: Path
) -> None:
    """The stamp is taken before the read starts, so a write that lands during the read leaves
    the stamp different from the one the view holds and is read next."""
    app, watch = shown
    watch.after = lambda number: (
        add_retro(home, KEY_A, retro_id=rid(10), session=S1, created=10_000)
        if number == 1
        else None
    )

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        add_retro(home, KEY_A, retro_id=rid(9), session=S1, created=9_000)
        gw.clock.advance(LIMIT * 2)
        await until(app, pilot, lambda: watch.reads == 1)
        await settle(app, pilot)
        assert rid(10) not in frame(app)  # written after the document was built
        gw.clock.advance(LIMIT * 2)
        await until(app, pilot, lambda: watch.reads == 2)
        await settle(app, pilot)
        assert rid(10)[:12] in frame(app) or rid(10) in frame(app)
        gw.clock.advance(LIMIT * 2)
        await ticks(app, pilot, watch)
        assert watch.reads == 2

    drive(app, scenario)


def test_a_failed_refresh_is_stale_not_retried_by_the_timer_and_recovers_on_a_change(
    shown: tuple[BrowseApp, Watch], gw: TickGateway, home: Path
) -> None:
    app, watch = shown

    def fail(number: int) -> None:
        if number == 1:
            raise ValueError("not shown")

    watch.before = fail

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        add_retro(home, KEY_A, retro_id=rid(9), session=S1, created=9_000)
        gw.clock.advance(LIMIT * 2)
        await until(app, pilot, lambda: watch.reads == 1)
        await settle(app, pilot)
        text = frame(app)
        assert "STALE: read failed (ValueError)" in text and "not shown" not in text
        gw.clock.advance(LIMIT * 10)
        await ticks(app, pilot, watch)
        assert watch.reads == 1  # not retried on a timer
        add_retro(home, KEY_A, retro_id=rid(11), session=S1, created=11_000)
        await until(app, pilot, lambda: watch.reads == 2)
        await settle(app, pilot)
        assert "STALE" not in frame(app)
        assert rid(11)[:12] in frame(app) or rid(11) in frame(app)

    drive(app, scenario)


def test_a_store_created_while_the_empty_state_shows_is_picked_up(
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, app = start(ctx, refresh_seconds=0.1)
    watch = Watch(app, monkeypatch)

    async def scenario(app: BrowseApp, pilot: Any) -> None:
        assert "no store yet" in frame(app)
        await ticks(app, pilot, watch)
        assert watch.reads == 0
        seeded(capsys, gw, home)
        gw.clock.advance(LIMIT * 2)
        await until(app, pilot, lambda: watch.reads == 1)
        await settle(app, pilot)
        assert "no store yet" not in frame(app)

    drive(app, scenario)
