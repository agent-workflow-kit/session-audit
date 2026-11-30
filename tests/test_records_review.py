"""Record enrichment, the review-run collection (#43, PR 3): strict parsing and grammar, the
immutability rules and the compare-and-write batches, the states and warnings, the budget and the
row cap, and the ``ingest`` wiring against the fake review-run."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from session_audit import records, rrversion
from session_audit.config import Settings
from session_audit.gateway import CallResult, CallStatus, SystemGateway
from session_audit.harness import Invalid
from session_audit.store import Store, open_store

from .fake_agent_spawn import FakeAgentSpawn
from .fake_agent_spawn import list_doc as as_list_doc
from .fake_agent_spawn import step as as_step
from .fake_agent_spawn import version_step as as_version
from .fake_claude_session import FakeClaudeSession
from .fake_claude_session import version_step as cs_version_step
from .fake_review_run import (
    AGENT,
    CSID,
    FakeReviewRun,
    error_doc,
    list_doc,
    run_doc,
    step,
    version_step,
)
from .ingesthelp import S1, Corpus, connect, ingest, messages, meta, scalar
from .schemas import REVIEW_RUN_SCHEMA_ROOT, validate
from .storehelp import ClockedGateway
from .test_harness import CS1, World
from .test_records import CUTOFF_MS, DAY_MS, NOW, NOW_MS, Quick, Recording, _dt, stamp

DEFS = json.loads((REVIEW_RUN_SCHEMA_ROOT / "defs.json").read_text(encoding="utf-8"))["$defs"]


def rid(n: int) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyz234567"
    return "rr-" + "".join(alphabet[(n >> (5 * i)) & 31] for i in range(8))


def ids(n: int) -> dict[str, Any]:
    """The agent and csession of run ``n``: one agent per run (review-run's exclusive_agent), so
    run 1 has the fake's ``AGENT`` and ``CSID`` and every other run its own."""
    tail = rid(n - 1)[3:]
    return {"agent_id": f"ag-{tail}", "csession_id": f"cs-{tail}"}


def doc(n: int = 1, **changes: Any) -> dict[str, Any]:
    """A finished run created two days ago and finished one day ago."""
    return run_doc(rid(n), created_at=stamp(2), finished_at=stamp(1), changes={**ids(n), **changes})


def running(n: int = 1, **changes: Any) -> dict[str, Any]:
    return run_doc(rid(n), state="running", created_at=stamp(2), changes={**ids(n), **changes})


def parse(document: object) -> tuple[list[records.ReviewRecord], int, bool]:
    text = document if isinstance(document, str) else json.dumps(document)
    return records.parse_review_list(text, now_ms=NOW_MS, cutoff_ms=CUTOFF_MS)


def only(document: dict[str, Any]) -> records.ReviewRecord:
    found, errors, _ = parse(list_doc([document]))
    assert errors == 0 and len(found) == 1, errors
    return found[0]


# --- the pinned grammar -----------------------------------------------------------------------


def test_the_code_grammar_is_the_pinned_one() -> None:
    assert records._REPO.pattern == DEFS["repo_id"]["pattern"][1:-1]
    assert records._PR.pattern == DEFS["pr"]["pattern"][1:-1]
    assert records._SKILL.pattern == DEFS["skill"]["pattern"][1:-1]
    assert records._REVIEW_ID.pattern == DEFS["run_id"]["pattern"][1:-1]
    assert DEFS["repo_id"]["maxLength"] == 255
    assert records.SEVERITIES == tuple(DEFS["severity_counts"]["properties"])
    assert set(DEFS["severity_counts"]["required"]) == set(records.SEVERITIES)


def test_the_kept_columns_are_members_of_the_run_object() -> None:
    members = set(DEFS["run"]["properties"]) | set(DEFS["run_summary"]["properties"])
    assert set(records.REVIEW_COLUMNS) - members == set()
    assert set(records.ReviewRecord.__dataclass_fields__) - {"canonical"} == set(
        records.REVIEW_COLUMNS
    )


def test_the_grammar_maximums_fit_the_table_checks(tmp_path: Path) -> None:
    host = "a.example.com"
    repo = host + "/" + "x" * (255 - len(host) - 1)
    pr = host + "/" + "x" * (266 - len(host) - 1 - 11) + "#1234567890"
    assert len(repo) == 255 and len(pr) == 266
    document = doc(
        1,
        repo=repo,
        pr=pr,
        skill="s" * 128,
        warnings=["w" * 64] * 16,
        state="s" * 64,
    )
    record = only(document)
    gw = ClockedGateway()
    store = open_store(gw, str(tmp_path / "state"))
    try:
        with store.transaction() as conn:
            conn.execute(records._REVIEW_UPSERT, record.values())
        assert store.conn.execute("SELECT COUNT(*) FROM review_records").fetchone()[0] == 1
    finally:
        store.close()


# --- the document -----------------------------------------------------------------------------


def test_a_valid_list_keeps_every_run_with_millisecond_times() -> None:
    found, errors, truncated = parse(list_doc([doc(1), running(2), doc(3, state="failed")]))
    assert errors == 0 and not truncated and len(found) == 3
    record = found[0]
    assert record.run_id == rid(1) and record.agent_id == AGENT and record.csession_id == CSID
    assert record.state == "done" and record.mode == "headless" and record.exit_code == 0
    assert record.verdict == "comment" and record.risk == "low" and record.coverage_status == "full"
    assert json.loads(record.severity_counts or "") == {
        "blocker": 0,
        "major": 1,
        "minor": 2,
        "nit": 0,
        "info": 1,
        "unspecified": 0,
    }
    assert record.created_at == NOW_MS - 2 * DAY_MS and record.finished_at == NOW_MS - DAY_MS
    assert record.teardown == "done" and record.warnings == "[]"


def test_an_unfinished_run_has_null_summary_columns_and_a_failed_one_too() -> None:
    record = only(running())
    assert record.phase == "session" and record.exit_code is None and record.finished_at is None
    assert record.verdict is record.risk is record.coverage_status is record.severity_counts is None
    failed = only(doc(2, state="failed", summary=None, exit_code=16, reason="timeout"))
    assert failed.verdict is None and failed.exit_code == 16


def test_unknown_members_are_ignored_and_unkept_text_is_never_stored() -> None:
    hostile = "‮SECRET\x1b[31m"
    record = only(doc(1, labels=[hostile], extra=hostile, failure={"tool": hostile}))
    assert hostile not in repr(record) and "SECRET" not in repr(record)


def test_the_truncated_flag_is_read() -> None:
    assert parse(list_doc([doc(1)], truncated=True))[2] is True


@pytest.mark.parametrize(
    "document",
    [
        [],
        {"runs": []},
        {"runs": {}, "truncated": False},
        {"runs": [], "truncated": "false"},
        {"runs": [], "truncated": 0},
        {"runs": None, "truncated": False},
        "null",
        "[]",
        "",
        "{",
    ],
)
def test_a_document_that_is_not_a_runs_array_is_invalid(document: object) -> None:
    with pytest.raises(Invalid):
        parse(document)


def test_a_duplicate_key_nan_or_nesting_makes_the_document_invalid() -> None:
    for text in (
        '{"runs": [], "runs": [], "truncated": false}',
        '{"runs": [], "truncated": false, "x": NaN}',
        '{"runs": [], "truncated": false, "x": ' + "[" * 10000 + "]" * 10000 + "}",
        '{"runs": [], "truncated": false, "x": ' + "9" * 5000 + "}",
    ):
        try:
            found, errors, _ = parse(text)
        except Invalid:
            continue
        assert (found, errors) == ([], 0)  # a huge integer in an unkept member is ignored


BAD = {
    "run id": {"run_id": "rr-ABCDEFGH"},
    "run id short": {"run_id": "rr-abcdefg"},
    "run id newline": {"run_id": "rr-abcdefgh\n"},
    "run id type": {"run_id": 5},
    "agent id": {"agent_id": "ag-abc"},
    "agent id upper": {"agent_id": "AG-aaaaaaaa"},
    "csession id": {"csession_id": "cs-1"},
    "previous run": {"previous_run": "rr-1"},
    "state upper": {"state": "Done"},
    "state digit": {"state": "1done"},
    "state long": {"state": "a" * 65},
    "state null": {"state": None},
    "mode space": {"mode": "head less"},
    "phase": {"phase": "a b"},
    "reason": {"reason": "X"},
    "teardown": {"teardown": "d" * 65},
    "teardown type": {"teardown": 1},
    "exit bool": {"exit_code": True},
    "exit high": {"exit_code": 256},
    "exit negative": {"exit_code": -1},
    "exit string": {"exit_code": "0"},
    "exit float": {"exit_code": 1.0},
    "skill space": {"skill": "a b"},
    "skill empty": {"skill": ""},
    "skill lead": {"skill": "-a"},
    "skill long": {"skill": "a" * 129},
    "skill newline": {"skill": "a\n"},
    "repo upper": {"repo": "Git.example.com/a"},
    "repo dotdot": {"repo": "git.example.com/../a"},
    "repo no path": {"repo": "git.example.com"},
    "repo long": {"repo": "a.com/" + "x" * 250},
    "repo newline": {"repo": "git.example.com/a\n"},
    "repo null": {"repo": None},
    "pr no number": {"pr": "git.example.com/a"},
    "pr zero": {"pr": "git.example.com/a#0"},
    "pr leading zero": {"pr": "git.example.com/a#01"},
    "pr long": {"pr": "a.com/" + "x" * 260 + "#1"},
    "pr newline": {"pr": "git.example.com/a#1\n"},
    "warnings type": {"warnings": "teardown_failed"},
    "warnings token": {"warnings": ["Teardown"]},
    "warnings many": {"warnings": ["teardown_failed"] * 17},
    "warnings item": {"warnings": [1]},
    "created bad": {"created_at": "yesterday"},
    "created null": {"created_at": None},
    "created before 1970": {"created_at": "1969-12-31T23:59:59Z"},
    "created future": {"created_at": "2026-06-03T12:00:01Z"},
    "escalated future": {"escalated_at": "2099-01-01T00:00:00Z"},
    "finished future": {"finished_at": "2099-01-01T00:00:00Z"},
    "finished type": {"finished_at": 5},
}


@pytest.mark.parametrize("changes", list(BAD.values()), ids=list(BAD))
def test_an_entry_out_of_grammar_or_range_is_dropped_whole_with_one_error(
    changes: dict[str, Any],
) -> None:
    found, errors, _ = parse(list_doc([doc(1, **changes), doc(2)]))
    assert [r.run_id for r in found] == [rid(2)] and errors == 1


SUMMARY_BAD = {
    "verdict": {"verdict": "Approve"},
    "verdict null": {"verdict": None},
    "risk": {"risk": "x" * 65},
    "coverage": {"coverage_status": 1},
    "counts missing key": {"severity_counts": {"blocker": 0}},
    "counts extra key": {"severity_counts": {**dict.fromkeys(records.SEVERITIES, 0), "extra": 1}},
    "counts negative": {"severity_counts": {**dict.fromkeys(records.SEVERITIES, 0), "nit": -1}},
    "counts bool": {"severity_counts": {**dict.fromkeys(records.SEVERITIES, 0), "nit": True}},
    "counts huge": {"severity_counts": {**dict.fromkeys(records.SEVERITIES, 0), "nit": 2**31 + 1}},
    "counts float": {"severity_counts": {**dict.fromkeys(records.SEVERITIES, 0), "nit": 1.5}},
    "counts type": {"severity_counts": []},
    "counts null": {"severity_counts": None},
}


@pytest.mark.parametrize("changes", list(SUMMARY_BAD.values()), ids=list(SUMMARY_BAD))
def test_a_summary_out_of_shape_drops_the_entry(changes: dict[str, Any]) -> None:
    from .fake_review_run import SUMMARY

    found, errors, _ = parse(list_doc([doc(1, summary={**SUMMARY, **changes})]))
    assert found == [] and errors == 1


def test_a_missing_kept_member_and_a_non_object_entry_are_errors() -> None:
    for member in records.REVIEW_COLUMNS:
        if member in ("verdict", "risk", "coverage_status", "severity_counts"):
            continue  # they live in ``summary``
        entry = doc(1)
        del entry[member]
        assert parse(list_doc([entry]))[1:] == (1, False), member
    entry = doc(1)
    del entry["summary"]
    assert parse(list_doc([entry]))[1] == 1
    assert parse({"runs": [5, "x", None, []], "truncated": False})[1] == 4


def test_an_instant_one_day_ahead_is_accepted_and_just_beyond_is_not() -> None:
    ahead = (NOW.replace(microsecond=0) + records.FUTURE_SLACK).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert parse(list_doc([doc(1, created_at=ahead)]))[1] == 0
    beyond = (NOW + records.FUTURE_SLACK).strftime("%Y-%m-%dT%H:%M:%S.001Z")
    assert parse(list_doc([doc(1, created_at=beyond)]))[1] == 1


def test_an_offset_and_fractions_are_kept_in_milliseconds() -> None:
    record = only(doc(1, created_at="2026-05-30T12:00:00.123456+02:00"))
    assert record.created_at == records.to_ms(_dt("2026-05-30T10:00:00.123+00:00"))


def test_a_run_older_than_the_cutoff_is_dropped_without_an_error() -> None:
    long_ago = stamp(401)
    assert parse(list_doc([doc(1, created_at=long_ago, finished_at=long_ago)])) == ([], 0, False)
    # finished_at, then escalated_at, then created_at is the instant retention measures
    kept = doc(2, created_at=long_ago, finished_at=stamp(1))
    assert [r.run_id for r in parse(list_doc([kept]))[0]] == [rid(2)]
    esc = running(3, created_at=long_ago, escalated_at=stamp(1), state="escalated")
    assert [r.run_id for r in parse(list_doc([esc]))[0]] == [rid(3)]
    stale = doc(4, created_at=long_ago, finished_at=None, state="failed")
    assert parse(list_doc([stale]))[0] == []


def test_a_run_listed_twice_identically_keeps_one() -> None:
    found, errors, _ = parse(list_doc([doc(1), doc(1)]))
    assert len(found) == 1 and errors == 0


@pytest.mark.parametrize(
    "member", ["state", "skill", "agent_id", "finished_at", "warnings", "labels"]
)
def test_a_run_listed_twice_with_different_content_drops_both(member: str) -> None:
    other: dict[str, Any] = {
        "state": "failed",
        "skill": "other",
        "agent_id": "ag-bbbbbbbb",
        "finished_at": stamp(0.5),
        "warnings": ["hook_failed"],
        "labels": ["a=b"],
    }
    found, errors, _ = parse(list_doc([doc(1), doc(1, **{member: other[member]}), doc(2)]))
    assert [r.run_id for r in found] == [rid(2)] and errors == 2


def test_a_forged_invalid_twin_does_not_shadow_the_valid_run() -> None:
    found, errors, _ = parse(list_doc([doc(1), doc(1, state="Bad")]))
    assert [r.run_id for r in found] == [rid(1)] and errors == 1


# --- the immutability rules -------------------------------------------------------------------


def stored_of(record: records.ReviewRecord, **changes: Any) -> tuple[Any, ...]:
    values: dict[str, Any] = dict(zip(records.REVIEW_COLUMNS, record.values(), strict=True))
    values.update(changes)
    return tuple(values[name] for name in records.REVIEW_COLUMNS)


def test_classify_a_new_run_an_equal_run_and_a_changed_one() -> None:
    record = only(doc(1))
    assert records.classify_review(None, record) is records.Upsert.INSERTED
    assert records.classify_review(stored_of(record), record) is records.Upsert.UNCHANGED
    older = stored_of(record, teardown="pending", warnings='["teardown_failed"]')
    assert records.classify_review(older, record) is records.Upsert.UPDATED


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("skill", "other"),
        ("repo", "git.example.com/other"),
        ("pr", "git.example.com/team/app#7"),
        ("mode", "interactive"),
        ("previous_run", "rr-bbbbbbbb"),
        ("created_at", NOW_MS),
        ("agent_id", "ag-bbbbbbbb"),
        ("csession_id", "cs-bbbbbbbb"),
    ],
)
def test_a_changed_identity_column_is_a_violation(column: str, value: str) -> None:
    record = only(doc(1))
    assert records.classify_review(stored_of(record, **{column: value}), record) is None
    unfinished = only(running(1))
    assert records.classify_review(stored_of(unfinished, **{column: value}), unfinished) is None


def test_an_agent_or_session_id_may_be_set_once_but_never_changed_or_cleared() -> None:
    launched = only(running(1))
    prelaunch = stored_of(launched, agent_id=None, csession_id=None)
    assert records.classify_review(prelaunch, launched) is records.Upsert.UPDATED
    cleared = only(running(1, agent_id=None, csession_id=None))
    assert records.classify_review(stored_of(launched), cleared) is None
    assert (
        records.classify_review(stored_of(launched, agent_id=None), launched)
        is records.Upsert.UPDATED
    )


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("state", "failed"),
        ("exit_code", 1),
        ("finished_at", NOW_MS),
        ("verdict", "approve"),
        ("verdict", None),
        ("risk", "high"),
        ("coverage_status", "partial"),
        ("reason", "timeout"),
        ("severity_counts", None),
        ("severity_counts", '{"blocker":9}'),
    ],
)
def test_a_finished_runs_final_columns_never_change(column: str, value: Any) -> None:
    record = only(doc(1))
    assert records.classify_review(stored_of(record, **{column: value}), record) is None


@pytest.mark.parametrize("column", ["agent_id", "csession_id"])
def test_a_finished_run_never_gains_an_agent_or_session_id(column: str) -> None:
    record = only(doc(1))
    assert records.classify_review(stored_of(record, **{column: None}), record) is None
    unfinished = only(running(1))
    assert (
        records.classify_review(stored_of(unfinished, **{column: None}), unfinished)
        is records.Upsert.UPDATED
    )


def test_a_finished_run_that_never_had_ids_keeps_none() -> None:
    bare = only(doc(1, agent_id=None, csession_id=None))
    assert records.classify_review(stored_of(bare), bare) is records.Upsert.UNCHANGED


def test_a_finished_run_never_returns_to_unfinished() -> None:
    record = only(doc(1))
    reopened = dataclasses.replace(record, finished_at=None)
    assert records.classify_review(stored_of(record), reopened) is None


@pytest.mark.parametrize(
    ("column", "value"),
    [("phase", "session"), ("escalated_at", NOW_MS), ("teardown", "pending")]
    + [("warnings", '["hook_failed"]')],
)
def test_a_finished_run_still_takes_its_teardown_and_warnings(column: str, value: Any) -> None:
    record = only(doc(1))
    assert (
        records.classify_review(stored_of(record, **{column: value}), record)
        is records.Upsert.UPDATED
    )


def test_an_unfinished_run_may_change_every_other_column() -> None:
    record = only(doc(1))
    stored = stored_of(
        record,
        state="running",
        phase="session",
        exit_code=None,
        finished_at=None,
        verdict=None,
        risk=None,
        coverage_status=None,
        severity_counts=None,
        teardown=None,
    )
    assert records.classify_review(stored, record) is records.Upsert.UPDATED


# --- the collection ---------------------------------------------------------------------------


class Script(ClockedGateway):
    """The real file system and a scripted clock; ``review-run`` is answered from ``listing``
    (a ``CallResult`` or a document) and every call is recorded."""

    def __init__(self) -> None:
        super().__init__()
        self.clock.advance((NOW - _dt("2026-01-01T00:00:00Z")).total_seconds())
        self.version = "review-run 0.24.0\n"
        self.version_result: CallResult | None = None
        self.listing: Any = list_doc([])
        self.calls: list[tuple[list[str], float, int]] = []

    def monotonic(self) -> float:
        return self.clock.monotonic()

    def run(self, argv: Any, *, timeout: float, **kwargs: Any) -> CallResult:
        argv = list(argv)
        self.calls.append((argv, timeout, kwargs.get("stdout_limit", 0)))
        if argv[1:] == ["--version"]:
            return self.version_result or CallResult(CallStatus.EXITED, 0, stdout=self.version)
        assert argv[1] == "list", argv
        value = self.listing
        if isinstance(value, CallResult):
            return value
        text = value if isinstance(value, str) else json.dumps(value)
        return CallResult(CallStatus.EXITED, 0, stdout=text)

    def keys(self) -> list[str]:
        return [c[0][1] for c in self.calls]


@pytest.fixture
def gw() -> Script:
    return Script()


@pytest.fixture
def store(tmp_path: Path, gw: Script) -> Iterator[Store]:
    opened = open_store(gw, str(tmp_path / "state"))
    yield opened
    opened.close()


def settings(*sources: str, cmd: str = "review-run") -> Settings:
    return Settings.model_validate(
        {"harness": {"records": list(sources or ["review-run"]), "review_run_cmd": cmd}}
    )


def collect(gw: Script, store: Store, *sources: str, budget: float = 300.0) -> records.RecordCounts:
    return records.collect(gw, store, settings(*sources), gw.monotonic() + budget)


def publish(gw: Script, ns: list[int], **changes: Any) -> None:
    gw.listing = list_doc([doc(n, **changes) for n in ns])


def rows(store: Store, sql: str = "SELECT run_id FROM review_records ORDER BY 1") -> list[Any]:
    return [tuple(r) if len(r) > 1 else r[0] for r in store.conn.execute(sql)]


def state_meta(store: Store) -> dict[str, Any]:
    value = store.conn.execute("SELECT value FROM meta WHERE key = 'records.review-run'")
    return json.loads(value.fetchone()[0])  # type: ignore[no-any-return]


class Writes:
    """The ``review_records`` write statements a store sees."""

    def __init__(self, store: Store) -> None:
        self.statements: list[str] = []
        store.conn.set_trace_callback(self._see)

    def _see(self, sql: str) -> None:
        if sql.startswith("INSERT INTO review_records"):
            self.statements.append(sql)


def test_a_collection_stores_the_runs_and_reports_ok(gw: Script, store: Store) -> None:
    publish(gw, [1, 2, 3])
    counts = collect(gw, store)
    assert counts.review_run.to_json() == {"state": "ok", "listed": 3, "captured": 3, "errors": 0}
    assert counts.agent_spawn.state == "off" and counts.warnings == []
    assert rows(store) == sorted(rid(n) for n in (1, 2, 3))
    assert rows(
        store,
        "SELECT agent_id, csession_id, state, mode, skill, repo, pr, verdict, risk, "
        "coverage_status, teardown, exit_code, created_at, finished_at "
        f"FROM review_records WHERE run_id = '{rid(1)}'",
    ) == [
        (
            AGENT,
            CSID,
            "done",
            "headless",
            "review-run:review-pr",
            "git.example.com/team/app",
            "git.example.com/team/app#42",
            "comment",
            "low",
            "full",
            "done",
            0,
            NOW_MS - 2 * DAY_MS,
            NOW_MS - DAY_MS,
        )
    ]
    stored = state_meta(store)
    assert stored == {
        "state": "ok",
        "checked_at": NOW_MS,
        "last_ok_at": NOW_MS,
        "version": "0.24.0",
    }


def test_the_calls_use_fixed_tokens_and_the_newest_two_thousand(gw: Script, store: Store) -> None:
    publish(gw, [1])
    collect(gw, store)
    (version, v_timeout, v_limit), (listing, l_timeout, l_limit) = gw.calls
    assert version == ["review-run", "--version"] and v_timeout == 10.0 and v_limit == 64 * 1024
    assert listing == ["review-run", "list", "--since", "400d", "--limit", "2000", "--json"]
    assert l_timeout == 60.0 and l_limit == 16 * 1024 * 1024
    assert records.REVIEW_LIMIT == 2000


def test_the_configured_command_is_the_program_and_nothing_else_is_in_argv(
    gw: Script, store: Store
) -> None:
    publish(gw, [1])
    records.collect(gw, store, settings(cmd="my-rr"), gw.monotonic() + 300)
    assert {c[0][0] for c in gw.calls} == {"my-rr"}


def test_a_second_identical_list_writes_no_run(gw: Script, store: Store) -> None:
    publish(gw, [1, 2])
    collect(gw, store)
    writes = Writes(store)
    again = collect(gw, store)
    assert writes.statements == [] and again.review_run.captured == 0
    assert again.review_run.state == "ok" and again.review_run.listed == 2


def test_only_the_changed_run_is_rewritten(gw: Script, store: Store) -> None:
    gw.listing = list_doc([doc(1, teardown="pending"), doc(2)])
    collect(gw, store)
    writes = Writes(store)
    publish(gw, [1, 2])  # run 1 reached teardown done
    counts = collect(gw, store)
    assert len(writes.statements) == 1 and rid(1) in writes.statements[0]
    assert counts.review_run.captured == 1 and counts.review_run.errors == 0
    assert rows(store, f"SELECT teardown FROM review_records WHERE run_id = '{rid(1)}'") == ["done"]


def test_a_teardown_and_warning_change_of_a_finished_run_is_rewritten(
    gw: Script, store: Store
) -> None:
    gw.listing = list_doc([doc(1, teardown="pending")])
    collect(gw, store)
    gw.listing = list_doc([doc(1, teardown="failed", warnings=["teardown_failed"])])
    counts = collect(gw, store)
    assert counts.review_run.captured == 1 and counts.review_run.errors == 0
    assert rows(store, "SELECT teardown, warnings FROM review_records") == [
        ("failed", '["teardown_failed"]')
    ]


def test_a_running_run_is_followed_to_its_end(gw: Script, store: Store) -> None:
    gw.listing = list_doc([running(1, agent_id=None, csession_id=None)])
    collect(gw, store)
    assert rows(store, "SELECT agent_id, state, finished_at FROM review_records") == [
        (None, "running", None)
    ]
    gw.listing = list_doc([running(1)])
    assert collect(gw, store).review_run.captured == 1  # the agent was launched
    gw.listing = list_doc([doc(1)])
    counts = collect(gw, store)
    assert counts.review_run.captured == 1 and counts.review_run.errors == 0
    assert rows(store, "SELECT state, phase, finished_at, verdict FROM review_records") == [
        ("done", None, NOW_MS - DAY_MS, "comment")
    ]


@pytest.mark.parametrize(
    "changes",
    [
        {"skill": "other"},
        {"repo": "git.example.com/other"},
        {"pr": "git.example.com/team/app#9"},
        {"mode": "interactive"},
        {"previous_run": "rr-bbbbbbbb"},
        {"created_at": "2026-05-30T00:00:00Z"},
        {"reason": "timeout"},
        {"agent_id": "ag-bbbbbbbb"},
        {"agent_id": None},
        {"csession_id": "cs-bbbbbbbb"},
        {"csession_id": None},
        {"state": "failed"},
        {"exit_code": 16},
        {"finished_at": "2026-05-31T13:00:00Z"},
        {"finished_at": None},
    ],
)
def test_a_violation_is_one_error_and_leaves_the_row_unchanged(
    gw: Script, store: Store, changes: dict[str, Any]
) -> None:
    publish(gw, [1, 2])
    collect(gw, store)
    before = rows(store, "SELECT * FROM review_records ORDER BY run_id")
    gw.listing = list_doc([doc(1, **changes), doc(2)])
    counts = collect(gw, store)
    assert counts.review_run.errors == 1 and counts.review_run.captured == 0
    assert counts.review_run.state == "ok"
    assert rows(store, "SELECT * FROM review_records ORDER BY run_id") == before


def test_a_finished_run_listed_later_with_ids_it_never_had_is_an_error(
    gw: Script, store: Store
) -> None:
    gw.listing = list_doc([doc(1, agent_id=None, csession_id=None)])
    collect(gw, store)
    before = rows(store, "SELECT * FROM review_records")
    gw.listing = list_doc([doc(1)])
    counts = collect(gw, store)
    assert counts.review_run.errors == 1 and counts.review_run.captured == 0
    assert rows(store, "SELECT * FROM review_records") == before


def test_two_listed_runs_sharing_an_agent_or_session_id_are_all_dropped() -> None:
    found, errors, _ = parse(list_doc([doc(1), doc(2, agent_id=ids(1)["agent_id"]), doc(3)]))
    assert [r.run_id for r in found] == [rid(3)] and errors == 2
    found, errors, _ = parse(list_doc([doc(1), doc(2, csession_id=ids(1)["csession_id"]), doc(3)]))
    assert [r.run_id for r in found] == [rid(3)] and errors == 2


def test_runs_without_ids_do_not_collide_and_a_shared_previous_run_is_fine() -> None:
    bare = {"agent_id": None, "csession_id": None}
    found, errors, _ = parse(
        list_doc(
            [
                doc(1, **bare),
                doc(2, **bare),
                doc(3, previous_run=rid(1)),
                doc(4, previous_run=rid(1)),
            ]
        )
    )
    assert len(found) == 4 and errors == 0


def test_a_listed_run_claiming_a_stored_runs_agent_or_session_is_refused(
    gw: Script, store: Store
) -> None:
    publish(gw, [1])
    collect(gw, store)
    before = rows(store, "SELECT * FROM review_records")
    gw.listing = list_doc([doc(2, agent_id=AGENT), doc(3, csession_id=CSID), doc(4)])
    counts = collect(gw, store)
    assert counts.review_run.errors == 2 and counts.review_run.captured == 1
    assert rows(store) == [rid(1), rid(4)]
    assert rows(store, f"SELECT * FROM review_records WHERE run_id = '{rid(1)}'") == before


def test_a_stored_run_cannot_take_the_agent_of_another_run_later(gw: Script, store: Store) -> None:
    gw.listing = list_doc([doc(1), running(2, agent_id=None, csession_id=None)])
    collect(gw, store)
    before = rows(store, "SELECT * FROM review_records ORDER BY run_id")
    gw.listing = list_doc([running(2, agent_id=AGENT)])
    counts = collect(gw, store)
    assert counts.review_run.errors == 1 and counts.review_run.captured == 0
    assert rows(store, "SELECT * FROM review_records ORDER BY run_id") == before
    gw.listing = list_doc([running(2, csession_id=CSID)])
    assert collect(gw, store).review_run.errors == 1
    assert rows(store, "SELECT * FROM review_records ORDER BY run_id") == before
    gw.listing = list_doc([doc(1), running(2)])  # its own ids: the normal NULL to value
    counts = collect(gw, store)
    assert counts.review_run.errors == 0 and counts.review_run.captured == 1
    assert rows(store, f"SELECT agent_id FROM review_records WHERE run_id = '{rid(2)}'") == [
        ids(2)["agent_id"]
    ]


def test_a_shared_agent_in_one_document_stores_neither_run_across_batches(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(records, "REVIEW_BATCH", 1)
    gw.listing = list_doc([doc(1), doc(2, agent_id=AGENT), doc(3)])
    counts = collect(gw, store)
    assert counts.review_run.errors == 2 and rows(store) == [rid(3)]


def test_a_finished_summary_that_turns_null_is_an_error(gw: Script, store: Store) -> None:
    publish(gw, [1])
    collect(gw, store)
    before = rows(store, "SELECT * FROM review_records")
    gw.listing = list_doc([doc(1, summary=None)])
    assert collect(gw, store).review_run.errors == 1
    assert rows(store, "SELECT * FROM review_records") == before


def test_a_duplicate_forged_run_changes_no_stored_row(gw: Script, store: Store) -> None:
    publish(gw, [1])
    collect(gw, store)
    before = rows(store, "SELECT * FROM review_records")
    gw.listing = list_doc([doc(1, teardown="failed"), doc(1, teardown="pending")])
    counts = collect(gw, store)
    assert counts.review_run.errors == 2 and counts.review_run.listed == 0
    assert rows(store, "SELECT * FROM review_records") == before


def test_a_truncated_list_stores_the_runs_warns_and_keeps_older_rows(
    gw: Script, store: Store
) -> None:
    publish(gw, [1])
    collect(gw, store)
    gw.listing = list_doc([doc(2), doc(3)], truncated=True)  # run 1 fell off the newest 2000
    counts = collect(gw, store)
    assert counts.review_run.state == "ok" and counts.warnings == ["records_truncated: review-run"]
    assert rows(store) == sorted(rid(n) for n in (1, 2, 3))


def test_errors_are_counted_and_the_valid_runs_still_stored(gw: Script, store: Store) -> None:
    gw.listing = list_doc([doc(1, state="Bad"), doc(2), doc(3, repo="x")])
    counts = collect(gw, store)
    assert counts.review_run.to_json() == {"state": "ok", "listed": 1, "captured": 1, "errors": 2}
    assert rows(store) == [rid(2)]


def test_a_run_older_than_the_cutoff_is_never_collected(gw: Script, store: Store) -> None:
    long_ago = stamp(401)
    gw.listing = list_doc([doc(1, created_at=long_ago, finished_at=long_ago), doc(2)])
    counts = collect(gw, store)
    assert counts.review_run.listed == 1 and counts.review_run.errors == 0
    assert rows(store) == [rid(2)]


def test_the_row_cap_refuses_new_runs_and_still_updates_stored_ones(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(records, "ROW_CAP", 2)
    gw.listing = list_doc([doc(1, teardown="pending"), doc(2)])
    collect(gw, store)
    gw.listing = list_doc([doc(1), doc(2), doc(3), doc(4)])
    counts = collect(gw, store)
    assert rows(store) == [rid(1), rid(2)]
    assert counts.review_run.state == "partial" and counts.review_run.captured == 1
    assert counts.warnings == ["records_capture_partial: review-run", "records_capped: review-run"]
    assert rows(store, f"SELECT teardown FROM review_records WHERE run_id = '{rid(1)}'") == ["done"]
    assert state_meta(store)["last_ok_at"] == NOW_MS  # kept from the first, complete collection


def test_the_cap_keeps_the_newest_runs_of_a_first_collection(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(records, "ROW_CAP", 2)
    gw.listing = list_doc(
        [
            doc(1, created_at=stamp(5), finished_at=stamp(4)),
            doc(2, created_at=stamp(3), finished_at=stamp(2)),
            doc(3, created_at=stamp(9), finished_at=stamp(8)),
        ]
    )
    collect(gw, store)
    assert rows(store) == [rid(1), rid(2)]


def test_batches_are_short_transactions_of_at_most_the_batch_size(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(records, "REVIEW_BATCH", 2)
    sizes: list[int] = []
    original = store.transaction

    @contextmanager
    def watched() -> Iterator[sqlite3.Connection]:
        with original() as conn:
            before = conn.execute("SELECT COUNT(*) FROM review_records").fetchone()[0]
            yield conn
        after = store.conn.execute("SELECT COUNT(*) FROM review_records").fetchone()[0]
        sizes.append(after - before)

    monkeypatch.setattr(store, "transaction", watched)
    publish(gw, [1, 2, 3, 4, 5])
    collect(gw, store)
    assert [s for s in sizes if s] == [2, 2, 1]


def test_the_budget_ending_between_batches_is_partial_and_keeps_what_was_written(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(records, "REVIEW_BATCH", 2)
    original = store.transaction
    count = {"n": 0}

    @contextmanager
    def watched() -> Iterator[sqlite3.Connection]:
        with original() as conn:
            yield conn
        count["n"] += 1
        if count["n"] == 1:
            gw.clock.advance(1000)  # the budget is gone after the first batch

    monkeypatch.setattr(store, "transaction", watched)
    publish(gw, [1, 2, 3, 4, 5])
    counts = collect(gw, store)
    assert counts.review_run.state == "partial" and counts.review_run.captured == 2
    assert counts.warnings == ["records_capture_partial: review-run"]
    assert len(rows(store)) == 2
    monkeypatch.undo()
    assert collect(gw, store).review_run.state == "ok"  # the next ingest finishes
    assert len(rows(store)) == 5


# --- the states -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("result", "state"),
    [
        (CallResult(CallStatus.SPAWN_FAILED, detail="x"), "absent"),
        (CallResult(CallStatus.EXITED, 3, stdout="review-run 0.24.0\n"), "failed"),
        (CallResult(CallStatus.TIMEOUT), "failed"),
        (CallResult(CallStatus.SIGNALED), "failed"),
        (CallResult(CallStatus.EXITED, 0, stdout="review-run 0.0.0\n"), "too_old"),
        (CallResult(CallStatus.EXITED, 0, stdout="review-run 0.23.9\n"), "too_old"),
        (CallResult(CallStatus.EXITED, 0, stdout="agent-spawn 0.99.0\n"), "too_old"),
        (CallResult(CallStatus.EXITED, 0, stdout="0.99.0\n"), "too_old"),
        (CallResult(CallStatus.EXITED, 0, stdout=""), "too_old"),
        (CallResult(CallStatus.EXITED, 0, stdout="review-run 1.0.0\n"), "ok"),
        (CallResult(CallStatus.EXITED, 0, stdout="review-run 0.24.0 (abc)\n"), "ok"),
    ],
)
def test_a_missing_old_or_failing_review_run_is_a_reported_state(
    gw: Script, store: Store, result: CallResult, state: str
) -> None:
    publish(gw, [1])
    gw.version_result = result
    counts = collect(gw, store)
    assert counts.review_run.state == state
    if state == "ok":
        assert counts.warnings == []
    else:
        assert counts.warnings == [f"records_unusable: review-run: {state}"]
        assert gw.keys() == ["--version"] and rows(store) == []
    assert state_meta(store)["state"] == state


def test_the_floor_is_the_pinned_release() -> None:
    from .schemas import REVIEW_RUN_PINNED_VERSION

    assert ".".join(map(str, rrversion.MIN_RR)) == REVIEW_RUN_PINNED_VERSION
    assert (
        (REVIEW_RUN_SCHEMA_ROOT / "README.md").read_text("utf-8").count(REVIEW_RUN_PINNED_VERSION)
    )


@pytest.mark.parametrize(
    "listing",
    [
        CallResult(CallStatus.EXITED, 2, stdout='{"error": {}}'),
        CallResult(CallStatus.EXITED, 12, stdout=""),
        CallResult(CallStatus.TIMEOUT),
        CallResult(CallStatus.OUTPUT_LIMIT),
        CallResult(CallStatus.SIGNALED),
        "not json",
        "[]",
        {"runs": "x", "truncated": False},
        {"schema_version": 1, "runs": []},
    ],
)
def test_a_list_that_fails_is_the_failed_state(gw: Script, store: Store, listing: Any) -> None:
    gw.listing = listing
    counts = collect(gw, store)
    assert counts.review_run.state == "failed"
    assert counts.warnings == ["records_unusable: review-run: failed"]


def test_a_failed_collection_keeps_the_stored_rows_and_the_last_ok(
    gw: Script, store: Store
) -> None:
    publish(gw, [1])
    collect(gw, store)
    gw.clock.advance(60)
    gw.listing = CallResult(CallStatus.EXITED, 1)
    collect(gw, store)
    assert rows(store) == [rid(1)]
    stored = state_meta(store)
    assert stored["state"] == "failed" and stored["last_ok_at"] == NOW_MS
    assert stored["checked_at"] == NOW_MS + 60_000


def test_an_empty_budget_is_skipped_and_no_program_starts(gw: Script, store: Store) -> None:
    publish(gw, [1])
    counts = collect(gw, store, budget=0.5)
    assert counts.review_run.state == "skipped" and gw.calls == []
    assert counts.warnings == ["records_capture_skipped: review-run"]
    assert state_meta(store)["state"] == "skipped"


def test_every_call_timeout_is_the_smaller_of_its_limit_and_what_is_left(
    gw: Script, store: Store
) -> None:
    publish(gw, [1])
    collect(gw, store, budget=7.0)
    assert [c[1] for c in gw.calls] == [7.0, 7.0]


def test_a_budget_gone_after_the_version_check_is_skipped(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish(gw, [1])
    real = gw.run

    def slow(argv: Any, *, timeout: float, **kwargs: Any) -> CallResult:
        result = real(argv, timeout=timeout, **kwargs)
        gw.clock.advance(5)
        return result

    monkeypatch.setattr(gw, "run", slow)
    counts = collect(gw, store, budget=5.5)
    assert counts.review_run.state == "skipped" and gw.keys() == ["--version"]


def test_both_sources_run_agent_spawn_first_and_do_not_share_state(tmp_path: Path) -> None:
    class Both(Script):
        def run(self, argv: Any, *, timeout: float, **kwargs: Any) -> CallResult:
            if argv[0] == "agent-spawn":
                self.calls.append((list(argv), timeout, 0))
                return CallResult(CallStatus.SPAWN_FAILED, detail="x")
            return super().run(argv, timeout=timeout, **kwargs)

    both = Both()
    publish(both, [1])
    opened = open_store(both, str(tmp_path / "both"))
    try:
        counts = records.collect(
            both,
            opened,
            Settings.model_validate({"harness": {"records": ["agent-spawn", "review-run"]}}),
            both.monotonic() + 300,
        )
    finally:
        opened.close()
    assert counts.agent_spawn.state == "absent" and counts.review_run.state == "ok"
    assert [c[0][0] for c in both.calls] == ["agent-spawn", "review-run", "review-run"]
    assert counts.warnings == ["records_unusable: agent-spawn: absent"]


def test_a_review_collection_writes_neither_a_failure_cache_nor_a_cursor(
    gw: Script, store: Store
) -> None:
    publish(gw, [1])
    collect(gw, store)
    keys = [r[0] for r in store.conn.execute("SELECT key FROM meta WHERE key LIKE 'records.%'")]
    assert keys == ["records.review-run"]


def test_nothing_the_sibling_printed_is_echoed(gw: Script, store: Store) -> None:
    secret = "SECRET" + "-" + "TOKEN-xyz"
    gw.listing = list_doc([doc(1, state=secret, extra=secret)])
    counts = collect(gw, store)
    assert secret not in json.dumps(counts.to_json()) and secret not in repr(counts.warnings)
    assert secret not in "\n".join(store.conn.iterdump())


def test_review_run_is_no_longer_not_run_when_listed(gw: Script, store: Store) -> None:
    counts = collect(gw, store)
    assert counts.review_run.state == "ok" and counts.agent_spawn.state == "off"


# --- ingest -----------------------------------------------------------------------------------


@pytest.fixture
def fake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _private_environment: Path
) -> FakeReviewRun:
    Corpus(_private_environment).write_main(S1, messages("a", 1))  # a readable transcript root
    fake = FakeReviewRun(tmp_path)
    for name, value in fake.env().items():
        if name.startswith("FAKE_REVIEW_RUN"):
            monkeypatch.setenv(name, value)
    return fake


def configure(
    home: Path, fake: FakeReviewRun, *, records_list: str = "[review-run]", extra: str = ""
) -> None:
    directory = home / ".config" / "session-audit"
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = directory / "config.yaml"
    path.write_text(
        f"harness:\n  records: {records_list}\n  review_run_cmd: {fake.program}\n{extra}",
        encoding="utf-8",
    )
    path.chmod(0o600)


def script_world(fake: FakeReviewRun, ns: list[int]) -> None:
    fake.script("--version", version_step("0.24.0"))
    fake.script("list", step(list_doc([doc(n) for n in ns])))


def test_ingest_collects_with_the_fake_and_reports_the_records(
    fake: FakeReviewRun, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    script_world(fake, [1, 2])
    run = ingest(capsys, Recording())
    assert run.code == 0, run.out + run.err
    validate(run.doc, "session-audit/cli/ingest.json")
    assert run.doc["records"] == {
        "agent_spawn": {"state": "off", "listed": 0, "captured": 0, "errors": 0},
        "review_run": {"state": "ok", "listed": 2, "captured": 2, "errors": 0},
    }
    assert run.doc["warnings"] == [] and run.doc["complete"] is True
    assert scalar(_private_environment, "SELECT COUNT(*) FROM review_records") == 2
    calls = fake.calls()
    assert [c["argv"] for c in calls] == [
        ["--version"],
        ["list", "--since", "400d", "--limit", "2000", "--json"],
    ]
    fake.assert_outputs_valid()


def test_the_fake_documents_are_the_pinned_ones() -> None:
    from .schemas import REVIEW_RUN_PINNED_VERSION

    validate(run_doc(), "review-run/defs.json#/$defs/run")
    validate(
        list_doc([run_doc(), run_doc("rr-bbbbbbbb", state="running")]), "review-run/cli/list.json"
    )
    validate(error_doc(), "review-run/cli/error.json")
    assert REVIEW_RUN_PINNED_VERSION == "0.24.0"


@pytest.mark.parametrize(
    "since",
    ["0", "0s", "5ms", "5s", "5m", "5h", "400d", "36500d", "2026-05-31T13:00:00Z"]
    + ["2026-05-31T13:00:00.123+02:00"],
)
def test_the_fake_takes_the_since_values_the_real_program_takes(tmp_path: Path, since: str) -> None:
    fake = FakeReviewRun(tmp_path)
    fake.script("list", step(list_doc([])))
    done = SystemGateway(kill_grace=1).run(
        [str(fake.program), "list", "--since", since, "--json"], env=fake.env(), timeout=10
    )
    assert done.ok, since


@pytest.mark.parametrize(
    "since",
    ["5", "00001", "36501d", "876001h", "3153600000001s", "99999999999999999999d", "-5d"]
    + ["2026-13-45T25:61:61Z", "2026-02-30T00:00:00Z", "2026-05-31", "5 d", "soon", ""],
)
def test_the_fake_refuses_the_since_values_the_real_program_refuses(
    tmp_path: Path, since: str
) -> None:
    fake = FakeReviewRun(tmp_path)
    fake.script("list", step(list_doc([])))
    done = SystemGateway(kill_grace=1).run(
        [str(fake.program), "list", "--since", since, "--json"], env=fake.env(), timeout=10
    )
    assert done.status is CallStatus.EXITED and done.returncode == 2, since
    assert fake.keys() == ["<usage>"]


def test_the_default_config_starts_no_review_run_at_all(
    fake: FakeReviewRun, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake, records_list="[]")
    gateway = Recording()
    run = ingest(capsys, gateway)
    assert run.code == 0 and run.doc["records"]["review_run"]["state"] == "off"
    assert "review-run" not in gateway.programs and fake.calls() == []


@pytest.mark.parametrize("flags", [["--dry-run"], ["--no-harness"]])
def test_a_run_without_a_harness_step_reports_not_run_and_starts_nothing(
    fake: FakeReviewRun,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
    flags: list[str],
) -> None:
    configure(_private_environment, fake)
    script_world(fake, [1])
    run = ingest(capsys, Recording(), *flags)
    assert run.code == 0, run.out + run.err
    assert run.doc["records"]["review_run"]["state"] == "not_run" and fake.calls() == []


def test_the_hook_path_never_collects_records(
    fake: FakeReviewRun,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _private_environment: Path,
) -> None:
    directory = tmp_path / "fake-cs"
    directory.mkdir()
    sessions = FakeClaudeSession(directory)
    monkeypatch.setenv("FAKE_CLAUDE_SESSION_SCENARIO", str(sessions.scenario_path))
    monkeypatch.setenv("FAKE_CLAUDE_SESSION_LOG", str(sessions.log_path))
    sessions.script("--version", cs_version_step("0.45.3"))
    configure(_private_environment, fake, extra=f"  claude_session_cmd: {sessions.program}\n")
    script_world(fake, [1])
    World(sessions).add(CS1, [S1]).publish()
    gateway = ClockedGateway()
    gateway.clock.advance(30 * 86400)
    run = ingest(capsys, gateway, "--session", CS1)
    assert run.code == 0, run.out + run.err
    assert run.doc["records"]["review_run"]["state"] == "not_run"
    assert fake.calls() == []


def test_harness_off_is_not_run(
    fake: FakeReviewRun, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake, extra='  enabled: "off"\n')
    script_world(fake, [1])
    run = ingest(capsys, Recording())
    assert run.doc["records"]["review_run"]["state"] == "not_run" and fake.calls() == []


def test_collection_runs_when_claude_session_is_missing_under_auto(
    fake: FakeReviewRun, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    script_world(fake, [1])
    run = ingest(capsys, Recording())
    assert run.doc["harness"]["enabled"] is False
    assert run.doc["records"]["review_run"]["state"] == "ok"


def test_harness_on_with_claude_session_missing_is_exit_12_before_any_collection(
    fake: FakeReviewRun, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake, extra='  enabled: "on"\n')
    script_world(fake, [1])
    run = ingest(capsys, Recording())
    assert run.code == 12 and fake.calls() == []


@pytest.mark.parametrize(
    ("version", "state"),
    [(version_step("0.23.0"), "too_old"), (version_step("0.24.0", exit=3), "failed")],
)
def test_an_old_or_failing_review_run_changes_no_exit_code_and_no_freshness(
    fake: FakeReviewRun,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
    version: dict[str, Any],
    state: str,
) -> None:
    configure(_private_environment, fake)
    fake.script("--version", version)
    run = ingest(capsys, Recording())
    assert run.code == 0 and run.doc["records"]["review_run"]["state"] == state
    assert run.doc["complete"] is True
    assert run.doc["warnings"] == [f"records_unusable: review-run: {state}"]
    values = meta(_private_environment)
    assert values["last_complete_ingest_at"] and values["fail_count"] == 0
    assert fake.keys(skip=()) == ["--version"]
    assert json.loads(values["records.review-run"])["state"] == state


def test_a_missing_review_run_is_absent_with_a_warning(
    fake: FakeReviewRun, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    directory = _private_environment / "elsewhere"
    directory.mkdir()
    path = _private_environment / ".config" / "session-audit" / "config.yaml"
    path.write_text(
        f"harness:\n  records: [review-run]\n  review_run_cmd: {directory / 'review-run'}\n",
        encoding="utf-8",
    )
    run = ingest(capsys, Recording())
    assert run.code == 0 and run.doc["records"]["review_run"]["state"] == "absent"
    assert run.doc["warnings"] == ["records_unusable: review-run: absent"]


def test_a_truncated_list_warns_through_ingest(
    fake: FakeReviewRun, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    fake.script("--version", version_step())
    fake.script("list", step(list_doc([doc(1)], truncated=True)))
    run = ingest(capsys, Recording())
    validate(run.doc, "session-audit/cli/ingest.json")
    assert run.doc["warnings"] == ["records_truncated: review-run"]
    assert run.doc["records"]["review_run"]["state"] == "ok"


def test_a_hostile_sibling_prints_nothing_on_stdout_stderr_or_the_log(
    fake: FakeReviewRun, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    fake.script("--version", version_step())
    secret = "SECRET" + "-" + "TOKEN-xyz"
    fake.script(
        "list",
        step(
            list_doc([doc(1, labels=[secret], state=secret), doc(2, extra=secret)]),
            unvalidated=True,
            stderr=secret,
        ),
    )
    run = ingest(capsys, Recording(), json_output=True)
    assert run.code == 0 and run.doc["records"]["review_run"]["errors"] == 1
    assert secret not in run.out and secret not in run.err
    state = _private_environment / ".local" / "state" / "session-audit"
    for file in state.iterdir():
        if file.is_file() and file.suffix in {".jsonl", ".log"}:
            assert secret not in file.read_text(encoding="utf-8", errors="replace")
    conn = connect(_private_environment)
    try:
        dump = "\n".join(conn.iterdump())
    finally:
        conn.close()
    assert secret not in dump


def test_an_unsafe_config_refuses_ingest_before_any_collection(
    fake: FakeReviewRun, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    path = _private_environment / ".config" / "session-audit" / "config.yaml"
    path.chmod(0o666)
    script_world(fake, [1])
    run = ingest(capsys, Recording())
    assert run.code == 20 and fake.calls() == []


def test_a_hung_list_is_ended_by_group_and_is_the_failed_state(
    fake: FakeReviewRun, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    fake.script("--version", version_step())
    fake.script("list", step(list_doc(), sleep=5, ignore_term=True))
    run = ingest(capsys, Quick())  # the process guard of conftest fails the test on a survivor
    assert run.code == 0 and run.doc["records"]["review_run"]["state"] == "failed"
    assert run.doc["warnings"] == ["records_unusable: review-run: failed"]


def test_a_list_over_the_output_cap_is_failed_not_truncated(
    fake: FakeReviewRun,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure(_private_environment, fake)
    script_world(fake, [1])
    monkeypatch.setattr(records, "LIST_OUTPUT_LIMIT", 500)
    run = ingest(capsys, Recording())
    assert run.code == 0 and run.doc["records"]["review_run"]["state"] == "failed"
    assert scalar(_private_environment, "SELECT COUNT(*) FROM review_records") == 0


def test_a_failing_list_envelope_is_the_failed_state_not_an_exit_code(
    fake: FakeReviewRun, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    fake.script("--version", version_step())
    fake.script("list", step(error_doc("config_invalid"), exit=2))
    run = ingest(capsys, Recording())
    assert run.code == 0 and run.doc["records"]["review_run"]["state"] == "failed"
    fake.assert_outputs_valid()


def test_both_sources_collect_agent_spawn_first(
    fake: FakeReviewRun,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
) -> None:
    spawn = FakeAgentSpawn(tmp_path)
    for name, value in spawn.env().items():
        if name.startswith("FAKE_AGENT_SPAWN"):
            monkeypatch.setenv(name, value)
    spawn.script("--version", as_version("0.38.3"))
    spawn.script("list", as_step(as_list_doc([])))
    configure(
        _private_environment,
        fake,
        records_list="[agent-spawn, review-run]",
        extra=f"  agent_spawn_cmd: {spawn.program}\n",
    )
    script_world(fake, [1])
    gateway = Recording()
    run = ingest(capsys, gateway)
    assert run.code == 0, run.out + run.err
    assert run.doc["records"]["agent_spawn"]["state"] == "ok"
    assert run.doc["records"]["review_run"]["state"] == "ok"
    names = [p for p in gateway.programs if p in ("agent-spawn", "review-run")]
    assert names == ["agent-spawn", "agent-spawn", "review-run", "review-run"]


def _prune_records(store: Store, listed: tuple[str, ...] = ("review-run",)) -> None:
    from datetime import timedelta

    from session_audit import retention

    zone = __import__("zoneinfo").ZoneInfo("UTC")
    day = timedelta(days=400)
    config = retention.Settings(day, day, day, day, (), zone, listed)
    retention.record_rows(store.conn, store.transaction, NOW_MS, config, retention.Report())


def test_a_capped_table_recovers_as_prune_removes_old_rows_and_keeps_recent_ones(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(records, "ROW_CAP", 2)
    publish(gw, [1, 2])
    collect(gw, store)
    publish(gw, [1, 2, 3])
    counts = collect(gw, store)
    assert counts.review_run.state == "partial" and rows(store) == [rid(1), rid(2)]
    # Run 1 ages out (finished long ago); run 2 stays recent.
    old = NOW_MS - 401 * DAY_MS
    store.conn.execute(
        "UPDATE review_records SET created_at = ?, finished_at = ? WHERE run_id = ?",
        (old, old, rid(1)),
    )
    store.conn.commit()
    _prune_records(store)
    assert rows(store) == [rid(2)]  # the valid recent row survives the prune
    publish(gw, [2, 3])  # review-run no longer lists the aged-out run either
    counts = collect(gw, store)
    assert counts.review_run.state == "ok" and counts.warnings == []
    assert rows(store) == [rid(2), rid(3)]


def test_a_table_at_the_cap_with_only_recent_rows_loses_nothing_to_prune(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(records, "ROW_CAP", 2)
    publish(gw, [1, 2])
    collect(gw, store)
    _prune_records(store)
    assert rows(store) == [rid(1), rid(2)]
    publish(gw, [1, 2, 3])
    assert collect(gw, store).review_run.state == "partial"  # still capped, nothing evicted


def test_collect_and_prune_agree_at_the_cutoff(gw: Script, store: Store) -> None:
    from datetime import timedelta

    at = (_dt("2026-06-01T12:00:00Z") - timedelta(days=400)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    older = (_dt("2026-06-01T12:00:00Z") - timedelta(days=400, milliseconds=1)).strftime(
        "%Y-%m-%dT%H:%M:%S.%f"
    )[:-3] + "Z"
    gw.listing = list_doc(
        [doc(1, created_at=at, finished_at=at), doc(2, created_at=older, finished_at=older)]
    )
    collect(gw, store)
    assert rows(store) == [rid(1)]  # at the cutoff is stored, one ms older is not
    from session_audit import retention

    report = retention.Report()
    day = timedelta(days=400)
    config = retention.Settings(
        day, day, day, day, (), __import__("zoneinfo").ZoneInfo("UTC"), ("review-run",)
    )
    retention.record_rows(store.conn, store.transaction, NOW_MS, config, report)
    assert report.tables["review_records"] == 0
    assert rows(store) == [rid(1)]
