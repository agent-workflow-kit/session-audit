"""``prune`` and the ``retro_publications`` rows (issue #42, PR 4; interface, Retention): a
final row older than 400 days goes unless it is the newest ``published`` or ``unknown`` row of a
pair whose retro still exists; a ``sending`` row is never touched; ``--dry-run`` counts and writes
nothing; a store from before migration 4200 does not break either run."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

from session_audit import retention

from .ingesthelp import TickGateway, state_dir_of
from .schemas import validate
from .test_prune import NOW_MS, add_retro, open_db, prune

DAY_MS = 86_400_000
OLD = NOW_MS - 401 * DAY_MS
EDGE = NOW_MS - 400 * DAY_MS  # exactly 400 days: not older
RETRO = "ra-aaaaaaaa"


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> TickGateway:
    gateway = TickGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    return gateway


@pytest.fixture
def home(_private_environment: Path) -> Path:
    return _private_environment


def add(conn: sqlite3.Connection, pid: str, **given: Any) -> None:
    values: dict[str, Any] = {
        "id": pid,
        "retro_id": RETRO,
        "retro_key": "9f" * 32,
        "digest_sha256": "51" * 32,
        "target": "chat",
        "target_type": "command",
        "state": "failed",
        "reason": "not_sent",
        "payload_sha256": "ab" * 32,
        "payload_bytes": 100,
        "payload_format": 1,
        "target_sha256": "cd" * 32,
        "include": '["summary"]',
        "actor": "human:me",
        "confirmed": "prompt",
        "day": "2024-01-01",
        "created_at": OLD,
        "finished_at": OLD + 1,
    }
    values.update(given)
    conn.execute(
        f"INSERT INTO retro_publications ({', '.join(values)}) "
        f"VALUES ({', '.join('?' for _ in values)})",
        tuple(values.values()),
    )


def left(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT id FROM retro_publications")}


def with_retro(conn: sqlite3.Connection) -> None:
    add_retro(conn, RETRO, "done", NOW_MS)


def test_the_table_is_reported_in_the_order_after_retro_agents() -> None:
    tables = retention.PRUNE_TABLES
    assert tables[tables.index("retro_agents") + 1] == "retro_publications"


def test_old_final_rows_go_and_the_boundary_stays(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    conn = open_db(home)
    with_retro(conn)
    add(conn, "pb-failaaaa", state="failed")
    add(conn, "pb-cancaaaa", state="canceled", reason="hook_vetoed")
    add(conn, "pb-edgeaaaa", created_at=EDGE)
    add(conn, "pb-newaaaaa", created_at=NOW_MS)
    run = prune(capsys, gw)
    validate(run.doc, "session-audit/cli/prune.json")
    assert run.doc["tables"]["retro_publications"] == 2
    assert left(conn) == {"pb-edgeaaaa", "pb-newaaaaa"}


def test_the_newest_published_or_unknown_row_of_a_pair_with_a_retro_is_kept(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    conn = open_db(home)
    with_retro(conn)
    add(conn, "pb-pub1aaaa", state="published", reason=None, created_at=OLD - 10)
    add(conn, "pb-pub2aaaa", state="published", reason=None, created_at=OLD)
    add(conn, "pb-unk1aaaa", state="unknown", reason="command_failed", created_at=OLD - 5)
    # another pair, newest is unknown
    add(conn, "pb-othpubaa", target="other", state="published", reason=None, created_at=OLD - 9)
    add(conn, "pb-othunkaa", target="other", state="unknown", reason="command_failed")
    run = prune(capsys, gw)
    assert left(conn) == {"pb-pub2aaaa", "pb-othunkaa"}
    assert run.doc["tables"]["retro_publications"] == 3


def test_a_tie_in_created_at_keeps_the_greater_id(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    conn = open_db(home)
    with_retro(conn)
    add(conn, "pb-aaaaaaab", state="published", reason=None)
    add(conn, "pb-aaaaaaac", state="unknown", reason="command_failed")
    prune(capsys, gw)
    assert left(conn) == {"pb-aaaaaaac"}


def test_rows_of_a_pair_whose_retro_is_gone_are_not_kept(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    conn = open_db(home)
    add(conn, "pb-pubaaaaa", state="published", reason=None)
    add(conn, "pb-unkaaaaa", state="unknown", reason="command_failed")
    run = prune(capsys, gw)
    assert left(conn) == set() and run.doc["tables"]["retro_publications"] == 2


def test_a_sending_row_is_never_removed_whatever_its_age_or_lease(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    conn = open_db(home)
    with_retro(conn)
    add(conn, "pb-sendaaaa", state="sending", reason=None, finished_at=None)
    add(
        conn,
        "pb-livesend",
        target="live",
        state="sending",
        reason=None,
        finished_at=None,
        lease_pid=1,
        lease_start="x",
        lease_expires_at=NOW_MS + 10**9,
    )
    run = prune(capsys, gw)
    assert left(conn) == {"pb-sendaaaa", "pb-livesend"}
    assert run.doc["tables"]["retro_publications"] == 0


def test_a_resolved_dead_row_is_final_for_the_rule(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    """A dead ``sending`` row that a run resolved (``unknown/runner_lost``) is an ordinary final
    row: kept as the pair's newest unknown, removed when something newer replaces it."""
    conn = open_db(home)
    with_retro(conn)
    add(conn, "pb-resolved", state="unknown", reason="runner_lost", send_started_at=OLD)
    prune(capsys, gw)
    assert left(conn) == {"pb-resolved"}
    add(conn, "pb-pubnewer", state="published", reason=None, created_at=OLD + 5)
    prune(capsys, gw)
    assert left(conn) == {"pb-pubnewer"}


def test_the_dry_run_counts_and_writes_nothing(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    conn = open_db(home)
    with_retro(conn)
    add(conn, "pb-failaaaa")
    before = list(conn.execute("SELECT * FROM retro_publications"))
    run = prune(capsys, gw, "--dry-run")
    assert run.doc["tables"]["retro_publications"] == 1
    assert list(conn.execute("SELECT * FROM retro_publications")) == before
    real = prune(capsys, gw)
    assert real.doc["tables"] == run.doc["tables"]


def test_audit_jsonl_is_never_touched(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    conn = open_db(home)
    with_retro(conn)
    add(conn, "pb-failaaaa")
    audit = state_dir_of(home) / "audit.jsonl"
    audit.write_text('{"v":1}\n', encoding="ascii")
    audit.chmod(0o600)
    prune(capsys, gw)
    assert audit.read_text(encoding="ascii") == '{"v":1}\n'


@pytest.mark.parametrize("dry", [False, True])
def test_a_store_without_the_table_prunes_with_a_zero(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path, dry: bool
) -> None:
    conn = open_db(home)
    conn.execute("DROP TABLE retro_publications")
    run = prune(capsys, gw, *(["--dry-run"] if dry else []))
    assert run.code == 0 and run.doc["tables"]["retro_publications"] == 0


def test_the_log_entry_carries_the_count(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    import json

    conn = open_db(home)
    add(conn, "pb-failaaaa")
    prune(capsys, gw)
    lines = (state_dir_of(home) / "log.jsonl").read_text(encoding="utf-8").splitlines()
    entry = json.loads(lines[-1])
    assert entry["action"] == "prune" and entry["tables"]["retro_publications"] == 1
    validate(entry, "session-audit/log.json")


def test_the_plan_counts_the_rows_of_a_retro_the_same_plan_deletes(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], home: Path
) -> None:
    conn = open_db(home)
    add_retro(conn, RETRO, "done", NOW_MS - 1000 * DAY_MS)  # old enough for the retro rule
    add(conn, "pb-pubaaaaa", state="published", reason=None)
    add(conn, "pb-failaaaa", state="failed")
    plan = prune(capsys, gw, "--dry-run")
    assert plan.doc["tables"]["retros"] == 1 and plan.doc["tables"]["retro_publications"] == 2
    real = prune(capsys, gw)
    assert real.doc["tables"]["retro_publications"] == 2
    assert real.doc["tables"] == plan.doc["tables"] and left(conn) == set()
