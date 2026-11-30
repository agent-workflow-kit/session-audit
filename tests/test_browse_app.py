"""The ``browse`` app in Textual's headless driver (#41, PR 3)."""

from __future__ import annotations

from pathlib import Path

import pytest

from session_audit.command import Context

from .browsehelp import drive, frame, settle, start
from .digesthelp import make_ctx
from .ingesthelp import TickGateway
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


def test_smoke(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    _, app = start(ctx)

    async def scenario(app, pilot):  # type: ignore[no-untyped-def]
        await settle(app, pilot)
        print(frame(app))
        await pilot.press("enter")
        await settle(app, pilot)
        print(frame(app))
        await pilot.press("2")
        await settle(app, pilot)
        print(frame(app))
        await pilot.press("enter")
        await settle(app, pilot)
        print(frame(app))
        await pilot.press("question_mark")
        await pilot.pause()
        print(frame(app))

    drive(app, scenario)
