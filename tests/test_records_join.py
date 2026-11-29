"""Record enrichment, the query-time join and its outputs (interface, Record enrichment, The join
and Outputs; design E2, E9, E17, E19): ``sessions``, ``show``, ``export sessions`` and ``usage``
through the real CLI on a synthetic corpus, with record rows inserted directly (the collection has
its own tests). Nothing here starts a sibling program."""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from session_audit import records
from session_audit.cli import main
from session_audit.commands import usage as usage_command

from .golden import assert_golden
from .ingesthelp import S1, S2, S3, Corpus, TickGateway, ingest, state_dir_of
from .schemas import OWN_SCHEMA_ROOT, validate
from .storehelp import ClockedGateway

A1, A2, A3 = "ag-aaaaaaaa", "ag-bbbbbbbb", "ag-cccccccc"
C1, C2, C3 = "cs-aaaaaaaa", "cs-bbbbbbbb", "cs-cccccccc"
R1, R2, R3 = "rr-aaaaaaaa", "rr-bbbbbbbb", "rr-cccccccc"
T0 = 1_700_000_000_000
REPO = "git.example.com/team/app"


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> TickGateway:
    gateway = TickGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    return gateway


@pytest.fixture
def home(gw: TickGateway, capsys: pytest.CaptureFixture[str], _private_environment: Path) -> Path:
    corpus = Corpus(_private_environment)
    from .eventhelp import message

    for number, sid in enumerate((S1, S2, S3)):
        corpus.write_main(sid, [message(f"m{number}", 10 + number, t=100 * number)], project="p")
    assert ingest(capsys, gw).code == 0
    return _private_environment


def configure(home: Path, listed: str, *, collect: bool = True) -> None:
    """List the sources in the config and, by default, record a good collection for each."""
    if collect:
        for source in ("agent-spawn", "review-run"):
            if source in listed:
                collected(home, source)
    directory = home / ".config" / "session-audit"
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = directory / "config.yaml"
    path.write_text(f"harness:\n  records: {listed}\n", encoding="utf-8")
    path.chmod(0o600)


def db(home: Path) -> sqlite3.Connection:
    return sqlite3.connect(state_dir_of(home) / "state.db")


def sql(home: Path, text: str, *params: object) -> None:
    conn = db(home)
    try:
        conn.execute(text, params)
        conn.commit()
    finally:
        conn.close()


def add_snapshot(home: Path, csession: str, claude_ids: list[str]) -> None:
    sql(
        home,
        "INSERT INTO harness_runs (csession_id, updated_at, claude_session_ids, kind, labels, "
        "run, outcome, end_reason, cost_usd, turns, skill, repo, final) "
        "VALUES (?, '2026-01-01T00:00:00Z', ?, 'review', '[]', 1, 'done', NULL, 0.5, 3, NULL, "
        "NULL, 1)",
        csession,
        json.dumps(claude_ids),
    )


def add_agent(
    home: Path,
    agent: str,
    *,
    csession: str | None = None,
    claude: str | None = None,
    updated: int = T0,
    park_reason: str | None = "done",
) -> None:
    sql(
        home,
        "INSERT INTO agent_records (agent_id, csession_id, status, kind, run_kind, mode, "
        "park_reason, ephemeral, created_at, updated_at) "
        "VALUES (?, ?, 'torn_down', 'review', 'review', 'headless', ?, 0, ?, ?)",
        agent,
        csession,
        park_reason,
        T0 - 1000,
        updated,
    )
    sql(
        home,
        "INSERT INTO agent_record_runs (agent_id, run, csession_id, claude_session_id, mode, "
        "promoted, auto_resumed, outcome, cost_usd) VALUES (?, 1, ?, ?, 'headless', 0, 1, "
        "'done', 0.25)",
        agent,
        csession or C3,
        claude,
    )


def add_review(
    home: Path,
    run: str,
    *,
    agent: str | None = None,
    csession: str | None = None,
    created: int = T0,
    state: str = "done",
    repo: str = REPO,
    counts: str | None = None,
) -> None:
    sql(
        home,
        "INSERT INTO review_records (run_id, agent_id, csession_id, state, mode, skill, repo, pr, "
        "verdict, risk, severity_counts, coverage_status, warnings, created_at, finished_at) "
        "VALUES (?, ?, ?, ?, 'headless', 'review-pr', ?, ?, 'comment', 'low', ?, 'full', '[]', "
        "?, ?)",
        run,
        agent,
        csession,
        state,
        repo,
        f"{repo}#42",
        counts,
        created,
        created + 5,
    )


def collected(home: Path, source: str, *, ok: bool = True) -> None:
    value = {
        "state": "ok" if ok else "failed",
        "checked_at": T0 + 10,
        "last_ok_at": T0 + 10 if ok else None,
        "version": "0.38.3",
    }
    sql(
        home,
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        f"records.{source}",
        json.dumps(value),
    )


class Result:
    def __init__(self, code: int, out: str, err: str) -> None:
        self.code, self.out, self.err = code, out, err

    @property
    def doc(self) -> dict[str, Any]:
        return json.loads(self.out)  # type: ignore[no-any-return]


def run(capsys: pytest.CaptureFixture[str], gw: ClockedGateway, *argv: str) -> Result:
    capsys.readouterr()
    code = main([*argv], gateway=gw, stdin_is_tty=False)
    captured = capsys.readouterr()
    return Result(code, captured.out, captured.err)


def slots(capsys: pytest.CaptureFixture[str], gw: ClockedGateway, sid: str = S1) -> dict[str, Any]:
    result = run(capsys, gw, "show", "--json", sid)
    assert result.code == 0, result.err
    validate(result.doc, "session-audit/cli/show.json")
    return result.doc["session"]["records"]  # type: ignore[no-any-return]


BOTH = "[agent-spawn, review-run]"


# --- opt-in and the empty states ----------------------------------------------------------------


def test_with_no_source_listed_stored_rows_join_nothing_and_slots_are_not_collected(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    add_agent(home, A1, claude=S1)
    add_review(home, R1, agent=A1)
    collected(home, "agent-spawn")
    got = slots(capsys, gw)
    for slot in got.values():
        assert slot == {
            "state": "not_collected",
            "via": None,
            "matches": 0,
            "conflict": False,
            "record": None,
        }
    listing = run(capsys, gw, "sessions", "--json").doc
    validate(listing, "session-audit/cli/sessions.json")
    assert {json.dumps(s["records"], sort_keys=True) for s in listing["sessions"]} == {
        json.dumps(got, sort_keys=True)
    }


def test_a_listed_source_without_a_match_is_unmatched_once_collected_else_not_collected(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH, collect=False)
    assert slots(capsys, gw)["agent_spawn"]["state"] == "not_collected"
    collected(home, "agent-spawn")
    collected(home, "review-run", ok=False)  # failed, never ok: still not collected
    got = slots(capsys, gw)
    assert got["agent_spawn"]["state"] == "unmatched"
    assert got["review_run"]["state"] == "not_collected"


def test_a_source_not_listed_is_ignored_even_with_stored_rows_and_state(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    add_agent(home, A1, claude=S1)
    add_review(home, R1, agent=A1)
    collected(home, "agent-spawn")
    collected(home, "review-run")
    configure(home, "[review-run]")  # agent-spawn was listed earlier and was removed
    got = slots(capsys, gw)
    assert got["agent_spawn"]["state"] == "not_collected"
    assert got["review_run"]["state"] == "unmatched"  # no agent to reach the review through
    store = run(capsys, gw, "show", "--json", S1).doc["store"]["records"]
    assert store["agent_spawn"] == {"state": None, "checked_at": None, "last_ok_at": None}
    assert store["review_run"]["state"] == "ok"


def test_a_store_without_the_record_tables_reads_as_empty(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    """A read-only command leaves migration 4300 pending: the tables may not exist."""
    configure(home, BOTH, collect=False)
    collected(home, "agent-spawn")
    for table in ("agent_record_runs", "agent_records", "review_records"):
        sql(home, f"DROP TABLE {table}")
    got = slots(capsys, gw)
    assert got["agent_spawn"]["state"] == "unmatched"
    assert got["review_run"]["state"] == "not_collected"
    assert run(capsys, gw, "usage", "--json", "--by", "review_repo").code == 0


# --- the agent slot -----------------------------------------------------------------------------


def test_agent_via_session_id_needs_no_snapshot(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_agent(home, A1, csession=C1, claude=S1)
    slot = slots(capsys, gw)["agent_spawn"]
    assert (slot["state"], slot["via"], slot["matches"], slot["conflict"]) == (
        "matched",
        "session_id",
        1,
        False,
    )
    record = slot["record"]
    assert record["agent_id"] == A1 and record["source"] == "agent-spawn"
    assert record["ephemeral"] is False and record["run_count"] == 1
    assert [r["claude_session_id"] for r in record["runs"]] == [S1]
    assert record["runs"][0]["cost_usd"] == 0.25
    assert record["updated_at"].endswith("Z")


def test_agent_via_csession_id_needs_the_snapshot_and_lists_no_runs(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_agent(home, A1, csession=C1, claude="99999999-9999-4999-8999-999999999999")
    assert slots(capsys, gw)["agent_spawn"]["state"] == "unmatched"  # no snapshot: no link
    add_snapshot(home, C1, [S1])
    slot = slots(capsys, gw)["agent_spawn"]
    assert (slot["state"], slot["via"]) == ("matched", "csession_id")
    assert slot["record"]["runs"] == [] and slot["record"]["run_count"] == 1


def test_agent_via_both(home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]) -> None:
    configure(home, BOTH)
    add_agent(home, A1, csession=C1, claude=S1)
    add_snapshot(home, C1, [S1])
    assert slots(capsys, gw)["agent_spawn"]["via"] == "both"


def test_no_guess_from_labels_directories_or_other_text(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_agent(home, A1, csession=C2, claude=None)  # records no transcript id
    add_review(home, R1, agent=A1, repo="git.example.com/p")  # the transcript project is "p"
    sql(
        home,
        "INSERT INTO harness_runs (csession_id, updated_at, claude_session_ids, kind, labels, "
        "run, outcome, end_reason, cost_usd, turns, skill, repo, final) VALUES ('cs-dddddddd', "
        f"'2026-01-01T00:00:00Z', '[\"{S1}\"]', 'review', '[\"agent={A1}\"]', 1, 'done', NULL, "
        "NULL, 1, 'review-pr', 'git.example.com/p', 1)",
    )
    got = slots(capsys, gw)
    assert got["agent_spawn"]["state"] == "unmatched"
    assert got["review_run"]["state"] == "unmatched"


def test_ranking_prefers_stronger_via_over_a_newer_forged_record(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_snapshot(home, C1, [S1])
    add_agent(home, A1, csession=C1, claude=S1, updated=T0)  # both
    add_agent(home, A2, csession=C3, claude=S1, updated=T0 + 5000)  # newer, session_id only
    add_agent(home, A3, csession=C1, claude=None, updated=T0 + 9000)  # newest, csession_id only
    slot = slots(capsys, gw)["agent_spawn"]
    assert (slot["record"]["agent_id"], slot["via"], slot["matches"]) == (A1, "both", 3)
    assert slot["conflict"] is False


def test_equal_strength_picks_the_newest_then_the_smallest_id_and_flags_a_conflict(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_agent(home, A2, csession=C2, claude=S1, updated=T0)
    add_agent(home, A3, csession=C3, claude=S1, updated=T0 + 1)
    slot = slots(capsys, gw)["agent_spawn"]
    assert (slot["record"]["agent_id"], slot["matches"], slot["conflict"]) == (A3, 2, True)
    add_agent(home, A1, csession=C1, claude=S1, updated=T0 + 1)  # same time: smallest id wins
    slot = slots(capsys, gw)["agent_spawn"]
    assert (slot["record"]["agent_id"], slot["matches"], slot["conflict"]) == (A1, 3, True)


def test_an_agent_with_two_runs_naming_the_session_counts_once(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_agent(home, A1, csession=C1, claude=S1)
    sql(
        home,
        "INSERT INTO agent_record_runs (agent_id, run, csession_id, claude_session_id, mode, "
        "promoted, auto_resumed) VALUES (?, 2, ?, ?, 'headless', 0, 0)",
        A1,
        C1,
        S1,
    )
    slot = slots(capsys, gw)["agent_spawn"]
    assert slot["matches"] == 1 and slot["conflict"] is False
    assert [r["run"] for r in slot["record"]["runs"]] == [1, 2]
    assert slot["record"]["run_count"] == 2


# --- the review slot ----------------------------------------------------------------------------


def test_review_via_agent_id_csession_id_and_both(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_agent(home, A1, csession=C2, claude=S1)
    add_review(home, R1, agent=A1, csession=None, counts=None)
    slot = slots(capsys, gw)["review_run"]
    assert (slot["state"], slot["via"], slot["record"]["run_id"]) == ("matched", "agent_id", R1)
    assert slot["record"]["severity_counts"] is None
    # the snapshot link only: no agent matched, the review names the snapshot's csession_id
    sql(home, "DELETE FROM review_records")
    sql(home, "DELETE FROM agent_records")
    sql(home, "DELETE FROM agent_record_runs")
    add_snapshot(home, C1, [S1])
    add_review(home, R2, csession=C1)
    slot = slots(capsys, gw)["review_run"]
    assert (slot["via"], slot["record"]["run_id"]) == ("csession_id", R2)
    # both: the matched agent and the snapshot name the same run
    sql(home, "DELETE FROM review_records")
    add_agent(home, A1, csession=C2, claude=S1)
    add_review(
        home,
        R3,
        agent=A1,
        csession=C1,
        counts='{"blocker":0,"major":1,"minor":2,"nit":0,"info":1,"unspecified":0}',
    )
    slot = slots(capsys, gw)["review_run"]
    assert slot["via"] == "both"
    assert slot["record"]["severity_counts"]["major"] == 1


def test_the_matched_agents_csession_id_is_never_a_join_key(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    """A forged review that merely claims the matched agent's csession_id joins nothing."""
    configure(home, BOTH)
    add_agent(home, A1, csession=C2, claude=S1)
    add_review(home, R1, csession=C2)  # no agent_id, not the snapshot's id (there is no snapshot)
    assert slots(capsys, gw)["review_run"]["state"] == "unmatched"


def test_a_csession_match_of_a_review_that_names_another_agent_does_not_join(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_snapshot(home, C1, [S1])
    add_agent(home, A1, csession=C1, claude=S1)
    add_review(home, R1, agent=A2, csession=C1)  # names a different agent
    assert slots(capsys, gw)["review_run"]["state"] == "unmatched"
    sql(home, "DELETE FROM agent_records")
    sql(home, "DELETE FROM agent_record_runs")  # no matched agent: the exclusion does not apply
    assert slots(capsys, gw)["review_run"]["via"] == "csession_id"


def test_review_ranking_by_strength_then_newest_then_smallest_id(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_snapshot(home, C1, [S1])
    add_agent(home, A1, csession=C2, claude=S1)
    add_review(home, R1, agent=A1, csession=C1, created=T0)  # both
    add_review(home, R2, csession=C1, created=T0 + 99)  # newer, csession only
    slot = slots(capsys, gw)["review_run"]
    assert (slot["record"]["run_id"], slot["via"], slot["matches"], slot["conflict"]) == (
        R1,
        "both",
        2,
        False,
    )
    sql(home, "DELETE FROM review_records WHERE run_id = ?", R1)
    add_review(home, R3, csession=C1, created=T0 + 99)
    slot = slots(capsys, gw)["review_run"]
    assert (slot["record"]["run_id"], slot["conflict"], slot["matches"]) == (R2, True, 2)


# --- outputs ------------------------------------------------------------------------------------


def test_sessions_show_and_export_carry_the_same_records_and_the_human_lines(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_agent(home, A1, csession=C1, claude=S1)
    add_review(home, R1, agent=A1)
    collected(home, "agent-spawn")
    collected(home, "review-run")
    shown = slots(capsys, gw)
    listing = run(capsys, gw, "sessions", "--json").doc
    validate(listing, "session-audit/cli/sessions.json")
    by_id = {s["session_id"]: s["records"] for s in listing["sessions"]}
    assert by_id[S1] == shown
    assert by_id[S2]["agent_spawn"]["state"] == "unmatched"
    exported = run(capsys, gw, "export", "sessions")
    lines = [json.loads(x) for x in exported.out.splitlines()]
    for line in lines:
        validate(line, "session-audit/cli/export-sessions.json")
    assert {line["session_id"]: line["records"] for line in lines} == by_id
    human = run(capsys, gw, "show", S1).out.splitlines()
    index = next(i for i, x in enumerate(human) if x.startswith("agents:"))
    assert human[index - 2 : index] == [
        f"agent-spawn: {A1} torn_down (done) via session_id",
        f"review-run: {R1} done comment {REPO}",
    ]
    assert not any("agent-spawn:" in x for x in run(capsys, gw, "show", S2).out.splitlines())
    assert "records" not in run(capsys, gw, "sessions").out


def test_hostile_review_text_is_sanitized_in_the_human_line(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_agent(home, A1, claude=S1)
    # The collection never stores this (grammar); a tampered store reads as no record at all.
    add_review(home, R1, agent=A1, repo="x\nforged: line\x1b[31m")
    out = run(capsys, gw, "show", S1).out
    assert "\x1b" not in out
    assert not any(x.startswith("forged:") for x in out.splitlines())
    assert "review-run:" not in out


def test_store_records_report_the_last_collection(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH, collect=False)
    collected(home, "agent-spawn")
    collected(home, "review-run", ok=False)
    for argv in (("sessions",), ("show", S1), ("usage", "--by", "day")):
        store = run(capsys, gw, *argv, "--json").doc["store"]["records"]
        assert store["agent_spawn"]["state"] == "ok"
        assert store["agent_spawn"]["last_ok_at"] == "2023-11-14T22:13:20.01Z"
        assert store["review_run"] == {
            "state": "failed",
            "checked_at": "2023-11-14T22:13:20.01Z",
            "last_ok_at": None,
        }


def test_a_garbled_meta_state_reads_as_never_ran(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH, collect=False)
    sql(home, "INSERT INTO meta (key, value) VALUES ('records.agent-spawn', 'not json')")
    sql(
        home,
        "INSERT INTO meta (key, value) VALUES ('records.review-run', ?)",
        json.dumps({"state": "weird", "checked_at": -1, "last_ok_at": True}),
    )
    store = run(capsys, gw, "sessions", "--json").doc["store"]["records"]
    assert store["agent_spawn"] == {"state": None, "checked_at": None, "last_ok_at": None}
    assert store["review_run"] == {"state": None, "checked_at": None, "last_ok_at": None}


def test_golden_show_with_both_records(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_snapshot(home, C1, [S1])
    add_agent(home, A1, csession=C1, claude=S1)
    add_review(
        home,
        R1,
        agent=A1,
        csession=C1,
        counts='{"blocker":0,"major":1,"minor":2,"nit":0,"info":1,"unspecified":0}',
    )
    collected(home, "agent-spawn")
    collected(home, "review-run")
    doc = run(capsys, gw, "show", "--json", S1).doc
    assert_golden(doc, "show-records")
    assert doc["session"]["records"]["review_run"]["record"]["pr"] == f"{REPO}#42"


# --- usage --------------------------------------------------------------------------------------


def usage(capsys: pytest.CaptureFixture[str], gw: ClockedGateway, *argv: str) -> dict[str, Any]:
    result = run(capsys, gw, "usage", "--json", *argv)
    assert result.code == 0, result.err
    validate(result.doc, "session-audit/cli/usage.json")
    return result.doc


def seed_reviews(home: Path) -> None:
    add_agent(home, A1, claude=S1)
    add_review(home, R1, agent=A1, repo="git.example.com/team/app", state="done")
    add_agent(home, A2, claude=S2)
    add_review(home, R2, agent=A2, repo="git.example.com/team/lib", state="failed")


def test_usage_by_review_repo_and_state_group_sessions_without_overlap(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    seed_reviews(home)
    plain = usage(capsys, gw, "--by", "project")["totals"]
    for dim, keys in (
        ("review_repo", {"git.example.com/team/app", "git.example.com/team/lib", None}),
        ("review_state", {"done", "failed", None}),
    ):
        doc = usage(capsys, gw, "--by", dim)
        assert {tuple(r["key"])[0] for r in doc["rows"]} == keys
        assert sum(r["sessions"] for r in doc["rows"]) == doc["totals"]["sessions"] == 3
        assert doc["totals"] == plain
        none_row = next(r for r in doc["rows"] if r["key"] == [None])
        assert none_row["sessions"] == 1


def test_usage_review_dimensions_combine_and_do_not_null_reported_cost(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    seed_reviews(home)
    doc = usage(capsys, gw, "--by", "review_state,review_repo")
    assert {tuple(r["key"]) for r in doc["rows"]} == {
        ("done", "git.example.com/team/app"),
        ("failed", "git.example.com/team/lib"),
        (None, None),
    }
    with_day = usage(capsys, gw, "--by", "day,review_state")
    assert {r["key"][1] for r in with_day["rows"]} == {"done", "failed", None}
    # not a splitting dimension: the reported total is exactly what an unsplit view reports
    assert (
        usage(capsys, gw, "--by", "review_state")["totals"]["cost"]
        == (usage(capsys, gw, "--by", "entrypoint")["totals"]["cost"])
    )
    limited = usage(capsys, gw, "--by", "review_repo", "--limit", "1")
    assert limited["truncated"] is True and len(limited["rows"]) == 1


def test_usage_review_keys_are_null_while_review_run_is_not_listed(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    seed_reviews(home)
    configure(home, "[agent-spawn]")
    for dim in ("review_repo", "review_state"):
        assert [r["key"] for r in usage(capsys, gw, "--by", dim)["rows"]] == [[None]]
    configure(home, "[]")
    assert [r["key"] for r in usage(capsys, gw, "--by", "review_state")["rows"]] == [[None]]


def test_usage_review_keys_pass_sanitize_at_print_time(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_agent(home, A1, claude=S1)
    add_review(home, R1, agent=A1, repo="x\nforged  1 session\x1b[0m")
    out = run(capsys, gw, "usage", "--by", "review_repo").out
    assert "\x1b" not in out
    assert not any(x.startswith("forged") for x in out.splitlines())
    keys = [r["key"] for r in usage(capsys, gw, "--by", "review_repo")["rows"]]
    assert keys == [[None]]  # a repo off its grammar is the null group, whatever it says


def test_usage_by_hint_and_pattern_accept_the_new_dimensions(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    result = run(capsys, gw, "usage", "--json", "--by", "review_x")
    assert result.code != 0
    assert "review_repo" in result.out + result.err


# --- the schemas follow the code ----------------------------------------------------------------


def _defs() -> dict[str, Any]:
    return json.loads((OWN_SCHEMA_ROOT / "defs.json").read_text())["$defs"]  # type: ignore[no-any-return]


def test_schema_enums_are_pinned_to_the_code() -> None:
    defs = _defs()
    via = set(defs["record_slot_agent"]["properties"]["via"]["anyOf"][0]["enum"])
    assert via == set(records._STRENGTH)  # noqa: SLF001
    states = set(defs["record_slot_review"]["properties"]["state"]["enum"])
    assert states == {records.MATCHED, records.UNMATCHED, records.NOT_COLLECTED}
    collection = defs["record_collection"]["properties"]["state"]["anyOf"][0]["enum"]
    assert tuple(collection) == records.COLLECTION_STATES
    severity = defs["record_review"]["properties"]["severity_counts"]["anyOf"][0]["properties"]
    assert tuple(severity) == records.SEVERITIES
    assert defs["record_review"]["properties"]["warnings"]["maxItems"] == records.MAX_WARNINGS
    assert defs["record_agent"]["properties"]["runs"]["maxItems"] == records.MAX_RUNS
    assert set(defs["records"]["properties"]) == set(records.SLOT_NAMES.values())


def test_the_by_pattern_lists_every_dimension_of_the_code() -> None:
    schema = json.loads((OWN_SCHEMA_ROOT / "cli" / "usage.json").read_text())
    pattern = schema["properties"]["by"]["items"]["pattern"]
    alternatives = pattern.removeprefix("^(").split("|label=")[0].split("|")
    assert tuple(alternatives) == usage_command.DIMENSIONS


def test_a_matched_slot_without_a_record_is_invalid() -> None:
    bad = {"state": "matched", "via": None, "matches": 1, "conflict": False, "record": None}
    good = {"state": "unmatched", "via": None, "matches": 0, "conflict": False, "record": None}
    wrong = {**good, "matches": 2}
    for document, ok in ((good, True), (bad, False), (wrong, False)):
        try:
            validate(
                {"agent_spawn": document, "review_run": good},
                "session-audit/defs.json#/$defs/records",
            )
            passed = True
        except Exception:  # noqa: BLE001
            passed = False
        assert passed is ok


# --- round 1: the forged tie, the timestamp bound, hostile stored values, the lean index --------


def tamper(home: Path, text: str) -> None:
    """Edit stored rows the way a tampered store would: CHECK constraints are length-only, and a
    hostile writer is not bound by them either."""
    conn = db(home)
    try:
        conn.execute("PRAGMA ignore_check_constraints = ON")
        conn.execute(text)
        conn.commit()
    finally:
        conn.close()


def test_a_forged_agent_tie_does_not_exclude_the_real_review(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_snapshot(home, C1, [S1])
    add_agent(home, A1, csession=C1, claude=None, updated=T0)  # the real agent, by csession only
    add_agent(home, A2, csession=C1, claude=None, updated=T0 + 99)  # forged, newer: wins the tie
    add_review(home, R1, agent=A1, csession=C1)  # the real review names a candidate
    add_review(home, R2, agent=A3, csession=C1, created=T0 + 50)  # names a non-candidate
    got = slots(capsys, gw)
    assert (got["agent_spawn"]["record"]["agent_id"], got["agent_spawn"]["conflict"]) == (A2, True)
    review = got["review_run"]
    assert (review["record"]["run_id"], review["via"], review["matches"]) == (R1, "csession_id", 1)


def test_a_timestamp_past_the_year_9999_reads_as_unset_in_both_places(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH, collect=False)
    late = 300_000_000_000_000  # under 1 << 50, over the last representable millisecond
    value = {"state": "ok", "checked_at": late, "last_ok_at": late}
    sql(home, "INSERT INTO meta (key, value) VALUES ('records.agent-spawn', ?)", json.dumps(value))
    doc = run(capsys, gw, "show", "--json", S1).doc
    assert doc["session"]["records"]["agent_spawn"]["state"] == "not_collected"
    assert doc["store"]["records"]["agent_spawn"] == {
        "state": "ok",
        "checked_at": None,
        "last_ok_at": None,
    }


def _walk(value: Any) -> Any:
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)
    else:
        yield value


_BAD_TEXT = "[\x00-\x1f\x7f-\x9f‎‏‪-‮⁦-⁩]"
_HUGE = "replace(hex(zeroblob(1500000)), '0', 'a')"  # three million characters
_FEW = '{"blocker":1,"major":2,"minor":3,"nit":4,"info":5,"unspecified":6}'
HOSTILE = {
    "agent_updated_text": "UPDATE agent_records SET updated_at = 'x'",
    "agent_created_blob": "UPDATE agent_records SET created_at = x'ff00'",
    "agent_updated_huge": "UPDATE agent_records SET updated_at = 9223372036854775807",
    "agent_updated_past_9999": "UPDATE agent_records SET updated_at = 300000000000000",
    "agent_torn_down_negative": "UPDATE agent_records SET torn_down_at = -5",
    "agent_status_escape": "UPDATE agent_records SET status = char(27) || '[31mred'",
    "agent_mode_nul": "UPDATE agent_records SET mode = 'a' || char(0) || 'b'",
    "agent_mode_not_utf8": "UPDATE agent_records SET mode = CAST(x'80ff' AS TEXT)",
    "agent_park_reason_bidi": "UPDATE agent_records SET park_reason = char(8238) || 'gnp'",
    "agent_park_reason_huge": f"UPDATE agent_records SET park_reason = {_HUGE}",
    "agent_needs_attention_blob": "UPDATE agent_records SET needs_attention = x'ff'",
    "agent_ephemeral_text": "UPDATE agent_records SET ephemeral = 'yes'",
    "agent_run_float": "UPDATE agent_records SET run = 1.5",
    "agent_run_text": "UPDATE agent_records SET run = '1'",
    "agent_forked_from_bad": (
        "UPDATE agent_records SET forked_from = 'ag-' || char(27) || '1234567'"
    ),
    "agent_csession_bad": "UPDATE agent_records SET csession_id = 'cs-!!!!!!!!'",
    "agent_id_bad": "UPDATE agent_records SET agent_id = 'ag-!!!!!!!!'",
    "run_exit_float": "UPDATE agent_record_runs SET exit_code = 1.5",
    "run_exit_range": "UPDATE agent_record_runs SET exit_code = 999",
    "run_exit_text": "UPDATE agent_record_runs SET exit_code = 'x'",
    "run_cost_inf": "UPDATE agent_record_runs SET cost_usd = 9e999",
    "run_cost_text": "UPDATE agent_record_runs SET cost_usd = 'x'",
    "run_cost_negative": "UPDATE agent_record_runs SET cost_usd = -1",
    "run_outcome_escape": "UPDATE agent_record_runs SET outcome = char(27)",
    "run_end_reason_huge": f"UPDATE agent_record_runs SET end_reason = {_HUGE}",
    "run_adopted_text": "UPDATE agent_record_runs SET adopted_at = 'x'",
    "run_number_zero": "UPDATE agent_record_runs SET run = 0",
    "run_flag_text": "UPDATE agent_record_runs SET promoted = 'x'",
    "review_state_blob": "UPDATE review_records SET state = x'ff'",
    "review_repo_huge": f"UPDATE review_records SET repo = {_HUGE}",
    "review_repo_none_label": "UPDATE review_records SET repo = '(none)'",
    "review_skill_escape": "UPDATE review_records SET skill = char(27) || '[2J'",
    "review_pr_newline": "UPDATE review_records SET pr = 'x' || char(10) || 'forged: 1'",
    "review_verdict_bidi": "UPDATE review_records SET verdict = char(8238) || 'x'",
    "review_exit_float": "UPDATE review_records SET exit_code = 1.5",
    "review_created_text": "UPDATE review_records SET created_at = 'x'",
    "review_finished_huge": "UPDATE review_records SET finished_at = 9223372036854775807",
    "review_warnings_nested": (
        "UPDATE review_records SET warnings = "
        '\'[1, {"a": [[]]}, "\\u001b[31m", "ok_code", null, ["x"], "A-b"]\''
    ),
    "review_warnings_object": "UPDATE review_records SET warnings = '{\"a\":1}'",
    "review_warnings_huge_item": (
        f"UPDATE review_records SET warnings = '[\"' || {_HUGE} || '\"]'"
    ),
    "review_counts_text": 'UPDATE review_records SET severity_counts = \'{"blocker":"x"}\'',
    "review_counts_list": "UPDATE review_records SET severity_counts = '[1]'",
    "review_counts_float": (
        "UPDATE review_records SET severity_counts = "
        '\'{"blocker":1.5,"major":2,"minor":3,"nit":4,"info":5,"unspecified":6}\''
    ),
    "review_counts_negative": (
        "UPDATE review_records SET severity_counts = "
        '\'{"blocker":-1,"major":2,"minor":3,"nit":4,"info":5,"unspecified":6}\''
    ),
    "review_counts_huge": (
        "UPDATE review_records SET severity_counts = "
        '\'{"blocker":99999999999999999999,"major":2,"minor":3,"nit":4,"info":5,'
        '"unspecified":6}\''
    ),
    "review_counts_extra_keys": (
        "UPDATE review_records SET severity_counts = "
        '\'{"blocker":1,"major":2,"minor":3,"nit":4,"info":5,"unspecified":6,"zzz":7}\''
    ),
}


@pytest.mark.parametrize("name", sorted(HOSTILE))
def test_hostile_stored_values_never_break_or_poison_any_output(
    name: str, home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_snapshot(home, C1, [S1])
    add_agent(home, A1, csession=C1, claude=S1)
    add_review(home, R1, agent=A1, csession=C1, counts=_FEW)
    add_agent(home, A2, csession=C2, claude=S2)  # a healthy neighbour
    if name.startswith("agent_"):
        tamper(home, HOSTILE[name] + f" WHERE agent_id = '{A1}'")
        if name == "agent_id_bad":
            tamper(
                home,
                f"UPDATE agent_record_runs SET agent_id = 'ag-!!!!!!!!' WHERE agent_id = '{A1}'",
            )
    elif name.startswith("run_"):
        tamper(home, HOSTILE[name] + f" WHERE agent_id = '{A1}'")
    else:
        tamper(home, HOSTILE[name] + f" WHERE run_id = '{R1}'")
    shown = run(capsys, gw, "show", "--json", S1)
    assert shown.code == 0, shown.err
    validate(shown.doc, "session-audit/cli/show.json")
    listing = run(capsys, gw, "sessions", "--json")
    assert listing.code == 0, listing.err
    validate(listing.doc, "session-audit/cli/sessions.json")
    exported = run(capsys, gw, "export", "sessions")
    assert exported.code == 0, exported.err
    for line in exported.out.splitlines():
        validate(json.loads(line), "session-audit/cli/export-sessions.json")
    for doc in (shown.doc["session"]["records"], listing.doc["sessions"]):
        for text in _walk(doc):
            if isinstance(text, str):
                assert not re.search(_BAD_TEXT, text), (name, text)
                assert len(text) <= 300, (name, len(text))
    for dims in ("review_repo", "review_state", "review_repo,review_state"):
        used = usage(capsys, gw, "--by", dims)
        for text in _walk(used):
            if isinstance(text, str):
                assert not re.search(_BAD_TEXT, text) and len(text) <= 300
    human = run(capsys, gw, "show", S1)
    assert human.code == 0, human.err
    assert not re.search("[\x1b‮]", human.out)
    by_session = {s["session_id"]: s["records"] for s in listing.doc["sessions"]}
    assert by_session[S2]["agent_spawn"]["record"]["agent_id"] == A2  # the neighbour is intact


def test_a_stored_repo_none_is_the_null_group_not_a_forged_label(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_agent(home, A1, claude=S1)
    add_review(home, R1, agent=A1, repo="(none)")
    doc = usage(capsys, gw, "--by", "review_repo")
    assert [r["key"] for r in doc["rows"]] == [[None]]


def test_review_key_is_the_null_group_when_a_required_field_of_the_winner_is_unusable(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    """The slot is `unmatched` (fail-closed: no fallback to another candidate), so the key is the
    null group for both dimensions, never a state read from a row the slot refused."""
    configure(home, BOTH)
    add_agent(home, A1, claude=S1)
    add_review(home, R1, agent=A1, state="done")
    tamper(home, f"UPDATE review_records SET repo = 'bad repo' WHERE run_id = '{R1}'")
    assert slots(capsys, gw)["review_run"]["state"] == "unmatched"
    doc = usage(capsys, gw, "--by", "review_state,review_repo")
    assert {tuple(r["key"]) for r in doc["rows"]} == {(None, None)}


def test_a_newer_hostile_review_makes_the_slot_and_the_key_fail_closed_together(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_snapshot(home, C1, [S1])
    add_agent(home, A1, csession=C1, claude=S1)
    add_review(home, R1, agent=A1, csession=C1, state="done", created=T0)
    add_review(home, R2, agent=A1, csession=C1, state="failed", created=T0 + 50)
    tamper(home, f"UPDATE review_records SET pr = 'x y' WHERE run_id = '{R2}'")
    assert slots(capsys, gw)["review_run"]["state"] == "unmatched"  # no fallback to R1
    doc = usage(capsys, gw, "--by", "review_state")
    assert {tuple(r["key"]) for r in doc["rows"]} == {(None,)}
    sql(home, "DELETE FROM review_records WHERE run_id = ?", R2)  # the hostile row gone: R1 joins
    assert slots(capsys, gw)["review_run"]["record"]["run_id"] == R1
    assert {tuple(r["key"]) for r in usage(capsys, gw, "--by", "review_state")["rows"]} == {
        ("done",),
        (None,),
    }


def test_a_forged_agent_that_loses_ranking_still_lets_a_review_naming_it_join(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pinned consequence of the candidate-set exemption: a forged agent claiming the victim's
    csession_id is a candidate even when it loses, so a forged review naming it and carrying the
    victim's csession_id joins (by csession_id). It takes the slot only when no stronger direct
    review exists."""
    configure(home, BOTH)
    add_snapshot(home, C1, [S1])
    add_agent(home, A1, csession=C1, claude=S1)  # the real agent: wins (both)
    add_agent(home, A2, csession=C1, claude=None, updated=T0 + 99)  # forged: loses on strength
    add_review(home, R2, agent=A2, csession=C1)  # forged review naming the forged agent
    got = slots(capsys, gw)
    assert got["agent_spawn"]["record"]["agent_id"] == A1
    assert (got["review_run"]["record"]["run_id"], got["review_run"]["via"]) == (R2, "csession_id")
    add_review(home, R1, agent=A1, csession=None, created=T0 - 500)  # real, direct: stronger
    got = slots(capsys, gw)
    assert (got["review_run"]["record"]["run_id"], got["review_run"]["via"]) == (R1, "agent_id")


def _without_flags(doc: dict[str, Any]) -> dict[str, Any]:
    """The usage rows and totals minus the `rolled_up` flag (the one thing a rollup may add)."""
    rows = [{k: v for k, v in r.items() if k != "flags"} for r in doc["rows"]]
    return {"rows": rows, "totals": {k: v for k, v in doc["totals"].items() if k != "flags"}}


def test_usage_by_review_state_and_repo_are_exact_over_rolled_up_sessions(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    """D25: the dimension is a per-session attribute read before the event fold, so sessions whose
    events were rolled up into 15-minute totals give the same rows as the events did."""
    from .rolluphelp import roll_up

    configure(home, BOTH)
    seed_reviews(home)  # S1 done/app, S2 failed/lib, S3 no review
    dims = ("review_state", "review_repo", "review_state,review_repo", "day,review_state")
    before = {d: usage(capsys, gw, "--by", d) for d in dims}
    assert before["review_state"]["totals"]["sessions"] == 3
    assert sum(map(sum, (r["tokens"].values() for r in before["review_state"]["rows"]))) > 0
    assert roll_up(home, (S1, S2, S3)) > 0
    conn = db(home)
    try:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE counted = 1").fetchone()[0] == 0
    finally:
        conn.close()
    for d in dims:
        after = usage(capsys, gw, "--by", d)
        assert _without_flags(after) == _without_flags(before[d]), d
    assert "rolled_up" in usage(capsys, gw, "--by", "review_state")["totals"]["flags"]


def test_usage_review_dimensions_with_a_limit_keep_the_totals(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    seed_reviews(home)
    full = usage(capsys, gw, "--by", "review_state")
    cut = usage(capsys, gw, "--by", "review_state", "--limit", "1")
    assert cut["truncated"] is True and len(cut["rows"]) == 1
    assert cut["totals"] == full["totals"]
    assert cut["rows"][0] == full["rows"][0]


def test_a_failed_only_collection_still_matches_stored_agent_rows(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH, collect=False)
    collected(home, "agent-spawn", ok=False)  # failed, never ok: no last_ok_at
    add_agent(home, A1, claude=S1)
    doc = run(capsys, gw, "show", "--json", S1).doc
    assert doc["session"]["records"]["agent_spawn"]["state"] == "matched"
    assert doc["store"]["records"]["agent_spawn"]["state"] == "failed"
    assert doc["store"]["records"]["agent_spawn"]["last_ok_at"] is None


def test_run_count_is_capped_while_runs_lists_only_the_matching_runs(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_agent(home, A1, claude=S1)
    for number in range(2, 71):
        sql(
            home,
            "INSERT INTO agent_record_runs (agent_id, run, csession_id, claude_session_id, mode, "
            "promoted, auto_resumed) VALUES (?, ?, ?, NULL, 'headless', 0, 0)",
            A1,
            number,
            C3,
        )
    record = slots(capsys, gw)["agent_spawn"]["record"]
    assert (len(record["runs"]), record["run_count"]) == (1, 64)


def test_malformed_stored_warnings_and_counts_read_as_empty_and_null(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(home, BOTH)
    add_agent(home, A1, claude=S1)
    add_review(home, R1, agent=A1, counts='"text"')
    sql(home, "UPDATE review_records SET warnings = '\"text\"'")
    record = slots(capsys, gw)["review_run"]["record"]
    assert (record["warnings"], record["severity_counts"]) == ([], None)
    sql(home, "UPDATE review_records SET warnings = '[1, \"ok_code\", {}]'")
    assert slots(capsys, gw)["review_run"]["record"]["warnings"] == ["ok_code"]


def test_the_show_index_reads_only_the_rows_that_can_join_the_session(
    home: Path, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    add_agent(home, A1, csession=C1, claude=S1)
    add_agent(home, A2, claude=S2)
    add_agent(home, A3, csession=C3, claude=None)
    add_review(home, R1, agent=A1)
    add_review(home, R2, agent=A2)
    add_review(home, R3, csession=C1)
    conn = db(home)
    try:
        full = records.record_index(conn, ["agent-spawn", "review-run"])
        part = records.record_index(conn, ["agent-spawn", "review-run"], only=(S1, C1))
        assert set(part.agent_updated) == {A1}
        assert set(part.review_created) == {R1, R3}
        assert set(full.agent_updated) == {A1, A2, A3}
        for session, snapshot in ((S1, C1), (S2, None), (S3, None)):
            narrow = records.record_index(
                conn, ["agent-spawn", "review-run"], only=(session, snapshot)
            )
            for index in (full, narrow):
                found = records.records_for(conn, index, session, _Snapshot(snapshot))
                assert found == records.records_for(conn, full, session, _Snapshot(snapshot))
    finally:
        conn.close()


class _Snapshot:
    def __init__(self, csession_id: str | None) -> None:
        self.csession_id = csession_id


def test_human_sessions_never_build_the_record_index(
    home: Path,
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure(home, BOTH)

    def boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("the index is only needed for --json")

    monkeypatch.setattr(records, "record_index", boom)
    assert run(capsys, gw, "sessions").code == 0
