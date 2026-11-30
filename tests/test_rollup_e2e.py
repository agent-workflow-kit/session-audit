"""The ``rollup`` command end to end (#45, PR 3): real transcripts, real ingests, the real CLI.

The property under test is the one the design rests on: every number the tool prints is the same
before and after the events of a vanished session are rolled up, for every grouping, every zone,
``sessions``, ``show`` and ``export``; and nothing is deleted unless the whole gate (age, files
gone, a clean ingest after the mark) holds."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from session_audit.cli import main
from session_audit.lease import IngestTarget, acquire
from session_audit.store import open_store

from .eventhelp import (
    compaction,
    denial_and_interruption,
    message,
    raw,
    tool_error,
    tool_use,
    turn,
)
from .golden import assert_golden
from .ingesthelp import (
    S1,
    S2,
    Corpus,
    TickGateway,
    connect,
    ingest,
    meta,
    scalar,
    state_dir_of,
)
from .schemas import validate  # noqa: I001


@pytest.fixture
def gw() -> TickGateway:
    return TickGateway()


@pytest.fixture
def corpus(_private_environment: Path) -> Corpus:
    return Corpus(_private_environment)


def rich_main(prefix: str) -> list[bytes]:
    """Messages of two models and a missing one, calls with an error and a denial, turns, a
    compaction, a line with no timestamp, and events in slots far apart."""
    no_time = raw(
        {"type": "assistant", "message": {"id": f"{prefix}-nots", "usage": {"output_tokens": 7}}}
    )
    return [
        message(f"{prefix}-a", 11, t=0),
        message(f"{prefix}-b", 12, t=100, model="model-b", inp=5),
        tool_use(f"{prefix}-t1", f"{prefix}-c1", "Bash", t=200),
        tool_error(f"{prefix}-c1", t=210, uuid=f"{prefix}-e1"),
        tool_use(f"{prefix}-t2", f"{prefix}-c2", "Read", t=1000),
        denial_and_interruption(t=1010, uuid=f"{prefix}-d1", tool_id=f"{prefix}-c2"),
        turn(1234, t=1020, uuid=f"{prefix}-turn1"),
        turn(5, t=1021, uuid=f"{prefix}-turn2"),
        compaction(f"{prefix}-comp", t=2000),
        message(f"{prefix}-c", 13, t=3000, model="model-b"),
        no_time,
    ]


def cli(gw: TickGateway, capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    capsys.readouterr()
    code = main([*argv], gateway=gw, stdin_is_tty=False)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def rollup(gw: TickGateway, capsys: pytest.CaptureFixture[str], *argv: str) -> dict[str, Any]:
    code, out, err = cli(gw, capsys, "rollup", "--json", "--yes", "--after", "1d", *argv)
    assert code == 0, err
    doc: dict[str, Any] = json.loads(out)
    return doc


def wrapped_corpus(corpus: Corpus) -> list[Path]:
    """Two sessions in two projects, one with subagents; returns every file written."""
    return [
        corpus.write_main(S1, rich_main("s1"), project="proj-a"),
        corpus.write_agent(S1, "ag1", rich_main("g1"), project="proj-a"),
        corpus.write_main(S2, rich_main("s2"), project="proj-b"),
    ]


ZONES = ("UTC", "Asia/Kolkata", "Pacific/Chatham", "America/St_Johns")
GROUPS = (
    "day",
    "week",
    "month",
    "model",
    "tool",
    "kind",
    "session",
    "project",
    "entrypoint",
    "day,model",
    "week,tool",
    "month,kind",
    "model,tool",
    "session,day",
    "project,model",
)


# A grouping with no day, week or month does not depend on the zone: one zone is enough.
ZONE_FREE = frozenset(
    {"model", "tool", "kind", "session", "project", "entrypoint", "model,tool", "project,model"}
)


def snapshot(
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    sessions: tuple[str, ...] = (S1, S2),
    zones: tuple[str, ...] = ZONES,
    windows: tuple[tuple[str, str], ...] = (),
) -> dict[str, Any]:
    """Every output the design says stays exact, under every zone: ``usage`` per grouping,
    ``sessions``, ``show`` of each session and both exports. ``flags`` lose ``rolled_up``."""
    out: dict[str, Any] = {}
    for zone in zones:
        for group in GROUPS:
            if group in ZONE_FREE and zone != zones[0]:
                continue
            code, text, err = cli(gw, capsys, "usage", "--json", "--by", group, "--tz", zone)
            assert code == 0, err
            out[f"usage {group} {zone}"] = _plain(json.loads(text))
    for since, until in windows:  # bounds on 15-minute boundaries: exact, never rounded
        for group in ("day,model", "tool", "kind"):
            code, text, err = cli(
                gw, capsys, "usage", "--json", "--by", group, "--since", since, "--until", until
            )
            assert code == 0, err
            out[f"usage {group} {since} {until}"] = _plain(json.loads(text))
            assert json.loads(text)["window_rounded"] is False
    code, text, _ = cli(gw, capsys, "sessions", "--json")
    assert code == 0
    out["sessions"] = _plain(json.loads(text))
    for session in sessions:
        code, text, _ = cli(gw, capsys, "show", session, "--json")
        assert code == 0
        out[f"show {session}"] = _plain(json.loads(text))
    for what in ("sessions", "usage"):
        code, text, _ = cli(gw, capsys, "export", what)
        assert code == 0
        out[f"export {what}"] = [_plain(json.loads(line)) for line in text.splitlines()]
    return out


def _plain(value: Any) -> Any:
    """The document without the ``rolled_up`` flag, which is the one allowed difference."""
    if isinstance(value, dict):
        return {
            k: (
                [f for f in v if f != "rolled_up"]
                if k == "flags" and isinstance(v, list)
                else _plain(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def vanish(files: list[Path]) -> None:
    for path in files:
        path.unlink()


def counts(home: Path) -> tuple[int, int]:
    return scalar(home, "SELECT COUNT(*) FROM events"), scalar(home, "SELECT COUNT(*) FROM rollups")


def test_every_output_is_exact_after_the_events_of_vanished_sessions_roll_up(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    home = _private_environment
    files = wrapped_corpus(corpus)
    assert ingest(capsys, gw).code == 0
    before = snapshot(gw, capsys)
    events_before = counts(home)[0]
    assert events_before > 20 and before["export usage"]
    vanish(files)
    assert ingest(capsys, gw).doc["complete"]  # lists nothing: the files are gone
    first = rollup(gw, capsys)
    assert first["waiting"]["first_seen_gone"] == 2  # S1 and S2 are marked, nothing is deleted
    assert counts(home) == (events_before, 0)
    assert ingest(capsys, gw).code == 0  # the clean ingest after the mark
    second = rollup(gw, capsys)
    assert second["sessions"] == {"rolled": 2, "remaining": 0}
    assert second["complete"] and second["events"]["kept"] == 0
    events_after, rows = counts(home)
    assert events_after == 0 and rows == second["rows"] and 0 < rows < events_before
    assert second["events"]["rolled"] == events_before
    assert snapshot(gw, capsys) == before
    assert scalar(home, "SELECT COUNT(*) FROM sessions WHERE rolled_at IS NOT NULL") == 2
    log = [json.loads(line) for line in (state_dir_of(home) / "log.jsonl").read_text().splitlines()]
    entries = [e for e in log if e["action"] == "rollup"]  # only the pass that rolled logged
    assert len(entries) == 1
    validate(entries[0], "session-audit/log.json")
    assert (entries[0]["sessions"], entries[0]["events"], entries[0]["rows"]) == (
        2,
        events_before,
        rows,
    )
    assert entries[0]["complete"] is True and entries[0]["vacuumed"] is False
    third = rollup(gw, capsys)  # a rolled session is not a candidate again
    assert third["sessions"] == {"rolled": 0, "remaining": 0} and third["events"]["rolled"] == 0


def test_the_flag_rolled_up_appears_and_nothing_else_changes_in_sessions(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str]
) -> None:
    files = wrapped_corpus(corpus)
    ingest(capsys, gw)
    vanish(files)
    ingest(capsys, gw)
    rollup(gw, capsys)
    ingest(capsys, gw)
    rollup(gw, capsys)
    code, text, _ = cli(gw, capsys, "sessions", "--json")
    assert code == 0
    assert all("rolled_up" in row["flags"] for row in json.loads(text)["sessions"])


def test_a_present_file_keeps_the_session_waiting_and_clears_its_mark(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    home = _private_environment
    files = wrapped_corpus(corpus)
    ingest(capsys, gw)
    events = counts(home)[0]
    keep = files[2]  # S2's file stays
    vanish(files[:2])
    ingest(capsys, gw)
    out = rollup(gw, capsys)
    assert out["waiting"] == {
        "present": 1,
        "first_seen_gone": 1,
        "no_clean_ingest": 0,
        "rereading": 0,
    }
    ingest(capsys, gw)
    out = rollup(gw, capsys)
    assert out["sessions"]["rolled"] == 1 and out["waiting"]["present"] == 1
    assert counts(home)[0] < events and keep.exists()
    assert scalar(home, "SELECT COUNT(*) FROM events WHERE session_id = ?", S2) > 0
    assert scalar(home, "SELECT COUNT(*) FROM rollups WHERE session_id = ?", S2) == 0


def test_without_a_clean_ingest_after_the_mark_nothing_is_deleted(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    home = _private_environment
    files = wrapped_corpus(corpus)
    ingest(capsys, gw)
    vanish(files)
    ingest(capsys, gw)
    rollup(gw, capsys)  # marks
    for flags in (["--path", str(corpus.root)], ["--since", "2021-01-01"], ["--dry-run"]):
        ingest(capsys, gw, *flags)  # none of these is a clean full ingest
    out = rollup(gw, capsys)
    assert out["waiting"]["no_clean_ingest"] == 2 and out["warnings"] == ["no_clean_ingest"]
    assert out["events"]["rolled"] == 0 and counts(home)[1] == 0
    ingest(capsys, gw)
    assert rollup(gw, capsys)["sessions"]["rolled"] == 2


def test_a_file_that_returns_unchanged_and_vanishes_again_is_marked_again(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    home = _private_environment
    data = {p: p.read_bytes() for p in wrapped_corpus(corpus)}
    ingest(capsys, gw)
    vanish(list(data))
    ingest(capsys, gw)
    rollup(gw, capsys)  # mark at counter 2
    for path, content in data.items():  # back on disk, byte for byte
        path.write_bytes(content)
    ingest(capsys, gw)  # lists them present: the marks are cleared even though nothing changed
    assert scalar(home, "SELECT COUNT(*) FROM files WHERE gone_seq IS NOT NULL") == 0
    vanish(list(data))
    out = rollup(gw, capsys)  # gone again, marked again: the earlier clean ingest does not count
    assert out["waiting"]["first_seen_gone"] == 2 and counts(home)[1] == 0
    assert rollup(gw, capsys)["waiting"]["no_clean_ingest"] == 2


def test_dry_run_writes_nothing_and_reports_what_a_pass_would_do(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    home = _private_environment
    files = wrapped_corpus(corpus)
    ingest(capsys, gw)
    vanish(files)
    ingest(capsys, gw)
    dry = rollup(gw, capsys, "--dry-run")
    assert dry["dry_run"] and dry["waiting"]["first_seen_gone"] == 2
    assert scalar(home, "SELECT COUNT(*) FROM files WHERE gone_seq IS NOT NULL") == 0  # no marks
    real = rollup(gw, capsys)
    assert real["waiting"] == dry["waiting"]
    ingest(capsys, gw)
    dry = rollup(gw, capsys, "--dry-run")
    dump = [tuple(r) for r in connect(home).execute("SELECT * FROM events ORDER BY id")]
    real = rollup(gw, capsys)
    assert_golden(dry, "rollup-dry-run")
    assert dry["dry_run"] and dry["sessions"] == real["sessions"] == {"rolled": 2, "remaining": 0}
    assert (dry["events"], dry["rows"]) == (real["events"], real["rows"])
    assert dump and counts(home)[0] == 0
    assert meta(home)["clean_ingest_seq"] == 3
    assert_golden(real, "rollup-real", normalize=lambda d: d)


def test_it_needs_confirmation_and_checks_its_flags(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str]
) -> None:
    wrapped_corpus(corpus)
    ingest(capsys, gw)
    code, out, err = cli(gw, capsys, "rollup", "--json")
    assert code == 2 and json.loads(out)["error"]["details"]["reason"] == "confirmation_required"
    assert cli(gw, capsys, "rollup", "--dry-run", "--json")[0] == 0  # needs none
    for flag, value in (("--after", "12h"), ("--after", "4000d"), ("--budget", "3601")):
        code, out, err = cli(gw, capsys, "rollup", "--json", "--yes", flag, value)
        assert code == 2 and json.loads(out)["error"]["details"]["field"] == flag
    assert cli(gw, capsys, "rollup", "--vacuum", "--yes")[0] == 2  # not before the vacuum step


def test_it_exits_0_already_running_when_the_lease_is_held(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    wrapped_corpus(corpus)
    ingest(capsys, gw)
    store = open_store(gw, str(state_dir_of(_private_environment)))
    lease = acquire(store, IngestTarget())
    assert lease is not None
    try:
        out = rollup(gw, capsys)
    finally:
        lease.release()
        store.close()
    assert out["already_running"] and not out["complete"] and out["rows"] == 0
    assert out["sessions"] == {"rolled": 0, "remaining": 0}
    assert os.path.exists(state_dir_of(_private_environment) / "state.db")


# --- the command's edges --------------------------------------------------------------------------


def ready(gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str]) -> list[Path]:
    """Both sessions gone, marked and followed by a clean ingest: the next pass rolls them."""
    files = wrapped_corpus(corpus)
    ingest(capsys, gw)
    vanish(files)
    ingest(capsys, gw)
    rollup(gw, capsys)  # the marks
    ingest(capsys, gw)
    return files


def tty_cli(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, str, str]:
    capsys.readouterr()
    code = main([*argv], gateway=gw, stdin_is_tty=True)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def read_log(home: Path) -> list[dict[str, Any]]:
    lines = (state_dir_of(home) / "log.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def test_a_terminal_is_asked_and_only_y_or_yes_rolls(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _private_environment: Path,
) -> None:
    home = _private_environment
    ready(gw, corpus, capsys)
    events = counts(home)[0]
    asked: list[str] = []
    answers = ["n\n", "", "maybe\n", "y\n"]  # "" is end of input

    def ask(prompt: str, *, limit: int = 64) -> str:
        asked.append(prompt)
        return answers.pop(0)

    monkeypatch.setattr(gw, "ask", ask, raising=False)
    for _ in range(3):
        code, out, err = tty_cli(gw, capsys, "rollup", "--json", "--after", "1d")
        assert (
            code == 2 and json.loads(out)["error"]["details"]["reason"] == "confirmation_required"
        )
        assert counts(home)[0] == events
    assert len(asked) == 3 and "1d" in asked[0] and "cannot be restored" in asked[0]
    code, out, err = tty_cli(gw, capsys, "rollup", "--json", "--after", "1d")
    assert code == 0 and json.loads(out)["sessions"]["rolled"] == 2 and counts(home)[0] == 0
    assert len(asked) == 4


def test_yes_never_asks(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ready(gw, corpus, capsys)

    def ask(prompt: str, *, limit: int = 64) -> str:
        raise AssertionError("asked")

    monkeypatch.setattr(gw, "ask", ask, raising=False)
    assert tty_cli(gw, capsys, "rollup", "--yes", "--json", "--after", "1d")[0] == 0


def test_a_newer_store_is_refused_with_exit_20(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    home = _private_environment
    ready(gw, corpus, capsys)
    conn = connect(home)
    conn.execute("INSERT INTO schema_migrations (number, name, applied_at) VALUES (99999, 'x', 0)")
    conn.commit()
    conn.close()
    events = counts(home)
    code, out, err = cli(gw, capsys, "rollup", "--yes", "--json", "--after", "1d")
    assert code == 20 and json.loads(out)["error"]["details"] == {"reason": "store_newer"}
    assert counts(home) == events


def test_the_human_report_names_the_waiting_sessions_and_the_hint_goes_to_stderr(
    gw: TickGateway, corpus: Corpus, capsys: pytest.CaptureFixture[str]
) -> None:
    files = wrapped_corpus(corpus)
    ingest(capsys, gw)
    vanish(files)
    ingest(capsys, gw)
    rollup(gw, capsys)  # marks
    ingest(capsys, gw, "--path", str(corpus.root))  # not a clean full ingest
    code, out, err = cli(gw, capsys, "rollup", "--yes", "--after", "1d")
    assert code == 0
    assert "2 waiting" in out and "no clean ingest 2" in out and "rolled 0 sessions" in out
    assert "waits for" not in out and "clean full ingest" in err and "session-audit ingest" in err


def test_the_actor_is_in_the_log_entry(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    ready(gw, corpus, capsys)
    code, _out, err = cli(
        gw, capsys, "rollup", "--yes", "--json", "--after", "1d", "--actor", "human:tester"
    )
    assert code == 0, err
    entries = [e for e in read_log(_private_environment) if e["action"] == "rollup"]
    assert len(entries) == 1 and entries[0]["actor"] == "human:tester"


def test_a_pass_that_fails_after_a_batch_still_logs_what_it_rolled(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _private_environment: Path,
) -> None:
    from session_audit import rollup as rollup_module
    from session_audit.commands import rollup as command
    from session_audit.lease import lease_lost

    home = _private_environment
    ready(gw, corpus, capsys)
    events = counts(home)[0]
    real_batch = rollup_module.Pass._apply_batch
    real_pass = rollup_module.run_pass
    calls = [0]

    def failing(self: Any, *args: Any) -> str:
        calls[0] += 1
        if calls[0] == 2:
            raise lease_lost()  # the second batch finds the lease gone
        return real_batch(self, *args)

    def small(*args: Any, **kwargs: Any) -> Any:
        return real_pass(*args, batch=3, **kwargs)

    monkeypatch.setattr(rollup_module.Pass, "_apply_batch", failing)
    monkeypatch.setattr(command, "run_pass", small)
    code, out, err = cli(gw, capsys, "rollup", "--yes", "--json", "--after", "1d")
    assert code == 1 and "lease" in json.loads(out)["error"]["message"]
    rolled = events - counts(home)[0]
    assert 0 < rolled < events
    entries = [e for e in read_log(home) if e["action"] == "rollup"]
    assert len(entries) == 1 and entries[0]["complete"] is False
    assert entries[0]["events"] == rolled and entries[0]["rows"] == counts(home)[1]
    validate(entries[0], "session-audit/log.json")


def test_a_failed_checkpoint_still_reports_what_was_rolled_and_exits_12(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    _private_environment: Path,
) -> None:
    from session_audit.store import Store, unwritable

    home = _private_environment
    ready(gw, corpus, capsys)

    def busy(self: Store) -> None:
        raise unwritable("a reader holds the log", retryable=True)

    monkeypatch.setattr(Store, "checkpoint", busy)
    code, out, err = cli(gw, capsys, "rollup", "--yes", "--json", "--after", "1d")
    assert code == 12 and json.loads(out)["error"]["details"]["reason"] == "store_unwritable"
    assert counts(home)[0] == 0 and "rolled 2 sessions" in err  # committed, and said so
    assert len([e for e in read_log(home) if e["action"] == "rollup"]) == 1


def test_the_lease_is_renewed_only_a_little_past_the_budget(
    gw: TickGateway,
    corpus: Corpus,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from session_audit.commands import rollup as command
    from session_audit.rollup import Counts

    ready(gw, corpus, capsys)
    seen: list[tuple[float, float | None]] = []

    def fake(store: Any, lease: Any, gateway: Any, *args: Any, **kwargs: Any) -> Counts:
        seen.append((gateway.monotonic(), lease.renew_until))
        return kwargs["counts"]

    monkeypatch.setattr(command, "run_pass", fake)
    assert cli(gw, capsys, "rollup", "--yes", "--json", "--after", "1d", "--budget", "5m")[0] == 0
    ((now, until),) = seen
    assert until is not None
    assert until - now == pytest.approx(300 + command.RENEW_SLACK_SECONDS, abs=1)
