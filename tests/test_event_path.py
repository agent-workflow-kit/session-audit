"""D30 part A (#91, PR 1 of 4): the transcript path is stored once per file.

New ``events`` rows leave ``file_path`` NULL and the owner order reads ``files.path`` through
``file_id``. Migration 9100 fences older binaries. The property below builds one store with the
old writer (a path on every row), one with the new writer and a mixed one, from the same
transcripts and the same sequence of ingests, and compares the owners, the counters and every
output of the read commands."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

import pytest

from session_audit import eventstore
from session_audit.errors import CliError
from session_audit.lease import IngestTarget, acquire
from session_audit.migrations import MIGRATIONS
from session_audit.migrations.m800_initial_schema import MIGRATION as M800
from session_audit.migrations.m9100_event_path import MIGRATION as M9100
from session_audit.store import (
    inspect_store,
    open_memory_copy,
    open_read_only,
    open_store,
    read_consistent,
)

from .eventhelp import SESSION_A, SESSION_B, Env, EnvGateway, make_env, message
from .ingesthelp import S1, S2, S3, Corpus, TickGateway, ingest
from .storehelp import ClockedGateway, ledger, state_path
from .test_eventstore_property import block_lines
from .test_rollup_e2e import _plain, cli, rollup, vanish

OLD_REGISTRY = tuple(m for m in MIGRATIONS if m.number != 9100)


# --- migration 9100 -----------------------------------------------------------------------------


def test_the_number_is_the_issue_times_100_and_the_registry_keeps_its_order() -> None:
    assert M9100.number == 9100 and M9100 in MIGRATIONS
    numbers = [m.number for m in MIGRATIONS]
    assert numbers == sorted(set(numbers)) and numbers[-1] == 9100 and 4500 in numbers


def test_a_fresh_store_is_seeded_and_records_the_migration(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    store = open_store(ClockedGateway(), directory)
    try:
        seed = store.conn.execute("SELECT value FROM meta WHERE key = 'event_path'").fetchone()
    finally:
        store.close()
    assert seed == ("files",)
    assert ledger(directory) == [m.number for m in MIGRATIONS]


def test_a_pre_9100_store_upgrades_in_place_and_keeps_every_old_path(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    old = open_store(ClockedGateway(), directory, migrations=OLD_REGISTRY)
    old.conn.execute("INSERT INTO files (id, path, dev, inode) VALUES (1, x'01', 1, 1)")
    old.conn.execute(
        "INSERT INTO events (key, file_id, file_path, line_offset, kind, session_id, native, "
        "counted) VALUES ('kkkkkkkkkkkkkkkk', 1, x'01', 0, 'message', 's', 1, 1)"
    )
    assert old.conn.execute("SELECT 1 FROM meta WHERE key = 'event_path'").fetchone() is None
    old.close()
    assert inspect_store(ClockedGateway(), directory).pending == (9100,)
    new = open_store(ClockedGateway(), directory)
    try:
        assert new.conn.execute("SELECT file_path FROM events").fetchall() == [(b"\x01",)]
        assert new.conn.execute("SELECT value FROM meta WHERE key = 'event_path'").fetchone() == (
            "files",
        )
    finally:
        new.close()
    assert ledger(directory) == [m.number for m in MIGRATIONS]


def tie_after_upgrade(tmp_path: Path, name: str, *, old_writer: bool) -> list[tuple[Any, ...]]:
    """Ingest ``m`` into a pre-9100 store (its row holds a path), upgrade it in place, then place
    ``a`` (a smaller path, the same key); return the owner path and counted flag of every row."""
    base = tmp_path / name
    base.mkdir()
    directory = state_path(base)
    gateway = EnvGateway()
    store = open_store(gateway, directory, migrations=OLD_REGISTRY)
    lease = acquire(store, IngestTarget())
    assert lease is not None
    old = Env(base / "corpus", gateway, store, lease)
    old.write("m", [message("x", 5, t=10)])
    old.ingest("m")
    old.conn.execute("UPDATE events SET file_path = (SELECT path FROM files)")
    old.lease.release()
    old.close()
    new_store = open_store(gateway, directory)
    new_lease = acquire(new_store, IngestTarget())
    assert new_lease is not None
    env = Env(base / "corpus", gateway, new_store, new_lease)
    try:
        env.write("a", [message("x", 5, t=10)])
        env.ingest("a")
        if old_writer:
            env.conn.execute(
                "UPDATE events SET file_path = (SELECT path FROM files f WHERE f.id = file_id)"
            )
        return env.conn.execute(
            "SELECT f.path, e.counted FROM events e JOIN files f ON f.id = e.file_id "
            "ORDER BY f.path"
        ).fetchall()
    finally:
        env.close()


def test_a_tie_placed_against_a_row_kept_by_the_upgrade_matches_the_old_writer(
    tmp_path: Path,
) -> None:
    new = tie_after_upgrade(tmp_path, "new", old_writer=False)
    old = tie_after_upgrade(tmp_path, "old", old_writer=True)
    names = [[(bytes(p).rsplit(b"/", 1)[1], counted) for p, counted in rows] for rows in (new, old)]
    assert names[0] == names[1] == [(b"a.jsonl", 1), (b"m.jsonl", 0)]  # "a" owns the tie


def test_the_migration_is_one_meta_seed() -> None:
    assert len(M9100.statements) == 1
    assert M9100.statements[0].startswith("INSERT OR IGNORE INTO meta")


def test_a_store_at_800_takes_9100_after_the_others(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    open_store(ClockedGateway(), directory, migrations=(M800,)).close()
    open_store(ClockedGateway(), directory).close()
    assert ledger(directory) == [m.number for m in MIGRATIONS]


# --- an older binary refuses the store (exit 20) ------------------------------------------------


def refused(action: Any) -> None:
    with pytest.raises(CliError) as caught:
        action()
    assert caught.value.exit_code == 20 and caught.value.details["reason"] == "store_newer"


def test_an_older_registry_refuses_a_9100_store_through_every_door(tmp_path: Path) -> None:
    directory = state_path(tmp_path)
    open_store(ClockedGateway(), directory).close()
    gateway = ClockedGateway()
    refused(lambda: open_store(gateway, directory, migrations=OLD_REGISTRY))
    refused(lambda: open_read_only(gateway, directory, migrations=OLD_REGISTRY))
    refused(lambda: read_consistent(gateway, directory, lambda c: 1, migrations=OLD_REGISTRY))
    refused(lambda: open_memory_copy(gateway, directory, migrations=OLD_REGISTRY))
    assert inspect_store(gateway, directory, migrations=OLD_REGISTRY).state == "newer"
    assert ledger(directory) == [m.number for m in MIGRATIONS]  # nothing was touched


# --- the writer and the reader of the path ------------------------------------------------------


def paths(env: Any) -> list[Any]:
    return [r[0] for r in env.conn.execute("SELECT file_path FROM events ORDER BY id")]


def test_new_rows_store_no_path_and_the_owner_comes_from_the_files_row(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    try:
        for name in ("b", "a"):  # the larger path is read first
            env.write(name, [message("m", 5, t=10)])
            env.ingest(name)
        assert paths(env) == [None, None]
        owner = env.conn.execute(
            "SELECT f.path FROM events e JOIN files f ON f.id = e.file_id WHERE e.counted = 1"
        ).fetchall()
        assert owner == [(bytes(env.path("a")),)]  # the smaller path owns the tie
    finally:
        env.close()


def test_copies_read_the_same_bytes_for_a_null_row_and_a_pathed_row(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    try:
        env.write("a", [message("m", 5, t=10)])
        env.ingest("a")
        before = eventstore._copies(
            env.conn, env.conn.execute("SELECT key FROM events").fetchone()[0]
        )
        env.conn.execute("UPDATE events SET file_path = (SELECT path FROM files)")
        key = env.conn.execute("SELECT key FROM events").fetchone()[0]
        after = eventstore._copies(env.conn, key)
        assert before == after and before[0].path == bytes(env.path("a"))
    finally:
        env.close()


def test_a_row_whose_file_row_is_missing_reads_as_an_empty_path(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    try:
        env.conn.execute(
            "INSERT INTO events (key, file_id, line_offset, kind, session_id, native, counted) "
            "VALUES ('kkkkkkkkkkkkkkkk', 999, 0, 'message', 's', 1, 1)"
        )
        assert [c.path for c in eventstore._copies(env.conn, "kkkkkkkkkkkkkkkk")] == [b""]
    finally:
        env.close()


SENTINEL = b"/sentinel/stored-path"


def test_a_pathed_row_is_read_by_its_stored_path_not_the_files_row(tmp_path: Path) -> None:
    """A row written before 9100 holds a path of its own; it wins over ``files.path`` (kills a
    COALESCE order swap and a ``f.path``-only read)."""
    env = make_env(tmp_path)
    try:
        env.write("a", [message("x", 5, t=10)])
        env.ingest("a")
        env.conn.execute("UPDATE events SET file_path = ?", (SENTINEL,))
        key = env.conn.execute("SELECT key FROM events").fetchone()[0]
        assert [c.path for c in eventstore._copies(env.conn, key)] == [SENTINEL]
        assert bytes(env.path("a")) != SENTINEL
    finally:
        env.close()


def test_a_pathed_row_whose_file_row_is_gone_keeps_its_stored_path(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    try:
        env.write("a", [message("x", 5, t=10)])
        env.ingest("a")
        env.conn.execute("UPDATE events SET file_path = ?", (SENTINEL,))
        env.conn.execute("PRAGMA foreign_keys = OFF")
        env.conn.execute("DELETE FROM files")
        key = env.conn.execute("SELECT key FROM events").fetchone()[0]
        assert [c.path for c in eventstore._copies(env.conn, key)] == [SENTINEL]
    finally:
        env.close()


def test_a_pathed_row_and_a_null_row_of_one_key_order_by_the_same_bytes(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    try:
        env.write("m", [message("x", 5, t=10)])
        env.ingest("m")
        env.conn.execute("UPDATE events SET file_path = (SELECT path FROM files)")
        env.write("a", [message("x", 5, t=10)])
        env.ingest("a")  # a new NULL row with a smaller path takes over
        owner = env.conn.execute(
            "SELECT f.path FROM events e JOIN files f ON f.id = e.file_id WHERE e.counted = 1"
        ).fetchall()
        assert owner == [(bytes(env.path("a")),)]
    finally:
        env.close()


# --- old, new and mixed stores are equal --------------------------------------------------------

SEEDS = range(2)
ZONES = ("UTC", "Asia/Kolkata")


def build_lines(seed: int) -> dict[str, list[bytes]]:
    """Three sessions and an agent: forks copy groups of lines (some attributed to another
    session) so keys have several copies, and identical copies tie."""
    rng = random.Random(seed * 31 + 5)
    universe = [block_lines(rng, i) for i in range(rng.randint(4, 8))]
    out: dict[str, list[bytes]] = {}
    for name in ("main1", "main2", "main3", "agent1"):
        lines: list[bytes] = []
        for group in rng.sample(universe, rng.randint(1, len(universe))):
            chosen = group if rng.random() < 0.6 else group[: rng.randint(1, len(group))]
            for line in chosen:
                if rng.random() < 0.3:
                    sid = rng.choice([SESSION_A, SESSION_B])
                    line = line.replace(
                        b'"timestamp"', f'"sessionId": "{sid}", "timestamp"'.encode(), 1
                    )
                lines.append(line)
        lines.append(b"corrupt line\n")
        out[name] = lines
    return out


def write_all(corpus: Corpus, data: dict[str, list[bytes]]) -> list[Path]:
    return [
        corpus.write_main(S1, data["main1"], project="proj-a"),
        corpus.write_agent(S1, "ag1", data["agent1"], project="proj-a"),
        corpus.write_main(S2, data["main2"], project="proj-b"),
        corpus.write_main(S3, data["main3"], project="proj-b"),
    ]


GROUPS = ("day,model", "tool", "session")


def snapshot(
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    sessions: tuple[str, ...],
    zones: tuple[str, ...],
    *,
    light: bool = False,
) -> dict[str, Any]:
    """The outputs that read events: ``usage`` per grouping and zone, ``sessions``, ``show`` and
    both exports (a lighter twin of ``test_rollup_e2e.snapshot``, the equality is the point)."""
    out: dict[str, Any] = {}
    for zone in zones:
        for group in GROUPS[:1] if light else GROUPS:
            if group.split(",")[0] in ("tool", "session") and (zone != zones[0]):
                continue
            code, text, err = cli(gw, capsys, "usage", "--json", "--by", group, "--tz", zone)
            assert code == 0, err
            out[f"usage {group} {zone}"] = _plain(json.loads(text))
    code, text, _ = cli(gw, capsys, "sessions", "--json")
    assert code == 0
    out["sessions"] = _plain(json.loads(text))
    for session in sessions[:1] if light else sessions[:2]:
        code, text, _ = cli(gw, capsys, "show", session, "--json")
        assert code == 0
        out[f"show {session}"] = _plain(json.loads(text))
    for what in ("sessions", "usage"):
        code, text, _ = cli(gw, capsys, "export", what)
        assert code == 0
        out[f"export {what}"] = [_plain(json.loads(line)) for line in text.splitlines()]
    return out


def dump(state: Path) -> dict[str, Any]:
    """The store without the one column that differs: events by their file's path, the files'
    counters."""
    import sqlite3

    conn = sqlite3.connect(state / "session-audit" / "state.db")
    try:
        raw = conn.execute(
            "SELECT e.key, f.path, e.line_offset, e.kind, e.ts, e.slot, e.session_id, e.agent_id, "
            "e.model, e.tool, e.input_tokens, e.output_tokens, e.cache_read_tokens, "
            "e.cache_write_5m_tokens, e.cache_write_1h_tokens, e.seconds, e.native, e.counted, "
            "e.ref FROM events e JOIN files f ON f.id = e.file_id"
        ).fetchall()
        # A key of an event with no id of its own holds its file id, and file ids follow the order
        # the files were found in, which is not fixed: a key is compared as the set of the copies
        # it groups (path and offset of each), never as text.
        groups: dict[str, list[tuple[bytes, int]]] = {}
        for row in raw:
            groups.setdefault(row[0], []).append((row[1], row[2]))
        events = sorted(((tuple(sorted(groups[r[0]])), *r[1:19]) for r in raw), key=repr)
        files = conn.execute(
            'SELECT path, copies_dropped, rereading, size, "offset", parse_errors, unknown_lines '
            "FROM files ORDER BY path"
        ).fetchall()
        nulls = conn.execute("SELECT count(*) FROM events WHERE file_path IS NULL").fetchone()[0]
        total = conn.execute("SELECT count(*) FROM events").fetchone()[0]
        rolled = conn.execute("SELECT count(*) FROM rollups").fetchone()[0]
        return {"events": events, "files": files, "rollups": rolled, "nulls": (nulls, total)}
    finally:
        conn.close()


def run_variant(
    variant: str,
    seed: int,
    home: Path,
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, Any], dict[str, Any]]:
    state = home / f"state-{variant}"
    state.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    rng = random.Random(seed)
    real = eventstore._insert_row

    def writer(*args: Any, **kwargs: Any) -> tuple[object, ...]:
        row = list(real(*args, **kwargs))
        old = variant == "old" or (variant == "mixed" and rng.random() < 0.5)
        row[3] = args[2].path if old else None  # (key, event, file, new, counted): file at 2
        return tuple(row)

    monkeypatch.setattr(eventstore, "_insert_row", writer)
    corpus = Corpus(home)
    for path in sorted(corpus.root.rglob("*.jsonl")):
        path.unlink()
    data = build_lines(seed)
    files = write_all(corpus, data)
    assert ingest(capsys, gw).code == 0
    corpus.append_main(S1, [message("late1", 9, t=40), *data["main2"][:3]], project="proj-a")
    assert ingest(capsys, gw).code == 0  # an incremental read of a grown file
    corpus.write_main(S3, [*data["main3"][:2], message("short", 3, t=7)], project="proj-b")
    assert ingest(capsys, gw).code == 0  # a changed file is read again from the start
    assert ingest(capsys, gw, "--rebuild", "--yes").code == 0
    live = snapshot(gw, capsys, (S1, S2, S3), ZONES[:1], light=True)
    vanish(files[2:])  # S2 and S3 vanish; S1 stays
    assert ingest(capsys, gw).code == 0
    rollup(gw, capsys)
    assert ingest(capsys, gw).code == 0
    rollup(gw, capsys)
    gone = snapshot(gw, capsys, (S1, S2, S3), ZONES)
    return {"live": live, "gone": gone}, dump(state)


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> TickGateway:
    gateway = TickGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    monkeypatch.setattr(gateway, "sleep", lambda seconds: None)
    return gateway


@pytest.mark.parametrize("seed", SEEDS)
def test_old_new_and_mixed_stores_give_equal_owners_counters_and_outputs(
    seed: int,
    gw: TickGateway,
    capsys: pytest.CaptureFixture[str],
    _private_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = _private_environment
    results: dict[str, Any] = {}
    for variant in ("new", "old", "mixed"):
        with monkeypatch.context() as m:
            m.setenv("TZ", "UTC")
            outputs, tables = run_variant(variant, seed, home, gw, capsys, m)
        results[variant] = (outputs, tables)
    new_out, new_tables = results["new"]
    assert new_tables["events"], "the scenario stored no events"
    assert any(len(row[0]) > 1 for row in new_tables["events"]), "no key has more than one copy"
    assert new_tables["nulls"][0] == new_tables["nulls"][1]  # every new row has no path
    assert results["old"][1]["nulls"][0] == 0
    mixed_nulls = results["mixed"][1]["nulls"]
    for variant in ("old", "mixed"):
        out, tables = results[variant]
        for stage in new_out:
            for name in new_out[stage]:
                assert out[stage][name] == new_out[stage][name], (variant, stage, name)
        for table in ("events", "files", "rollups"):
            if tables[table] != new_tables[table]:
                mine, theirs = tables[table], new_tables[table]
                if isinstance(mine, list):
                    only = [r for r in mine if r not in theirs][:3]
                    other = [r for r in theirs if r not in mine][:3]
                    raise AssertionError((variant, table, only, other))
            assert tables[table] == new_tables[table], (variant, table)
    assert 0 < mixed_nulls[0] < mixed_nulls[1]  # both writers took part


# --- a tie across files, whatever the read order and the writer ---------------------------------


@pytest.mark.parametrize("order", [("a", "b", "c"), ("c", "b", "a"), ("b", "c", "a")])
def test_a_three_way_tie_is_owned_by_the_smallest_path_in_any_read_order(
    tmp_path: Path, order: tuple[str, ...]
) -> None:
    env = make_env(tmp_path)
    try:
        for name in order:
            env.write(name, [message("m", 5, t=10), message("n", 7, t=11)])
            env.ingest(name, session=SESSION_A)
        rows = env.conn.execute(
            "SELECT f.path, count(*) FROM events e JOIN files f ON f.id = e.file_id "
            "WHERE e.counted = 1 GROUP BY f.path"
        ).fetchall()
        assert rows == [(bytes(env.path("a")), 2)]
        assert env.stored() == 6 and paths(env) == [None] * 6
    finally:
        env.close()


def test_a_cli_ingest_of_a_corpus_writes_no_path(
    gw: TickGateway, capsys: pytest.CaptureFixture[str], _private_environment: Path
) -> None:
    corpus = Corpus(_private_environment)
    corpus.write_main(S1, [message("a", 1, t=1)])
    assert ingest(capsys, gw).code == 0
    out = cli(gw, capsys, "usage", "--json", "--by", "day")
    assert out[0] == 0
    from .ingesthelp import scalar

    assert (
        scalar(_private_environment, "SELECT count(*) FROM events WHERE file_path IS NOT NULL") == 0
    )
    assert scalar(_private_environment, "SELECT count(*) FROM events") == 1
