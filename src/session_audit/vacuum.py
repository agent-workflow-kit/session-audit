"""``rollup --vacuum``: shrink ``state.db`` after a complete rollup pass (design, Rollup, Vacuum).

Deleting rows frees pages inside the file but never shrinks it. ``VACUUM`` copies the live data
into a new database and swaps it in, so it needs free disk about equal to the live data and holds
the write lock for the whole copy. It is therefore never run by ``ingest`` or ``prune``, only by
this explicit flag, and only when every check below passes (the first that fails is the reason):

1. ``incomplete``: the pass did not finish (decided by the caller),
2. ``retro_running``: a non-final retro or a ``sending`` publication has a live lease (its 30 s
   renewals would stall),
3. ``too_large``: the live data, ``(page_count - freelist_count) x page_size``, exceeds 1 GiB
   (SQLite's temporary copy is kept in memory),
4. ``no_space``: the state directory's file system has less than the live data plus 64 MiB free
   (``Gateway.disk_free``; the copy passes through the ``-wal`` until the checkpoint).

The caller holds the ingest lease. ``VACUUM`` runs in autocommit (it cannot run inside a
transaction), after the renewal thread is stopped and the lease renewed to its full expiry (the
thread could not write during ``VACUUM`` anyway, and nobody can take the lease over while the
write lock is held). A failure leaves the original database as it was (SQLite's guarantee); a
full disk or a busy store is the retryable ``store_unwritable`` error, and the caller's final
checkpoint truncates whatever the failed copy left in the ``-wal``.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from . import retro
from .lease import Lease, LeaseState, is_live
from .store import Store, is_storage_failure, storage_error

LIVE_MAX = 1 << 30  # live data above this is not vacuumed (``too_large``)
MARGIN = 64 << 20  # free disk required beyond the live data
REASONS = ("incomplete", "retro_running", "too_large", "no_space")


@dataclass
class VacuumState:
    """Set to ``ran`` the moment ``VACUUM`` succeeds, so a caller whose later step raises (a
    signal, the checkpoint) still knows the store was vacuumed."""

    ran: bool = False


@dataclass(frozen=True)
class VacuumResult:
    ran: bool
    reason: str | None
    bytes_before: int
    bytes_after: int

    def document(self) -> dict[str, object]:
        return {
            "ran": self.ran,
            "reason": self.reason,
            "bytes_before": self.bytes_before,
            "bytes_after": self.bytes_after,
        }


def _pragma(conn: sqlite3.Connection, name: str) -> int:
    value = conn.execute(f"PRAGMA {name}").fetchone()[0]
    return int(value)


def sizes(conn: sqlite3.Connection) -> tuple[int, int]:
    """``(allocated, live)`` bytes: ``page_count x page_size`` and the same without the free
    pages."""
    page_size = _pragma(conn, "page_size")
    pages = _pragma(conn, "page_count")
    free = _pragma(conn, "freelist_count")
    return pages * page_size, (pages - free) * page_size


def _retro_running(store: Store) -> bool:
    """A non-final retro or a ``sending`` publication holds a live lease (one liveness rule)."""
    marks = ",".join("?" for _ in retro.NON_FINAL)
    rows = store.conn.execute(
        "SELECT lease_pid, lease_start, lease_expires_at FROM retros "
        f"WHERE state IN ({marks}) AND typeof(lease_pid) = 'integer' "
        "AND typeof(lease_start) = 'text' AND typeof(lease_expires_at) = 'integer'",
        retro.NON_FINAL,
    ).fetchall()
    rows += store.conn.execute(
        "SELECT lease_pid, lease_start, lease_expires_at FROM retro_publications "
        "WHERE state = 'sending' AND typeof(lease_pid) = 'integer' "
        "AND typeof(lease_start) = 'text' AND typeof(lease_expires_at) = 'integer'"
    ).fetchall()
    return any(is_live(store.gateway, LeaseState(pid, start, exp)) for pid, start, exp in rows)


def skipped(store: Store, reason: str) -> VacuumResult:
    allocated, _ = sizes(store.conn)
    return VacuumResult(False, reason, allocated, allocated)


def vacuum(store: Store, lease: Lease, state: VacuumState | None = None) -> VacuumResult:
    """Run the checks and, when they pass, ``VACUUM`` (the pass was complete and ``lease`` is the
    held ingest lease). Raises ``CliError`` (``store_unwritable``, retryable) when ``VACUUM``
    fails for a busy store or a full disk. ``state.ran`` is set as soon as ``VACUUM`` succeeds."""
    conn = store.conn
    allocated, live = sizes(conn)
    if _retro_running(store):
        return VacuumResult(False, "retro_running", allocated, allocated)
    if live > LIVE_MAX:
        return VacuumResult(False, "too_large", allocated, allocated)
    try:
        free = store.gateway.disk_free(store.directory)
    except OSError:
        return VacuumResult(False, "no_space", allocated, allocated)  # unknown: do not risk it
    if free < live + MARGIN:
        return VacuumResult(False, "no_space", allocated, allocated)
    lease.close()  # the renewal thread cannot write during VACUUM; the lease is renewed below
    lease.raise_if_lost()
    if not lease.renew():
        lease.raise_if_lost()
    try:
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("VACUUM")
        if state is not None:
            state.ran = True
    except sqlite3.Error as exc:
        if is_storage_failure(exc):
            raise storage_error(exc) from None
        raise
    after, _ = sizes(conn)
    return VacuumResult(True, None, allocated, after)
