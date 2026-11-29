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

import pytest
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


# A commented-out example line, as opposed to prose: after the ``# `` it is ``key:`` (optionally
# with one value and a trailing ``# note``) or a list item (``- value`` or ``- key: value``). A
# value is a quoted string, a flow collection or one token without white space, so prose such as
# ``# time_zone: see above`` or ``# Default: the machine's zone.`` is never an example line.
_VALUE = r"""(?:"[^"]*"|'[^']*'|\[[^\]]*\]|\{[^}]*\}|[^\s#"'\[\]{}]\S*)"""
_KEY = r"[A-Za-z_][\w.-]*:"
_KEY_LINE = rf"{_KEY}(?:\s+{_VALUE})?(?:\s+#.*)?\s*"
_EXAMPLE_LINE = re.compile(
    rf"^(?P<indent>\s*)# (?P<body>\s*(?:{_KEY_LINE}|- (?:{_VALUE}|{_KEY_LINE})(?:\s+#.*)?\s*))$"
)


class _MergingLoader(yaml.SafeLoader):
    """Safe loader that merges a mapping key given twice (an active ``hooks: {}`` and the commented
    ``hooks:`` example) instead of keeping only the last."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        result: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=True)
            value = self.construct_object(value_node, deep=True)
            if isinstance(result.get(key), dict) and isinstance(value, dict):
                result[key] = {**result[key], **value}
            elif key not in result or value not in ({}, None):
                result[key] = value
        return result


def uncommented(text: str) -> str:
    """The text with every commented-out example line uncommented (indentation kept), prose
    comments left as comments."""
    lines = []
    for line in text.splitlines():
        match = _EXAMPLE_LINE.match(line)
        lines.append(match.group("indent") + match.group("body") if match else line)
    return "\n".join(lines) + "\n"


def key_paths(node: Any, prefix: str = "") -> set[str]:
    paths: set[str] = set()
    if isinstance(node, dict):
        for name, sub in node.items():
            path = f"{prefix}{name}"
            paths.add(path)
            paths |= key_paths(sub, f"{path}.")
    return paths


def missing_schema_paths(text: str) -> list[str]:
    """Schema key paths the text shows neither as an active key at that path nor as a commented
    example line that sits at that path once uncommented."""
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    shown = key_paths(yaml.load(uncommented(text), Loader=_MergingLoader))  # noqa: S506
    return [path for path in property_paths(schema) if path not in shown]


def test_every_schema_key_is_shown_in_the_example_at_its_path() -> None:
    assert missing_schema_paths(EXAMPLE.read_text(encoding="utf-8")) == []


def test_a_key_shown_only_under_another_parent_does_not_count() -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    assert "\n  timeout: 20m\n" in text and "      timeout: 30s" in text
    # hooks keeps its commented ``timeout: 30s``, but retro.timeout is gone.
    assert missing_schema_paths(text.replace("\n  timeout: 20m\n", "\n", 1)) == ["retro.timeout"]


def test_a_prose_comment_does_not_count_as_a_shown_key() -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    assert "\n# time_zone: UTC\n" in text
    prose = text.replace("\n# time_zone: UTC\n", "\n# time_zone: see above\n", 1)
    assert missing_schema_paths(prose) == ["time_zone"]
    assert missing_schema_paths(prose.replace("# time_zone: see above", "# time_zone: UTC")) == []


def test_a_commented_key_at_the_wrong_indent_does_not_count() -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    assert "\n  # skill_marker: example-marker\n" in text
    moved = text.replace("\n  # skill_marker: example-marker\n", "\n", 1)
    moved += "# skill_marker: example-marker\n"
    assert missing_schema_paths(moved) == ["retro.skill_marker"]


def test_the_example_enables_nothing_that_executes_a_command() -> None:
    config = example()
    assert config.get("hooks", {}) == {}
    assert "schedule" not in config
    retro = config.get("retro", {})
    assert retro.get("plugin_dirs", []) == []
    assert "permission_profile" not in retro
    harness = config.get("harness", {})
    assert harness.get("claude_session_cmd", "claude-session") == "claude-session"
    assert harness.get("agent_spawn_cmd", "agent-spawn") == "agent-spawn"
    assert harness.get("review_run_cmd", "review-run") == "review-run"
    assert harness.get("records", []) == []


def test_the_harness_schema_keys_and_defaults_are_the_models() -> None:
    from session_audit.config import HarnessSettings

    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))["properties"]["harness"]["properties"]
    assert set(schema) == set(HarnessSettings.model_fields)
    defaults = HarnessSettings()
    for name, sub in schema.items():
        assert sub["default"] == list(getattr(defaults, name)) or sub["default"] == getattr(
            defaults, name
        ), name
    assert schema["records"]["items"]["enum"] == ["agent-spawn", "review-run"]


def test_the_example_shows_the_record_keys_at_their_defaults() -> None:
    harness = example()["harness"]
    assert harness["records"] == []
    assert harness["agent_spawn_cmd"] == "agent-spawn"
    assert harness["review_run_cmd"] == "review-run"


def _model_accepts(harness: dict[str, Any]) -> bool:
    from session_audit.config import Settings
    from session_audit.errors import CliError

    try:
        Settings.model_validate({"harness": harness})
    except (CliError, ValueError):
        return False
    return True


def _schema_accepts(harness: dict[str, Any]) -> bool:
    from jsonschema import ValidationError

    try:
        validate({"harness": harness}, "session-audit/config.json")
    except ValidationError:
        return False
    return True


_CMD_CASES: list[tuple[object, bool]] = [
    ("review-run", True),
    ("/opt/bin/rr+1_x.y", True),
    ("x" * 256, True),
    ("x" * 257, False),
    ("", False),
    ("review-run\n", False),
    ("review-run ", False),
    (" review-run", False),
    ("review run", False),
    ("review-run١", False),  # an Arabic-Indic digit is not [0-9]
    ("１", False),  # a full-width digit
    (1, False),
    (True, False),
    (None, False),
    (["review-run"], False),
]
_RECORDS_CASES: list[tuple[object, bool]] = [
    ([], True),
    (["agent-spawn"], True),
    (["review-run"], True),
    (["agent-spawn", "review-run"], True),
    (["review-run", "agent-spawn"], True),
    (["agent-spawn", "agent-spawn"], False),
    (["agent-spawn", "review-run", "agent-spawn"], False),
    ([True], False),
    ([None], False),
    (["Agent-Spawn"], False),
    (["agent-spawn\n"], False),
    (["agent-spawn "], False),
    (["claude-session"], False),
    ("agent-spawn", False),
    ({"agent-spawn": True}, False),
    (True, False),
    (None, False),
]


@pytest.mark.parametrize(("value", "valid"), _CMD_CASES)
def test_the_schema_and_the_model_agree_on_review_run_cmd(value: object, valid: bool) -> None:
    harness = {"review_run_cmd": value}
    assert _model_accepts(harness) is valid
    assert _schema_accepts(harness) is valid


@pytest.mark.parametrize(("value", "valid"), _RECORDS_CASES)
def test_the_schema_and_the_model_agree_on_records(value: object, valid: bool) -> None:
    harness = {"records": value}
    assert _model_accepts(harness) is valid
    assert _schema_accepts(harness) is valid
