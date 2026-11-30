"""The gateway's terminal methods (``browse``, #41): the terminal it reports, the environment drop
and the app runner. ``FakeGateway`` has the same three methods (``tests/fake_gateway.py``)."""

from __future__ import annotations

import io
import os
import sys
from typing import Any

import pytest

from session_audit.gateway import SystemGateway, TerminalInfo

from .fake_gateway import FakeGateway


def test_terminal_reports_term_and_the_encoding_of_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(sys, "stderr", io.TextIOWrapper(io.BytesIO(), encoding="latin-1"))
    assert SystemGateway().terminal() == TerminalInfo("xterm-256color", "latin-1")


def test_terminal_with_no_term_and_a_stream_without_an_encoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TERM", raising=False)
    monkeypatch.setattr(sys, "stderr", object())
    assert SystemGateway().terminal() == TerminalInfo(None, None)


def test_drop_env_prefix_removes_only_the_matching_names_and_never_returns_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEXTUAL", "debug")
    monkeypatch.setenv("TEXTUAL_LOG", "/x/secret-path")
    monkeypatch.setenv("TEXTUALX", "1")
    monkeypatch.setenv("NOT_TEXTUAL", "keep")
    monkeypatch.setenv("textual_lower", "keep too")  # names are case-sensitive
    names = SystemGateway().drop_env_prefix("TEXTUAL")
    assert names == ["TEXTUAL", "TEXTUALX", "TEXTUAL_LOG"]
    assert "secret-path" not in repr(names)
    assert [k for k in os.environ if k.startswith("TEXTUAL")] == []
    assert os.environ["NOT_TEXTUAL"] == "keep" and os.environ["textual_lower"] == "keep too"
    assert SystemGateway().drop_env_prefix("TEXTUAL") == []


def test_drop_env_names_removes_exactly_the_given_names_and_never_returns_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "20")
    monkeypatch.setenv("LINES", "5")
    monkeypatch.setenv("COLUMNS2", "keep")
    monkeypatch.setenv("MY_LINES", "keep too")
    names = SystemGateway().drop_env_names(("COLUMNS", "LINES", "NOT_SET"))
    assert names == ["COLUMNS", "LINES"]
    assert "COLUMNS" not in os.environ and "LINES" not in os.environ
    assert os.environ["COLUMNS2"] == "keep" and os.environ["MY_LINES"] == "keep too"
    assert SystemGateway().drop_env_names(("COLUMNS", "LINES")) == []


class App:
    def __init__(self, code: int | None) -> None:
        self.return_code = code
        self.ran = 0

    def run(self) -> Any:
        self.ran += 1
        return "ignored"


@pytest.mark.parametrize("code", [None, 0, 143])
def test_run_app_runs_the_app_once_and_returns_its_return_code(code: int | None) -> None:
    app = App(code)
    assert SystemGateway().run_app(app) == code
    assert app.ran == 1


def test_the_fake_gateway_records_instead_of_running() -> None:
    gateway = FakeGateway()
    app = App(7)
    gateway.app_code = 5
    assert gateway.run_app(app) == 5
    assert gateway.apps == [app] and app.ran == 0
    assert gateway.terminal() == TerminalInfo("xterm-256color", "utf-8")
    gateway.dropped_names = ["TEXTUAL_LOG"]
    assert gateway.drop_env_prefix("TEXTUAL") == ["TEXTUAL_LOG"]
    assert gateway.dropped_prefixes == ["TEXTUAL"]
    assert gateway.drop_env_names(("COLUMNS", "LINES")) == []
    assert gateway.dropped_exact == [("COLUMNS", "LINES")]
