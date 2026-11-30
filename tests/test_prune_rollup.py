"""``prune`` runs the rollup pass when ``rollup.enabled`` is true (#45, PR 4): the gate of the pass
is unchanged, the order is retention then pass under one lease, ``--dry-run`` plans the same counts
and writes nothing, and a failing pass is logged and fails the run."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from session_audit.lease import IngestTarget, acquire
from session_audit.store import open_store

from .eventhelp import message, ts
from .golden import assert_golden
from .ingesthelp import S1, S2, Corpus, TickGateway, ingest, scalar, state_dir_of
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
    assert_golden(real, "prune-rolled")  # a non-null rollup, validated against the schema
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
    buckets = scalar(home, "SELECT COUNT(*) FROM rollups")
    sessions = scalar(home, "SELECT COUNT(*) FROM sessions")
    again = prune(gw, capsys)  # a rolled session is not a candidate again
    assert again["rollup"]["sessions"] == {"rolled": 0, "remaining": 0}
    assert len(rollup_entries(home)) == 1
    # and retention leaves a rolled session that is not expired alone
    assert again["tables"]["sessions"] == 0 and again["tables"]["rollups"] == 0
    assert scalar(home, "SELECT COUNT(*) FROM rollups") == buckets
    assert scalar(home, "SELECT COUNT(*) FROM sessions") == sessions
    assert snapshot(gw, capsys, zones=("UTC", "Asia/Kolkata")) == before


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


def test_a_pass_that_fails_after_a_batch_is_logged_and_the_rest_of_prune_still_runs(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _private_environment: Path,
) -> None:
    from session_audit import rollup as rollup_module
    from session_audit.commands import prune as command
    from session_audit.store import Store

    home = _private_environment
    config(home, OPEN + ENABLED)
    _files, events = vanished(gw, corpus, capsys)
    prune(gw, capsys)
    assert ingest(capsys, gw).code == 0
    real_batch = rollup_module.Pass._apply_batch
    real_pass = rollup_module.run_pass
    real_checkpoint = Store.checkpoint
    real_harness_runs = command.harness_runs
    calls = [0]
    later: list[str] = []
    checkpoints: list[str] = []

    def failing(self: Any, *args: Any) -> str:
        calls[0] += 1
        if calls[0] == 2:
            raise lease_lost()
        return real_batch(self, *args)

    def small(*args: Any, **kwargs: Any) -> Any:
        return real_pass(*args, batch=3, **kwargs)

    def spy_harness_runs(*args: Any, **kwargs: Any) -> Any:
        later.append("harness_runs")
        return real_harness_runs(*args, **kwargs)

    def spy_checkpoint(self: Store) -> Any:
        checkpoints.append("checkpoint")
        return real_checkpoint(self)

    from session_audit.lease import lease_lost

    monkeypatch.setattr(rollup_module.Pass, "_apply_batch", failing)
    monkeypatch.setattr(command, "run_pass", small)
    monkeypatch.setattr(command, "harness_runs", spy_harness_runs)
    monkeypatch.setattr(Store, "checkpoint", spy_checkpoint)
    prunes_before = len([e for e in read_log(home) if e["action"] == "prune"])
    code, out, _err = cli(gw, capsys, "prune", "--json")
    assert code == 1 and "lease" in json.loads(out)["error"]["message"]
    assert later == ["harness_runs"]  # the steps after the pass ran
    assert checkpoints == ["checkpoint"]  # once, on the failure path
    rolled = events - scalar_events(home)
    assert 0 < rolled < events
    ((entry,),) = [rollup_entries(home)]
    assert entry["complete"] is False and entry["events"] == rolled
    assert entry["rows"] == counts(home)[1]
    validate(entry, "session-audit/log.json")
    prunes = [e for e in read_log(home) if e["action"] == "prune"]
    assert len(prunes) == prunes_before + 1  # this run's own entry, written after the failure
    assert prunes[-1]["tables"]["events"] == 0
    # the lease is released
    store = open_store(gw, str(state_dir_of(home)))
    lease = acquire(store, IngestTarget())
    assert lease is not None
    lease.release()
    store.close()
    # and the next prune finishes what was left
    monkeypatch.setattr(rollup_module.Pass, "_apply_batch", real_batch)
    monkeypatch.setattr(command, "run_pass", real_pass)
    again = prune(gw, capsys)
    assert again["rollup"]["complete"] and scalar_events(home) == 0


def test_a_failed_checkpoint_after_a_committed_rollup_still_reports_it_on_stderr(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _private_environment: Path,
) -> None:
    from session_audit.store import Store, unwritable

    home = _private_environment
    config(home, OPEN + ENABLED)
    vanished(gw, corpus, capsys)
    prune(gw, capsys)
    assert ingest(capsys, gw).code == 0

    def busy(self: Store) -> None:
        raise unwritable("a reader holds the log", retryable=True)

    monkeypatch.setattr(Store, "checkpoint", busy)
    code, out, err = cli(gw, capsys, "prune", "--json")
    assert code == 12 and json.loads(out)["error"]["details"]["reason"] == "store_unwritable"
    assert scalar_events(home) == 0 and "rolled 2 sessions" in err


def test_the_lease_is_held_while_the_pass_runs_and_released_after(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _private_environment: Path,
) -> None:
    from session_audit.commands import prune as command
    from session_audit.rollup import Counts

    home = _private_environment
    config(home, OPEN + ENABLED)
    vanished(gw, corpus, capsys)
    seen: list[Any] = []
    other = open_store(gw, str(state_dir_of(home)))

    def fake(store: Any, lease: Any, gateway: Any, *args: Any, **kwargs: Any) -> Counts:
        thread = lease._thread
        seen.append((acquire(other, IngestTarget()), thread is not None and thread.is_alive()))
        seen.append(lease)
        return kwargs["counts"]

    monkeypatch.setattr(command, "run_pass", fake)
    try:
        prune(gw, capsys)
        (taken, renewing), lease = seen
        assert taken is None and renewing  # held and renewed while the pass runs
        assert lease._thread is None or not lease._thread.is_alive()  # the renewal stopped
        after = acquire(other, IngestTarget())
        assert after is not None  # and released
        after.release()
    finally:
        other.close()


def test_a_hung_file_system_call_loses_the_lease_and_the_pass_fails_closed(
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    from session_audit.rollup import RENEW_SLACK_SECONDS

    home = _private_environment
    hang = HangingGateway()
    config(home, OPEN + ENABLED + "  budget: 30m\n")
    _files, events = vanished(hang, corpus, capsys)
    prune(hang, capsys)
    assert ingest(capsys, hang).code == 0
    stranger = OtherProcessGateway(hang)
    other = open_store(stranger, str(state_dir_of(home)))
    taken: list[Any] = []

    def wedge() -> None:
        # the lstat hangs past the budget and the renewal bound: the lease expires and a
        # later ingest takes it
        hang.clock.advance(30 * 60 + RENEW_SLACK_SECONDS + 60)
        taken.append(acquire(other, IngestTarget()))

    hang.on_path_absent = wedge
    try:
        code, out, _err = cli(hang, capsys, "prune", "--json")
        assert code == 1 and "lease" in json.loads(out)["error"]["message"]
        assert taken and taken[0] is not None
        assert scalar_events(home) == events  # nothing was deleted
    finally:
        for lease in taken:
            if lease is not None:
                lease.release()
        other.close()


class OtherProcessGateway(TickGateway):
    """Another process on the same clock: its own pid and start time, so a lease it takes is not
    the one of the process under test."""

    def __init__(self, shared: TickGateway) -> None:
        super().__init__()
        self.clock = shared.clock

    def pid(self) -> int:
        return 2**22 + 7

    def process_start(self, pid: int) -> str | None:
        return "another-process-start"


class HangingGateway(TickGateway):
    """``path_absent`` (the file-system look of the gate) calls ``on_path_absent`` once first."""

    def __init__(self) -> None:
        super().__init__()
        self.on_path_absent: Any = None

    def path_absent(self, path: Any) -> bool:
        hook, self.on_path_absent = self.on_path_absent, None
        if hook is not None:
            hook()
        return super().path_absent(path)


def stamped(prefix: str, when: datetime) -> list[bytes]:
    """One assistant line whose timestamp is ``when`` (UTC)."""
    iso = when.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return [message(f"{prefix}-a", 11).replace(ts(0).encode(), iso.encode())]


def aged(gw: TickGateway, corpus: Corpus, ages: dict[str, timedelta]) -> list[Path]:
    return [
        corpus.write_main(session, stamped(session[:4], gw.now() - age))
        for session, age in ages.items()
    ]


def session_events(home: Path, prefix: str) -> int:
    return int(scalar(home, f"SELECT COUNT(*) FROM events WHERE session_id LIKE '{prefix}%'"))


def marked_and_clean(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], files: list[Path]
) -> None:
    assert ingest(capsys, gw).code == 0
    vanish(files)
    assert ingest(capsys, gw).code == 0
    prune(gw, capsys)  # the marks
    assert ingest(capsys, gw).code == 0  # the clean ingest after them


def test_only_a_session_older_than_after_rolls_and_the_dry_run_agrees(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    home = _private_environment
    config(home, OPEN + ENABLED)  # after: 1d
    marked_and_clean(
        gw,
        capsys,
        aged(gw, corpus, {S1: timedelta(days=3), S2: timedelta(hours=12)}),
    )
    dry = prune(gw, capsys, "--dry-run")
    real = prune(gw, capsys)
    assert dry["rollup"] == real["rollup"]
    assert real["rollup"]["sessions"]["rolled"] == 1
    assert session_events(home, "1111") == 0 and session_events(home, "2222") > 0


def test_nothing_rolls_when_after_is_larger_than_every_session_age(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    home = _private_environment
    config(home, OPEN + "rollup:\n  enabled: true\n  after: 30d\n")
    marked_and_clean(
        gw,
        capsys,
        aged(gw, corpus, {S1: timedelta(days=3), S2: timedelta(hours=12)}),
    )
    events = scalar_events(home)
    dry = prune(gw, capsys, "--dry-run")
    real = prune(gw, capsys)
    assert dry["rollup"] == real["rollup"]
    assert real["rollup"]["sessions"]["rolled"] == 0
    assert scalar_events(home) == events and counts(home)[1] == 0


def test_a_session_aged_exactly_the_retention_cutoff_is_kept_by_retention_and_rolled(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    home = _private_environment
    config(home, "retention:\n  sessions: 2d\n" + ENABLED)
    marked_and_clean(gw, capsys, aged(gw, corpus, {S1: timedelta(days=2)}))
    dry = prune(gw, capsys, "--dry-run")
    real = prune(gw, capsys)
    assert dry["rollup"] == real["rollup"]
    assert real["tables"]["sessions"] == 0  # retention keeps it (age is not below the cutoff)
    assert real["rollup"]["sessions"]["rolled"] == 1  # and the pass rolls it
    assert session_events(home, "1111") == 0 and scalar(home, "SELECT COUNT(*) FROM sessions") == 1


def test_expired_sessions_not_before_is_inclusive(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    from session_audit.retention import epoch_ms, expired_sessions

    home = _private_environment
    when = gw.now() - timedelta(days=2)
    aged(gw, corpus, {S1: timedelta(days=2)})
    assert ingest(capsys, gw).code == 0
    age = epoch_ms(when)
    store = open_store(gw, str(state_dir_of(home)))
    try:
        far = epoch_ms(gw.now())
        assert list(expired_sessions(store.conn, far, not_before_ms=age)) == [S1]
        assert list(expired_sessions(store.conn, far, not_before_ms=age + 1)) == []
    finally:
        store.close()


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
