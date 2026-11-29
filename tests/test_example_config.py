"""``config.example.yaml`` matches ``schemas/config.json`` and enables nothing that runs a command.

The loader side (the example loads to exactly the defaults) is in ``test_config.py``; here the
file is checked against the schema in-process, every schema key is shown (active or commented),
and the keys that execute programs stay off.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml

from tests.schemas import validate

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config.example.yaml"
SCHEMA = ROOT / "schemas" / "config.json"


def example() -> dict[str, Any]:
    loaded = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict)
    return loaded


def property_paths(node: dict[str, Any], prefix: str = "") -> list[str]:
    paths: list[str] = []
    for name, sub in node.get("properties", {}).items():
        path = f"{prefix}{name}"
        paths.append(path)
        if isinstance(sub, dict):
            paths += property_paths(sub, f"{path}.")
    return paths


def test_the_example_validates_against_the_config_schema() -> None:
    validate(example(), "session-audit/config.json")


def test_every_schema_key_is_shown_in_the_example() -> None:
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    text = EXAMPLE.read_text(encoding="utf-8")
    missing = [
        path
        for path in property_paths(schema)
        if not re.search(rf"^\s*#?\s*{re.escape(path.rsplit('.', 1)[-1])}:", text, re.M)
    ]
    assert missing == []


def test_the_example_enables_nothing_that_executes_a_command() -> None:
    config = example()
    assert config.get("hooks", {}) == {}
    assert "schedule" not in config
    retro = config.get("retro", {})
    assert retro.get("plugin_dirs", []) == []
    assert "permission_profile" not in retro
    assert config.get("harness", {}).get("claude_session_cmd", "claude-session") == "claude-session"
