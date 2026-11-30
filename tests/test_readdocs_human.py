"""The human output of the five read commands, pinned byte for byte (#41, PR 1).

The ``--json`` documents have golden files; the human tables did not. These files were written
from the commands BEFORE they were rebuilt on ``readdocs`` and must not change with it. Set
``UPDATE_GOLDEN=1`` to rewrite them (review the diff)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from session_audit.cli import main

from .golden import GOLDEN_ROOT
from .ingesthelp import S1, S2, TickGateway, connect
from .retrohelp import KEY_A, add_retro, rid
from .test_sessions_show import Corpus, seed

HUMAN_ROOT = GOLDEN_ROOT / "human"


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> TickGateway:
    gateway = TickGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    return gateway


def seeded(capsys: pytest.CaptureFixture[str], gw: TickGateway, home: Path) -> None:
    seed(Corpus(home), capsys, gw)
    add_retro(home, KEY_A, retro_id=rid(1), session=S1)
    add_retro(
        home,
        KEY_A,
        retro_id=rid(2),
        session=S2,
        state="failed",
        reason="runner_lost",
        created=2_000,
        summary=None,
    )
    add_retro(home, "b" * 64, retro_id=rid(3), session=S1, created=3_000)
    conn = connect(home)  # a stored row that does not fit the layout: listed as a count, not a row
    conn.execute("UPDATE retros SET warnings = '[1]' WHERE id = ?", (rid(3),))
    conn.commit()
    conn.close()


CASES = {
    "usage-project": ["usage", "--by", "project"],
    "usage-day-model": ["usage", "--by", "day,model", "--tz", "UTC"],
    "usage-truncated": ["usage", "--by", "session", "--limit", "1"],
    "sessions": ["sessions"],
    "sessions-tokens": ["sessions", "--sort", "tokens"],
    "sessions-truncated": ["sessions", "--limit", "1"],
    "show": ["show", S1],
    "retro-list": ["retro", "list"],
    "retro-list-state": ["retro", "list", "--state", "failed"],
    "retro-list-truncated": ["retro", "list", "--limit", "1"],
    "retro-show": ["retro", "show", rid(2)],
    "retro-show-done": ["retro", "show", rid(1)],
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_the_human_output_is_unchanged(
    name: str, gw: TickGateway, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    seeded(capsys, gw, _private_environment)
    capsys.readouterr()
    code = main(CASES[name], gateway=gw, stdin_is_tty=False)
    captured = capsys.readouterr()
    assert code == 0, captured.err
    text = f"{captured.out}--- stderr ---\n{captured.err}"
    path = HUMAN_ROOT / f"{name}.txt"
    if os.environ.get("UPDATE_GOLDEN") == "1":
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    assert text == path.read_text(encoding="utf-8")
