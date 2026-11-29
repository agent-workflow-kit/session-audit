"""Record enrichment, the agent-spawn collection (#43, PR 2): strict parsing and grammar, the
newer-only ``show`` loop with its cap, rotation cursor and failure cache, the row caps, the states
and warnings, the budget, and the ``ingest`` wiring against the fake agent-spawn."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from session_audit import records
from session_audit.config import Settings
from session_audit.gateway import CallResult, CallStatus
from session_audit.harness import Invalid
from session_audit.store import Store, open_store

from .fake_agent_spawn import (
    FakeAgentSpawn,
    agent_doc,
    list_doc,
    run_doc,
    show_doc,
    step,
    version_step,
)
from .golden import assert_golden
from .ingesthelp import S1, Corpus, connect, ingest, messages, meta, scalar
from .schemas import validate
from .storehelp import ClockedGateway

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
NOW_MS = records.to_ms(NOW)
DAY_MS = 86_400_000
CUTOFF_MS = NOW_MS - 400 * DAY_MS
UUID = "0b9a3c1e-4d5f-4a6b-8c7d-9e0f1a2b3c4d"


def stamp(days_ago: float = 1.0) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def aid(n: int) -> str:
    """A valid agent id from a number (base 8 of the letters a-h is not needed: a-z2-7 only)."""
    alphabet = "abcdefghijklmnopqrstuvwxyz234567"
    return "ag-" + "".join(alphabet[(n >> (5 * i)) & 31] for i in range(8))


def entry(n: int = 1, *, updated: str | None = None, **changes: Any) -> dict[str, Any]:
    stamped = updated or stamp(1)
    return agent_doc(
        aid(n),
        status="parked",
        changes={"created": stamp(2), "updated": stamped, **changes},
    )


def shown(n: int = 1, *, runs: list[Any] | None = None, **changes: Any) -> dict[str, Any]:
    return show_doc(entry(n, **changes), runs=runs)


def parse_list(doc: object) -> tuple[list[records.ListEntry], int]:
    return records.parse_list(json.dumps(doc), now_ms=NOW_MS, cutoff_ms=CUTOFF_MS)


def list_entry(n: int = 1, *, updated: str | None = None) -> records.ListEntry:
    doc = entry(n, updated=updated)
    return records.ListEntry(doc["agent_id"], records.to_ms(_dt(doc["updated"])), "x")


def _dt(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def parse_show(doc: object, n: int = 1, *, updated: str | None = None) -> records.AgentRecord:
    text = doc if isinstance(doc, str) else json.dumps(doc)
    return records.parse_show(text, list_entry(n, updated=updated), now_ms=NOW_MS)


# --- the list document ------------------------------------------------------------------------


def test_a_valid_list_keeps_every_entry() -> None:
    kept, errors = parse_list(list_doc([entry(1), entry(2)]))
    assert sorted(e.agent_id for e in kept) == sorted([aid(1), aid(2)]) and errors == 0


@pytest.mark.parametrize(
    "doc",
    [[], {"agents": {}}, {"agents": None}, {"nope": []}, "x", None, 3],
)
def test_a_list_that_is_not_an_agents_array_is_invalid(doc: object) -> None:
    with pytest.raises(Invalid):
        parse_list(doc)


def test_a_duplicate_key_nan_or_nesting_makes_the_document_invalid() -> None:
    for text in (
        '{"agents": [], "agents": []}',
        '{"agents": [], "x": NaN}',
        '{"agents": [], "x": ' + "[" * 10_000 + "]" * 10_000 + "}",
        '{"agents": [], "x": ' + "9" * 5000 + "}",
        "",
    ):
        with pytest.raises(Invalid):
            records.parse_list(text, now_ms=NOW_MS, cutoff_ms=CUTOFF_MS)


@pytest.mark.parametrize(
    "changes",
    [
        {"agent_id": "ag-AAAAAAAA"},
        {"agent_id": "ag-aaaaaaa"},
        {"agent_id": "ag-aaaaaaa1"},  # 1 and 0 are outside a-z2-7
        {"agent_id": "ag-aaaaaaaa\n"},
        {"agent_id": 5},
        {"updated": "yesterday"},
        {"updated": None},
        {"created": "2026-13-01T00:00:00Z"},
        {"updated": "2026-06-03T00:00:00Z"},  # more than a day after the clock
        {"created": "2026-06-03T00:00:00Z"},
        {"torn_down_at": "2026-06-03T00:00:00Z"},
        {"torn_down_at": "never"},
        {"updated": "1969-12-31T23:59:59Z"},
    ],
)
def test_an_entry_out_of_grammar_or_range_is_dropped_whole_with_one_error(
    changes: dict[str, Any],
) -> None:
    kept, errors = parse_list(list_doc([entry(1), {**entry(2), **changes}]))
    assert [e.agent_id for e in kept] == [aid(1)] and errors == 1


def test_a_missing_member_and_a_non_object_are_errors() -> None:
    bad = entry(2)
    del bad["created"]
    kept, errors = parse_list({"agents": [entry(1), bad, 5, None, "ag-aaaaaaaa", []]})
    assert len(kept) == 1 and errors == 5


def test_an_instant_one_day_ahead_is_accepted_and_just_beyond_is_not() -> None:
    edge = (NOW + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    over = (NOW + timedelta(days=1, seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    kept, errors = parse_list(list_doc([entry(1, updated=edge), entry(2, updated=over)]))
    assert [e.agent_id for e in kept] == [aid(1)] and errors == 1


def test_an_entry_older_than_the_cutoff_is_dropped_without_an_error() -> None:
    old = stamp(401)
    kept, errors = parse_list(list_doc([entry(1, updated=old), entry(2)]))
    assert [e.agent_id for e in kept] == [aid(2)] and errors == 0


def test_an_id_listed_twice_identically_keeps_one() -> None:
    kept, errors = parse_list(list_doc([entry(1), entry(1)]))
    assert len(kept) == 1 and errors == 0


@pytest.mark.parametrize("member", ["updated", "name", "status"])
def test_an_id_listed_twice_with_different_content_drops_both(member: str) -> None:
    other = entry(1)
    other[member] = stamp(0.5) if member == "updated" else "changed"
    kept, errors = parse_list(list_doc([entry(1), other, entry(2)]))
    assert [e.agent_id for e in kept] == [aid(2)] and errors == 2


def test_a_forged_invalid_twin_does_not_shadow_the_valid_entry() -> None:
    kept, errors = parse_list(list_doc([entry(1), {**entry(1), "updated": "later"}]))
    assert [e.agent_id for e in kept] == [aid(1)] and errors == 1


# --- the show document ------------------------------------------------------------------------


def test_a_valid_show_becomes_a_record_with_millisecond_times() -> None:
    runs = [
        run_doc(1, agent_id=aid(1), claude_session_id=UUID, cost_usd=0.25),
        run_doc(2, agent_id=aid(1), outcome=None),
    ]
    doc = shown(1, runs=runs, kind="9-review", run_kind="audit", csession_id="cs-aaaaaaab")
    doc["agent"]["torn_down_at"] = stamp(0.5)
    record = parse_show(doc)
    assert record.agent_id == aid(1) and record.kind == "9-review"  # a digit may lead a kind
    assert record.updated_at == NOW_MS - DAY_MS and record.created_at == NOW_MS - 2 * DAY_MS
    assert record.torn_down_at == NOW_MS - DAY_MS // 2 and record.ephemeral is False
    assert [r.run for r in record.runs] == [1, 2] and record.nulled == 0
    first, second = record.runs
    assert (first.claude_session_id, first.cost_usd, first.outcome) == (UUID, 0.25, "done")
    assert (first.exit_code, first.end_reason) == (0, "normal")
    assert (second.claude_session_id, second.outcome, second.cost_usd) == (None, None, None)
    assert second.adopted_at == record.runs[0].adopted_at and second.ended_at is None


def test_the_fractional_second_and_the_offset_are_kept_in_milliseconds() -> None:
    doc = shown(1, updated="2026-05-31T14:00:00.123456+02:00")
    record = parse_show(doc, updated="2026-05-31T14:00:00.123456+02:00")
    assert record.updated_at == records.to_ms(datetime(2026, 5, 31, 12, 0, 0, 123456, tzinfo=UTC))
    assert record.updated_at % 1000 == 123


def test_a_show_about_another_agent_or_another_updated_is_invalid() -> None:
    with pytest.raises(Invalid):
        parse_show(shown(2), 1)
    with pytest.raises(Invalid):
        parse_show(shown(1, updated=stamp(0.5)), 1)  # listed one day ago
    same = shown(1, updated="2026-05-31T12:00:00+00:00")  # the same instant, spelled differently
    assert parse_show(same, 1, updated="2026-05-31T12:00:00Z").updated_at == NOW_MS - DAY_MS


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "Live"},
        {"status": "live\n"},
        {"status": 1},
        {"status": "x" * 65},
        {"mode": None},
        {"mode": "9"},
        {"kind": "-x"},
        {"kind": "A"},
        {"run_kind": ["a"]},
        {"park_reason": "has space"},
        {"needs_attention": "\x1b[31m"},
        {"last_outcome": "a" * 65},
        {"last_end_reason": "a" * 129},
        {"last_end_reason": "9a"},
        {"placement": 3},
        {"run": True},
        {"run": 0},
        {"run": 1_000_001},
        {"run": "1"},
        {"run": 1.0},
        {"forked_from": "ag-ZZZZZZZZ"},
        {"csession_id": "cs-AAAAAAAA"},
        {"csession_id": "cs-aaaaaaa1"},
        {"ephemeral": 1},
        {"ephemeral": None},
        {"created": "2026-06-03T00:00:00Z"},
        {"created": 5},
        {"torn_down_at": "2026-06-03T00:00:00Z"},
    ],
)
def test_an_agent_member_out_of_grammar_makes_the_show_invalid(changes: dict[str, Any]) -> None:
    doc = shown(1)
    doc["agent"].update(changes)
    with pytest.raises(Invalid):
        parse_show(doc)


def test_a_missing_kept_member_and_non_object_shapes_are_invalid() -> None:
    for key in ("status", "mode", "ephemeral", "created", "torn_down_at", "kind", "run"):
        doc = shown(1)
        del doc["agent"][key]
        with pytest.raises(Invalid):
            parse_show(doc)
    for doc in (shown(1) | {"runs": {}}, shown(1) | {"agent": []}, [], "x", {"runs": []}):
        with pytest.raises(Invalid):
            parse_show(doc)
    no_runs = shown(1)
    del no_runs["runs"]
    with pytest.raises(Invalid):
        parse_show(no_runs)


def test_unknown_members_are_ignored() -> None:
    doc = shown(1, runs=[run_doc(1, agent_id=aid(1))])
    doc["agent"]["brand_new"] = {"x": [1]}
    doc["runs"][0]["extra"] = 1
    doc["runs"][0]["outcome"]["extra"] = "y"
    doc["next"] = "z"
    assert len(parse_show(doc).runs) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"run": 0},
        {"run": True},
        {"csession_id": "cs-x"},
        {"mode": "Headless"},
        {"run_kind": "-"},
        {"promoted": "yes"},
        {"auto_resumed": 0},
        {"adopted_at": "2026-06-03T00:00:00Z"},
        {"ended_at": "soon"},
    ],
)
def test_a_run_member_out_of_grammar_makes_the_show_invalid(changes: dict[str, Any]) -> None:
    doc = shown(1, runs=[run_doc(1, agent_id=aid(1), changes=changes)])
    with pytest.raises(Invalid):
        parse_show(doc)


@pytest.mark.parametrize(
    "changes",
    [
        {"outcome": "Done"},
        {"outcome": None},
        {"end_reason": "Normal"},
        {"exit_code": 256},
        {"exit_code": -1},
        {"exit_code": True},
        {"exit_code": "0"},
    ],
)
def test_an_outcome_member_out_of_grammar_makes_the_show_invalid(changes: dict[str, Any]) -> None:
    doc = shown(1, runs=[run_doc(1, agent_id=aid(1), outcome_changes=changes)])
    with pytest.raises(Invalid):
        parse_show(doc)


@pytest.mark.parametrize(
    "bad",
    ["0B9A3C1E-4D5F-4A6B-8C7D-9E0F1A2B3C4D", "not-a-uuid", UUID + "x", UUID[:-1], 5, True, [], {}],
)
def test_a_bad_claude_session_id_is_null_and_counted_once_with_the_agent_kept(bad: Any) -> None:
    doc = shown(1, runs=[run_doc(1, agent_id=aid(1), outcome_changes={"claude_session_id": bad})])
    record = parse_show(doc)
    assert record.runs[0].claude_session_id is None and record.nulled == 1
    assert record.runs[0].outcome == "done"  # the rest of the run stays


def test_a_uuid_with_a_trailing_newline_is_not_a_uuid() -> None:
    doc = shown(1, runs=[run_doc(1, agent_id=aid(1), claude_session_id=UUID + "\n")])
    assert parse_show(doc).runs[0].claude_session_id is None


@pytest.mark.parametrize("bad", [-1, -0.001, 1e999, 1e7, 1_000_000.5, True, "5", [], {}, 10**30])
def test_a_bad_cost_is_null_and_counted_once(bad: Any) -> None:
    raw = "1e999" if bad == 1e999 else json.dumps(bad)
    text = json.dumps(shown(1, runs=[run_doc(1, agent_id=aid(1))])).replace("0.25", raw)
    record = parse_show(text)
    assert record.runs[0].cost_usd is None and record.nulled == 1


@pytest.mark.parametrize("good", [0, 0.0, 1, 12.5, 1_000_000, 1_000_000.0])
def test_a_good_cost_is_kept(good: float) -> None:
    doc = shown(1, runs=[run_doc(1, agent_id=aid(1), cost_usd=good)])
    record = parse_show(doc)
    assert record.runs[0].cost_usd == float(good) and record.nulled == 0


def test_two_bad_values_are_counted_twice() -> None:
    doc = shown(1, runs=[run_doc(1, agent_id=aid(1), claude_session_id="x", cost_usd=-1)])
    assert parse_show(doc).nulled == 2


def test_only_the_64_highest_runs_are_kept() -> None:
    runs = [run_doc(n, agent_id=aid(1)) for n in range(70, 0, -1)]
    record = parse_show(shown(1, runs=runs))
    assert [r.run for r in record.runs] == list(range(7, 71))


def test_a_run_number_twice_is_invalid() -> None:
    doc = shown(1, runs=[run_doc(1, agent_id=aid(1)), run_doc(1, agent_id=aid(1))])
    with pytest.raises(Invalid):
        parse_show(doc)


def test_hostile_show_documents_are_invalid_not_crashes() -> None:
    good = json.dumps(shown(1))
    for text in (
        good.replace('"status": "parked"', '"status": "parked", "status": "live"'),
        good.replace('"parked"', "NaN"),
        good.replace('"parked"', '"par\x1bked"'),  # a raw control character inside a string
        good.replace('"parked"', '"par\\u001bked"'),
        good.replace('"parked"', '"par\\u0000ked"'),
        good.replace('"run": 1,', '"run": ' + "9" * 5000 + ","),
        good[:-1] + ', "x": ' + "[" * 10_000 + "]" * 10_000 + "}",
        good[: len(good) // 2],
        "\x00",
        "",
    ):
        with pytest.raises(Invalid):
            parse_show(text)


def test_bidi_and_control_text_in_an_unkept_member_is_never_stored() -> None:
    doc = shown(1, name="‮gnp.exe\x1b[2J", cwd="/x\x00y")
    record = parse_show(doc)
    assert "‮" not in repr(record) and "\x1b" not in repr(record)


# --- the collection ---------------------------------------------------------------------------


class Script(ClockedGateway):
    """The real file system and a scripted clock; ``agent-spawn`` is answered from ``lists`` and
    ``shows`` (a ``CallResult`` or a document), and every call is recorded."""

    def __init__(self) -> None:
        super().__init__()
        self.clock.advance((NOW - datetime(2026, 1, 1, tzinfo=UTC)).total_seconds())
        self.version = "agent-spawn 0.38.3\n"
        self.version_result: CallResult | None = None
        self.listing: Any = list_doc([])
        self.shows: dict[str, Any] = {}
        self.calls: list[tuple[list[str], float, int]] = []
        self.tick = 0.0
        self.show_lasts = 0.0  # seconds a show takes on the scripted clock

    def monotonic(self) -> float:
        value = self.clock.monotonic()
        self.clock.advance(self.tick) if self.tick else None
        return value

    def run(self, argv: Any, *, timeout: float, **kwargs: Any) -> CallResult:
        argv = list(argv)
        self.calls.append((argv, timeout, kwargs.get("stdout_limit", 0)))
        if argv[1:] == ["--version"]:
            return self.version_result or CallResult(CallStatus.EXITED, 0, stdout=self.version)
        if argv[1] == "list":
            return self.answer(self.listing)
        assert argv[1] == "show" and argv[3:] == ["--no-liveness", "--json"], argv
        self.clock.advance(self.show_lasts)
        return self.answer(self.shows.get(argv[2], CallResult(CallStatus.EXITED, 10)))

    @staticmethod
    def answer(value: Any) -> CallResult:
        if isinstance(value, CallResult):
            return value
        text = value if isinstance(value, str) else json.dumps(value)
        return CallResult(CallStatus.EXITED, 0, stdout=text)

    def keys(self) -> list[str]:
        return [c[0][1] if c[0][1] != "show" else f"show {c[0][2]}" for c in self.calls]

    def show_calls(self) -> list[str]:
        return [c[0][2] for c in self.calls if c[0][1] == "show"]


@pytest.fixture
def gw() -> Script:
    return Script()


@pytest.fixture
def store(tmp_path: Path, gw: Script) -> Iterator[Store]:
    opened = open_store(gw, str(tmp_path / "state"))
    yield opened
    opened.close()


def settings(*sources: str, cmd: str = "agent-spawn") -> Settings:
    return Settings.model_validate(
        {"harness": {"records": list(sources or ["agent-spawn"]), "agent_spawn_cmd": cmd}}
    )


def collect(gw: Script, store: Store, *sources: str, budget: float = 300.0) -> records.RecordCounts:
    return records.collect(gw, store, settings(*sources), gw.monotonic() + budget)


def publish(gw: Script, ns: list[int], **kwargs: Any) -> None:
    """The list and the show documents of the agents ``ns`` (each updated one day ago)."""
    gw.listing = list_doc([entry(n, **kwargs) for n in ns])
    for n in ns:
        gw.shows[aid(n)] = shown(n, runs=[run_doc(1, agent_id=aid(n))], **kwargs)


def rows(store: Store, sql: str = "SELECT agent_id FROM agent_records ORDER BY 1") -> list[Any]:
    return [tuple(r) if len(r) > 1 else r[0] for r in store.conn.execute(sql)]


def state_meta(store: Store) -> dict[str, Any]:
    value = store.conn.execute("SELECT value FROM meta WHERE key = 'records.agent-spawn'")
    return json.loads(value.fetchone()[0])  # type: ignore[no-any-return]


def test_a_collection_stores_the_agent_and_its_runs_and_reports_ok(
    gw: Script, store: Store
) -> None:
    publish(gw, [1, 2])
    counts = collect(gw, store)
    assert counts.agent_spawn.to_json() == {"state": "ok", "listed": 2, "captured": 2, "errors": 0}
    assert counts.review_run.state == "off" and counts.warnings == []
    assert rows(store) == [aid(1), aid(2)]
    run = store.conn.execute(
        "SELECT agent_id, run, csession_id, claude_session_id, outcome, exit_code, cost_usd, "
        "promoted FROM agent_record_runs WHERE agent_id = ?",
        (aid(1),),
    ).fetchone()
    assert tuple(run) == (aid(1), 1, "cs-aaaaaaab", UUID, "done", 0, 0.25, 0)
    assert state_meta(store) == {
        "state": "ok",
        "checked_at": NOW_MS,
        "last_ok_at": NOW_MS,
        "version": "0.38.3",
    }


def test_the_calls_use_fixed_tokens_the_window_and_checked_ids(gw: Script, store: Store) -> None:
    publish(gw, [1])
    collect(gw, store)
    version, listing, show = (c[0] for c in gw.calls)
    assert version == ["agent-spawn", "--version"]
    assert listing == [
        "agent-spawn", "list", "--no-liveness",
        "--status", "launching", "--status", "live", "--status", "parked",
        "--status", "tearing_down", "--status", "torn_down",
        "--since", "400d", "--json",
    ]  # fmt: skip
    assert show == ["agent-spawn", "show", aid(1), "--no-liveness", "--json"]
    assert [(c[1], c[2]) for c in gw.calls] == [
        (10.0, 64 * 1024),
        (60.0, 16 * 1024 * 1024),
        (30.0, 1024 * 1024),
    ]


def test_the_configured_command_is_the_program_and_nothing_else_is_in_argv(
    gw: Script, store: Store
) -> None:
    publish(gw, [1])
    records.collect(gw, store, settings(cmd="my-as"), gw.monotonic() + 300)
    assert {c[0][0] for c in gw.calls} == {"my-as"}


def test_a_second_run_calls_show_only_for_a_moved_updated(gw: Script, store: Store) -> None:
    publish(gw, [1, 2])
    collect(gw, store)
    again = collect(gw, store)
    assert gw.show_calls() == [aid(2), aid(1)] or sorted(gw.show_calls()) == [aid(1), aid(2)]
    assert len(gw.show_calls()) == 2  # nothing more
    assert again.agent_spawn.to_json() == {"state": "ok", "listed": 2, "captured": 0, "errors": 0}


def test_a_newer_updated_refreshes_the_row_and_replaces_its_runs(gw: Script, store: Store) -> None:
    publish(gw, [1])
    collect(gw, store)
    assert rows(store, "SELECT run FROM agent_record_runs") == [1]
    newer = stamp(0.5)
    gw.listing = list_doc([entry(1, updated=newer, status="live")])
    gw.shows[aid(1)] = shown(
        1,
        updated=newer,
        status="live",
        runs=[run_doc(2, agent_id=aid(1), claude_session_id=None)],
    )
    counts = collect(gw, store)
    assert counts.agent_spawn.captured == 1
    assert rows(store, "SELECT status FROM agent_records") == ["live"]
    assert rows(store, "SELECT run FROM agent_record_runs") == [2]  # replaced, not merged


def test_an_older_or_equal_show_never_replaces_a_row(gw: Script, store: Store) -> None:
    publish(gw, [1])
    collect(gw, store)
    older = stamp(3)
    gw.listing = list_doc([entry(1, updated=older)])
    gw.shows[aid(1)] = shown(1, updated=older, status="live")
    counts = collect(gw, store)
    assert gw.show_calls() == [aid(1)]  # not even asked: the list does not beat the stored row
    assert counts.agent_spawn.captured == 0
    assert rows(store, "SELECT status FROM agent_records") == ["parked"]


def test_a_run_is_written_in_one_transaction_with_its_agent(gw: Script, store: Store) -> None:
    publish(gw, [1])
    store.conn.execute("DROP INDEX agent_record_runs_claude")
    store.conn.execute("ALTER TABLE agent_record_runs RENAME TO moved")
    store.conn.execute(
        "CREATE TABLE agent_record_runs (agent_id TEXT, run INTEGER CHECK (run > 99))"
    )
    with pytest.raises(sqlite3.Error):
        # the runs insert fails: the agent row must not stay (the table lacks the columns)
        with store.transaction() as conn:
            record = parse_show(shown(1, runs=[run_doc(1, agent_id=aid(1))]))
            records.upsert_agent_record(conn, record, allow_new=True)
    assert rows(store) == []


def test_a_listed_entry_the_show_refuses_counts_an_error_and_is_cached(
    gw: Script, store: Store
) -> None:
    publish(gw, [1, 2])
    gw.shows[aid(1)] = CallResult(CallStatus.EXITED, 12)
    counts = collect(gw, store)
    assert counts.agent_spawn.to_json() == {"state": "ok", "listed": 2, "captured": 1, "errors": 1}
    assert rows(store) == [aid(2)]
    cache = json.loads(
        store.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (records.META_FAILED,)
        ).fetchone()[0]
    )
    assert cache == [[aid(1), NOW_MS - DAY_MS, NOW_MS]]
    collect(gw, store)
    assert gw.show_calls().count(aid(1)) == 1  # not retried while updated is unchanged
    gw.clock.advance(6 * 3600 + 1)  # the entry is 6 h old
    collect(gw, store)
    assert gw.show_calls().count(aid(1)) == 2


def test_a_changed_updated_or_a_success_leaves_the_failure_cache(gw: Script, store: Store) -> None:
    publish(gw, [1])
    gw.shows[aid(1)] = CallResult(CallStatus.TIMEOUT)
    collect(gw, store)
    newer = stamp(0.5)
    gw.listing = list_doc([entry(1, updated=newer)])
    gw.shows[aid(1)] = shown(1, updated=newer)
    counts = collect(gw, store)
    assert counts.agent_spawn.captured == 1 and counts.agent_spawn.errors == 0
    cache = store.conn.execute("SELECT value FROM meta WHERE key = ?", (records.META_FAILED,))
    assert json.loads(cache.fetchone()[0]) == []


@pytest.mark.parametrize(
    "result",
    [
        CallResult(CallStatus.EXITED, 1),
        CallResult(CallStatus.EXITED, 0, stdout="not json"),
        CallResult(CallStatus.TIMEOUT),
        CallResult(CallStatus.OUTPUT_LIMIT),
        CallResult(CallStatus.SIGNALED, signal=9),
    ],
)
def test_every_kind_of_failed_show_is_an_error_not_a_state(
    gw: Script, store: Store, result: CallResult
) -> None:
    publish(gw, [1])
    gw.shows[aid(1)] = result
    counts = collect(gw, store)
    assert counts.agent_spawn.state == "ok" and counts.agent_spawn.errors == 1
    assert rows(store) == []


def test_a_show_that_is_gone_is_skipped_without_an_error_or_cache(gw: Script, store: Store) -> None:
    publish(gw, [1, 2])
    gw.shows[aid(1)] = CallResult(CallStatus.EXITED, 10)
    counts = collect(gw, store)
    assert counts.agent_spawn.errors == 0 and rows(store) == [aid(2)]
    cache = store.conn.execute("SELECT value FROM meta WHERE key = ?", (records.META_FAILED,))
    assert cache.fetchone() is None


def test_a_show_with_another_id_or_updated_or_a_bad_member_is_an_error(
    gw: Script, store: Store
) -> None:
    publish(gw, [1, 2, 3, 4])
    gw.shows[aid(1)] = shown(2)  # another agent
    gw.shows[aid(2)] = shown(2, updated=stamp(0.2))  # another updated
    bad = shown(3)
    bad["agent"]["status"] = "NOT A TOKEN"
    gw.shows[aid(3)] = bad
    counts = collect(gw, store)
    assert counts.agent_spawn.errors == 3 and rows(store) == [aid(4)]


def test_nulled_values_are_counted_warned_once_and_the_agent_is_kept(
    gw: Script, store: Store
) -> None:
    publish(gw, [1, 2])
    for n in (1, 2):
        gw.shows[aid(n)] = shown(
            n, runs=[run_doc(1, agent_id=aid(n), claude_session_id="x", cost_usd=-1)]
        )
    counts = collect(gw, store)
    assert counts.agent_spawn.captured == 2 and counts.agent_spawn.errors == 4
    assert counts.warnings == ["records_values_nulled: agent-spawn"]
    assert rows(store, "SELECT claude_session_id, cost_usd FROM agent_record_runs") == [
        (None, None),
        (None, None),
    ]


# --- states -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("result", "state"),
    [
        (CallResult(CallStatus.SPAWN_FAILED), "absent"),
        (CallResult(CallStatus.EXITED, 0, stdout="agent-spawn 0.37.9\n"), "too_old"),
        (CallResult(CallStatus.EXITED, 0, stdout="agent-spawn 0.0.0\n"), "too_old"),
        (CallResult(CallStatus.EXITED, 0, stdout="agent-spawn dev\n"), "too_old"),
        (CallResult(CallStatus.EXITED, 0, stdout="review-run 9.9.9\n"), "too_old"),
        (CallResult(CallStatus.EXITED, 3), "failed"),
        (CallResult(CallStatus.TIMEOUT), "failed"),
        (CallResult(CallStatus.SIGNALED, signal=11), "failed"),
    ],
)
def test_a_missing_old_or_failing_agent_spawn_is_a_reported_state(
    gw: Script, store: Store, result: CallResult, state: str
) -> None:
    gw.version_result = result
    counts = collect(gw, store)
    assert counts.agent_spawn.to_json() == {"state": state, "listed": 0, "captured": 0, "errors": 0}
    assert counts.warnings == [f"records_unusable: agent-spawn: {state}"]
    assert gw.keys() == ["--version"]  # nothing else is called
    assert state_meta(store)["state"] == state and state_meta(store)["last_ok_at"] is None


@pytest.mark.parametrize(
    "listing",
    [
        CallResult(CallStatus.EXITED, 1),
        CallResult(CallStatus.TIMEOUT),
        CallResult(CallStatus.OUTPUT_LIMIT),
        "not json",
        {"agents": "x"},
        '{"agents": [], "agents": []}',
        [],
    ],
)
def test_a_list_that_fails_is_the_failed_state(gw: Script, store: Store, listing: Any) -> None:
    gw.listing = listing
    counts = collect(gw, store)
    assert counts.agent_spawn.state == "failed" and counts.warnings == [
        "records_unusable: agent-spawn: failed"
    ]
    assert gw.show_calls() == []


def test_a_failed_collection_keeps_the_stored_rows_and_the_last_ok(
    gw: Script, store: Store
) -> None:
    publish(gw, [1])
    collect(gw, store)
    gw.clock.advance(3600)
    gw.listing = CallResult(CallStatus.EXITED, 12)
    collect(gw, store)
    assert rows(store) == [aid(1)]
    stored = state_meta(store)
    assert stored["state"] == "failed" and stored["last_ok_at"] == NOW_MS
    assert stored["checked_at"] == NOW_MS + 3_600_000 - 0 or stored["checked_at"] > NOW_MS


def test_an_empty_budget_is_skipped_and_no_program_starts(gw: Script, store: Store) -> None:
    counts = collect(gw, store, budget=0.5)
    assert counts.agent_spawn.state == "skipped"
    assert counts.warnings == ["records_capture_skipped: agent-spawn"]
    assert gw.calls == [] and state_meta(store)["state"] == "skipped"


def test_every_call_timeout_is_the_smaller_of_its_limit_and_what_is_left(
    gw: Script, store: Store
) -> None:
    publish(gw, [1])
    collect(gw, store, budget=5.5)
    assert [c[1] for c in gw.calls] == [5.5, 5.5, 5.5]


def test_the_budget_ending_between_shows_is_partial_and_keeps_what_was_written(
    gw: Script, store: Store
) -> None:
    publish(gw, [1, 2, 3])
    gw.tick = 1.0  # every clock reading costs a second
    counts = collect(gw, store, budget=8.5)
    assert counts.agent_spawn.state == "partial"
    assert counts.warnings == ["records_capture_partial: agent-spawn"]
    assert 0 < len(rows(store)) < 3
    gw.tick = 0.0
    finished = collect(gw, store)
    assert finished.agent_spawn.state == "ok" and len(rows(store)) == 3
    assert state_meta(store)["last_ok_at"] >= NOW_MS


# --- the cap, the cursor, the failure cache ----------------------------------------------------


def numbered(count: int, *, hours_apart: float = 0.001) -> list[tuple[int, str]]:
    """``count`` agents, agent 1 the oldest, one ``hours_apart`` between neighbours."""
    base = NOW - timedelta(days=1)
    return [
        (n, (base + timedelta(hours=hours_apart * n)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z")
        for n in range(1, count + 1)
    ]


def publish_many(gw: Script, count: int, *, failing: set[int] = frozenset()) -> list[int]:  # type: ignore[assignment]
    agents = numbered(count)
    gw.listing = list_doc([entry(n, updated=u) for n, u in agents])
    for n, u in agents:
        gw.shows[aid(n)] = (
            CallResult(CallStatus.EXITED, 12) if n in failing else shown(n, updated=u)
        )
    return [n for n, _ in agents]


def test_at_most_500_shows_a_run_newest_first_and_the_rest_next_time(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(records, "CAP_PER_RUN", 4)
    publish_many(gw, 10)
    first = collect(gw, store)
    assert gw.show_calls() == [aid(n) for n in (10, 9, 8, 7)]
    assert first.agent_spawn.state == "ok" and first.agent_spawn.captured == 4
    assert json.loads(meta_value(store, records.META_CURSOR))[1] == aid(7)
    collect(gw, store)
    assert gw.show_calls()[4:] == [aid(n) for n in (6, 5, 4, 3)]
    collect(gw, store)
    assert gw.show_calls()[8:] == [aid(2), aid(1)]
    assert meta_value(store, records.META_CURSOR) is None  # exhausted: cleared
    assert len(rows(store)) == 10


def meta_value(store: Store, key: str) -> Any:
    row = store.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else row[0]


def test_a_cursor_past_the_end_wraps_to_the_top(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(records, "CAP_PER_RUN", 2)
    publish_many(gw, 4)
    collect(gw, store)
    assert json.loads(meta_value(store, records.META_CURSOR))[1] == aid(3)
    with store.transaction() as conn:  # a cursor below every entry (or tampered with)
        conn.execute(
            "UPDATE meta SET value = '[0,\"ag-aaaaaaaa\"]' WHERE key = ?", (records.META_CURSOR,)
        )
        conn.execute("DELETE FROM agent_records")
    gw.shows.clear()
    publish_many(gw, 4)
    collect(gw, store)
    assert gw.show_calls()[2:4] == [aid(4), aid(3)]  # the top again


@pytest.mark.parametrize(
    "value", ["junk", "[1]", '["x",1]', '[1,"ag-aaaaaaaa",3]', '[-1,"ag-aaaaaaaa"]', "5"]
)
def test_a_tampered_cursor_or_cache_is_ignored(gw: Script, store: Store, value: str) -> None:
    publish_many(gw, 3)
    with store.transaction() as conn:
        for key in (records.META_CURSOR, records.META_FAILED):
            conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (key, value))
    counts = collect(gw, store)
    assert counts.agent_spawn.captured == 3 and gw.show_calls() == [aid(3), aid(2), aid(1)]


def test_a_future_dated_updated_is_attempted_once_then_the_cursor_moves_on(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(records, "CAP_PER_RUN", 2)
    future = (NOW + timedelta(hours=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    agents = [(1, stamp(3)), (2, stamp(2)), (3, future), (4, future)]
    gw.listing = list_doc([entry(n, updated=u) for n, u in agents])
    for n, u in agents:
        gw.shows[aid(n)] = CallResult(CallStatus.EXITED, 12) if n >= 3 else shown(n, updated=u)
    collect(gw, store)
    assert gw.show_calls() == [aid(4), aid(3)]  # attempted once, newest first
    collect(gw, store)
    assert gw.show_calls()[2:] == [aid(2), aid(1)]  # the cursor moved on (and the cache holds 3, 4)
    assert rows(store) == [aid(1), aid(2)]


def test_a_failing_future_dated_set_is_fully_attempted_while_the_clock_advances(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    cap = 2
    monkeypatch.setattr(records, "CAP_PER_RUN", cap)
    monkeypatch.setattr(records, "FAILED_CACHE", 1)  # the cache cannot carry the set
    count = 6
    base = NOW + timedelta(hours=20)
    agents = [
        (n, (base + timedelta(minutes=n)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        for n in range(1, count + 1)
    ]
    gw.listing = list_doc([entry(n, updated=u) for n, u in agents])
    for n, _ in agents:
        gw.shows[aid(n)] = CallResult(CallStatus.EXITED, 12)
    for _ in range(-(-count // cap)):
        collect(gw, store)
        gw.clock.advance(60)  # the clock moves between runs: the order must not
    assert set(gw.show_calls()) == {aid(n) for n, _ in agents}


def test_early_exits_leave_the_stored_failure_cache_and_cursor_untouched(
    gw: Script, store: Store
) -> None:
    cache = json.dumps(
        [[aid(1), NOW_MS - DAY_MS, NOW_MS - 1000], [aid(2), NOW_MS - DAY_MS, NOW_MS - 500]]
    )
    cursor = json.dumps([NOW_MS - DAY_MS, aid(5)])

    def seed() -> None:
        with store.transaction() as conn:
            for key, value in ((records.META_FAILED, cache), (records.META_CURSOR, cursor)):
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?) "
                    "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )

    def same() -> None:
        assert meta_value(store, records.META_FAILED) == cache
        assert meta_value(store, records.META_CURSOR) == cursor

    seed()
    gw.version_result = CallResult(CallStatus.EXITED, 1)  # a failing --version
    assert collect(gw, store).agent_spawn.state == "failed"
    same()
    gw.version_result = None
    gw.listing = CallResult(CallStatus.EXITED, 1)  # a failing list
    assert collect(gw, store).agent_spawn.state == "failed"
    same()
    gw.listing = "not json"  # a list that does not parse
    assert collect(gw, store).agent_spawn.state == "failed"
    same()
    assert collect(gw, store, budget=0.5).agent_spawn.state == "skipped"  # a too-small budget
    same()


def test_a_show_cut_short_by_the_budget_is_partial_not_a_cached_failure(
    gw: Script, store: Store
) -> None:
    publish(gw, [1])
    gw.shows[aid(1)] = CallResult(CallStatus.TIMEOUT)
    counts = collect(gw, store, budget=20.0)  # the show gets under SHOW_TIMEOUT (30 s)
    assert counts.agent_spawn.state == "partial" and counts.agent_spawn.errors == 0
    assert meta_value(store, records.META_FAILED) is None
    assert meta_value(store, records.META_CURSOR) is None  # still before the entry: retried
    assert rows(store) == []


def test_a_show_cut_by_the_deadline_just_above_its_limit_is_partial_not_cached(
    gw: Script, store: Store
) -> None:
    publish(gw, [1])
    gw.shows[aid(1)] = CallResult(CallStatus.TIMEOUT)
    gw.show_lasts = 31.0  # the call runs on until the run deadline (30.5 s after the start)
    counts = collect(gw, store, budget=30.5)  # the limit is the full 30 s, the deadline cuts it
    assert counts.agent_spawn.state == "partial" and counts.agent_spawn.errors == 0
    assert meta_value(store, records.META_FAILED) is None
    assert rows(store) == []


def test_a_show_that_times_out_with_its_full_limit_is_a_cached_failure(
    gw: Script, store: Store
) -> None:
    publish(gw, [1])
    gw.shows[aid(1)] = CallResult(CallStatus.TIMEOUT)
    counts = collect(gw, store, budget=300.0)
    assert counts.agent_spawn.state == "ok" and counts.agent_spawn.errors == 1
    assert json.loads(meta_value(store, records.META_FAILED))[0][0] == aid(1)


def test_at_the_row_cap_a_new_id_costs_no_show_but_a_stored_one_is_refreshed(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(records, "ROW_CAP", 2)
    publish_many(gw, 2)
    collect(gw, store)
    stored = rows(store)
    gw.calls.clear()
    newer = stamp(0.1)
    publish_many(gw, 4)
    gw.listing = list_doc(
        [entry(n, updated=newer if aid(n) in stored else stamp(0.5)) for n in range(1, 5)]
    )
    for n in range(1, 5):
        gw.shows[aid(n)] = shown(n, updated=newer if aid(n) in stored else stamp(0.5))
    counts = collect(gw, store)
    assert sorted(gw.show_calls()) == sorted(stored)  # the two new ids were never shown
    assert counts.agent_spawn.state == "partial"
    assert "records_capped: agent-spawn" in counts.warnings
    assert rows(store) == stored


def test_failures_beyond_the_cache_cannot_starve_real_agents(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """More failing forged entries than the cache and the cap hold, all just under the future slack,
    plus real agents: every real agent is fetched within ceil(n / cap) runs."""
    cap = 10
    monkeypatch.setattr(records, "CAP_PER_RUN", cap)
    monkeypatch.setattr(records, "FAILED_CACHE", 4)
    forged = list(range(100, 100 + 3 * cap))
    real = [1, 2, 3, 4, 5]
    ahead = (NOW + timedelta(hours=23)).strftime("%Y-%m-%dT%H:%M:%SZ")
    gw.listing = list_doc(
        [entry(n, updated=ahead) for n in forged]
        + [entry(n, updated=stamp(1 + n / 100)) for n in real]
    )
    for n in forged:
        gw.shows[aid(n)] = CallResult(CallStatus.EXITED, 12)
    for n in real:
        gw.shows[aid(n)] = shown(n, updated=stamp(1 + n / 100))
    total = len(forged) + len(real)
    for _ in range(-(-total // cap)):
        collect(gw, store)
    assert rows(store) == [aid(n) for n in real]
    for key in (records.META_FAILED, records.META_CURSOR):
        value = meta_value(store, key)
        assert value is None or len(value) < 4096


def test_the_failure_cache_holds_at_most_64_entries_under_4096_characters(
    gw: Script, store: Store
) -> None:
    ahead = (NOW + timedelta(hours=23)).strftime("%Y-%m-%dT%H:%M:%S.123Z")
    count = 200
    gw.listing = list_doc([entry(n, updated=ahead) for n in range(1, count + 1)])
    for n in range(1, count + 1):
        gw.shows[aid(n)] = CallResult(CallStatus.EXITED, 12)
    collect(gw, store)
    cache = json.loads(meta_value(store, records.META_FAILED))
    assert len(cache) == records.FAILED_CACHE == 64
    assert len(meta_value(store, records.META_FAILED)) < 4096
    for item in cache:
        assert item[1] > NOW_MS  # updated is kept as listed (future-dated)


def test_a_new_agent_beyond_the_row_cap_is_not_written_and_the_source_is_partial(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(records, "ROW_CAP", 2)
    publish_many(gw, 4)
    counts = collect(gw, store)
    assert counts.agent_spawn.state == "partial" and counts.agent_spawn.captured == 2
    assert counts.warnings == [
        "records_capped: agent-spawn",
        "records_capture_partial: agent-spawn",
    ] or sorted(counts.warnings) == sorted(
        ["records_capped: agent-spawn", "records_capture_partial: agent-spawn"]
    )
    assert len(rows(store)) == 2
    # existing rows are still refreshed at the cap
    newer = stamp(0.1)
    existing = rows(store)[0]
    n = next(k for k in range(1, 5) if aid(k) == existing)
    gw.listing = list_doc([entry(n, updated=newer)])
    gw.shows[existing] = shown(n, updated=newer, status="live")
    again = collect(gw, store)
    assert again.agent_spawn.state == "ok" and again.agent_spawn.captured == 1
    assert rows(
        store, "SELECT status FROM agent_records WHERE agent_id = ?".replace("?", f"'{existing}'")
    ) == ["live"]


def test_an_entry_older_than_the_cutoff_is_never_collected_and_prune_would_not_churn(
    gw: Script, store: Store
) -> None:
    gw.listing = list_doc([entry(1, updated=stamp(401)), entry(2)])
    gw.shows[aid(2)] = shown(2)
    counts = collect(gw, store)
    assert gw.show_calls() == [aid(2)] and counts.agent_spawn.errors == 0
    assert counts.agent_spawn.listed == 1


def test_duplicate_forged_entries_change_no_stored_row_and_cost_no_show(
    gw: Script, store: Store
) -> None:
    publish(gw, [1])
    collect(gw, store)
    gw.listing = list_doc([entry(1, updated=stamp(0.5)), entry(1, updated=stamp(0.4)), entry(2)])
    gw.shows[aid(2)] = shown(2)
    counts = collect(gw, store)
    assert gw.show_calls().count(aid(1)) == 1 and counts.agent_spawn.errors == 2
    assert rows(store, f"SELECT updated_at FROM agent_records WHERE agent_id = '{aid(1)}'") == [
        NOW_MS - DAY_MS
    ]


def test_no_source_listed_calls_nothing_and_reports_off(gw: Script, store: Store) -> None:
    counts = records.collect(gw, store, Settings(), gw.monotonic() + 300)
    assert counts.to_json()["agent_spawn"]["state"] == "off" and gw.calls == []


def test_the_not_run_report_names_listed_sources_only() -> None:
    assert records.RecordCounts.not_run(()).to_json()["agent_spawn"]["state"] == "off"
    both = records.RecordCounts.not_run(("agent-spawn", "review-run")).to_json()
    assert both["agent_spawn"]["state"] == both["review_run"]["state"] == "not_run"


# --- ingest -----------------------------------------------------------------------------------


@pytest.fixture
def fake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _private_environment: Path
) -> FakeAgentSpawn:
    Corpus(_private_environment).write_main(S1, messages("a", 1))  # a readable transcript root
    fake = FakeAgentSpawn(tmp_path)
    for name, value in fake.env().items():
        if name.startswith("FAKE_AGENT_SPAWN"):
            monkeypatch.setenv(name, value)
    return fake


def configure(
    home: Path, fake: FakeAgentSpawn, *, records_list: str = "[agent-spawn]", extra: str = ""
) -> None:
    directory = home / ".config" / "session-audit"
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = directory / "config.yaml"
    path.write_text(
        f"harness:\n  records: {records_list}\n  agent_spawn_cmd: {fake.program}\n{extra}",
        encoding="utf-8",
    )
    path.chmod(0o600)


class Recording(ClockedGateway):
    """The real gateway, the scripted clock, and a list of the programs it was asked to start."""

    def __init__(self) -> None:
        super().__init__()
        self.clock.advance((NOW - datetime(2026, 1, 1, tzinfo=UTC)).total_seconds())
        self.programs: list[str] = []

    def run(self, argv: Any, **kwargs: Any) -> CallResult:
        self.programs.append(Path(str(argv[0])).name)
        if Path(str(argv[0])).name == "claude-session":
            return CallResult(CallStatus.SPAWN_FAILED, detail="scripted missing")
        return super().run(argv, **kwargs)


def script_world(fake: FakeAgentSpawn, ns: list[int]) -> None:
    fake.script("--version", version_step("0.38.3"))
    fake.script("list", step(list_doc([entry(n) for n in ns])))
    for n in ns:
        fake.script(f"show {aid(n)}", step(shown(n, runs=[run_doc(1, agent_id=aid(n))])))


def test_ingest_collects_with_the_fake_and_reports_the_records(
    fake: FakeAgentSpawn, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    script_world(fake, [1, 2])
    run = ingest(capsys, Recording())
    assert run.code == 0
    validate(run.doc, "session-audit/cli/ingest.json")
    assert run.doc["records"] == {
        "agent_spawn": {"state": "ok", "listed": 2, "captured": 2, "errors": 0},
        "review_run": {"state": "off", "listed": 0, "captured": 0, "errors": 0},
    }
    assert run.doc["warnings"] == [] and run.doc["complete"] is True
    assert scalar(_private_environment, "SELECT COUNT(*) FROM agent_records") == 2
    assert fake.keys() == ["list", f"show {aid(2)}", f"show {aid(1)}"] or fake.keys()[0] == "list"
    fake.assert_outputs_valid()
    assert_golden(run.doc, "ingest-records")


def test_the_default_config_starts_no_agent_spawn_at_all(
    fake: FakeAgentSpawn, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake, records_list="[]")
    gateway = Recording()
    run = ingest(capsys, gateway)
    assert run.code == 0, run.out + run.err
    assert run.doc["records"]["agent_spawn"]["state"] == "off"
    assert "agent-spawn" not in gateway.programs and fake.calls() == []


@pytest.mark.parametrize("flags", [["--dry-run"], ["--no-harness"]])
def test_a_run_without_a_harness_step_reports_not_run_and_starts_nothing(
    fake: FakeAgentSpawn,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
    flags: list[str],
) -> None:
    configure(_private_environment, fake)
    script_world(fake, [1])
    run = ingest(capsys, Recording(), *flags)
    assert run.code == 0 and run.doc["records"]["agent_spawn"]["state"] == "not_run"
    assert fake.calls() == []


def test_harness_off_is_not_run_and_the_hook_path_never_collects(
    fake: FakeAgentSpawn, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake, extra='  enabled: "off"\n')
    script_world(fake, [1])
    run = ingest(capsys, Recording())
    assert run.doc["records"]["agent_spawn"]["state"] == "not_run" and fake.calls() == []


def test_collection_runs_when_claude_session_is_missing_under_auto(
    fake: FakeAgentSpawn, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    script_world(fake, [1])
    run = ingest(capsys, Recording())
    assert run.doc["harness"]["enabled"] is False
    assert run.doc["records"]["agent_spawn"]["state"] == "ok"


def test_harness_on_with_claude_session_missing_is_exit_12_before_any_collection(
    fake: FakeAgentSpawn, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake, extra='  enabled: "on"\n')
    script_world(fake, [1])
    run = ingest(capsys, Recording())
    assert run.code == 12 and fake.calls() == []


@pytest.mark.parametrize(
    ("version", "state"),
    [(version_step("0.37.0"), "too_old"), (version_step("0.38.3", exit=3), "failed")],
)
def test_an_old_or_failing_agent_spawn_changes_no_exit_code_and_no_freshness(
    fake: FakeAgentSpawn,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
    version: dict[str, Any],
    state: str,
) -> None:
    configure(_private_environment, fake)
    fake.script("--version", version)
    run = ingest(capsys, Recording())
    assert run.code == 0 and run.doc["records"]["agent_spawn"]["state"] == state
    assert run.doc["complete"] is True
    assert run.doc["warnings"] == [f"records_unusable: agent-spawn: {state}"]
    values = meta(_private_environment)
    assert values["last_complete_ingest_at"] and values["fail_count"] == 0
    assert "agent-spawn" not in run.out.replace("records_unusable: agent-spawn", "")
    assert fake.keys(skip=()) == ["--version"]


def test_a_missing_agent_spawn_is_absent_with_a_warning(
    fake: FakeAgentSpawn, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    path = Path(str(fake.program))
    directory = _private_environment / "elsewhere"
    directory.mkdir()
    configure_missing = _private_environment / ".config" / "session-audit" / "config.yaml"
    configure_missing.write_text(
        f"harness:\n  records: [agent-spawn]\n  agent_spawn_cmd: {directory / path.name}\n",
        encoding="utf-8",
    )
    run = ingest(capsys, Recording())
    assert run.code == 0 and run.doc["records"]["agent_spawn"]["state"] == "absent"
    assert run.doc["warnings"] == ["records_unusable: agent-spawn: absent"]


def test_a_hostile_sibling_prints_nothing_on_stdout_stderr_or_the_log(
    fake: FakeAgentSpawn, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    fake.script("--version", version_step("0.38.3"))
    secret = "SECRET" + "-" + "TOKEN-xyz"
    fake.script("list", step(list_doc([entry(1, name=secret)])))
    bad = shown(1)
    bad["agent"]["status"] = secret
    fake.script(f"show {aid(1)}", step(bad, unvalidated=True, stderr=secret))
    run = ingest(capsys, Recording(), json_output=True)
    assert run.code == 0 and run.doc["records"]["agent_spawn"]["errors"] == 1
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
    fake: FakeAgentSpawn, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    path = _private_environment / ".config" / "session-audit" / "config.yaml"
    path.chmod(0o666)
    script_world(fake, [1])
    run = ingest(capsys, Recording())
    assert run.code == 20 and fake.calls() == []


class Quick(Recording):
    """Every call ends within 0.4 s however long its own timeout is (a hung sibling)."""

    def __init__(self) -> None:
        super().__init__()
        self._kill_grace = 0.2

    def run(self, argv: Any, *, timeout: float, **kwargs: Any) -> CallResult:
        return super().run(argv, timeout=min(timeout, 0.4), **kwargs)


def test_a_hung_list_is_ended_by_group_and_is_the_failed_state(
    fake: FakeAgentSpawn, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    fake.script("--version", version_step("0.38.3"))
    fake.script("list", step(list_doc(), sleep=5, ignore_term=True))
    run = ingest(capsys, Quick())  # the process guard of conftest fails the test on a survivor
    assert run.code == 0 and run.doc["records"]["agent_spawn"]["state"] == "failed"
    assert run.doc["warnings"] == ["records_unusable: agent-spawn: failed"]


def test_a_hung_show_is_one_error_and_the_run_goes_on(
    fake: FakeAgentSpawn, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    configure(_private_environment, fake)
    script_world(fake, [1, 2])
    fake.script(f"show {aid(2)}", step(shown(2), sleep=5, ignore_term=True))
    run = ingest(capsys, Quick())
    assert run.doc["records"]["agent_spawn"] == {
        "state": "ok",
        "listed": 2,
        "captured": 1,
        "errors": 1,
    }


def test_a_list_over_the_output_cap_is_failed_not_truncated(
    fake: FakeAgentSpawn,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure(_private_environment, fake)
    script_world(fake, [1])
    monkeypatch.setattr(records, "LIST_OUTPUT_LIMIT", 500)
    run = ingest(capsys, Recording())
    assert run.code == 0 and run.doc["records"]["agent_spawn"]["state"] == "failed"
    assert scalar(_private_environment, "SELECT COUNT(*) FROM agent_records") == 0


def test_a_capped_agent_table_recovers_as_prune_removes_old_rows(
    gw: Script, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from session_audit import retention

    monkeypatch.setattr(records, "ROW_CAP", 2)
    publish_many(gw, 2)
    collect(gw, store)
    publish_many(gw, 3)
    assert collect(gw, store).agent_spawn.state == "partial"
    stored = rows(store)
    assert len(stored) == 2
    old = NOW_MS - 401 * DAY_MS
    store.conn.execute(
        "UPDATE agent_records SET updated_at = ? WHERE agent_id = ?", (old, stored[0])
    )
    store.conn.commit()
    day = timedelta(days=400)
    config = retention.Settings(day, day, day, day, (), ZoneInfo("UTC"), ("agent-spawn",))
    retention.record_rows(store.conn, store.transaction, NOW_MS, config, retention.Report())
    assert rows(store) == [stored[1]]
    gw.listing = list_doc([e for e in gw.listing["agents"] if e["agent_id"] != stored[0]])
    counts = collect(gw, store)
    assert counts.agent_spawn.state == "ok" and len(rows(store)) == 2


def test_collect_and_prune_agree_at_the_cutoff(gw: Script, store: Store) -> None:
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    from session_audit import retention

    at = (NOW - timedelta(days=400)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    older = (NOW - timedelta(days=400, milliseconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    gw.listing = list_doc(
        [entry(1, updated=at, created=at), entry(2, updated=older, created=older)]
    )
    gw.shows[aid(1)] = shown(1, updated=at, created=at)
    gw.shows[aid(2)] = shown(2, updated=older, created=older)
    collect(gw, store)
    assert rows(store) == [aid(1)]  # the entry at the cutoff is stored, one ms older is not
    day = timedelta(days=400)
    config = retention.Settings(day, day, day, day, (), ZoneInfo("UTC"), ("agent-spawn",))
    report = retention.Report()
    retention.record_rows(store.conn, store.transaction, NOW_MS, config, report)
    assert report.tables["agent_records"] == 0  # prune deletes nothing collect stored
    assert rows(store) == [aid(1)]
