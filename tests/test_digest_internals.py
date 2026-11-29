"""The digest internals that format 4 builds on (issue #47, part 1), exercised with format 3 data:
the source-aware sort key, the extensible priority table, the field join and value helpers, and
pass 2 over more than one file with the restart bookkeeping. None of them changes a digest."""

from __future__ import annotations

import os
import random
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from session_audit import digest, redact
from session_audit.digest import MAIN_SOURCE, _AgentBooks, _Scan
from session_audit.reader import open_discovery, store_excluded, store_pruned_at
from session_audit.sessionquery import read_store

from .digesthelp import OLD, assistant, build, call, make_ctx, prompt, result, write
from .ingesthelp import S1, Corpus, TickGateway

P, A, TC, TE, DEN, INT, REJ, COMP, SUB = range(9)  # the format 3 kind codes, by ITEM_KINDS


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> TickGateway:
    gateway = TickGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    return gateway


@pytest.fixture
def corpus(_private_environment: Path) -> Corpus:
    return Corpus(_private_environment)


def new_scan() -> _Scan:
    return _Scan("s", 1, b"/x", 0)


# --- the sort key --------------------------------------------------------------------------------


def reference_key(scan: _Scan, seq: int) -> int:
    """The format 3 key as it was before the source column: rank, time, offset, block, sequence."""
    ts = max(0, scan.ts[seq])
    key = (scan.rank[seq] << 42) | min(ts, (1 << 42) - 1)
    key = (key << 50) | min(max(0, scan.offset[seq]), (1 << 50) - 1)
    key = (key << 10) | min(scan.block[seq], (1 << 10) - 1)
    return (key << 40) | min(seq, (1 << 40) - 1)


def test_the_key_orders_format_3_items_as_it_did_without_a_source() -> None:
    rng = random.Random(47)
    scan = new_scan()
    for _ in range(300):
        scan.add(
            rng.choice([P, A, TC]),
            rng.choice([None, 0, 5, 5, 1 << 50]),  # a forged huge time is clamped, then tied
            rng.choice([0, 3, 3, 1 << 60]),
            rng.choice([0, 1, 2000]),
            10,
            0,
        )
    scan.main_items = len(scan)
    for index in range(12):  # subagents: parented (rank 0) and not (rank 1), shared times
        rank = rng.choice([0, 1])
        scan.add(SUB, None if rank else 5, 3 if not rank else 0, 0, 10, rank, index, False)
    expected = sorted(range(len(scan)), key=lambda seq: reference_key(scan, seq))
    assert scan.time_order() == expected


def test_an_item_with_no_time_sorts_directly_after_its_own_agent() -> None:
    scan = new_scan()
    for index in range(3):  # three unparented agents: equal rank, time, offset and block
        scan.add(SUB, None, 0, 0, 10, 1, index, False)
    for index in (1, 0, 2):  # derived items of the agents, added last, in another order
        scan.add(SUB, None, 0, 0, 10, 1, index, True)
    assert scan.time_order() == [0, 4, 1, 3, 2, 5]


def test_without_a_source_the_item_would_follow_every_agent() -> None:
    scan = new_scan()
    for index in range(2):
        scan.add(SUB, None, 0, 0, 10, 1, index, False)
    scan.add(SUB, None, 0, 0, 10, 1, MAIN_SOURCE, True)  # no agent: after main, before agents
    assert scan.time_order() == [2, 0, 1]


def test_a_main_item_of_equal_key_precedes_an_agent_item() -> None:
    scan = new_scan()
    scan.add(SUB, 5, 7, 0, 10, 0, 0, False)  # an agent item first in sequence...
    scan.add(TC, 5, 7, 0, 10, 0)  # ...a main item of the same time and offset
    assert scan.time_order() == [1, 0]


def test_a_rank_above_one_sorts_after_every_rank_one_item() -> None:
    scan = new_scan()
    scan.add(SUB, None, 0, 0, 10, 2, MAIN_SOURCE, True)
    scan.add(SUB, None, 0, 0, 10, 1, 0, False)
    scan.add(TC, 9, 1, 0, 10, 0)
    assert scan.time_order() == [2, 1, 0]


def test_newest_key_treats_every_item_with_no_time_of_its_own_as_newest() -> None:
    scan = new_scan()
    scan.add(TC, 9_000, 1, 0, 10, 0)
    scan.add(TC, 100, 2, 0, 10, 0)
    scan.add(SUB, None, 0, 0, 10, 1, 0, False)
    scan.add(SUB, None, 0, 0, 10, 2, MAIN_SOURCE, True)
    keys = [scan.newest_key(seq) for seq in range(4)]
    assert keys[2] == keys[3] < keys[0] < keys[1]


# --- the priority table --------------------------------------------------------------------------


def test_existing_kinds_keep_their_priorities() -> None:
    urgent = {TE, DEN, INT, REJ}
    for kind in range(9):
        assert digest.item_priority(kind, hot=False) == (0 if kind in urgent else 2)
        assert digest.item_priority(kind, hot=True) == (0 if kind in urgent else 1)


def test_scan_priority_follows_the_hot_turns() -> None:
    scan = new_scan()
    scan.add(P, 1, 0, 0, 10, 0)
    scan.add(TE, 1, 1, 0, 10, 0)
    scan.turn.extend([1, 1])
    scan.hot = frozenset({1})
    assert [scan.priority(0), scan.priority(1)] == [1, 0]
    scan.hot = frozenset()
    assert [scan.priority(0), scan.priority(1)] == [2, 0]


def test_a_cold_kind_can_take_priority_3_and_is_dropped_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert digest.PRIORITY_LEVELS == 4
    monkeypatch.setitem(digest._COLD_PRIORITY, COMP, 3)  # the way format 4 places `turn`
    scan = new_scan()
    for kind in (COMP, P, TE, COMP, A):
        scan.add(kind, 1, len(scan), 0, 10, 0)
        scan.turn.append(0)
    scan.hot = frozenset({0})  # every turn hot: the compaction still ranks last
    assert [scan.priority(seq) for seq in range(5)] == [1, 1, 0, 1, 1]
    scan.hot = frozenset()
    order = digest._priority_order(scan, scan.time_order())
    assert order == [
        2,
        4,
        1,
        3,
        0,
    ]  # urgent, then priority 2 newest first, then priority 3 newest first


def test_a_fixed_priority_ignores_the_hot_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(digest._FIXED_PRIORITY, SUB, 0)
    assert digest.item_priority(SUB, hot=True) == digest.item_priority(SUB, hot=False) == 0


# --- joining fields and trimming values ----------------------------------------------------------


def test_tool_written_numbers_survive_where_the_pipeline_would_redact_them() -> None:
    assert redact.digest_text("tokens=1234567", 128) != "tokens=1234567"  # the assignment pattern
    line = digest._join_fields("general-purpose", ("tool_calls", 3), ("tokens", 1234567))
    assert line == "general-purpose tool_calls=3 tokens=1234567"


def test_join_fields_with_no_field_is_the_head() -> None:
    assert digest._join_fields("head") == "head"


@pytest.mark.parametrize(
    ("raw", "empty", "expected"),
    [
        ("  x  denial ", "-", "x_denial"),
        ("a   b    c", "-", "a_b_c"),
        ("a transcript=unread", "-", "a_transcript=unread"),
        ("", "-", "-"),
        ("     ", "unknown", "unknown"),
        ("one", "-", "one"),
        ("tab\tstays", "-", "tab\tstays"),  # only the space character is the separator
    ],
)
def test_field_value_is_one_space_free_token(raw: str, empty: str, expected: str) -> None:
    assert digest._field_value(raw, empty) == expected


def test_a_value_through_the_pipeline_then_trimmed_cannot_forge_a_field() -> None:
    value = digest._field_value(redact.digest_text("x outcome=ok", 128))
    assert " " not in value


# --- agent books ---------------------------------------------------------------------------------


def test_opens_are_capped_per_session() -> None:
    books = _AgentBooks()
    opened = [books.open(i) for i in range(digest.MAX_AGENT_OPENS + 5)]
    assert opened.count(True) == digest.MAX_AGENT_OPENS and opened[-1] is False


def test_an_unread_agent_is_not_opened_again_and_keeps_its_slot() -> None:
    books = _AgentBooks()
    assert books.open(0)
    assert books.fail([0]) is True
    assert books.open(0) is False
    assert books.opens == 1 and books.tried == {0}


def test_a_restart_never_opens_an_agent_pass_1_did_not_try() -> None:
    books = _AgentBooks()
    assert books.open(0) and books.open(1)
    assert books.open(2) is True  # before any restart the tried set grows
    assert books.fail([1])
    assert books.open(5) is False and books.open(0) is True


def test_at_most_two_restarts_and_one_per_agent() -> None:
    books = _AgentBooks()
    assert books.fail([0]) is True
    assert books.fail([0]) is False  # the same agent again: no restart
    assert books.fail([1]) is True
    assert books.fail([2, 3]) is False  # over the session's two: unread, no restart
    assert books.unread == {0, 1, 2, 3} and books.restarts == 2
    assert books.fail([]) is False


def test_cap_counts_opens_across_restarts() -> None:
    books = _AgentBooks()
    for i in range(30):
        assert books.open(i)
    books.fail([0])
    spent = sum(books.open(i) for i in range(1, 30))
    assert books.opens == 30 + spent and books.opens <= digest.MAX_AGENT_OPENS


# --- pass 2 over more than one file --------------------------------------------------------------


def scan_stored_file(
    run: digest._Run, scan: _Scan, path: bytes, *, main: bool, source: int
) -> None:
    """Add the items of a stored file to ``scan`` the way pass 1 does."""
    got = run.open_checked(path)
    assert not isinstance(got, str)
    opened, previous = got
    try:
        for item in digest._stored_items(run, opened, previous, main=main):
            text = digest._render_text(item, run.caps, run.redactor)
            kind = item.kind.value
            size = digest._body_size(digest._stamp(item.ts), kind, text)
            scan.add(
                digest._KIND_CODE[kind], item.ts, item.offset, item.block, size, 0, source, True
            )
    finally:
        opened.close()


def with_run(
    corpus: Corpus, gw: TickGateway, body: Callable[[digest._Run, sqlite3.Connection], None]
) -> None:
    ctx = make_ctx(gw, corpus.home, corpus)

    def go(conn: sqlite3.Connection | None) -> None:
        assert conn is not None
        view = digest._View(conn)
        with open_discovery(
            ctx.gateway,
            ctx.settings.transcript_roots,
            excluded=store_excluded(view),
            pruned_at=store_pruned_at(view),
        ) as discovery:
            run = digest._Run(
                ctx,
                conn,
                discovery,
                redact.Redactor((), ()),
                digest.DigestScope(),
            )
            body(run, conn)

    read_store(ctx, go)


def agent_file_path(conn: sqlite3.Connection, session: str) -> bytes:
    rows = conn.execute(
        "SELECT f.path FROM agents a JOIN files f ON f.id = a.file_id WHERE a.session_id = ?",
        (session,),
    ).fetchall()
    assert len(rows) == 1
    return bytes(rows[0][0])


def two_file_scan(run: digest._Run, conn: sqlite3.Connection) -> tuple[_Scan, bytes, bytes]:
    """The scan of the main file and the one agent file of ``S1`` (agent index 0, no summary
    item), and the two stored paths."""
    row = conn.execute(
        "SELECT f.path FROM sessions s JOIN files f ON f.id = s.main_file_id"
    ).fetchone()
    main_path = bytes(row[0])
    scan = _Scan(S1, 1, main_path, 0)
    scan_stored_file(run, scan, main_path, main=True, source=MAIN_SOURCE)
    scan.main_items = len(scan)
    agent_path = agent_file_path(conn, S1)
    scan_stored_file(run, scan, agent_path, main=False, source=0)
    return scan, main_path, agent_path


def two_file_session(corpus: Corpus, gw: TickGateway, capsys: pytest.CaptureFixture[str]) -> Path:
    write(corpus, S1, [prompt("main one", 1), call("m1", "t1", "Bash", {"command": "ls"}, 2)])
    agent = corpus.write_agent(
        S1,
        "ag",
        [
            assistant("a1", [{"type": "text", "text": "agent says hi"}], 3, agentId="ag"),
            result("tx", "boom", 4, error=True, agentId="ag"),
        ],
        project="p1",
        mtime=OLD,
    )
    build(capsys, gw, corpus)  # ingest
    return agent


def test_pass_2_rereads_the_main_file_and_an_agent_file(
    corpus: Corpus, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    two_file_session(corpus, gw, capsys)

    def body(run: digest._Run, conn: sqlite3.Connection) -> None:
        scan, main_path, agent_path = two_file_scan(run, conn)
        scan.agents.append(digest._Agent("agent", agent_path))
        everything = set(range(len(scan)))
        out = digest._render_kept(run, scan, everything)
        assert out.ok and set(out.texts) == everything
        assert "agent says hi" in out.texts.values() and "boom" in out.texts.values()
        assert scan.books.opens == 1 and scan.books.tried == {0}
        assert (scan.main_items, len(scan)) == (2, 4)

    with_run(corpus, gw, body)


def test_a_changed_agent_file_is_reported_by_index_and_the_main_file_still_reads(
    corpus: Corpus, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    agent = two_file_session(corpus, gw, capsys)

    def body(run: digest._Run, conn: sqlite3.Connection) -> None:
        scan, main_path, agent_path = two_file_scan(run, conn)
        scan.agents.append(digest._Agent("agent", agent_path))
        agent.write_bytes(b"x" * 400)  # between pass 1 and pass 2
        os.utime(agent, (OLD, OLD))
        out = digest._render_kept(run, scan, set(range(len(scan))))
        assert not out.ok and not out.main_changed and out.bad_agents == (0,)
        assert scan.books.fail(out.bad_agents) is True  # a restart, the agent now unread
        again = digest._render_kept(run, scan, set(range(scan.main_items)))
        assert again.ok and scan.books.opens == 1  # the main file only: no agent opened

    with_run(corpus, gw, body)


def test_an_agent_without_a_path_or_over_the_open_cap_is_bad_not_read(
    corpus: Corpus, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    two_file_session(corpus, gw, capsys)

    def body(run: digest._Run, conn: sqlite3.Connection) -> None:
        scan, main_path, agent_path = two_file_scan(run, conn)
        scan.agents.append(digest._Agent("agent"))  # no file row: unread
        wanted = set(range(len(scan)))
        assert digest._render_kept(run, scan, wanted).bad_agents == (0,)
        assert scan.books.opens == 0
        scan.agents[0].path = agent_path
        scan.books.opens = digest.MAX_AGENT_OPENS  # the session's opens are spent
        assert digest._render_kept(run, scan, wanted).bad_agents == (0,)

    with_run(corpus, gw, body)


def test_a_main_file_that_changed_stops_before_any_agent_is_opened(
    corpus: Corpus, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    two_file_session(corpus, gw, capsys)

    def body(run: digest._Run, conn: sqlite3.Connection) -> None:
        scan, main_path, agent_path = two_file_scan(run, conn)
        scan.agents.append(digest._Agent("agent", agent_path))
        Path(os.fsdecode(main_path)).write_bytes(b"y" * 400)
        out = digest._render_kept(run, scan, set(range(len(scan))))
        assert out.main_changed and scan.books.opens == 0

    with_run(corpus, gw, body)
