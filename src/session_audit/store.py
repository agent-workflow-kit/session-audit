"""The store: ``state.db`` (SQLite, WAL) and the files beside it, opened safely and migrated.

What opening guarantees (interface.md, Files and Upgrades; design.md, Store):

* The state directory is ``$XDG_STATE_HOME/session-audit`` (``~/.local/state`` when the variable
  is unset, empty or not absolute). Missing directories are created with mode 0700, exactly,
  whatever the umask. An existing state directory, ``state.db``, ``state.db-wal`` and
  ``state.db-shm`` and ``state.db-journal`` must be real (no symlink, no FIFO), owned by this
  user, with exactly mode 0700 (directory) or 0600 (files; no group or other bit, no setuid,
  setgid or sticky bit) and a single link; anything else is refused as ``store_unwritable`` and
  nothing is changed, repaired or deleted. ``state.db`` is created 0600 before SQLite sees it.
* Every connection waits up to 30 s for a lock (``busy_timeout``; the switch to WAL mode, which
  SQLite refuses at once while another process holds the file, is retried inside the same
  budget), runs in WAL mode and has ``secure_delete`` on (a per-connection setting: every
  connection that writes must set it, and only ``Store.conn`` writes). ``checkpoint()`` is what
  ``retro delete`` and ``prune`` end with.
* Migrations (``migrations/``) are applied in number order, each in one ``BEGIN IMMEDIATE``
  transaction that also records it in the ``schema_migrations`` ledger, so a failure (disk full,
  a crash) leaves the store as it was and a concurrent opener applies each exactly once. A store
  whose ledger holds a number this code does not know is newer: ``open_store`` refuses it with
  ``store_newer`` (exit 20) and never touches it.
* ``inspect_store`` is the read-only view for ``validate``: it creates nothing, applies nothing
  and reports ``missing``, ``ok``, ``pending`` or ``newer``.
* Every read-only open (``inspect_store``, ``open_read_only``, ``read_consistent``) follows one
  rule, ``_open_view``: ``mode=ro`` when a log is in use (SQLite reads through the log, so it sees
  the committed state and is consistent whatever a writer does) and ``mode=ro&immutable=1`` when
  none is (so a read creates no ``-wal`` or ``-shm``), guarded: the files are compared after the
  read and a change makes the read start again. A read never writes ``state.db`` or the ``-wal``,
  never checkpoints, migrates or creates a file; SQLite may rebuild the wal-index inside an
  existing ``-shm``.

Every failure that is about the store being unusable (permissions, ownership, corruption, a lock
held too long, a full or read-only disk) is a ``CliError`` ``failed`` with reason
``store_unwritable``; the message is fixed and the hint names the cause without a path or any
database text.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import stat as statmod
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

from . import errors
from .gateway import Gateway
from .log import LogWriter
from .migrations import MIGRATIONS, Migration, validate_registry

PROGRAM_DIR = "session-audit"
DB_NAME = "state.db"
DIR_MODE = 0o700
FILE_MODE = 0o600
BUSY_TIMEOUT_MS = 30_000
LEDGER = "schema_migrations"
_SIDE_FILES = ("-wal", "-shm", "-journal")
RETRY_SECONDS = 0.02
READ_ATTEMPTS = 3
# An immutable view trusts a stamp only when ``state.db`` was last changed more than this long ago,
# so a later write gets a different timestamp even on a file system with a coarse clock tick.
STAMP_MARGIN_SECONDS = 0.05
_STAMP_LOOKS = 4
_LOG_LOOKS = 5
_LOG_LOOK_SECONDS = 0.05

__all__ = [
    "BUSY_TIMEOUT_MS",
    "DB_NAME",
    "READ_ATTEMPTS",
    "RETRY_SECONDS",
    "STAMP_MARGIN_SECONDS",
    "ReadConnection",
    "StaleRead",
    "Store",
    "StoreStatus",
    "check_read",
    "disturbed",
    "inspect_store",
    "open_memory_copy",
    "open_read_only",
    "open_store",
    "read_consistent",
    "stale_read",
    "state_dir",
    "wal_without_shm",
]


def state_dir(env: Mapping[str, str], home: str) -> str:
    """``$XDG_STATE_HOME/session-audit`` when the variable is an absolute path, else
    ``<home>/.local/state/session-audit``."""
    xdg = env.get("XDG_STATE_HOME", "")
    base = xdg if xdg.startswith("/") and "\x00" not in xdg else f"{home}/.local/state"
    return os.path.normpath(f"{base}/{PROGRAM_DIR}")


# --- errors ---------------------------------------------------------------------------------


def unwritable(hint: str, *, retryable: bool = False) -> errors.CliError:
    return errors.CliError(
        "failed",
        "the state directory or state.db cannot be created or written",
        details={"reason": "store_unwritable", "retryable": retryable},
        hint=hint,
    )


def store_newer() -> errors.CliError:
    return errors.CliError(
        "refused",
        "state.db was written by a newer version of session-audit",
        details={"reason": "store_newer"},
        hint="Upgrade session-audit; the store is not changed (only validate can read it).",
    )


def storage_error(exc: BaseException) -> errors.CliError:
    """The error for an ``OSError`` or ``sqlite3.Error`` met while using the store. Only the cause
    class is reported, never the text of the exception (it may hold a path)."""
    if isinstance(exc, sqlite3.Error):
        text = str(exc).lower()
        if "locked" in text or "busy" in text:
            return unwritable("another process holds state.db; try again", retryable=True)
        if "full" in text:
            return unwritable("the disk is full")
        if "readonly" in text or "read-only" in text:
            return unwritable("state.db or its directory is read-only")
        if "not a database" in text or "malformed" in text or "corrupt" in text:
            return unwritable(
                "state.db is corrupt; move it aside to start a new store (history is lost)"
            )
        if "disk i/o" in text:
            return unwritable("state.db cannot be read or written (disk I/O error)")
        return unwritable("state.db cannot be opened or written")
    if isinstance(exc, OSError):
        if exc.errno in (28, 122):  # ENOSPC, EDQUOT
            return unwritable("the disk is full")
        if exc.errno == 30:  # EROFS
            return unwritable("the state directory is on a read-only file system")
        if exc.errno == 40:  # ELOOP: a final symlink
            return unwritable("a state file is a symlink")
        if exc.errno in (1, 13):  # EPERM, EACCES
            return unwritable("state.db is not writable")
        return unwritable("the state directory or state.db cannot be created or written")
    raise exc


# Primary result codes that mean the store (not the statement) is the problem: busy, locked,
# read-only, I/O error, corrupt, full, cannot open, not a database.
_STORAGE_CODES = frozenset({5, 6, 8, 10, 11, 13, 14, 26})
_STORAGE_WORDS = (
    "locked",
    "busy",
    "full",
    "readonly",
    "read-only",
    "disk i/o",
    "unable to open",
    "not a database",
    "malformed",
    "corrupt",
)


def is_storage_failure(exc: BaseException) -> bool:
    """True for the sqlite errors that mean the store is unusable (a lock held too long, a full,
    read-only, unreadable or corrupt database). A bad statement (no such table or column, a syntax
    error, a constraint) is a bug in the caller and is not one."""
    if not isinstance(exc, sqlite3.Error):
        return False
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        return code & 0xFF in _STORAGE_CODES
    text = str(exc).lower()
    return any(word in text for word in _STORAGE_WORDS)


def _is_busy(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        return code & 0xFF in (5, 6)
    text = str(exc).lower()
    return "locked" in text or "busy" in text


def _retry_busy[T](gateway: Gateway, budget_ms: int, action: Callable[[int], T]) -> T:
    """Run ``action``, repeating it while SQLite reports busy or locked, until ``budget_ms`` has
    passed. ``action`` gets the milliseconds of budget left, which it uses as the busy timeout of
    that attempt, so the total never exceeds the budget. Some statements (the switch to WAL mode
    among them) fail at once instead of waiting for ``busy_timeout``. ``action`` must be safe to
    repeat."""
    deadline = gateway.monotonic() + budget_ms / 1000
    while True:
        remaining_ms = max(1, int((deadline - gateway.monotonic()) * 1000))
        try:
            return action(remaining_ms)
        except sqlite3.Error as exc:
            if not _is_busy(exc) or gateway.monotonic() >= deadline:
                raise
        gateway.sleep(RETRY_SECONDS)


# --- the directory and the files ------------------------------------------------------------


def _check_dir(info: os.stat_result, uid: int) -> None:
    if statmod.S_ISLNK(info.st_mode):
        raise unwritable("the state directory is a symlink; it is not followed")
    if not statmod.S_ISDIR(info.st_mode):
        raise unwritable("the state directory path is not a directory")
    if info.st_uid != uid:
        raise unwritable("the state directory is not owned by this user")
    if info.st_mode & 0o7777 != DIR_MODE:
        raise unwritable("the state directory must have mode 0700; fix it with chmod 700")


def _check_file(info: os.stat_result, uid: int, name: str) -> None:
    if not statmod.S_ISREG(info.st_mode):
        raise unwritable(f"{name} is not a regular file")
    if info.st_uid != uid:
        raise unwritable(f"{name} is not owned by this user")
    if info.st_mode & 0o7777 != FILE_MODE:
        raise unwritable(f"{name} must have mode 0600; fix it with chmod 600")
    if info.st_nlink != 1:
        raise unwritable(f"{name} has more than one hard link")


def _prepare_directory(gateway: Gateway, directory: str, *, create: bool) -> bool:
    """Check the state directory; create it (and missing parents, 0700) when ``create``.
    Returns False when it does not exist and ``create`` is false."""
    try:
        info = gateway.lstat(directory)
    except FileNotFoundError:
        if not create:
            return False
        missing: list[str] = []
        probe = directory
        while True:
            try:
                gateway.lstat(probe)
                break
            except FileNotFoundError:
                missing.append(probe)
                parent = os.path.dirname(probe)
                if parent == probe:
                    break
                probe = parent
        for path in reversed(missing):
            try:
                gateway.mkdir(path, DIR_MODE)
            except FileExistsError:
                pass  # created meanwhile by another process; checked below
        info = gateway.lstat(directory)
    _check_dir(info, gateway.uid())
    return True


def _check_side_files(gateway: Gateway, db_path: str) -> None:
    for suffix in _SIDE_FILES:
        try:
            info = gateway.lstat(db_path + suffix)
        except FileNotFoundError:
            continue
        if info.st_nlink == 0:
            continue  # unlinked by another connection's close while we looked: same as missing
        _check_file(info, gateway.uid(), DB_NAME + suffix)


def _check_db_file(
    gateway: Gateway, db_path: str, *, create: bool, read_only: bool = False
) -> bool:
    """Check ``state.db`` by ``lstat`` (regular, owner, mode, one link; a symlink is not regular);
    create it 0600 when ``create`` and missing. False when it is missing and not created. A caller
    that opens it for writing also needs ``access(W_OK)``; a read-only one (``inspect_store``) does
    not, so a file or file system it cannot write is still checked.

    Never open and close a descriptor on an existing ``state.db``: POSIX advisory locks belong to
    the process and the inode, so closing any descriptor drops the SQLite locks of every other
    connection of this process, and another process could then checkpoint and unlink the ``-wal``
    and ``-shm`` files under a live writer. The only open is the creation of a file that did not
    exist a moment ago (no connection of this process can hold it)."""
    uid = gateway.uid()
    try:
        info = gateway.lstat(db_path)
    except FileNotFoundError:
        if not create:
            return False
        try:
            gateway.open_private(db_path, create=True, exclusive=True).close()
        except FileExistsError:
            pass  # another thread or process created it first: never open (and close) it here
        except PermissionError:
            raise unwritable("state.db is not writable") from None
        info = gateway.lstat(db_path)
    if not read_only and statmod.S_ISREG(info.st_mode) and not gateway.writable(db_path):
        raise unwritable("state.db is not writable")
    _check_file(info, uid, DB_NAME)
    return True


# --- the ledger and the migrations ----------------------------------------------------------


def _tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {r[0] for r in rows if not r[0].startswith("sqlite_")}


def has_rollups(conn: sqlite3.Connection) -> bool:
    """Whether the store has migration 4500's ``rollups`` table. A read-only command never applies
    a pending migration, so every query that has a rollup twin asks this first and uses the
    events-only SQL when it is false (a store read before its migration has no rolled-up data)."""
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'rollups'"
        ).fetchone()
        is not None
    )


def _read_ledger(conn: sqlite3.Connection) -> set[int] | None:
    """The applied numbers; None for a database with no ledger yet. A database that holds tables
    but no ledger is not a session-audit store."""
    tables = _tables(conn)
    if LEDGER not in tables:
        if tables:
            raise unwritable("state.db is not a session-audit store")
        return None
    numbers: set[int] = set()
    for (number,) in conn.execute(f"SELECT number FROM {LEDGER}"):
        if type(number) is not int:  # a malformed ledger: not ours (the value is not echoed)
            raise unwritable("state.db is not a session-audit store (its ledger is malformed)")
        numbers.add(number)
    return numbers


@dataclass(frozen=True)
class StoreStatus:
    """What ``inspect_store`` found. ``version`` is the highest applied number (0 when none)."""

    state: Literal["missing", "ok", "pending", "newer"]
    version: int = 0
    latest: int = 0
    pending: tuple[int, ...] = ()


def _classify(
    applied: set[int] | None, migrations: Sequence[Migration]
) -> tuple[set[int], list[Migration], bool]:
    known = {m.number for m in migrations}
    done = applied or set()
    pending = [m for m in sorted(migrations, key=lambda m: m.number) if m.number not in done]
    return done, pending, bool(done - known)


def _apply(
    conn: sqlite3.Connection, migration: Migration, migrations: Sequence[Migration], now_ms: int
) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            f"CREATE TABLE IF NOT EXISTS {LEDGER} (number INTEGER PRIMARY KEY, "
            "name TEXT NOT NULL CHECK (length(name) <= 64), applied_at INTEGER NOT NULL)"
        )
        done, _, newer = _classify(_read_ledger(conn), migrations)
        if newer:
            raise store_newer()
        if migration.number not in done:  # a concurrent opener may have applied it
            for statement in migration.statements:
                conn.execute(statement)
            conn.execute(
                f"INSERT INTO {LEDGER} (number, name, applied_at) VALUES (?, ?, ?)",
                (migration.number, migration.name, now_ms),
            )
            if "meta" in _tables(conn):  # every real store has it (migration 800)
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
                    "ON CONFLICT (key) DO UPDATE SET value = max(value, excluded.value)",
                    (migration.number,),
                )
        conn.execute("COMMIT")
    except BaseException:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
        raise


def _epoch_ms(gateway: Gateway) -> int:
    return int(gateway.now().timestamp() * 1000)


# --- the store ------------------------------------------------------------------------------


class Store:
    """An open store. ``conn`` autocommits (``isolation_level`` None): a writer uses
    ``transaction()``. One ``Store`` is for one thread."""

    def __init__(
        self,
        gateway: Gateway,
        directory: str,
        conn: sqlite3.Connection,
        version: int,
        migrations: Sequence[Migration] = MIGRATIONS,
    ) -> None:
        self.gateway = gateway
        self.directory = directory
        self.conn = conn
        self.version = version
        self.migrations = migrations
        self.log = LogWriter(gateway, directory)

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """One write transaction (``BEGIN IMMEDIATE``): commit on success, roll back on any
        exception. A storage failure (lock held too long, disk full, ...) is raised as the
        ``store_unwritable`` error."""
        try:
            self.conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            if is_storage_failure(exc):
                raise storage_error(exc) from None
            raise
        try:
            yield self.conn
            self.conn.execute("COMMIT")
        except BaseException as exc:
            with contextlib.suppress(sqlite3.Error):
                self.conn.execute("ROLLBACK")
            if isinstance(exc, sqlite3.Error) and is_storage_failure(exc):
                raise storage_error(exc) from None
            raise

    def checkpoint(self) -> None:
        """``PRAGMA wal_checkpoint(TRUNCATE)``: what ``retro delete`` and ``prune`` end with, so
        deleted rows do not stay readable in the write-ahead log or the database file. A checkpoint
        that cannot finish because a reader holds the log (the ``busy`` column of the result) leaves
        the deleted bytes on disk, so it is a retryable ``store_unwritable`` error."""
        try:
            row = self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        except sqlite3.Error as exc:
            if is_storage_failure(exc):
                raise storage_error(exc) from None
            raise
        if row is None or row[0]:
            raise unwritable(
                "another connection is reading state.db, so deleted data is not yet removed "
                "from disk; try again",
                retryable=True,
            )

    def reopen(self) -> Store:
        """A second ``Store`` on the same directory with its own connection, for another thread
        (a ``Store`` is for one thread; the lease renewal thread writes through its own)."""
        return open_store(self.gateway, self.directory, migrations=self.migrations)

    def close(self) -> None:
        with contextlib.suppress(sqlite3.Error):
            self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def open_store(
    gateway: Gateway,
    directory: str,
    *,
    migrations: Sequence[Migration] = MIGRATIONS,
    busy_timeout_ms: int = BUSY_TIMEOUT_MS,
) -> Store:
    """Create the state directory and ``state.db`` if needed, check them, open the database and
    apply the pending migrations. Raises ``CliError`` (``store_unwritable`` or ``store_newer``);
    a registry that is not unique and ascending is a programming error (``ValueError``)."""
    validate_registry(migrations)
    try:
        with gateway.umask(0o077):
            _prepare_directory(gateway, directory, create=True)
            db_path = f"{directory}/{DB_NAME}"
            _check_db_file(gateway, db_path, create=True)
            _check_side_files(gateway, db_path)
            conn = sqlite3.connect(db_path, timeout=busy_timeout_ms / 1000, isolation_level=None)
            try:
                version = _retry_busy(
                    gateway,
                    busy_timeout_ms,
                    lambda left: _open_connection(gateway, conn, db_path, migrations, left),
                )
                conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")  # full budget again
            except BaseException:
                conn.close()
                raise
    except (OSError, sqlite3.Error) as exc:
        raise storage_error(exc) from None
    return Store(gateway, directory, conn, version, migrations)


def _open_connection(
    gateway: Gateway,
    conn: sqlite3.Connection,
    db_path: str,
    migrations: Sequence[Migration],
    busy_ms: int,
) -> int:
    conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
    # A database that is already WAL is left alone (setting the mode is a write, and a newer
    # store must not be touched before it is refused).
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    done, pending, newer = _classify(_read_ledger(conn), migrations)
    if newer:
        raise store_newer()
    if str(mode).lower() != "wal":
        if str(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower() != "wal":
            raise unwritable("this file system does not support WAL mode")
    conn.execute("PRAGMA secure_delete=ON")
    conn.execute("PRAGMA trusted_schema=OFF")
    _check_side_files(gateway, db_path)
    for migration in pending:
        _apply(conn, migration, migrations, _epoch_ms(gateway))
        done = done | {migration.number}
    return max(done, default=0)


# --- read-only views --------------------------------------------------------------------------


class StaleRead(Exception):
    """An ``immutable`` view may have read a ``state.db`` that a writer changed meanwhile."""


class ReadConnection(sqlite3.Connection):
    """A read-only connection. ``guard`` is set on a view opened ``immutable`` (no ``-wal`` file
    at the time): it returns False once the files changed since the open, which means pages read
    since may be from two states of the database."""

    guard: Callable[[], bool] | None = None

    def check(self) -> None:
        """Raise ``StaleRead`` when the data read so far may be torn (a no-op for a view that
        follows the log, which SQLite keeps consistent itself)."""
        if self.guard is not None and not self.guard():
            raise StaleRead


def disturbed(conn: sqlite3.Connection | None) -> bool:
    """True when a read error of ``conn`` came with a change to the files under an ``immutable``
    view: the error is then a torn read (retryable), not a corrupt store."""
    return isinstance(conn, ReadConnection) and conn.guard is not None and not conn.guard()


def check_read(conn: sqlite3.Connection | None) -> None:
    """``ReadConnection.check`` for any connection (a private in-memory one needs none)."""
    if isinstance(conn, ReadConnection):
        conn.check()


def _file_stamp(gateway: Gateway, db_path: str) -> tuple[object, ...]:
    """What a writer cannot change without it showing: the identity, size and times of
    ``state.db``, whether the ``-wal`` exists and holds data, and whether the ``-shm`` exists.

    The three ``lstat`` calls are not atomic: a writer that appears between them can be missed by
    this stamp alone. The guard (the same stamp compared after the read) covers that case: the
    stamp then differs and the read starts again."""
    parts: list[object] = []
    for suffix in ("", "-wal", "-shm"):
        try:
            info = gateway.lstat(db_path + suffix)
        except FileNotFoundError:
            parts.append(None)
            continue
        if suffix == "":
            parts.append((info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        elif suffix == "-wal":
            parts.append(info.st_size > 0)
        else:
            parts.append(True)
    return tuple(parts)


def _log_in_use(stamp: tuple[object, ...]) -> bool:
    """A ``-wal`` file that holds data, or an empty one a writer holds open (its ``-shm`` exists).
    An empty ``-wal`` with no ``-shm`` is what an earlier read-only open left behind: no log."""
    wal, shm = stamp[1], stamp[2]
    return wal is True or (wal is False and shm is True)


def _is_recent(gateway: Gateway, stamp: tuple[object, ...]) -> bool:
    """True when ``state.db``'s ctime is less than ``STAMP_MARGIN_SECONDS`` before now. Only the
    ctime counts: a program cannot set it, while it can set the mtime to any value. A ctime in the
    future (the clock was stepped back) is recent too; the wait stays bounded by the caller."""
    main = stamp[0]
    if not isinstance(main, tuple):
        return False
    now_ns = int(gateway.now().timestamp() * 1_000_000_000)
    return now_ns - main[3] < int(STAMP_MARGIN_SECONDS * 1_000_000_000)


def _settled_stamp(gateway: Gateway, db_path: str) -> tuple[object, ...]:
    """One stamp of the files, the one both the choice of view and the guard use. A view that will
    be immutable waits until ``state.db`` is older than the margin (the racy-stamp rule of git's
    index), so any later write shows in the stamp whatever the file system's clock tick; the wait
    is bounded and looks again, because a writer that appears meanwhile changes the choice."""
    stamp = _file_stamp(gateway, db_path)
    for _ in range(_STAMP_LOOKS):
        if _log_in_use(stamp) or not _is_recent(gateway, stamp):
            break
        gateway.sleep(STAMP_MARGIN_SECONDS)
        stamp = _file_stamp(gateway, db_path)
    return stamp


def _open_view(gateway: Gateway, db_path: str, timeout: float) -> ReadConnection:
    """Open ``state.db`` read-only, by the one rule every read follows (design.md, Concurrency).

    With a log (``_log_in_use``): ``mode=ro``. SQLite then reads through the log under the
    shared-memory index, so it sees every committed transaction and is consistent whatever a
    writer does; the ``-shm`` file exists (``open_read_only`` refuses a log without one), so
    nothing is created. If the writer closes between the stamp and the open, SQLite recreates an
    empty ``-wal`` and ``-shm`` (inherent to a plain read-only open); the next read counts them as
    no log and ``ingest`` removes them.

    Without one: ``mode=ro&immutable=1``. A plain read-only open of a WAL database creates and
    leaves behind an empty ``-wal`` and ``-shm`` (a read-only connection cannot delete them), and a
    read must leave none that was not there. An immutable open takes no lock, so the view carries a
    ``guard``: the caller checks it after reading, and a change since the stamp is ``StaleRead``."""
    return _connect_view(gateway, db_path, timeout, _settled_stamp(gateway, db_path))


def _connect_view(
    gateway: Gateway, db_path: str, timeout: float, stamp: tuple[object, ...]
) -> ReadConnection:
    """Open the view that ``stamp`` calls for; an immutable one is guarded against that stamp."""
    immutable = not _log_in_use(stamp)
    options = "mode=ro&immutable=1" if immutable else "mode=ro"
    conn = sqlite3.connect(
        f"file:{quote(db_path)}?{options}",
        uri=True,
        timeout=timeout,
        isolation_level=None,
        factory=ReadConnection,
    )
    if immutable:
        conn.guard = lambda: _file_stamp(gateway, db_path) == stamp
    return conn


def _read_ledger_read_only(gateway: Gateway, db_path: str) -> set[int] | None:
    """Read the ledger read-only, again when the view may have been torn by a writer."""
    for attempt in range(1, READ_ATTEMPTS + 1):
        conn = None
        stamp = _settled_stamp(gateway, db_path)
        immutable = not _log_in_use(stamp)
        try:
            conn = _connect_view(gateway, db_path, 1.0, stamp)
            applied = _read_ledger(conn)
            conn.check()
            return applied
        except StaleRead:
            if attempt == READ_ATTEMPTS:
                raise stale_read() from None
        except sqlite3.Error as exc:
            if not immutable or not is_storage_failure(exc):
                raise
            if attempt == READ_ATTEMPTS:
                if disturbed(conn):
                    raise stale_read() from None
                raise
        finally:
            if conn is not None:
                conn.close()
        gateway.sleep(RETRY_SECONDS)
    raise AssertionError("unreachable")  # pragma: no cover


def stale_read() -> errors.CliError:
    """The retryable error of a read that kept being disturbed by a writer."""
    return unwritable("state.db changed while it was read; try again", retryable=True)


def inspect_store(
    gateway: Gateway, directory: str, *, migrations: Sequence[Migration] = MIGRATIONS
) -> StoreStatus:
    """The state of the store for ``validate``: nothing is created, applied or changed (the
    database is opened read-only, by the rule of ``_open_view``). Raises ``CliError``
    ``store_unwritable`` when the directory or a file is unsafe or the database cannot be read."""
    validate_registry(migrations)
    try:
        if not _prepare_directory(gateway, directory, create=False):
            return StoreStatus("missing")
        db_path = f"{directory}/{DB_NAME}"
        if not _check_db_file(gateway, db_path, create=False, read_only=True):
            return StoreStatus("missing")
        _check_side_files(gateway, db_path)
        applied = _read_ledger_read_only(gateway, db_path)
    except (OSError, sqlite3.Error) as exc:
        raise storage_error(exc) from None
    done, pending, newer = _classify(applied, migrations)
    latest = max((m.number for m in migrations), default=0)
    version = max(done, default=0)
    if newer:
        return StoreStatus("newer", version, latest)
    if pending:
        return StoreStatus("pending", version, latest, tuple(m.number for m in pending))
    return StoreStatus("ok", version, latest)


def wal_without_shm(gateway: Gateway, directory: str) -> bool:
    """A non-empty, regular ``state.db-wal`` with no ``state.db-shm``: a log no writer holds right
    now (one that is closing, or whose ``-shm`` was removed). Opening it, even read-only, would
    create a persistent ``-shm``. Anything else about the ``-wal`` (a symlink, a device) is not
    this case: ``inspect_store`` refuses it for good."""
    db = os.path.join(directory, DB_NAME)
    try:
        info = gateway.lstat(db + "-wal")
        if not statmod.S_ISREG(info.st_mode) or info.st_size <= 0:
            return False
    except OSError:
        return False
    try:
        gateway.lstat(db + "-shm")
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def open_read_only(
    gateway: Gateway, directory: str, *, migrations: Sequence[Migration] = MIGRATIONS
) -> ReadConnection | None:
    """A read-only connection to ``state.db`` for a command that must write nothing, or None when
    there is no store yet. Nothing is created, applied or checkpointed, and ``state.db`` and the
    ``-wal`` are never written (SQLite may rebuild the wal-index inside an existing ``-shm``). A
    pending migration is left pending: the tables a read needs exist since migration 800. A store
    written by a newer version is refused as ``store_newer`` like any other open. The connection is
    a ``ReadConnection``: use it through ``read_consistent`` (or call ``check`` after reading),
    which is what makes the data safe against a writer that starts meanwhile.

    A log with no shared-memory file is refused (retryable) after a short wait: reading it would
    create the ``-shm``. That is mostly transient (a writer that is closing); ``ingest`` recovers
    it when it is not."""
    for look in range(_LOG_LOOKS):
        if not wal_without_shm(gateway, directory):
            break
        if look == _LOG_LOOKS - 1:
            raise unwritable(
                "state.db-wal has no state.db-shm (a writer is closing, or the -shm was removed); "
                "try again, or run ingest to recover it",
                retryable=True,
            )
        gateway.sleep(_LOG_LOOK_SECONDS)  # a writer that is closing deletes the -shm first
    status = inspect_store(gateway, directory, migrations=migrations)
    if status.state == "missing":
        return None
    if status.state == "newer":
        raise store_newer()
    db_path = f"{directory}/{DB_NAME}"
    try:
        conn = _open_view(gateway, db_path, 5.0)
        try:
            conn.execute("PRAGMA query_only=ON")
        except BaseException:
            conn.close()
            raise
        return conn
    except (OSError, sqlite3.Error) as exc:
        raise storage_error(exc) from None


def read_consistent[T](
    gateway: Gateway,
    directory: str,
    work: Callable[[ReadConnection | None], T],
    *,
    migrations: Sequence[Migration] = MIGRATIONS,
) -> T:
    """Run ``work`` on a read-only connection inside one read transaction (None without a store)
    and return its result, which is consistent: a writer that starts, checkpoints or closes while
    ``work`` reads makes the read start again (up to ``READ_ATTEMPTS`` times), and a read that
    cannot settle is the retryable ``store_unwritable`` error. ``work`` is repeated, so it must
    have no effect outside its result (and close what it opens when it raises). Any other
    ``sqlite3.Error`` is the store error."""
    for attempt in range(1, READ_ATTEMPTS + 1):
        conn = open_read_only(gateway, directory, migrations=migrations)
        try:
            if conn is not None:
                conn.execute("BEGIN")
            result = work(conn)
            if conn is not None:
                conn.check()
            return result
        except StaleRead:
            if attempt == READ_ATTEMPTS:
                raise stale_read() from None
        except sqlite3.DatabaseError as exc:  # a torn page of an immutable view reads as this
            if attempt == READ_ATTEMPTS:
                raise (stale_read() if disturbed(conn) else storage_error(exc)) from None
        except sqlite3.Error as exc:
            raise storage_error(exc) from None
        finally:
            if conn is not None:
                conn.close()
        gateway.sleep(RETRY_SECONDS)
    raise AssertionError("unreachable")  # pragma: no cover


def open_memory_copy(
    gateway: Gateway, directory: str, *, migrations: Sequence[Migration] = MIGRATIONS
) -> Store:
    """A ``Store`` on a private in-memory copy of ``state.db`` (an empty, fully migrated one when
    there is no store), for a dry run that must read to the current end of the transcripts without
    writing anything: the real store is opened read-only (``read_consistent``: nothing created, no
    ``-wal`` or ``-shm``, a newer store refused ``store_newer``), copied with SQLite's backup API
    (one consistent snapshot) and closed; pending migrations are applied to the copy only.

    The copy is as large as the database, in memory. It is not a ``Store`` for writing back: its
    directory is the real one only so the object has the shape of a ``Store``, and nothing here
    (the log, ``reopen``) may be used on it. The caller closes it."""
    validate_registry(migrations)

    def copy(source: ReadConnection | None) -> sqlite3.Connection:
        memory = sqlite3.connect(":memory:", isolation_level=None)
        try:
            if source is not None:
                source.backup(memory)
                source.check()
            return memory
        except BaseException:
            memory.close()
            raise

    memory = read_consistent(gateway, directory, copy, migrations=migrations)
    try:
        applied = _read_ledger(memory)
        done, pending, newer = _classify(applied, migrations)
        if newer:
            raise store_newer()
        for migration in pending:
            _apply(memory, migration, migrations, _epoch_ms(gateway))
            done = done | {migration.number}
        return Store(gateway, directory, memory, max(done, default=0), migrations)
    except BaseException as exc:
        memory.close()
        if isinstance(exc, sqlite3.Error):
            raise storage_error(exc) from None
        raise


def column_names(conn: sqlite3.Connection) -> dict[str, list[tuple[str, str]]]:
    """``{table: [(column, declared type)]}`` of every table (for the schema pin test and the
    ``validate`` report)."""
    result: dict[str, list[tuple[str, str]]] = {}
    for table in sorted(_tables(conn)):
        rows: list[Any] = conn.execute(f"PRAGMA table_info({table})").fetchall()
        result[table] = [(r[1], r[2]) for r in rows]
    return result
