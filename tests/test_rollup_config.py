"""``rollup.after`` and ``rollup.budget`` (the pass's config keys), ``Gateway.path_absent`` and the
``rollup`` log entry (#45, PR 3); ``rollup.enabled`` (PR 4, the prune integration)."""

from __future__ import annotations

import errno
import json
import os
from datetime import timedelta
from pathlib import Path

import pytest

from session_audit.gateway import SystemGateway
from session_audit.log import render
from tests.fake_gateway import FakeGateway
from tests.schemas import validate
from tests.test_config import field_of, load, ok, tree, write

DAY = timedelta(days=1)


def test_the_defaults_are_30_days_and_120_seconds() -> None:
    s = ok(tree())
    assert s.rollup.after == 30 * DAY and s.rollup.budget == timedelta(seconds=120)


def test_valid_values_load() -> None:
    gw = tree()
    write(gw, "rollup: {after: 90d, budget: 5m}\n")
    s = ok(gw)
    assert s.rollup.after == 90 * DAY and s.rollup.budget == timedelta(minutes=5)
    write(gw, "rollup: {after: 86400, budget: 3600}\n")  # numbers are seconds
    s = ok(gw)
    assert s.rollup.after == DAY and s.rollup.budget == timedelta(seconds=3600)


@pytest.mark.parametrize(
    ("text", "field"),
    [
        ("rollup: {after: 23h}", "rollup.after"),
        ("rollup: {after: 86399}", "rollup.after"),
        ("rollup: {after: 3651d}", "rollup.after"),
        ("rollup: {after: 0d}", "rollup.after"),
        ("rollup: {after: -1d}", "rollup.after"),
        ("rollup: {after: true}", "rollup.after"),
        ("rollup: {budget: 3601s}", "rollup.budget"),
        ("rollup: {budget: 0}", "rollup.budget"),
        ("rollup: {budget: 1d}", "rollup.budget"),
        ("rollup: {enabled: 1}", "rollup.enabled"),
        ('rollup: {enabled: "on"}', "rollup.enabled"),
        ("rollup: {vacuum: true}", "rollup.vacuum"),
    ],
)
def test_out_of_range_values_and_unknown_keys_are_refused(text: str, field: str) -> None:
    gw = tree()
    write(gw, text + "\n")
    loaded = load(gw)
    assert field_of(loaded) == field


def test_enabled_false_is_the_default_and_true_is_accepted() -> None:
    gw = tree()
    write(gw, "rollup: {enabled: false}\n")
    assert ok(gw).rollup.enabled is False
    assert ok(tree()).rollup.enabled is False
    write(gw, "rollup: {enabled: true, after: 7d, budget: 30s}\n")
    s = ok(gw)
    assert s.rollup.enabled is True and s.rollup.after == 7 * DAY


@pytest.mark.parametrize("value", ["1", '"true"', '"on"', "null", "yes_please", "[true]"])
def test_enabled_must_be_a_yaml_boolean(value: str) -> None:
    gw = tree()
    write(gw, f"rollup: {{enabled: {value}}}\n")
    assert field_of(load(gw)) == "rollup.enabled"
    assert "not available" not in load(gw).error.message  # type: ignore[union-attr]


def test_after_at_or_above_retention_sessions_is_accepted_without_a_warning() -> None:
    gw = tree()
    write(gw, "retention: {sessions: 30d}\nrollup: {enabled: true, after: 90d}\n")
    s = ok(gw)
    assert s.rollup.enabled and s.rollup.after > s.retention.sessions


# --- Gateway.path_absent ------------------------------------------------------------------------


def test_path_absent_is_true_only_for_enoent_and_enotdir(tmp_path: Path) -> None:
    gw = SystemGateway()
    present = tmp_path / "file"
    present.write_text("x")
    assert gw.path_absent(present) is False
    assert gw.path_absent(tmp_path) is False
    assert gw.path_absent(tmp_path / "missing") is True
    assert gw.path_absent(str(tmp_path / "missing" / "deeper")) is True
    assert gw.path_absent(os.fsencode(tmp_path / "missing")) is True
    assert gw.path_absent(present / "below-a-file") is True  # ENOTDIR


def test_path_absent_is_false_for_every_other_failure(tmp_path: Path) -> None:
    gw = SystemGateway()
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    assert gw.path_absent(tmp_path / "loop" / "x") is False  # ELOOP
    assert gw.path_absent(tmp_path / ("n" * 300)) is False  # ENAMETOOLONG
    assert gw.path_absent(str(tmp_path / "nul\0byte")) is False
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    assert gw.path_absent(tmp_path / "dangling") is False  # lstat sees the link itself
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "inner").write_text("x")
    locked.chmod(0)
    try:
        if os.geteuid() != 0:
            assert gw.path_absent(locked / "inner") is False  # EACCES: present for the gate
    finally:
        locked.chmod(0o700)


@pytest.mark.parametrize("code", [errno.EACCES, errno.EIO, errno.ELOOP, errno.ENAMETOOLONG])
def test_path_absent_follows_the_errno_of_lstat(code: int) -> None:
    class Failing(SystemGateway):
        def lstat(self, path: object) -> os.stat_result:
            raise OSError(code, "scripted")

    assert Failing().path_absent("/x") is False


def test_the_fake_gateway_answers_like_the_real_one() -> None:
    gw = FakeGateway()
    gw.add_dir("/r")
    gw.add_file("/r/f", "x")
    assert gw.path_absent("/r/f") is False
    assert gw.path_absent("/r/missing") is True
    assert gw.path_absent("/r/nul\0byte") is False  # not a plain absence, like the real one
    assert gw.path_absent(b"/r/nul\0byte") is False


# --- the log entry ------------------------------------------------------------------------------


def test_the_rollup_log_entry_is_valid_and_closed() -> None:
    entry = {
        "ts": "2026-01-01T00:00:00.000Z",
        "actor": "human:me",
        "action": "rollup",
        "complete": True,
        "sessions": 2,
        "events": 42,
        "rows": 36,
        "vacuumed": False,
    }
    validate(json.loads(render(entry)), "session-audit/log.json")
    with pytest.raises(ValueError):
        render({**entry, "extra": 1})
    with pytest.raises(ValueError):
        render({**entry, "rows": -1})
