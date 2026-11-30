"""``prune`` runs the rollup pass when ``rollup.enabled`` is true (#45, PR 4): the gate of the pass
is unchanged, the order is retention then pass under one lease, ``--dry-run`` plans the same counts
and writes nothing, and a failing pass is logged and fails the run."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from session_audit.lease import IngestTarget, acquire
from session_audit.store import open_store

from .ingesthelp import Corpus, TickGateway, ingest, scalar, state_dir_of
from .schemas import validate
from .test_rollup_e2e import cli, counts, read_log, snapshot, vanish, wrapped_corpus

OPEN = "retention:\n  sessions: 3650d\n"  # the 2021 test sessions are not expired
ENABLED = "rollup:\n  enabled: true\n  after: 1d\n"


@pytest.fixture
def gw() -> TickGateway:
    return TickGateway()


@pytest.fixture
def corpus(_private_environment: Path) -> Corpus:
    return Corpus(_private_environment)


def config(home: Path, text: str) -> None:
    directory = home / ".config" / "session-audit"
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / "config.yaml"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)


def prune(gw: TickGateway, capsys: pytest.CaptureFixture[str], *flags: str) -> dict[str, Any]:
    code, out, err = cli(gw, capsys, "prune", "--json", *flags)
    assert code == 0, err
    doc: dict[str, Any] = json.loads(out)
    validate(doc, "session-audit/cli/prune.json")
    return doc


def vanished(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str]
) -> tuple[list[Path], int]:
    """Both sessions ingested, then gone from disk and the absence ingested."""
    files = wrapped_corpus(corpus)
    assert ingest(capsys, gw).code == 0
    events = scalar_events(corpus.home)
    vanish(files)
    assert ingest(capsys, gw).doc["complete"]
    return files, events


def scalar_events(home: Path) -> int:
    return int(scalar(home, "SELECT COUNT(*) FROM events"))


def rollup_entries(home: Path) -> list[dict[str, Any]]:
    return [e for e in read_log(home) if e["action"] == "rollup"]


def test_disabled_prune_never_rolls_and_reports_null(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    home = _private_environment
    config(home, OPEN + "rollup:\n  enabled: false\n  after: 1d\n")
    _files, events = vanished(gw, corpus, capsys)
    for _ in range(3):  # three prunes with a clean ingest between: a pass would have rolled
        doc = prune(gw, capsys)
        assert doc["rollup"] is None and doc["tables"]["rollups"] == 0
        assert ingest(capsys, gw).code == 0
    assert prune(gw, capsys, "--dry-run")["rollup"] is None
    assert scalar_events(home) == events and counts(home)[1] == 0
    assert rollup_entries(home) == []
    assert scalar(home, "SELECT COUNT(*) FROM files WHERE gone_seq IS NOT NULL") == 0


def test_an_enabled_prune_rolls_after_the_mark_and_a_clean_ingest_and_every_output_is_exact(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    home = _private_environment
    config(home, OPEN + ENABLED)
    files = wrapped_corpus(corpus)
    assert ingest(capsys, gw).code == 0
    before = snapshot(gw, capsys, zones=("UTC", "Asia/Kolkata"))
    events = scalar_events(home)
    vanish(files)
    assert ingest(capsys, gw).code == 0
    first = prune(gw, capsys)  # marks the files; the gate still holds everything back
    assert first["rollup"]["sessions"] == {"rolled": 0, "remaining": 0}
    assert first["rollup"]["waiting"]["first_seen_gone"] == 2
    assert scalar_events(home) == events and rollup_entries(home) == []
    assert ingest(capsys, gw).code == 0  # the clean full ingest after the mark
    dry = prune(gw, capsys, "--dry-run")
    assert scalar_events(home) == events and counts(home)[1] == 0  # a dry run deletes nothing
    real = prune(gw, capsys)
    assert dry["dry_run"] and not real["dry_run"]
    assert dry["rollup"] == real["rollup"]  # the plan equals the pass
    assert real["rollup"]["sessions"] == {"rolled": 2, "remaining": 0}
    assert real["rollup"]["complete"] and real["rollup"]["events"] == {
        "rolled": events,
        "kept": 0,
    }
    assert dry["tables"] == real["tables"]  # rolled events are not in tables.events
    assert real["tables"]["events"] == 0 and real["tables"]["rollups"] == 0
    assert scalar_events(home) == 0 and counts(home)[1] == real["rollup"]["rows"] > 0
    assert snapshot(gw, capsys, zones=("UTC", "Asia/Kolkata")) == before
    ((entry,),) = [rollup_entries(home)]
    assert (entry["complete"], entry["sessions"], entry["events"], entry["vacuumed"]) == (
        True,
        2,
        events,
        False,
    )
    assert entry["rows"] == real["rollup"]["rows"] and entry["actor"] == "auto:unknown"
    validate(entry, "session-audit/log.json")
    prunes = [e for e in read_log(home) if e["action"] == "prune"]
    assert len(prunes) == 2 and prunes[-1]["tables"]["rollups"] == 0
    again = prune(gw, capsys)  # a rolled session is not a candidate again
    assert again["rollup"]["sessions"] == {"rolled": 0, "remaining": 0}
    assert len(rollup_entries(home)) == 1


def test_a_present_file_or_no_clean_ingest_deletes_nothing(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    home = _private_environment
    config(home, OPEN + ENABLED)
    files = wrapped_corpus(corpus)
    assert ingest(capsys, gw).code == 0
    events = scalar_events(home)
    vanish(files[:2])  # session 2's file stays
    assert ingest(capsys, gw).code == 0
    prune(gw, capsys)
    assert ingest(capsys, gw).code == 0
    out = prune(gw, capsys)["rollup"]
    assert out["sessions"]["rolled"] == 1 and out["waiting"]["present"] == 1
    assert scalar(home, "SELECT COUNT(*) FROM events WHERE session_id LIKE '2222%'") > 0
    assert scalar_events(home) < events
    # a dry-run and a path-limited ingest are not clean full ingests
    vanish(files[2:])
    assert ingest(capsys, gw).code == 0
    prune(gw, capsys)  # marks the second session
    assert ingest(capsys, gw, "--path", str(corpus.root)).code == 0
    before = scalar_events(home)
    out = prune(gw, capsys)["rollup"]
    assert out["waiting"]["no_clean_ingest"] == 1 and out["sessions"]["rolled"] == 0
    assert scalar_events(home) == before


def test_retention_deletes_an_expired_session_before_the_pass_and_the_dry_run_agrees(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    home = _private_environment
    config(home, "retention:\n  sessions: 400d\n" + ENABLED)  # the 2021 sessions are expired
    _files, events = vanished(gw, corpus, capsys)
    dry = prune(gw, capsys, "--dry-run")
    assert dry["tables"]["sessions"] == 2 and dry["tables"]["events"] == events
    assert dry["rollup"]["waiting"] == {
        "present": 0,
        "first_seen_gone": 0,
        "no_clean_ingest": 0,
        "rereading": 0,
    }
    assert dry["rollup"]["sessions"] == {"rolled": 0, "remaining": 0}
    real = prune(gw, capsys)
    assert real["tables"] == dry["tables"] and real["rollup"] == dry["rollup"]
    assert scalar_events(home) == 0 and counts(home)[1] == 0
    assert rollup_entries(home) == []


def test_a_rolled_session_and_its_buckets_go_together_when_retention_expires_it(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    home = _private_environment
    config(home, OPEN + ENABLED)
    _files, _events = vanished(gw, corpus, capsys)
    prune(gw, capsys)
    assert ingest(capsys, gw).code == 0
    rolled = prune(gw, capsys)["rollup"]
    rows = counts(home)[1]
    assert rows == rolled["rows"] > 0
    config(home, "retention:\n  sessions: 400d\n" + ENABLED)
    dry = prune(gw, capsys, "--dry-run")
    assert dry["tables"]["rollups"] == rows and dry["tables"]["sessions"] == 2
    assert dry["rollup"]["sessions"] == {"rolled": 0, "remaining": 0}
    real = prune(gw, capsys)
    assert real["tables"] == dry["tables"]
    assert counts(home) == (0, 0)
    assert scalar(home, "SELECT COUNT(*) FROM sessions") == 0
    assert scalar(home, "SELECT COUNT(*) FROM files") == 0  # no bucket keeps a files row
    assert scalar(home, "SELECT COUNT(*) FROM pruned_sessions") == 2


def test_a_busy_lease_skips_the_pass_with_a_warning_and_a_null_rollup(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    home = _private_environment
    config(home, OPEN + ENABLED)
    _files, events = vanished(gw, corpus, capsys)
    prune(gw, capsys)
    assert ingest(capsys, gw).code == 0
    store = open_store(gw, str(state_dir_of(home)))
    lease = acquire(store, IngestTarget())
    assert lease is not None
    try:
        real = prune(gw, capsys)
        dry = prune(gw, capsys, "--dry-run")
    finally:
        lease.release()
        store.close()
    assert real["rollup"] is None and real["warnings"] == ["ingest_busy"]
    assert dry["rollup"] is None and dry["warnings"] == ["ingest_busy"]
    assert scalar_events(home) == events and rollup_entries(home) == []


def test_the_lease_is_renewed_only_a_little_past_the_budget(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _private_environment: Path,
) -> None:
    from session_audit.commands import prune as command
    from session_audit.rollup import RENEW_SLACK_SECONDS, Counts

    config(_private_environment, OPEN + ENABLED + "  budget: 5m\n")
    wrapped_corpus(corpus)
    ingest(capsys, gw)
    seen: list[tuple[float, float | None, Any]] = []

    def fake(store: Any, lease: Any, gateway: Any, *args: Any, **kwargs: Any) -> Counts:
        seen.append((gateway.monotonic(), lease.renew_until, kwargs["budget"]))
        return kwargs["counts"]

    monkeypatch.setattr(command, "run_pass", fake)
    prune(gw, capsys)
    ((now, until, budget),) = seen
    assert until is not None and budget.total_seconds() == 300
    assert until - now == pytest.approx(300 + RENEW_SLACK_SECONDS, abs=1)


def test_a_pass_that_fails_after_a_batch_is_logged_and_fails_the_run(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _private_environment: Path,
) -> None:
    from session_audit import rollup as rollup_module
    from session_audit.commands import prune as command
    from session_audit.lease import lease_lost

    home = _private_environment
    config(home, OPEN + ENABLED)
    _files, events = vanished(gw, corpus, capsys)
    prune(gw, capsys)
    assert ingest(capsys, gw).code == 0
    real_batch = rollup_module.Pass._apply_batch
    real_pass = rollup_module.run_pass
    calls = [0]

    def failing(self: Any, *args: Any) -> str:
        calls[0] += 1
        if calls[0] == 2:
            raise lease_lost()
        return real_batch(self, *args)

    def small(*args: Any, **kwargs: Any) -> Any:
        return real_pass(*args, batch=3, **kwargs)

    monkeypatch.setattr(rollup_module.Pass, "_apply_batch", failing)
    monkeypatch.setattr(command, "run_pass", small)
    code, out, _err = cli(gw, capsys, "prune", "--json")
    assert code == 1 and "lease" in json.loads(out)["error"]["message"]
    rolled = events - scalar_events(home)
    assert 0 < rolled < events
    ((entry,),) = [rollup_entries(home)]
    assert entry["complete"] is False and entry["events"] == rolled
    assert entry["rows"] == counts(home)[1]
    validate(entry, "session-audit/log.json")
    assert [e for e in read_log(home) if e["action"] == "prune"][-1]["tables"]["events"] == 0
    # the lease is free again and the next prune finishes what was left
    monkeypatch.setattr(rollup_module.Pass, "_apply_batch", real_batch)
    monkeypatch.setattr(command, "run_pass", real_pass)
    again = prune(gw, capsys)
    assert again["rollup"]["complete"] and scalar_events(home) == 0


def test_a_budget_stop_reports_incomplete_and_the_next_prune_resumes(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    home = _private_environment
    config(home, OPEN + ENABLED)
    _files, events = vanished(gw, corpus, capsys)
    prune(gw, capsys)
    assert ingest(capsys, gw).code == 0
    gw.tick = 1000.0  # every clock reading moves 1000 s: the 120 s budget is over after one look
    stopped = prune(gw, capsys)["rollup"]
    gw.tick = 0.0
    assert not stopped["complete"] and stopped["sessions"]["remaining"] >= 1
    assert scalar_events(home) <= events
    entries_after_stop = len(rollup_entries(home))
    done = prune(gw, capsys)["rollup"]
    assert done["complete"] and scalar_events(home) == 0
    assert len(rollup_entries(home)) >= entries_after_stop


def test_the_human_report_names_the_rollup_and_nothing_untrusted(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    home = _private_environment
    config(home, OPEN + ENABLED)
    vanished(gw, corpus, capsys)
    code, out, err = cli(gw, capsys, "prune")
    assert code == 0, err
    assert "rollup: rolled 0 sessions" in out and "first seen gone 2" in out
    code, out, _ = cli(gw, capsys, "prune", "--dry-run")
    assert "rollup: would roll 0 sessions" in out
    config(home, OPEN)
    assert "rollup:" not in cli(gw, capsys, "prune")[1]


def test_a_dry_run_with_no_store_creates_none_and_plans_zero(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    home = _private_environment
    config(home, OPEN + ENABLED)
    doc = prune(gw, capsys, "--dry-run")
    assert doc["rollup"]["complete"] and doc["rollup"]["rows"] == 0
    assert not (state_dir_of(home) / "state.db").exists()


def test_a_dry_run_writes_nothing_to_the_database(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    home = _private_environment
    config(home, OPEN + ENABLED)
    vanished(gw, corpus, capsys)
    prune(gw, capsys)
    assert ingest(capsys, gw).code == 0

    def dump() -> list[Any]:
        conn = sqlite3.connect(state_dir_of(home) / "state.db")
        try:
            return [
                list(conn.execute(f"SELECT * FROM {t} ORDER BY 1"))  # noqa: S608 - fixed names
                for t in ("events", "rollups", "files", "sessions", "meta")
            ]
        finally:
            conn.close()

    before = dump()
    prune(gw, capsys, "--dry-run")
    assert dump() == before
