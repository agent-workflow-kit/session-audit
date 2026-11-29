"""The digest internals that format 4 builds on (issue #47, part 1), exercised with format 3 data:
the source-aware sort key, the extensible priority table, the field join and value helpers, and
pass 2 over more than one file with the restart bookkeeping. None of them changes a digest."""

from __future__ import annotations

import json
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


def test_newest_key_of_a_rank_0_item_with_no_time_stays_the_oldest() -> None:
    scan = new_scan()  # only rank >= 1 counts as newest; a main item with no time sorts oldest
    scan.add(TC, 100, 1, 0, 10, 0)
    scan.add(TC, None, 2, 0, 10, 0)
    scan.add(SUB, None, 0, 0, 10, 1, 0, False)
    keys = [scan.newest_key(seq) for seq in range(3)]
    assert keys[1] == 1 and keys[0] < keys[1]  # -ts is -100 for the timed item, +1 for no time
    assert keys[2] < keys[0]


@pytest.mark.parametrize("column", ["block", "source"])
@pytest.mark.parametrize("wide_first", [True, False])
def test_a_key_field_at_its_width_is_clamped_not_masked_and_not_spilled(
    column: str, wide_first: bool
) -> None:
    """A value at 1 << bits clamps to the top value and ties with it (then the sequence decides);
    a mask would sort it first, a missing clamp would spill into the field above."""
    top, wide = {"block": (1023, 1 << 10), "source": ((1 << 20) - 2, 1 << 20)}[column]
    scan = new_scan()
    for value in (wide, top) if wide_first else (top, wide):
        block, source = (value, MAIN_SOURCE) if column == "block" else (0, value)
        scan.add(SUB, 5, 7, block, 10, 0, source, False)
    assert scan.time_order() == [0, 1]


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


def test_the_open_limits_are_pinned() -> None:
    assert digest.MAX_AGENT_OPENS == 50
    assert digest.MAX_RESTARTS == 2
    assert digest.PASS2_OPEN_RESERVE == 20


def test_opens_are_capped_per_session() -> None:
    books = _AgentBooks()
    opened = [books.take(i, pass_two=True) for i in range(digest.MAX_AGENT_OPENS + 5)]
    assert opened.count(True) == digest.MAX_AGENT_OPENS and opened[-1] is False


def test_pass_1_leaves_the_reserve_for_pass_2() -> None:
    books = _AgentBooks()
    first = digest.MAX_AGENT_OPENS - digest.PASS2_OPEN_RESERVE
    assert all(books.take(i) for i in range(first))  # 30 agents with no item to keep
    assert books.take(first) is False  # pass 1 may not touch the reserve
    assert all(books.take(i, pass_two=True) for i in range(first, first + 20))
    assert books.take(first + 20, pass_two=True) is False
    assert books.opens == digest.MAX_AGENT_OPENS


def test_an_unread_agent_is_not_opened_again_and_keeps_its_slot() -> None:
    books = _AgentBooks()
    assert books.take(0)
    assert books.fail([0]) is True
    assert books.take(0) is False
    assert books.opens == 1 and books.tried == {0}


def test_a_restart_never_opens_an_agent_pass_1_did_not_try() -> None:
    books = _AgentBooks()
    assert books.take(0) and books.take(1)
    assert books.take(2) is True  # before any restart the tried set grows
    assert books.fail([1])
    assert books.take(5) is False and books.take(0) is True


def test_at_most_two_restarts_and_one_per_agent() -> None:
    books = _AgentBooks()
    assert books.fail([0]) is True
    assert books.fail([0]) is False  # the same agent again: no restart
    assert books.fail([1]) is True
    assert books.fail([2, 3]) is False  # over the session's two: unread, no restart
    assert books.unread == {0, 1, 2, 3} and books.restarts == 2
    assert books.fail([]) is False


def test_cap_counts_opens_across_restarts() -> None:
    # The cap is cumulative by design; a rescan replays pass 1 (_AgentBooks.reads), opens nothing.
    books = _AgentBooks()
    for i in range(30):
        assert books.take(i)
    books.fail([0])
    spent = sum(books.take(i, pass_two=True) for i in range(1, 30))
    assert spent == 20 and books.opens == digest.MAX_AGENT_OPENS  # stopped at the cap


# --- pass 2 over more than one file --------------------------------------------------------------


def scan_stored_file(
    run: digest._Run, scan: _Scan, path: bytes, *, main: bool, source: int
) -> None:
    """Add the items of a stored file to ``scan`` the way pass 1 does: every item of the main
    file, and only the failures (``agent_error`` items, token ``agent``) of an agent file."""
    got = run.open_checked(path)
    assert not isinstance(got, str)
    opened, previous = got
    try:
        if main:
            for item in digest._stored_items(run, opened, previous, main=True):
                text = digest._render_text(item, run.caps, run.redactor)
                kind = item.kind.value
                size = digest._body_size(digest._stamp(item.ts), kind, text)
                scan.add(
                    digest._KIND_CODE[kind], item.ts, item.offset, item.block, size, 0, source, True
                )
            return
        for item in digest._agent_failures(run, opened, previous, 5):
            text = digest._agent_error_text(run, "agent", item)
            size = digest._line_size(
                digest._stamp(item.ts), "agent_error", len(text.encode("utf-8"))
            )
            scan.agent_at[len(scan)] = (item.offset, item.block)
            scan.add(digest._AGENT_ERROR, item.ts, item.offset, item.block, size, 0, source, True)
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
        scan.agents.append(digest._Agent("agent", agent_path, "agent"))
        everything = set(range(len(scan)))
        out = digest._render_kept(run, scan, everything)
        assert out.ok and set(out.texts) == everything
        assert "agent tool_error boom" in out.texts.values() and "main one" in out.texts.values()
        assert "agent says hi" not in out.texts.values()  # not a failure: never an item
        assert scan.books.opens == 1 and scan.books.tried == {0}
        assert (scan.main_items, len(scan)) == (2, 3)

    with_run(corpus, gw, body)


def test_a_changed_agent_file_is_reported_by_index_and_the_main_file_still_reads(
    corpus: Corpus, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    agent = two_file_session(corpus, gw, capsys)

    def body(run: digest._Run, conn: sqlite3.Connection) -> None:
        scan, main_path, agent_path = two_file_scan(run, conn)
        scan.agents.append(digest._Agent("agent", agent_path, "agent"))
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
        scan.agents.append(digest._Agent("agent", agent_path, "agent"))
        Path(os.fsdecode(main_path)).write_bytes(b"y" * 400)
        out = digest._render_kept(run, scan, set(range(len(scan))))
        assert not out.ok and out.main_changed and scan.books.opens == 0

    with_run(corpus, gw, body)


def test_an_agent_file_that_gives_more_items_than_the_scan_holds_makes_the_agent_bad(
    corpus: Corpus, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pass 2 maps the file's failures to the agent's scan items by position: a file that now
    gives more (or fewer) than pass 1 stored is not what was counted."""
    agent = two_file_session(corpus, gw, capsys)

    def body(run: digest._Run, conn: sqlite3.Connection) -> None:
        scan, main_path, agent_path = two_file_scan(run, conn)
        scan.agents.append(digest._Agent("agent", agent_path, "agent"))
        assert len(scan) == 3 and scan.agents[0].limit == 5
        scan.read[scan.main_items] = 0  # the scan lost the agent's only item
        out = digest._render_kept(run, scan, {1})
        assert out.ok  # nothing wanted from the agent: not opened
        scan.read[scan.main_items] = 1
        scan.kind[scan.main_items] = digest._SUBAGENT  # ...or holds another kind of item
        scan.size[scan.main_items] += 1
        out = digest._render_kept(run, scan, {scan.main_items})
        assert out.bad_agents == (0,) and not out.ok and not out.texts

    with_run(corpus, gw, body)
    assert agent.exists()


def test_with_restarts_exhausted_a_bad_agent_stays_bad(
    corpus: Corpus, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    """Pinned for issue 2: a refused open (unread agent, restarts used up) is not told apart from
    a changed file, and ``_Pass2.ok`` stays false."""
    agent = two_file_session(corpus, gw, capsys)

    def body(run: digest._Run, conn: sqlite3.Connection) -> None:
        scan, main_path, agent_path = two_file_scan(run, conn)
        scan.agents.append(digest._Agent("agent", agent_path, "agent"))
        scan.books.restarts = digest.MAX_RESTARTS
        agent.write_bytes(b"x" * 400)
        os.utime(agent, (OLD, OLD))
        wanted = set(range(len(scan)))
        first = digest._render_kept(run, scan, wanted)
        assert first.bad_agents == (0,)
        assert scan.books.fail(first.bad_agents) is False  # no restart left
        again = digest._render_kept(run, scan, wanted)
        assert not again.ok and again.bad_agents == (0,) and scan.books.opens == 1

    with_run(corpus, gw, body)


@pytest.mark.parametrize("swap", ["symlink", "hardlink", "fifo"])
def test_an_agent_path_that_is_not_the_stored_file_is_bad_with_no_agent_text(
    corpus: Corpus, gw: TickGateway, capsys: pytest.CaptureFixture[str], swap: str
) -> None:
    agent = two_file_session(corpus, gw, capsys)

    def body(run: digest._Run, conn: sqlite3.Connection) -> None:
        scan, main_path, agent_path = two_file_scan(run, conn)
        scan.agents.append(digest._Agent("agent", agent_path, "agent"))
        main = Path(os.fsdecode(main_path))
        agent.unlink()
        if swap == "symlink":
            agent.symlink_to(main)
        elif swap == "hardlink":
            other = agent.parent / "other.bin"  # not the main file: it would be refused itself
            other.write_bytes(b"z" * 400)
            os.link(other, agent)
        else:
            os.mkfifo(agent)
        out = digest._render_kept(run, scan, set(range(len(scan))))
        assert out.bad_agents == (0,) and not out.ok
        assert not any("agent says hi" in text or "boom" in text for text in out.texts.values())

    with_run(corpus, gw, body)


def test_the_main_flag_reaches_the_parser_for_each_file(
    corpus: Corpus,
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cost-state line counts in the main file only; the spy sees that ``_stored_items`` passes
    ``main`` through (no digest item depends on it)."""

    def cost(t: int) -> bytes:
        return json.dumps({"type": "cost-state", "totalCostUSD": 1.5}).encode() + b"\n"

    main_lines = [prompt("main one", 1), cost(2), call("m1", "t1", "Bash", {"command": "ls"}, 3)]
    write(corpus, S1, main_lines)
    corpus.write_agent(
        S1,
        "ag",
        [assistant("a1", [{"type": "text", "text": "agent says hi"}], 4, agentId="ag"), cost(5)],
        project="p1",
        mtime=OLD,
    )
    build(capsys, gw, corpus)
    seen: list[tuple[bool, float | None]] = []
    real = digest.parse_line

    def spy(data: bytes, context: object) -> object:
        got = real(data, context)  # type: ignore[arg-type]
        if b"cost-state" in data:
            seen.append((context.main, got.cost_usd))  # type: ignore[attr-defined]
        return got

    monkeypatch.setattr(digest, "parse_line", spy)

    def body(run: digest._Run, conn: sqlite3.Connection) -> None:
        scan, _, _ = two_file_scan(run, conn)
        assert seen == [(True, 1.5), (False, None)]
        assert [scan.kind[seq] for seq in range(len(scan))] == [P, TC]  # no failure in the agent

    with_run(corpus, gw, body)


def test_a_rescan_after_a_restart_keeps_the_books_of_the_session(
    corpus: Corpus, gw: TickGateway, capsys: pytest.CaptureFixture[str]
) -> None:
    two_file_session(corpus, gw, capsys)

    def body(run: digest._Run, conn: sqlite3.Connection) -> None:
        scans = [digest._scan_session(run, S1) for _ in range(4)]
        assert all(isinstance(s, _Scan) for s in scans)
        books = scans[0].books  # type: ignore[union-attr]
        assert all(s.books is books for s in scans)  # type: ignore[union-attr]
        before = books.opens
        for i in range(30 - before):  # pass 1 spends its share of the opens before any restart
            assert books.take(i)
        assert books.opens == 30
        assert books.fail([0]) is True  # restart 1, then a rescan
        assert digest._scan_session(run, S1).books.unread == {0}  # type: ignore[union-attr]
        assert books.fail([1]) is True  # restart 2
        assert digest._scan_session(run, S1).books.restarts == 2  # type: ignore[union-attr]
        assert books.fail([2]) is False  # the third failure does not restart
        spent = sum(books.take(i, pass_two=True) for i in range(1, 100))
        assert spent == digest.MAX_AGENT_OPENS - 30  # the opens of every rescan share one budget
        assert books.opens == digest.MAX_AGENT_OPENS

    with_run(corpus, gw, body)
