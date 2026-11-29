"""Every copy of the retro failure-reason enum in ``schemas/`` lists the interactive reasons (#40),
and the code agrees with them."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from session_audit.errors import REASONS

SCHEMAS = Path(__file__).resolve().parent.parent / "schemas"
NEW = {"agent_spawn_error", "agent_spawn_too_old", "agent_spawn_missing"}


def enums_with(node: Any, member: str, found: list[list[str]]) -> None:
    if isinstance(node, dict):
        values = node.get("enum")
        if isinstance(values, list) and member in values:
            found.append(values)
        for value in node.values():
            enums_with(value, member, found)
    elif isinstance(node, list):
        for value in node:
            enums_with(value, member, found)


def test_the_error_reasons_of_the_code_include_the_interactive_ones() -> None:
    assert NEW <= REASONS["failed"]


def copies(marker: str) -> list[tuple[str, list[str]]]:
    out: list[tuple[str, list[str]]] = []
    for path in sorted(SCHEMAS.rglob("*.json")):
        found: list[list[str]] = []
        enums_with(json.loads(path.read_text(encoding="utf-8")), marker, found)
        out += [(path.name, values) for values in found]
    return out


def test_the_stored_reasons_of_every_schema_copy_include_agent_spawn_error() -> None:
    # The reasons a stored retro can carry; the publication reasons (retro publish, #42) also hold
    # runner_lost but are another enum.
    found = [
        (n, v)
        for n, v in copies("runner_lost")
        if "stdin_incomplete" not in v and "not_sent" not in v  # not a publication enum
    ]
    assert len(found) >= 5
    for name, values in found:
        assert "agent_spawn_error" in values, name
        assert not {"agent_spawn_missing", "agent_spawn_too_old"} & set(values), name  # error only


@pytest.mark.parametrize("member", sorted(NEW))
def test_the_error_reasons_of_every_schema_copy_include_the_new_ones(member: str) -> None:
    found = copies("claude_session_missing")  # the reasons of the ``failed`` error code
    assert found
    for name, values in found:
        if name != "validate.json":  # validate only warns about agent-spawn
            assert member in values, name
