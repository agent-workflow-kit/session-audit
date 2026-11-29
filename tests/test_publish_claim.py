"""The claim, the lease and the final write of a publication (issue #42, step 3): one
``BEGIN IMMEDIATE`` transaction, compare-and-set resolution of dead rows, the unique partial index
as the second wall, ``send_started_at`` and the final state by compare-and-set on the lease."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from session_audit import lease as leases
from session_audit import publish
from session_audit.config import CommandTarget, FileTarget
from session_audit.errors import CliError
from session_audit.store import Store, open_store

from .storehelp import state_path
from .test_lease import ProcGateway

RETRO = "ra-k3v7q2xa"
SHA = "ab" * 32
NOW_DAY = "2026-01-01"
PAYLOAD = b'{"x":1}'


def basis(retro: str = RETRO, payload: bytes = PAYLOAD) -> publish.Basis:
    return publish.Basis(retro, "9f" * 32, "51" * 32, payload, SHA, ("summary", "findings"))


def refuse(decision: publish.Decision, retro_id: str) -> CliError:
    return CliError(
        "refused",
        "refused",
        details={"reason": decision.kind or "already_running", "retro_id": retro_id},
    )


def claim(store: Store, **over: Any) -> publish.Claimed:
    given: dict[str, Any] = {
        "rebuild": lambda conn: basis(),
        "refuse": refuse,
        "name": "team-chat",
        "target_type": "command",
        "target_hash": "cd" * 32,
        "actor": "human:me",
        "confirmed": "prompt",
        "again": False,
        "per_day": 10,
        "day": NOW_DAY,
        "resolutions": {},
        "ttl": 120.0,
        "renew_every": 30.0,
        "renew_until": store.gateway.monotonic() + 600,
    }
    given.update(over)
    return publish.claim(store, **given)


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return open_store(ProcGateway(100, "s100"), state_path(tmp_path))


def rows(store: Store) -> list[sqlite3.Row]:
    conn = sqlite3.connect(f"{store.directory}/state.db")
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM retro_publications ORDER BY rowid").fetchall()
    finally:
        conn.close()


def insert_dead(
    store: Store, id: str = "pb-aaaaaaaa", sent: int | None = None, **given: Any
) -> None:
    values: dict[str, Any] = {
        "id": id,
        "retro_id": RETRO,
        "retro_key": "9f" * 32,
        "digest_sha256": "51" * 32,
        "target": "team-chat",
        "target_type": "command",
        "state": "sending",
        "payload_sha256": SHA,
        "payload_bytes": 7,
        "payload_format": 1,
        "target_sha256": "cd" * 32,
        "include": '["summary","findings"]',
        "actor": "human:me",
        "confirmed": "prompt",
        "day": NOW_DAY,
        "lease_pid": 999,
        "lease_start": "gone",
        "lease_expires_at": 10**15,
        "send_started_at": sent,
        "created_at": 1_000,
    }
    values.update(given)
    with store.transaction() as conn:
        conn.execute(
            f"INSERT INTO retro_publications ({', '.join(values)}) "
            f"VALUES ({', '.join('?' for _ in values)})",
            tuple(values.values()),
        )


def resolution(store: Store, state: str, reason: str | None) -> dict[str, publish.Resolution]:
    pair = publish.pair_state(store.conn, RETRO, "team-chat", NOW_DAY)
    (row,) = publish.dead_rows(store.gateway, pair)
    return {row.id: publish.Resolution(row, state, reason)}


# --- the claim -----------------------------------------------------------------------------------


def test_a_claim_inserts_a_sending_row_with_a_lease_and_every_hash(store: Store) -> None:
    claimed = claim(store, again=False)
    (row,) = rows(store)
    assert row["id"] == claimed.id and claimed.id.startswith("pb-") and len(claimed.id) == 11
    assert row["state"] == "sending" and row["reason"] is None and row["ref"] is None
    assert (row["lease_pid"], row["lease_start"]) == (100, "s100")
    assert row["lease_expires_at"] > row["created_at"] and row["send_started_at"] is None
    assert row["retro_key"] == "9f" * 32 and row["digest_sha256"] == "51" * 32
    assert row["payload_sha256"] == SHA and row["payload_bytes"] == len(PAYLOAD)
    assert row["target_sha256"] == "cd" * 32 and row["include"] == '["summary","findings"]'
    assert (row["actor"], row["confirmed"], row["day"]) == ("human:me", "prompt", NOW_DAY)
    assert claimed.lease.holder.pid == 100 and claimed.resolved == ()


def test_the_unique_partial_index_refuses_a_second_sending_row(store: Store) -> None:
    claim(store)
    with pytest.raises(sqlite3.IntegrityError), store.transaction() as conn:
        conn.execute(
            "INSERT INTO retro_publications (id, retro_id, retro_key, digest_sha256, target, "
            "target_type, state, payload_sha256, payload_bytes, payload_format, target_sha256, "
            "include, actor, confirmed, day, created_at) VALUES ('pb-bbbbbbbb', ?, ?, ?, "
            "'team-chat', 'command', 'sending', ?, 1, 1, ?, '[]', 'human:me', 'prompt', ?, 1)",
            (RETRO, "9f" * 32, "51" * 32, SHA, SHA, NOW_DAY),
        )


def test_a_live_row_refuses_the_second_claim_with_nothing_stored(store: Store) -> None:
    claim(store)
    other_gateway = ProcGateway(200, "s200")
    other_gateway.clock = store.gateway.clock  # type: ignore[attr-defined]
    other_gateway.running = store.gateway.running  # type: ignore[attr-defined]
    other_gateway.running[200] = "s200"
    other = open_store(other_gateway, store.directory)
    with pytest.raises(CliError) as caught:
        claim(other)
    assert caught.value.details["reason"] == "already_running" and len(rows(store)) == 1


def test_two_claims_at_once_send_for_exactly_one(tmp_path: Path) -> None:
    for round_ in range(8):
        directory = state_path(tmp_path / f"r{round_}")
        first_gateway = ProcGateway(100, "s100")
        open_store(first_gateway, directory).close()  # migrated once, before the race
        results: list[object] = []
        barrier = threading.Barrier(4)

        def work(
            me: int,
            first_gateway: ProcGateway = first_gateway,
            directory: str = directory,
            barrier: threading.Barrier = barrier,
            results: list[object] = results,
        ) -> None:
            gateway = ProcGateway(me, f"s{me}")
            gateway.clock = first_gateway.clock  # type: ignore[attr-defined]
            gateway.running = first_gateway.running  # type: ignore[attr-defined]
            gateway.running[me] = f"s{me}"
            own = open_store(gateway, directory)  # a connection belongs to its thread
            barrier.wait()
            try:
                results.append(claim(own))
            except CliError as exc:
                results.append(exc)
            finally:
                own.close()

        threads = [threading.Thread(target=work, args=(me,)) for me in (201, 202, 203, 204)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        won = [r for r in results if isinstance(r, publish.Claimed)]
        lost = [r for r in results if isinstance(r, CliError)]
        assert len(won) == 1 and len(lost) == 3, results
        assert {e.details["reason"] for e in lost} == {"already_running"}
        check = open_store(first_gateway, directory)
        assert len(rows(check)) == 1
        check.close()


def test_the_rebuild_error_leaves_nothing_stored(store: Store) -> None:
    def broken(conn: sqlite3.Connection) -> publish.Basis:
        raise CliError("not_found", "gone", details={"id": RETRO})

    with pytest.raises(CliError):
        claim(store, rebuild=broken)
    assert rows(store) == []


def test_a_pair_published_meanwhile_commits_the_resolutions_and_claims_nothing(
    store: Store,
) -> None:
    insert_dead(store, "pb-aaaaaaaa", sent=None)
    resolved = resolution(store, "canceled", "runner_lost")
    insert_dead(
        store, "pb-bbbbbbbb", state="published", lease_pid=None, lease_start=None,
        lease_expires_at=None, send_started_at=5, created_at=2_000,
    )  # fmt: skip
    with pytest.raises(publish.AlreadyPublished) as done:
        claim(store, resolutions=resolved)
    assert done.value.row.id == "pb-bbbbbbbb"
    assert [r["state"] for r in rows(store)] == ["canceled", "published"]  # resolved, no claim
    assert [r.row.id for r in done.value.resolved] == ["pb-aaaaaaaa"]


def test_the_claim_waits_at_most_the_busy_budget_for_the_write_lock(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(publish, "CLAIM_BUSY_MS", 200)
    holder = sqlite3.connect(f"{store.directory}/state.db", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    started = time.monotonic()
    try:
        with pytest.raises(CliError) as caught:
            claim(store)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert time.monotonic() - started < 5
    assert (
        caught.value.details["reason"] == "store_unwritable" and caught.value.details["retryable"]
    )
    assert rows(store) == []
    # the long busy timeout of the store is restored afterwards
    assert store.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000


# --- dead rows -----------------------------------------------------------------------------------


def test_a_dead_row_without_a_resolution_is_already_running_and_untouched(store: Store) -> None:
    insert_dead(store)
    with pytest.raises(CliError) as caught:
        claim(store)
    assert caught.value.details["reason"] == "already_running"
    assert rows(store)[0]["state"] == "sending"


@pytest.mark.parametrize(
    ("sent", "state", "reason"),
    [
        (None, "canceled", "runner_lost"),
        (5, "unknown", "runner_lost"),
        (5, "failed", "runner_lost"),
    ],
)
def test_a_dead_row_is_moved_by_compare_and_set_to_the_decided_state(
    store: Store, sent: int | None, state: str, reason: str
) -> None:
    insert_dead(store, sent=sent)
    claimed = claim(store, again=True, resolutions=resolution(store, state, reason))
    old, new = rows(store)
    assert (old["state"], old["reason"]) == (state, reason)
    assert old["lease_pid"] is None and old["finished_at"] is not None
    assert old["send_started_at"] == sent
    assert new["state"] == "sending" and new["id"] == claimed.id
    assert [r.row.id for r in claimed.resolved] == ["pb-aaaaaaaa"]


def test_a_row_that_changed_since_it_was_inspected_is_already_running(store: Store) -> None:
    insert_dead(store, sent=None)
    stale = resolution(store, "canceled", "runner_lost")
    with store.transaction() as conn:  # another process took the lease over meanwhile
        conn.execute("UPDATE retro_publications SET lease_pid = 7, lease_start = 'new'")
    with pytest.raises(CliError) as caught:
        claim(store, resolutions=stale)
    assert caught.value.details["reason"] == "already_running"
    assert rows(store)[0]["lease_pid"] == 7 and len(rows(store)) == 1


def test_a_published_dead_file_row_makes_the_pair_already_published_and_is_persisted(
    store: Store,
) -> None:
    insert_dead(store, sent=5, target_type="file")
    with pytest.raises(publish.AlreadyPublished) as done:
        claim(store, target_type="file", resolutions=resolution(store, "published", None))
    (only,) = rows(store)  # no new row; the dead one is final
    assert (only["state"], only["reason"], only["lease_pid"]) == ("published", None, None)
    assert only["finished_at"] is not None
    assert [r.row.id for r in done.value.resolved] == ["pb-aaaaaaaa"]


def test_an_unknown_resolution_blocks_the_claim_and_is_persisted(store: Store) -> None:
    insert_dead(store, sent=5)
    with pytest.raises(publish.ClaimRefused) as caught:
        claim(store, resolutions=resolution(store, "unknown", "runner_lost"))
    assert caught.value.error.details["reason"] == "previous_unknown"
    (only,) = rows(store)
    assert (only["state"], only["reason"]) == ("unknown", "runner_lost")
    assert [r.row.id for r in caught.value.resolved] == ["pb-aaaaaaaa"]


def test_the_daily_limit_still_persists_the_resolution_of_a_dead_row(store: Store) -> None:
    insert_dead(store, sent=None)
    insert_dead(
        store, "pb-cccccccc", state="published", retro_id="ra-bbbbbbbb", lease_pid=None,
        lease_start=None, lease_expires_at=None, send_started_at=5, created_at=2_000,
    )  # fmt: skip
    with pytest.raises(publish.ClaimRefused) as caught:
        claim(store, per_day=1, resolutions=resolution(store, "canceled", "runner_lost"))
    assert caught.value.error.details["reason"] == "publish_limit"
    assert [r["state"] for r in rows(store)] == ["canceled", "published"]


def test_resolutions_are_persisted_without_a_claim(store: Store) -> None:
    insert_dead(store, sent=5)
    done = publish.persist_resolutions(
        store, retro_id=RETRO, name="team-chat", day=NOW_DAY,
        resolutions=resolution(store, "unknown", "runner_lost"),
    )  # fmt: skip
    assert [r.row.id for r in done] == ["pb-aaaaaaaa"]
    (only,) = rows(store)
    assert (only["state"], only["reason"]) == ("unknown", "runner_lost")


def test_persisting_a_row_that_changed_meanwhile_is_already_running_and_stores_nothing(
    store: Store,
) -> None:
    insert_dead(store, sent=5)
    stale = resolution(store, "unknown", "runner_lost")
    with store.transaction() as conn:
        conn.execute("UPDATE retro_publications SET lease_pid = 7, lease_start = 'new'")
    with pytest.raises(CliError) as caught:
        publish.persist_resolutions(
            store, retro_id=RETRO, name="team-chat", day=NOW_DAY, resolutions=stale
        )
    assert caught.value.details["reason"] == "already_running"
    assert rows(store)[0]["state"] == "sending"


def test_the_daily_limit_is_checked_inside_the_claim(store: Store) -> None:
    insert_dead(
        store, "pb-cccccccc", state="published", retro_id="ra-bbbbbbbb", lease_pid=None,
        lease_start=None, lease_expires_at=None, send_started_at=5,
    )  # fmt: skip
    with pytest.raises(publish.ClaimRefused) as caught:
        claim(store, per_day=1)
    assert caught.value.error.details["reason"] == "publish_limit"
    assert len(rows(store)) == 1


def test_a_canceled_row_that_never_sent_does_not_count_against_the_limit(store: Store) -> None:
    insert_dead(
        store, "pb-cccccccc", state="canceled", reason="hook_vetoed", retro_id="ra-bbbbbbbb",
        lease_pid=None, lease_start=None, lease_expires_at=None, send_started_at=None,
    )  # fmt: skip
    assert claim(store, per_day=1).id.startswith("pb-")


# --- start_send, renew_for_send, finish ----------------------------------------------------------


def test_send_started_at_is_set_once_by_the_holder(store: Store) -> None:
    claimed = claim(store)
    assert publish.start_send(claimed.lease) is True
    assert rows(store)[0]["send_started_at"] is not None
    assert publish.start_send(claimed.lease) is False  # never twice


def test_a_stolen_lease_cannot_start_the_send_or_finish(store: Store) -> None:
    claimed = claim(store)
    with store.transaction() as conn:
        conn.execute("UPDATE retro_publications SET lease_pid = 7, lease_start = 'new'")
    assert publish.start_send(claimed.lease) is False
    assert publish.finish(claimed.lease, "published", None, None) is False
    (row,) = rows(store)
    assert row["state"] == "sending" and row["send_started_at"] is None


def test_renew_for_send_needs_the_lease_and_enough_of_it(store: Store) -> None:
    claimed = claim(store, ttl=120)
    assert publish.renew_for_send(claimed.lease, 60) is True
    assert publish.renew_for_send(claimed.lease, 1000) is False  # less than needed is left
    with store.transaction() as conn:
        conn.execute("UPDATE retro_publications SET lease_pid = 7")
    assert publish.renew_for_send(claimed.lease, 1) is False


@pytest.mark.parametrize(
    ("state", "reason", "ref"),
    [("published", None, "https://x/y"), ("failed", "not_sent", None),
     ("unknown", "command_timeout", None), ("canceled", "audit_failed", None)],
)  # fmt: skip
def test_finish_writes_the_final_state_once_and_clears_the_lease(
    store: Store, state: str, reason: str | None, ref: str | None
) -> None:
    claimed = claim(store)
    assert publish.finish(claimed.lease, state, reason, ref) is True
    (row,) = rows(store)
    assert (row["state"], row["reason"], row["ref"]) == (state, reason, ref)
    assert row["lease_pid"] is None and row["finished_at"] is not None
    assert publish.finish(claimed.lease, "failed", "not_sent", None) is False
    assert rows(store)[0]["state"] == state


def test_finish_refuses_a_state_that_is_not_final(store: Store) -> None:
    claimed = claim(store)
    with pytest.raises(ValueError):
        publish.finish(claimed.lease, "sending", None, None)


def test_a_canceled_row_never_carries_send_started_at(store: Store) -> None:
    claimed = claim(store)
    publish.finish(claimed.lease, "canceled", "target_unsafe", None)
    assert rows(store)[0]["send_started_at"] is None
    assert publish.start_send(claimed.lease) is False  # a final row cannot start a send


def test_the_renewal_thread_stops_at_its_bound(store: Store) -> None:
    claimed = claim(store, ttl=4.0, renew_every=0.2, renew_until=store.gateway.monotonic() + 0.6)
    with claimed.lease:
        deadline = time.monotonic() + 10
        while claimed.lease.renewing and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not claimed.lease.renewing


def test_the_lease_target_only_touches_a_sending_row(store: Store) -> None:
    claimed = claim(store)
    publish.finish(claimed.lease, "published", None, None)
    target = leases.PublicationTarget(claimed.id)
    with store.transaction() as conn:
        assert target.read(conn) is None
        assert target.renew(conn, claimed.lease.holder, 5) is False
        assert target.holds(conn, claimed.lease.holder) is False


# --- ids and target hash -------------------------------------------------------------------------


def test_new_ids_follow_the_grammar() -> None:
    gateway = ProcGateway()
    seen = {publish.new_id(gateway) for _ in range(50)}
    assert len(seen) == 50
    for value in seen:
        assert publish.is_publication_id(value) if hasattr(publish, "is_publication_id") else True
        assert len(value) == 11 and value.startswith("pb-")


def command(argv: tuple[str, ...], **over: Any) -> CommandTarget:
    return CommandTarget.model_validate({"type": "command", "argv": list(argv), **over})


def test_the_target_hash_covers_argv0_and_the_argument_count_but_not_the_arguments() -> None:
    one = publish.target_sha256(command(("/usr/bin/true", "https://hooks.example/SECRET")))
    two = publish.target_sha256(command(("/usr/bin/true", "https://hooks.example/OTHER")))
    assert one == two and len(one) == 64
    assert one != publish.target_sha256(command(("/usr/bin/true",)))
    assert one != publish.target_sha256(command(("/usr/bin/false", "x")))
    assert one != publish.target_sha256(command(("/usr/bin/true", "x"), timeout="31s"))
    assert one != publish.target_sha256(command(("/usr/bin/true", "x"), include=["summary"]))
    assert one != publish.target_sha256(command(("/usr/bin/true", "x"), max_bytes="1KB"))
    assert one != publish.target_sha256(command(("/usr/bin/true", "x"), env_allowlist=["PATH"]))


def test_the_file_target_hash_covers_the_directory() -> None:
    a = publish.target_sha256(FileTarget.model_validate({"type": "file", "directory": "/a/b"}))
    b = publish.target_sha256(FileTarget.model_validate({"type": "file", "directory": "/a/c"}))
    assert a != b
