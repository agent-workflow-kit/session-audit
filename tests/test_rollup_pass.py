"""The rollup pass (``session_audit.rollup``) over stores written by hand (#45, PR 3): the groups,
the gate, the batches, the crash points, the budget, the lease and hostile values. The totals oracle
(``rollupfix.totals``) sums what every query would print, in Python integers, so equality before
and after is the property that matters."""

from __future__ import annotations

import contextlib
import errno
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from session_audit import errors
from session_audit.migrations import MIGRATIONS
from session_audit.rollup import GROUP_MAX, INT_MAX, Acc, plan_pass, run_pass
from session_audit.store import open_store

from .rollupfix import (
    DAY,
    SLOT_MS,
    T0,
    A,
    B,
    C,
    Crash,
    Fixture,
    crash_at,
    drop,
    make,
    touch,
)
from .storehelp import state_path

HOUR_MS = 3_600_000


@pytest.fixture
def fx(tmp_path: Path) -> Iterator[Fixture]:
    fixture = make(tmp_path)
    yield fixture
    fixture.close()


def seed_simple(fx: Fixture, n: int = 6, *, session: str = A, fid: int = 1) -> None:
    fx.file(fid, session)
    for i in range(n):
        fx.event(
            session,
            fid,
            ("message", "turn", "compaction")[i % 3],
            ts=T0 + i * 400_000,
            tokens=(i, 2 * i, 0, 0, 1),
            seconds=(1.25 if i % 3 == 1 else None),
        )


# --- the gate ----------------------------------------------------------------------------------


def test_a_session_rolls_up_only_when_every_part_of_the_gate_holds(fx: Fixture) -> None:
    seed_simple(fx)
    before = fx.totals()
    out = fx.run()  # no marks yet
    assert out.waiting["first_seen_gone"] == 1 and out.events_rolled == 0
    assert (
        fx.conn.execute("SELECT gone_seq FROM files").fetchone()[0] == 0
    )  # the counter (absent: 0)
    assert fx.run().waiting["no_clean_ingest"] == 1  # the counter did not move: 0 is not above 0
    fx.conn.execute("INSERT INTO meta (key, value) VALUES ('clean_ingest_seq', 1)")
    out = fx.run()
    assert (out.rolled, out.events_rolled) == (1, 6) and fx.ids() == set()
    assert fx.totals() == before
    assert fx.conn.execute("SELECT rolled_at FROM sessions").fetchone()[0] is not None


def test_the_counter_must_be_strictly_above_the_mark(fx: Fixture) -> None:
    seed_simple(fx)
    fx.gone(seq=3, clean=3)  # equal: not enough
    assert fx.run().waiting["no_clean_ingest"] == 1 and len(fx.ids()) == 6
    fx.gone(seq=3, clean=2)  # a counter below the mark (reset or tampered)
    assert fx.run().waiting["no_clean_ingest"] == 1 and len(fx.ids()) == 6
    fx.gone(seq=3, clean=4)
    assert fx.run().events_rolled == 6


@pytest.mark.parametrize("value", ["junk", "-5", "", "1e3", str(2**70), "9" * 40])
def test_an_unreadable_counter_counts_as_zero_and_nothing_rolls(fx: Fixture, value: str) -> None:
    seed_simple(fx)
    fx.gone(seq=0, clean=0)
    fx.conn.execute("UPDATE meta SET value = ? WHERE key = 'clean_ingest_seq'", (value,))
    out = fx.run()
    assert out.events_rolled == 0 and len(fx.ids()) == 6 and fx.rollup_rows() == []


def test_a_present_file_keeps_the_session_and_clears_the_mark_of_that_file_only(
    fx: Fixture,
) -> None:
    seed_simple(fx)
    fx.file(2, A, agent="ag")
    fx.event(A, 2, agent="ag", ts=T0)
    fx.gone(seq=1, clean=2)
    touch(fx.files[2])
    out = fx.run()
    assert out.waiting["present"] == 1 and out.events_rolled == 0
    marks = dict(fx.conn.execute("SELECT id, gone_seq FROM files"))
    assert marks == {1: 1, 2: None}
    drop(fx.files[2])
    assert (
        fx.run().waiting["first_seen_gone"] == 1
    )  # the cleared file is marked again, the session waits
    assert len(fx.ids()) == 7
    fx.conn.execute("UPDATE meta SET value = 3 WHERE key = 'clean_ingest_seq'")
    assert fx.run().events_rolled == 7


def test_a_session_with_a_file_under_reread_waits(fx: Fixture) -> None:
    seed_simple(fx)
    fx.gone()
    fx.conn.execute("UPDATE files SET rereading = 1")
    out = fx.run()
    assert out.waiting["rereading"] == 1 and len(fx.ids()) == 6


def test_a_session_that_names_a_file_with_no_row_or_no_file_at_all_waits(fx: Fixture) -> None:
    seed_simple(fx)
    fx.gone()
    fx.event(A, 99)  # an event that names a file with no files row
    out = fx.run()
    assert out.waiting["present"] == 1 and len(fx.ids()) == 7
    fx.conn.execute("DELETE FROM events WHERE file_id = 99")
    fx.conn.execute(
        "INSERT INTO sessions (session_id, project_dir, first_ingest_at, last_ingest_at) "
        "VALUES (?, 'p', 1, 2)",
        (B,),
    )
    fx.event(B, 98, ts=T0)  # a session with no files at all
    assert fx.run().waiting["present"] == 1


def test_an_age_below_the_cutoff_waits_unseen(fx: Fixture) -> None:
    fx.file(1, A)
    now_ms = int(fx.env.gateway.now().timestamp() * 1000)
    for i in range(3):
        fx.event(A, 1, ts=now_ms - 12 * HOUR_MS + i)
    fx.gone()
    out = fx.run()  # younger than a day: not a candidate, not even counted as waiting
    assert (out.rolled, out.events_rolled, sum(out.waiting.values())) == (0, 0, 0)
    fx.env.gateway.clock.advance(13 * 3600)
    assert fx.run().events_rolled == 3


def test_the_session_being_pruned_and_a_closed_session_are_not_candidates(fx: Fixture) -> None:
    seed_simple(fx)
    seed_simple(fx, session=B, fid=2)
    fx.gone()
    fx.conn.execute("INSERT INTO meta (key, value) VALUES ('prune_session', ?)", (f"{A}|123",))
    fx.conn.execute("UPDATE sessions SET rolled_at = 5 WHERE session_id = ?", (B,))
    out = fx.run()
    assert (out.rolled, out.events_rolled) == (0, 0) and len(fx.ids()) == 12
    fx.conn.execute("DELETE FROM meta WHERE key = 'prune_session'")
    assert fx.run().rolled == 1 and fx.ids(A) == set() and len(fx.ids(B)) == 6


def test_a_transcript_root_that_lists_no_project_makes_every_file_present(fx: Fixture) -> None:
    seed_simple(fx)
    fx.gone()
    (fx.root / "proj").rmdir()  # an unmounted root is an empty directory
    out = fx.run()
    assert out.waiting["present"] == 1 and len(fx.ids()) == 6
    (fx.root / "afile").write_text("x")  # files are not projects
    assert fx.run().waiting["present"] == 1
    (fx.root / "other").mkdir()  # a project directory: now an absent file is absent
    assert fx.run().waiting["first_seen_gone"] == 1  # the marks were cleared while it was present
    fx.conn.execute("UPDATE meta SET value = 9 WHERE key = 'clean_ingest_seq'")
    assert fx.run().events_rolled == 6


def test_a_path_below_no_configured_root_and_a_missing_root_count_as_present(fx: Fixture) -> None:
    seed_simple(fx)
    fx.gone()
    elsewhere = fx.root.parent / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "p").mkdir()
    for roots in ([str(elsewhere)], [str(fx.root.parent / "nowhere")], []):
        counts = run_pass(
            fx.env.store,
            fx.env.lease,
            fx.env.gateway,
            roots,
            after=DAY,
            budget=timedelta(seconds=60),
        )
        assert counts.waiting["present"] == 1 and len(fx.ids()) == 6


def test_no_file_system_call_is_made_inside_a_transaction(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_simple(fx, 30)
    fx.gone()
    inside = [False]
    calls: list[str] = []
    real_tx = fx.env.store.transaction

    @contextlib.contextmanager
    def tracked() -> Iterator[sqlite3.Connection]:
        inside[0] = True
        try:
            with real_tx() as conn:
                yield conn
        finally:
            inside[0] = False

    gw = fx.env.gateway
    for name in ("path_absent", "open_root", "lstat"):
        real = getattr(gw, name)

        def guard(*args: object, _real=real, _name=name, **kw: object) -> object:  # noqa: ANN001
            assert not inside[0], f"{_name} called inside a transaction"
            calls.append(_name)
            return _real(*args, **kw)

        monkeypatch.setattr(gw, name, guard)
    monkeypatch.setattr(fx.env.store, "transaction", tracked)
    out = fx.run(batch=7)
    assert out.events_rolled == 30 and "path_absent" in calls and "open_root" in calls


# --- groups ------------------------------------------------------------------------------------


def seed_groups(fx: Fixture) -> dict[str, str]:
    """Session A (candidate) with every group shape; session B, young, holds a referring event and
    a copy. Returns the keys by name."""
    fx.file(1, A)
    fx.file(2, A, agent="ag")
    fx.file(3, B)
    k: dict[str, str] = {}
    now_ms = int(fx.env.gateway.now().timestamp() * 1000)
    # c1 with an error and a denial, all in file 1: rolls, with the call's model and tool
    k["c1"] = fx.event(A, 1, "tool_call", model="model-x", tool="Bash", ts=T0)
    k["e1"] = fx.event(A, 1, "tool_error", ref=k["c1"], model=None, ts=T0 + 5)
    k["d1"] = fx.event(A, 1, "denial", ref=k["c1"], model=None, ts=T0 + 6)
    # c2 in file 1 whose error is in file 2: both stay
    k["c2"] = fx.event(A, 1, "tool_call", model="model-y", tool="Read", ts=T0 + 10)
    k["e2"] = fx.event(A, 2, "tool_error", ref=k["c2"], model=None, agent="ag", ts=T0 + 11)
    # c3 whose error is in another session: both stay
    k["c3"] = fx.event(A, 1, "tool_call", model="model-z", tool="Edit", ts=T0 + 20)
    k["e3"] = fx.event(B, 3, "tool_error", ref=k["c3"], model=None, ts=now_ms)
    # an error whose call is not stored, and one with a null ref: the second rolls
    k["e4"] = fx.event(A, 1, "tool_error", ref="f" * 16, model=None, ts=T0 + 30)
    k["e5"] = fx.event(A, 1, "tool_error", ref=None, model="model-w", ts=T0 + 31)
    # c6 with nine referring events: more than a group may hold
    k["c6"] = fx.event(A, 1, "tool_call", model="model-q", tool="Bash", ts=T0 + 40)
    for i in range(GROUP_MAX):
        k[f"r6{i}"] = fx.event(A, 1, "denial", ref=k["c6"], model=None, ts=T0 + 41 + i)
    # c7 with eight referring events: the largest group, rolls
    k["c7"] = fx.event(A, 1, "tool_call", model="model-q", tool="Bash", ts=T0 + 60)
    for i in range(GROUP_MAX - 1):
        k[f"r7{i}"] = fx.event(A, 1, "tool_error", ref=k["c7"], model=None, ts=T0 + 61 + i)
    # a message with a copy (counted 0) in another session's file, and the same call copied
    k["m8"] = fx.event(A, 1, "message", tokens=(1, 2, 3, 4, 5), ts=T0 + 80)
    fx.event(B, 3, "message", key=k["m8"], counted=0, tokens=(9, 9, 9, 9, 9), ts=T0 + 80)
    k["m9"] = fx.event(A, 1, "message", ts=T0 + 90)
    # a non-call event that something refers to (a hostile ref): stays, with its referrer
    k["m10"] = fx.event(A, 1, "message", model="model-m", ts=T0 + 100)
    k["x10"] = fx.event(A, 1, "tool_error", ref=k["m10"], model=None, ts=T0 + 101)
    # a message with a ref, a non-counted event of A, and a plain event
    k["m11"] = fx.event(A, 1, "message", ref="e" * 16, ts=T0 + 110)
    k["nc"] = fx.event(A, 1, "message", counted=0, key="d" * 16, ts=T0 + 111)
    k["m12"] = fx.event(A, 1, "turn", seconds=0.5, ts=T0 + 112)
    return k


def keys_left(fx: Fixture) -> set[str]:
    return {r[0] for r in fx.conn.execute("SELECT key FROM events")}


def test_groups_roll_whole_or_stay_whole(fx: Fixture) -> None:
    k = seed_groups(fx)
    fx.gone()
    before = fx.totals()
    out = fx.run()
    left = keys_left(fx)
    rolled = {"c1", "e1", "d1", "e5", "c7", "m9", "m12"} | {f"r7{i}" for i in range(8)}
    kept = {
        "c2", "e2", "c3", "e3", "e4", "c6", "m8", "m10", "x10", "m11", "nc",
        *(f"r6{i}" for i in range(GROUP_MAX)),
    }  # fmt: skip
    assert {n for n, key in k.items() if key in left} == kept
    assert not {k[n] for n in rolled} & left
    assert fx.totals() == before
    # counted events of A that stayed: everything kept that is counted and in A
    in_a_counted = kept - {"e3", "nc"}  # e3 is in session B, nc is not counted
    assert out.events_kept == len(in_a_counted)
    assert out.events_rolled == len(rolled) and out.rolled == 1
    # the errors and the denial of c1 carry the call's model and tool, frozen into their buckets
    rows = {(r[4], r[5], r[6]) for r in fx.rollup_rows()}
    assert ("tool_error", "model-x", "Bash") in rows and ("denial", "model-x", "Bash") in rows
    assert ("tool_error", "model-w", None) in rows


@pytest.mark.parametrize("elsewhere", [False, True])
def test_a_chain_of_refs_keeps_the_whole_group_as_events(fx: Fixture, elsewhere: bool) -> None:
    """An error that has its own model and no tool resolves its tool from its call; a denial that
    refers to that error resolves through it. Rolling the call and the error while the denial
    stays would change what the denial resolves to."""
    fx.file(1, A)
    fx.file(2, B)
    call = fx.event(A, 1, "tool_call", model="m", tool="Bash", ts=T0)
    err = fx.event(A, 1, "tool_error", ref=call, model="own-m", tool=None, ts=T0 + 1)
    now_ms = int(fx.env.gateway.now().timestamp() * 1000)
    if elsewhere:
        fx.event(B, 2, "denial", ref=err, model=None, tool=None, ts=now_ms)
    else:
        fx.event(A, 1, "denial", ref=err, model=None, tool=None, ts=T0 + 2)
    fx.gone()
    before = fx.totals()
    out = fx.run()
    assert fx.totals() == before
    assert {call, err} <= keys_left(fx) and len(fx.ids(A)) == (2 if elsewhere else 3)
    assert out.events_rolled == 0 and fx.rollup_rows() == []


def test_a_second_pass_decides_the_kept_events_again_and_changes_nothing(fx: Fixture) -> None:
    seed_groups(fx)
    fx.gone()
    fx.run()
    rows, ids = fx.rollup_rows(), fx.ids()
    out = fx.run()
    assert (out.rolled, out.events_rolled, out.events_kept) == (0, 0, 0)  # rolled_at is set
    assert fx.rollup_rows() == rows and fx.ids() == ids


def test_a_reopened_session_rolls_what_came_back_and_keeps_its_old_buckets(fx: Fixture) -> None:
    seed_simple(fx)
    fx.gone()
    fx.run()
    old = fx.rollup_rows()
    before_ids = fx.ids()
    # the reader's _reset: rolled_at cleared; the file's events return (new ones) while the
    # buckets of another file of the session stay
    fx.file(2, A, agent="ag")
    fx.event(A, 2, agent="ag", ts=T0 + 5 * SLOT_MS)
    fx.conn.execute("UPDATE sessions SET rolled_at = NULL")
    fx.conn.execute("UPDATE files SET gone_seq = 1 WHERE id = 2")
    before = fx.totals()
    out = fx.run()
    assert out.events_rolled == 1 and before_ids == set() and fx.ids() == set()
    assert fx.rollup_rows()[: len(old)] == old
    assert fx.totals() == before


# --- hostile values ----------------------------------------------------------------------------


def test_huge_counts_split_into_rows_that_stay_inside_the_integer_range(fx: Fixture) -> None:
    fx.file(1, A)
    big = 2**62
    for _ in range(5):
        fx.event(A, 1, tokens=(big, big, 7, 0, INT_MAX - 3), seconds=2.5, ts=T0)
    fx.event(A, 1, tokens=(1, 1, 1, 1, 10), ts=T0)
    fx.gone()
    before = {  # Python integers: the SQL SUM would overflow here
        "n": 6,
        "input": 5 * big + 1,
        "last": 5 * (INT_MAX - 3) + 10,
    }
    out = fx.run()
    assert out.events_rolled == 6 and fx.ids() == set()
    rows = fx.rollup_rows()
    assert len(rows) >= 4 and all(0 < r[8] and max(r[9:14]) <= INT_MAX for r in rows)
    assert sum(r[8] for r in rows) == before["n"]
    assert sum(r[9] for r in rows) == before["input"]
    assert sum(r[13] for r in rows) == before["last"]
    assert all(type(v) is int for r in rows for v in r[8:14])


def test_acc_refuses_a_sum_past_the_integer_range() -> None:
    acc = Acc()
    acc.add(1, (INT_MAX, 0, 0, 0, 0), None, None, None)
    assert not acc.fits(1, (1, 0, 0, 0, 0), None) and acc.fits(1, (0, 0, 0, 0, 0), None)
    acc.add(1, (0, 0, 0, 0, 0), INT_MAX, 5, 6)
    assert not acc.fits(1, (0, 0, 0, 0, 0), 1) and acc.fits(1, (0, 0, 0, 0, 0), None)
    assert (acc.min_ts, acc.max_ts, acc.events) == (5, 6, 2)


def test_values_a_bucket_cannot_hold_exactly_keep_their_events(fx: Fixture) -> None:
    fx.file(1, A)
    good = fx.event(A, 1, tokens=(1, 1, 1, 1, 1))
    fx.event(A, 1, tokens=(-4, 0, 0, 0, 0), key="1" * 16)  # a negative count
    fx.event(A, 1, tokens=("abc", 0, 0, 0, 0), key="2" * 16)  # text in a number column
    fx.event(A, 1, tokens=(1.5, 0, 0, 0, 0), key="3" * 16)  # a fraction
    fx.event(A, 1, seconds=-2.0, key="4" * 16)  # negative time
    fx.event(A, 1, ts=T0, slot="x", key="5" * 16)  # a slot that is not a number
    fx.gone()
    out = fx.run()
    assert out.rolled == 1 and out.events_rolled == 1 and out.events_kept == 5
    assert good not in keys_left(fx) and len(keys_left(fx)) == 5


def test_a_null_model_null_tool_and_null_time_roll_into_their_own_buckets(fx: Fixture) -> None:
    fx.file(1, A)
    fx.event(A, 1, model=None, ts=None, tokens=(1, 2, 3, 4, 5))
    fx.event(A, 1, model=None, ts=None, tokens=(1, 2, 3, 4, 5))
    fx.event(A, 1, model=None, ts=T0, tokens=(1, 2, 3, 4, 5))
    fx.event(A, 1, "turn", model=None, ts=None, seconds=0.0)
    fx.event(A, 1, "turn", model=None, ts=T0, seconds=None)
    fx.gone()
    before = fx.totals()
    fx.run()
    rows = fx.rollup_rows()
    assert fx.totals() == before and fx.ids() == set()
    untimed = [r for r in rows if r[7] == 0]
    assert all(r[15] is None and r[16] is None for r in untimed)  # no first or last time
    msg = [r for r in rows if r[4] == "message" and r[7] == 0]
    assert msg[0][8] == 2 and msg[0][5] is None and msg[0][3] is None
    zero_turn = [r for r in rows if r[4] == "turn" and r[7] == 0][0]
    assert zero_turn[14] == 0  # a zero-millisecond turn stays 0, not null
    no_time_turn = [r for r in rows if r[4] == "turn" and r[7] == 1][0]
    assert no_time_turn[14] is None  # a turn without a duration keeps a null sum


def test_clock_boundary_slots_and_duplicate_keys_keep_their_totals(fx: Fixture) -> None:
    fx.file(1, A)
    edges = [0, SLOT_MS - 1, SLOT_MS, 96 * SLOT_MS - 1, 96 * SLOT_MS, 7 * 96 * SLOT_MS]
    for i, edge in enumerate(edges * 2):  # the same slots twice: equal bucket keys
        fx.event(A, 1, ts=T0 - T0 % (96 * SLOT_MS) + edge, tokens=(i, 0, 0, 0, 0))
    fx.gone()
    before = fx.totals()
    fx.run()
    assert fx.totals() == before
    rows = fx.rollup_rows()
    assert len(rows) == len(edges) - 1 + 0 or len(rows) <= len(edges)
    for slot, low, high in ((r[3], r[15], r[16]) for r in rows):
        assert low // SLOT_MS == slot == high // SLOT_MS


def test_an_event_in_another_file_of_the_session_keeps_its_own_bucket(fx: Fixture) -> None:
    fx.file(1, A)
    fx.file(2, A, agent="ag")
    for fid, agent in ((1, None), (2, "ag"), (1, None), (2, "ag")):
        fx.event(A, fid, agent=agent, ts=T0)
    fx.gone()
    fx.run()
    assert sorted((r[0], r[2], r[8]) for r in fx.rollup_rows()) == [(1, None, 2), (2, "ag", 2)]


# --- batches -----------------------------------------------------------------------------------


@pytest.mark.parametrize("batch", [1, 2, 7, 2000])
def test_totals_do_not_depend_on_the_batch_size_and_rows_stay_few(fx: Fixture, batch: int) -> None:
    k = seed_groups(fx)
    for i in range(40):
        fx.event(A, 1, ts=T0 + (i // 8) * SLOT_MS + i, tokens=(i, 0, 0, 0, 0))
    fx.gone()
    before = fx.totals()
    out = fx.run(batch=batch)
    assert fx.totals() == before and out.rolled == 1
    buckets = len(before)
    batches = -(-(out.events_rolled + out.events_kept) // batch) if batch < 2000 else 1
    assert len(fx.rollup_rows()) == out.rows <= buckets + batches + len(k)


def test_a_group_is_never_split_by_a_small_batch(fx: Fixture) -> None:
    fx.file(1, A)
    call = fx.event(A, 1, "tool_call", model="model-x", tool="Bash", ts=T0)
    for i in range(8):
        fx.event(A, 1, "tool_error", ref=call, model=None, ts=T0 + i)
    fx.gone()
    before = fx.totals()
    out = fx.run(batch=2)  # smaller than the group
    assert out.events_rolled == 9 and fx.totals() == before
    assert {(r[5], r[6]) for r in fx.rollup_rows()} == {("model-x", "Bash")}


def test_the_boundary_row_of_a_split_slot_is_merged_not_repeated(fx: Fixture) -> None:
    fx.file(1, A)
    for i in range(20):
        fx.event(A, 1, ts=T0 + i, tokens=(1, 0, 0, 0, 0))
    fx.gone()
    out = fx.run(batch=3)
    rows = fx.rollup_rows()
    assert out.rows == len(rows) == 1 and rows[0][8] == 20 and rows[0][9] == 20


# --- crash and resume --------------------------------------------------------------------------


def build_crash_store(fx: Fixture) -> None:
    with fx.bulk():
        seed_groups(fx)
        for i in range(10):
            fx.event(A, 1, ts=T0 + i * 50_000, tokens=(i, 1, 0, 0, 0))
        fx.gone()


def final_state(fx: Fixture) -> tuple[object, ...]:
    return (
        sorted(keys_left(fx)),
        sorted(((r[0], r[2], r[3], r[4], r[5], r[6], r[7]) for r in fx.rollup_rows()), key=repr),
        fx.conn.execute(
            "SELECT rolled_at IS NOT NULL FROM sessions WHERE session_id = ?", (A,)
        ).fetchone()[0],
    )


def test_a_crash_at_every_transaction_boundary_leaves_exact_totals_and_resumes(
    tmp_path: Path,
) -> None:
    reference = make(tmp_path / "ref")
    build_crash_store(reference)
    original = reference.totals()
    with crash_at(reference, None) as count:
        reference.run(batch=4)
    steps = count[0]
    reference_state = final_state(reference)
    reference.close()
    assert steps >= 4
    for n in range(1, steps + 1):
        # "after n" is the state "before n + 1": only the last step needs its own "after"
        for where in ("before", "inside", "after") if n == steps else ("before", "inside"):
            fx = make(tmp_path / f"{n}-{where}")
            try:
                build_crash_store(fx)
                with crash_at(fx, (n, where)), pytest.raises(Crash):
                    fx.run(batch=4)
                assert fx.totals() == original  # exact after the crash, whatever committed
                fx.run(batch=4)  # the next pass resumes
                assert fx.totals() == original
                state = final_state(fx)
                assert state[0] == reference_state[0] and state[2] == 1
                assert (
                    fx.conn.execute(
                        "SELECT COUNT(*) FROM events WHERE counted = 1 AND key IN "
                        "(SELECT key FROM events GROUP BY key HAVING COUNT(*) > 1 "
                        "AND SUM(counted) != 1)"
                    ).fetchone()[0]
                    == 0
                )
            finally:
                fx.close()


def test_a_pass_never_counts_an_event_twice_when_run_again_and_again(fx: Fixture) -> None:
    build_crash_store(fx)
    original = fx.totals()
    for _ in range(3):
        fx.run(batch=3)
        assert fx.totals() == original


def test_a_file_that_comes_back_between_batches_ends_the_session(fx: Fixture) -> None:
    build_crash_store(fx)
    original = fx.totals()
    gw = fx.env.gateway
    real = gw.path_absent
    calls = [0]

    def returning(path: object) -> bool:
        calls[0] += 1
        if calls[0] == 2:  # the gate of the second batch: the file is back
            touch(fx.files[1])
        return real(path)  # type: ignore[arg-type]

    gw.path_absent = returning  # type: ignore[method-assign]
    out = fx.run(batch=4)
    assert out.rolled == 0 and out.waiting["present"] == 1
    assert 0 < out.events_rolled < 28 and fx.totals() == original
    assert fx.conn.execute("SELECT rolled_at FROM sessions").fetchone()[0] is None
    assert fx.conn.execute("SELECT gone_seq FROM files WHERE id = 1").fetchone()[0] is None
    left = fx.ids()
    gw.path_absent = real  # type: ignore[method-assign]
    drop(fx.files[1])
    again = fx.run(batch=4)  # marked again: waits for a clean ingest
    assert again.waiting["first_seen_gone"] == 1 and fx.ids() == left


def test_a_lost_lease_stops_the_pass_before_its_next_write(fx: Fixture) -> None:
    build_crash_store(fx)
    original = fx.totals()
    store = fx.env.store
    real = store.transaction
    count = [0]

    @contextlib.contextmanager
    def losing() -> Iterator[sqlite3.Connection]:
        count[0] += 1
        if count[0] == 2:  # someone takes the lease over between two batches
            fx.conn.execute("UPDATE meta SET value = '' WHERE key = 'ingest_lease'")
        with real() as conn:
            yield conn

    store.transaction = losing  # type: ignore[method-assign]
    try:
        with pytest.raises(errors.CliError) as raised:
            fx.run(batch=4)
    finally:
        store.transaction = real  # type: ignore[method-assign]
    assert count[0] == 2 and "lease" in str(raised.value).lower()
    assert fx.totals() == original and len(fx.ids()) > 0
    assert fx.conn.execute("SELECT rolled_at FROM sessions").fetchone()[0] is None


def test_a_budget_stop_leaves_the_session_open_and_the_next_pass_finishes_it(fx: Fixture) -> None:
    build_crash_store(fx)
    original = fx.totals()
    fx.env.gateway.tick = 0.6
    out = fx.run(batch=4, budget=timedelta(seconds=1))
    assert not out.complete and out.remaining == 1 and out.rolled == 0
    assert 0 < out.events_rolled and fx.totals() == original
    assert fx.conn.execute("SELECT rolled_at FROM sessions").fetchone()[0] is None
    fx.env.gateway.tick = 0.0
    done = fx.run(batch=4)
    assert done.complete and done.rolled == 1 and fx.totals() == original


def test_candidates_after_a_budget_stop_are_counted_remaining(fx: Fixture) -> None:
    for i, session in enumerate((A, B, C)):
        seed_simple(fx, session=session, fid=i + 1)
    fx.gone()
    fx.env.gateway.tick = 2.0
    out = fx.run(budget=timedelta(seconds=1))
    assert out.rolled + out.remaining == 3 and out.remaining >= 1 and not out.complete


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("UPDATE files SET gone_seq = NULL", "first_seen_gone"),
        ("UPDATE files SET rereading = 1", "rereading"),
        ("UPDATE meta SET value = 1 WHERE key = 'clean_ingest_seq'", "no_clean_ingest"),
        ("UPDATE sessions SET rolled_at = 5", None),  # closed meanwhile: counts nothing
    ],
)
def test_the_batch_transaction_reads_the_gate_again_under_the_lease(
    fx: Fixture, change: str, reason: str | None
) -> None:
    """A change that lands after the gate and before the batch transaction (another process
    cannot write while this one holds the lease, but a stale view must never delete)."""
    build_crash_store(fx)
    fx.conn.execute("UPDATE files SET gone_seq = 1")
    fx.conn.execute("UPDATE meta SET value = 2 WHERE key = 'clean_ingest_seq'")
    original = fx.totals()
    store = fx.env.store
    real = store.transaction
    count = [0]

    @contextlib.contextmanager
    def late() -> Iterator[sqlite3.Connection]:
        count[0] += 1
        if count[0] == 1:
            fx.conn.execute(change)
        with real() as conn:
            yield conn

    store.transaction = late  # type: ignore[method-assign]
    try:
        out = fx.run(batch=4)
    finally:
        store.transaction = real  # type: ignore[method-assign]
    # the batch transaction, and (a rolled session exists) the catch-up's one transaction
    assert count[0] == (1 if reason else 2) and out.events_rolled == 0 and out.rolled == 0
    assert fx.rollup_rows() == [] and fx.totals() == original
    expected: dict[str, int] = dict.fromkeys(
        ("present", "first_seen_gone", "no_clean_ingest", "rereading"), 0
    )
    if reason is not None:
        expected[reason] = 1
    assert dict(out.waiting) == expected
    rolled = fx.conn.execute("SELECT rolled_at FROM sessions").fetchone()[0]
    assert (rolled == 5) == (reason is None)


def test_a_lost_lease_writes_no_mark(fx: Fixture) -> None:
    seed_simple(fx)  # no mark yet: the pass would write one
    fx.conn.execute("UPDATE meta SET value = '' WHERE key = 'ingest_lease'")
    with pytest.raises(errors.CliError) as raised:
        fx.run()
    assert "lease" in str(raised.value).lower()
    assert fx.conn.execute("SELECT gone_seq FROM files").fetchone()[0] is None


@pytest.mark.parametrize("code", [errno.EACCES, errno.EIO, errno.ELOOP, errno.ENAMETOOLONG])
def test_a_file_that_cannot_be_looked_at_is_present_not_absent(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    seed_simple(fx)
    fx.gone()

    def failing(path: object) -> object:
        raise OSError(code, "scripted")

    monkeypatch.setattr(fx.env.gateway, "lstat", failing)
    out = fx.run()
    assert out.waiting["present"] == 1 and out.events_rolled == 0 and len(fx.ids()) == 6
    assert fx.conn.execute("SELECT gone_seq FROM files").fetchone()[0] is None


def test_a_path_with_a_nul_byte_is_present(fx: Fixture) -> None:
    seed_simple(fx)
    fx.gone()
    fx.conn.execute("UPDATE files SET path = ?", (bytes(fx.root / "proj" / "a\0b"),))
    out = fx.run()
    assert out.waiting["present"] == 1 and len(fx.ids()) == 6


def dry(fx: Fixture, **options: object) -> object:
    options.setdefault("after", DAY)
    options.setdefault("budget", timedelta(seconds=60))
    return plan_pass(fx.env.gateway, fx.env.store.directory, [str(fx.root)], **options)  # type: ignore[arg-type]


@pytest.mark.parametrize("batch", [1, 2, 3, 5, 7, 2000])
def test_the_dry_run_makes_the_batches_of_the_real_pass(fx: Fixture, batch: int) -> None:
    seed_groups(fx)
    for i in range(40):
        fx.event(A, 1, ts=T0 + (i // 8) * SLOT_MS + i, tokens=(i, 0, 0, 0, 0))
    fx.gone()
    planned = dry(fx, batch=batch)
    real = fx.run(batch=batch)
    assert real.rolled == 1 and real.events_kept > 0
    shape = ("rows", "events_rolled", "rolled", "events_kept", "remaining")
    assert {n: getattr(planned, n) for n in shape} == {n: getattr(real, n) for n in shape}  # type: ignore[attr-defined]


def test_events_kept_counts_only_the_sessions_that_finish(fx: Fixture) -> None:
    build_crash_store(fx)  # a kept group (c2) lies in the first batch
    fx.env.gateway.tick = 0.6
    out = fx.run(batch=4, budget=timedelta(seconds=1))
    assert out.remaining == 1 and out.rolled == 0 and out.events_kept == 0
    fx.env.gateway.tick = 0.0
    done = fx.run(batch=4)
    assert done.rolled == 1 and done.events_kept > 0


def test_a_pass_that_fails_leaves_its_counts_in_the_object_the_caller_gave(fx: Fixture) -> None:
    from session_audit.rollup import Counts

    build_crash_store(fx)
    counts = Counts()
    with crash_at(fx, (2, "before")), pytest.raises(Crash):
        fx.run(batch=4, counts=counts)
    assert counts.events_rolled > 0 and counts.rows > 0 and counts.rolled == 0


# --- a store without migration 4500 --------------------------------------------------------------


def test_dry_run_plan_reads_the_gate_with_missing_columns_as_null(tmp_path: Path) -> None:
    from .eventhelp import EnvGateway
    from .rollupfix import Fixture as F

    old = tuple(m for m in MIGRATIONS if m.number != 4500)
    gateway = EnvGateway()
    gateway.clock.advance(1)
    directory = state_path(tmp_path / "pre")
    store = open_store(gateway, directory, migrations=old)
    root = tmp_path / "root"
    (root / "proj").mkdir(parents=True)
    from .eventhelp import Env

    fixture = F(Env(root, gateway, store, None))  # type: ignore[arg-type]
    assert not fixture.has("files", "gone_seq")
    fixture.file(1, A)
    fixture.event(A, 1)
    fixture.event(A, 1, "turn", seconds=1.0, ts=T0 + 1)
    store.close()
    counts = plan_pass(gateway, directory, [str(root)], after=DAY, budget=timedelta(seconds=60))
    assert counts.waiting["first_seen_gone"] == 1 and counts.events_rolled == 0
    assert (counts.rolled, counts.rows) == (0, 0)


def test_the_dry_run_of_an_empty_state_directory_creates_nothing(tmp_path: Path) -> None:
    from .eventhelp import EnvGateway

    gateway = EnvGateway()
    directory = state_path(tmp_path / "none")
    counts = plan_pass(gateway, directory, [str(tmp_path)], after=DAY, budget=timedelta(seconds=5))
    assert counts.document()["complete"] and counts.rows == 0
    assert not Path(directory).exists()
