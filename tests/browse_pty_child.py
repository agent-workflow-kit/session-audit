"""Child process of the ``browse`` pty tests that need a changed model:
``python -I browse_pty_child.py crash|slow|hold <marker>`` runs ``session-audit browse`` on the pty it
was started on.

``crash``: the second ``Model.poll`` (the first one after the screen opened, made by the ``r``
key) raises ``RuntimeError`` inside the real Textual driver. ``slow``: every ``Model.run`` after
the first (the read before the screen opens) creates the file ``<marker>`` and lasts 1.5 s.
``hold``: the app does not look at the signals until the handler has run twice, and the handler
creates ``<marker>.1`` and ``<marker>.2`` after the first and the second call, so a test can send
two signals strictly one after the other with the first still being handled."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

from session_audit import browsemodel, cli, interrupt
from session_audit.tui import app as appmodule

mode, marker = sys.argv[1], Path(sys.argv[2])
calls = {"poll": 0, "run": 0}
real_poll = browsemodel.Model.poll
real_run = browsemodel.Model.run


def poll(self: Any) -> Any:
    calls["poll"] += 1
    if mode == "crash" and calls["poll"] > 1:
        raise RuntimeError("local value: s3cret-token")
    return real_poll(self)


def run(ctx: Any, ticket: Any) -> Any:
    calls["run"] += 1
    if mode == "slow" and calls["run"] > 1:
        marker.touch()
        time.sleep(1.5)
    return real_run(ctx, ticket)


real_handle = interrupt.Signals.handle
real_check = appmodule.BrowseApp._check_signals  # noqa: SLF001


def handle(self: Any, signum: int, frame: object = None) -> None:
    real_handle(self, signum, frame)
    calls["handled"] += 1
    Path(f"{marker}.{calls['handled']}").touch()


def check(self: Any) -> None:
    if mode != "hold" or calls["handled"] >= 2:
        real_check(self)


calls["handled"] = 0
if mode == "hold":
    interrupt.Signals.handle = handle  # type: ignore[method-assign]
    appmodule.BrowseApp._check_signals = check  # type: ignore[method-assign]
browsemodel.Model.poll = poll  # type: ignore[method-assign]
browsemodel.Model.run = staticmethod(run)  # type: ignore[method-assign,assignment]
raise SystemExit(cli.main(["browse"]))
