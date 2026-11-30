"""The documents of the five read commands, built from a typed request (design.md, Browse TUI).

One request type and one function per command (``usage``, ``sessions``, ``show``, ``retro list``
and ``retro show``). Each function runs exactly one ``read_store`` (one read transaction, the #66
rules, no connection kept afterwards) and returns ``(document, extras)``: the document is exactly
what the command prints with ``--json``, and ``extras`` carries what the command needs besides it
(the store was missing, the stored retros that did not fit, the session values of the human
table).

The commands are argument checks, a request and one call here; any other front end (the ``browse``
TUI) builds a request directly, so there is one set of query semantics, limits, rollup rules and
errors. Nothing here prints, reads the process environment or starts a program; untrusted values
(a project path, a model, a label) travel only inside the request, never in argv or env.

``cancel`` (a ``threading.Event``, None for the CLI) ends a long read: it is looked at before the
read, before each session is taken and before each chunk of ``usage`` is folded, and a set event
raises ``Cancelled``. ``Cancelled`` is neither a ``sqlite3.Error`` nor ``StaleRead``, so
``read_store`` lets it through and it is never reported as a store error.
"""

from __future__ import annotations

import dataclasses
import heapq
import sqlite3
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import Any

from . import aggregate, derive, errors
from . import args as a
from .command import Context
from .derive import SessionValues
from .grammar import (
    GrammarError,
    parse_label,
    parse_label_key,
    parse_retro_prefix,
    parse_session_prefix,
)
from .retroquery import ListFilters, list_rows, resolve_retro, with_superseded
from .retroview import load_retro
from .sessionquery import (
    Filters,
    RecordJoin,
    Snapshot,
    checked,
    freshness,
    read_store,
    resolve_session,
    selected,
    session_json,
    snapshot_for,
    usage_rows,
)

DIMENSIONS = (
    "day",
    "week",
    "month",
    "project",
    "model",
    "kind",
    "entrypoint",
    "tool",
    "session",
    "review_repo",
    "review_state",
)
MAX_DIMENSIONS = 2
ENTRYPOINTS = ("interactive", "headless")
SORTS = ("start", "tokens", "cost", "active")
LIMIT_MIN, LIMIT_MAX = a.LIMIT_RANGE

Row = tuple[SessionValues, Snapshot | None]


class Cancelled(Exception):  # noqa: N818 - a signal, not an error: named for what it says
    """The ``cancel`` event of a request was set: the read stopped early."""


@dataclass(frozen=True)
class Extras:
    """What a command needs besides the document. ``store_missing``: there was no store (the
    document is the empty one). ``unfit``: stored retros that did not fit the layout and were left
    out of a ``retro list`` (reset on every attempt of a retried read). ``rows``: the session
    values (with their snapshots) of the rows of ``sessions``, for its table. ``store``: the
    ``freshness`` object, read in the same ``read_store`` when a retro builder was asked for it
    (``want_store``; the retro documents carry no ``store`` of their own), else None."""

    store_missing: bool = False
    unfit: int = 0
    rows: tuple[Row, ...] = ()
    store: dict[str, Any] | None = None


# --- request validation ---------------------------------------------------------------------------


def check_dimensions(parts: Sequence[str]) -> list[str]:
    """One or two distinct dimensions, ``label=<key>`` allowed (the ``--by`` list)."""
    hint = "Use one or two of: " + ", ".join(DIMENSIONS) + ", label=<key>."
    if not 1 <= len(parts) <= MAX_DIMENSIONS:
        raise errors.usage("invalid dimensions", field="--by", hint=hint)
    for part in parts:
        if not isinstance(part, str):
            raise errors.usage("invalid dimensions", field="--by", hint=hint)
        if part in DIMENSIONS:
            continue
        name, sep, key = part.partition("=")
        if name == "label" and sep:
            try:
                parse_label_key(key, field="--by")
            except GrammarError as exc:
                raise errors.from_grammar(exc) from None
            continue
        raise errors.usage("invalid dimensions", field="--by", hint=hint)
    if len(set(parts)) != len(parts):
        raise errors.usage("invalid dimensions", field="--by", hint="Name each dimension once.")
    return list(parts)


def parse_dimensions(value: str) -> list[str]:
    """The ``--by`` text as a list of dimensions (``check_dimensions`` after the split)."""
    if len(value) > 512:
        hint = "Use one or two of: " + ", ".join(DIMENSIONS) + ", label=<key>."
        raise errors.usage("invalid dimensions", field="--by", hint=hint)
    return check_dimensions(value.split(","))


def check_limit(limit: object) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int) or not LIMIT_MIN <= limit <= LIMIT_MAX:
        raise errors.usage(
            "invalid limit",
            field="--limit",
            hint=f"Use a whole number from {LIMIT_MIN} to {LIMIT_MAX}.",
        )
    return limit


def check_session_filters(filters: Filters) -> None:
    """Each value of ``filters`` through the validator of the flag it stands for."""
    for flag, moment in (("--since", filters.since), ("--until", filters.until)):
        if moment is not None and (not isinstance(moment, datetime) or moment.tzinfo is None):
            raise errors.usage("invalid time", field=flag)
    if filters.project is not None:
        a.check_path(filters.project, "--project")
    for name in ("kind", "outcome"):
        value = getattr(filters, name)
        if value is not None:
            a.check_token(value, f"--{name}")
    if filters.model is not None:
        a.check_model(filters.model, "--model")
    if filters.entrypoint is not None and filters.entrypoint not in ENTRYPOINTS:
        raise errors.usage("invalid entrypoint", field="--entrypoint")
    for pair in filters.labels:
        if (
            not isinstance(pair, (list, tuple))
            or len(pair) != 2
            or not all(isinstance(part, str) for part in pair)
        ):
            raise errors.usage("invalid label", field="--label")
        key, value = pair
        try:
            parsed = parse_label(f"{key}={value}", field="--label")
        except GrammarError as exc:
            raise errors.from_grammar(exc) from None
        if parsed != (key, value):  # a key with an `=` in it reads back as another label
            raise errors.usage("invalid label", field="--label")


def _set(request: object, name: str, value: object) -> None:
    object.__setattr__(request, name, value)  # a frozen request normalizes itself once


@dataclass(frozen=True)
class UsageRequest:
    """``usage``: the dimensions, the Session filters, the zone of the time dimensions, the event
    window (``since`` inclusive, ``until`` exclusive, aware instants) and the row limit.
    ``filters`` may carry no time bounds of its own: the window is ``since``/``until`` and any
    ``filters.since``/``until`` are ignored, as the command does."""

    by: tuple[str, ...]
    filters: Filters
    tz: tzinfo
    since: datetime | None = None
    until: datetime | None = None
    limit: int = 100

    def __post_init__(self) -> None:
        _set(self, "by", tuple(check_dimensions(list(self.by))))
        check_session_filters(self.filters)
        check_limit(self.limit)
        for flag, moment in (("--since", self.since), ("--until", self.until)):
            if moment is not None and moment.tzinfo is None:
                raise errors.usage("invalid time", field=flag)


@dataclass(frozen=True)
class SessionsRequest:
    filters: Filters
    sort: str = "start"
    limit: int = 100

    def __post_init__(self) -> None:
        check_session_filters(self.filters)
        if self.sort not in SORTS:
            raise errors.usage(
                "invalid sort", field="--sort", hint="Use one of: " + ", ".join(SORTS)
            )
        check_limit(self.limit)


@dataclass(frozen=True)
class ShowRequest:
    """``show``: a session id or a prefix of 8 or more characters."""

    session_id: str

    def __post_init__(self) -> None:
        try:
            _set(self, "session_id", parse_session_prefix(self.session_id, field="SESSION_ID"))
        except GrammarError as exc:
            raise errors.from_grammar(exc) from None


@dataclass(frozen=True)
class RetroListRequest:
    """``retro list``. ``session`` is a session id or prefix resolved INSIDE the read (a full id
    is taken as it is, a prefix is resolved against the stored sessions); it takes the place of
    ``filters.session_id``, which stays None."""

    filters: ListFilters = field(default_factory=ListFilters)
    limit: int = 100
    session: str | None = None

    def __post_init__(self) -> None:
        check_limit(self.limit)
        for state in self.filters.states:
            if state not in a.RETRO_STATES:
                raise errors.usage("invalid state", field="--state")
        if self.filters.key is not None:
            a.check_retro_key(self.filters.key)
        if self.filters.skill is not None:
            a.check_skill(self.filters.skill)
        since_ms = self.filters.since_ms
        if since_ms is not None and (
            isinstance(since_ms, bool)
            or not isinstance(since_ms, int)
            or not -(2**63) <= since_ms < 2**63
        ):
            raise errors.usage("invalid time", field="--since")
        if self.filters.session_id is not None:
            if self.session is not None:
                raise errors.usage("invalid session", field="--session")
            try:
                full = parse_session_prefix(self.filters.session_id, field="--session")
            except GrammarError as exc:
                raise errors.from_grammar(exc) from None
            if len(full) != 36:  # a filter takes a whole id; a prefix is ``session``
                raise errors.usage("invalid session", field="--session")
            _set(self, "filters", dataclasses.replace(self.filters, session_id=full))
        if self.session is not None:
            try:
                _set(self, "session", parse_session_prefix(self.session, field="--session"))
            except GrammarError as exc:
                raise errors.from_grammar(exc) from None


@dataclass(frozen=True)
class RetroShowRequest:
    """``retro show``: a retro id or a prefix (``ra-`` and 4 or more characters)."""

    retro_id: str

    def __post_init__(self) -> None:
        try:
            _set(self, "retro_id", parse_retro_prefix(self.retro_id, field="RETRO_ID"))
        except GrammarError as exc:
            raise errors.from_grammar(exc) from None


# --- cancellation ---------------------------------------------------------------------------------


def _checker(cancel: threading.Event | None) -> Callable[[], None] | None:
    if cancel is None:
        return None

    def check() -> None:
        if cancel.is_set():
            raise Cancelled

    return check


# --- the documents --------------------------------------------------------------------------------


def usage_document(
    ctx: Context, request: UsageRequest, cancel: threading.Event | None = None
) -> tuple[dict[str, Any], Extras]:
    """The ``usage --json`` document of ``request`` (one ``read_store``)."""
    query = aggregate.UsageQuery(
        request.by,
        request.tz,
        *aggregate.window_bounds(request.since, request.until),
        request.limit,
    )
    session_filters = dataclasses.replace(request.filters, since=None, until=None)
    check = _checker(cancel)

    def read(
        conn: sqlite3.Connection | None,
    ) -> tuple[aggregate.UsageResult, dict[str, Any], bool]:
        if check is not None:
            check()
        listed = ctx.settings.harness.records
        result = aggregate.usage(conn, ctx, session_filters, query, check)
        return result, freshness(conn, listed), conn is None

    result, store, missing = read_store(ctx, read)
    document = {
        "by": list(request.by),
        "rows": result.rows,
        "totals": result.totals,
        "truncated": result.truncated,
        "window_rounded": result.window_rounded,
        "store": store,
    }
    return document, Extras(store_missing=missing)


def sort_key(sort: str) -> Callable[[Row], tuple[Any, ...]]:
    """Ascending keys that give the documented order: descending by the value, nulls last,
    ties by session id ascending."""
    if sort == "tokens":
        return lambda r: (-(r[0].tokens.total + r[0].subagent_tokens), r[0].session_id)
    if sort == "cost":
        return lambda r: (-derive.usd(r[0].cost.estimated), r[0].session_id)
    if sort == "active":
        return lambda r: (r[0].active_ms is None, -(r[0].active_ms or 0), r[0].session_id)
    return lambda r: (r[0].started_ms is None, -(r[0].started_ms or 0), r[0].session_id)


def sessions_document(
    ctx: Context,
    request: SessionsRequest,
    cancel: threading.Event | None = None,
    *,
    want_document: bool = True,
) -> tuple[dict[str, Any], Extras]:
    """The ``sessions --json`` document of ``request`` (one ``read_store``). ``extras.rows`` holds
    the session values of the rows. With ``want_document`` false (the human table) the record
    index is not read and no session object is built: the document then has only ``truncated`` and
    ``store``."""
    check = _checker(cancel)
    limit = request.limit

    def read(
        conn: sqlite3.Connection | None,
    ) -> tuple[list[Row], dict[str, Any], list[dict[str, object]], bool]:
        if check is not None:
            check()
        found: list[Row] = []
        if conn is not None:
            found = heapq.nsmallest(
                limit + 1,
                checked(selected(conn, ctx, request.filters), check),
                key=sort_key(request.sort),
            )
        listed = ctx.settings.harness.records
        docs: list[dict[str, object]] = []
        if want_document:  # the record index is only read for the document, never for the table
            joined = RecordJoin(conn, listed)
            docs = [session_json(v, s, joined) for v, s in found[:limit]]
        return found, freshness(conn, listed), docs, conn is None

    rows, store, docs, missing = read_store(ctx, read)
    document: dict[str, Any] = {}
    if want_document:  # the keys in the order the command always printed them
        document["sessions"] = docs
    document["truncated"] = len(rows) > limit
    document["store"] = store
    return document, Extras(store_missing=missing, rows=tuple(rows[:limit]))


def show_document(
    ctx: Context, request: ShowRequest, cancel: threading.Event | None = None
) -> tuple[dict[str, Any], Extras]:
    """The ``show --json`` document of ``request`` (one ``read_store``). An unknown or ambiguous
    prefix is the CLI's exit 10 or 21 error. ``extras.store_missing`` is always False here: without
    a store the read is that exit 10 error, there is no empty document."""
    check = _checker(cancel)

    def read(conn: sqlite3.Connection | None) -> dict[str, Any]:
        if check is not None:
            check()
        try:
            session_id = resolve_session(conn, request.session_id)
        except GrammarError as exc:
            raise errors.from_grammar(exc) from None
        assert conn is not None  # resolve_session raises not_found without a store
        values = derive.session_values(conn, ctx.settings, session_id)
        if values is None:  # removed between the lookup and the read: cannot happen in one read
            raise errors.from_grammar(
                GrammarError("not found", "SESSION_ID", details={"id": session_id})
            )
        snapshot = snapshot_for(conn, session_id)
        listed = ctx.settings.harness.records
        agents, agents_cut = derive.agent_values(conn, session_id)
        usage, usage_cut = usage_rows(conn, session_id, ctx.settings.zone())
        return {
            "session": session_json(
                values,
                snapshot,
                RecordJoin(
                    conn,
                    listed,
                    only=(session_id, None if snapshot is None else snapshot.csession_id),
                ),
            ),
            "agents": [x.to_json() for x in agents],
            "usage": usage,
            "truncated": agents_cut or usage_cut,
            "store": freshness(conn, listed),
        }

    return read_store(ctx, read), Extras()


def _session_id(conn: sqlite3.Connection | None, prefix: str) -> str:
    """The full id a ``--session`` value names: a full id is taken as it is (the retro keeps the
    ids of sessions that were pruned since), a prefix is resolved against the stored sessions."""
    if len(prefix) == 36:
        return prefix
    try:
        return resolve_session(conn, prefix)
    except GrammarError as exc:
        raise errors.from_grammar(exc) from None


def retro_list_document(
    ctx: Context,
    request: RetroListRequest,
    cancel: threading.Event | None = None,
    *,
    want_store: bool = False,
) -> tuple[dict[str, Any], Extras]:
    """The ``retro list --json`` document of ``request`` (one ``read_store``). ``extras.unfit``
    counts the stored retros that did not fit and were left out; it is the count of the attempt
    that returned. With ``want_store`` the store's ``freshness`` is read in the same transaction
    and returned in ``extras.store`` (the document never changes)."""
    check = _checker(cancel)
    unfit = [0]

    def read(
        conn: sqlite3.Connection | None,
    ) -> tuple[list[dict[str, Any]], bool, bool, dict[str, Any] | None]:
        unfit[0] = 0  # a retried read starts over
        if check is not None:
            check()
        fresh = freshness(conn, ctx.settings.harness.records) if want_store else None
        session = (
            request.filters.session_id
            if request.session is None
            else _session_id(conn, request.session)
        )
        if conn is None:
            return [], False, True, fresh
        filters = dataclasses.replace(
            request.filters,
            states=tuple(dict.fromkeys(request.filters.states)),
            session_id=session,
        )
        rows, truncated = list_rows(conn, filters, request.limit, unfit)
        return rows, truncated, False, fresh

    rows, truncated, missing, store = read_store(ctx, read)
    document = {"retros": rows, "truncated": truncated}
    return document, Extras(store_missing=missing, unfit=unfit[0], store=store)


def not_fit(retro_id: str) -> errors.CliError:
    """A stored retro that does not fit the documented layout is exit 10, as an unknown one."""
    return errors.CliError(
        "not_found",
        "the stored retro does not fit the documented layout",
        details={"id": retro_id},
    )


def retro_show_document(
    ctx: Context,
    request: RetroShowRequest,
    cancel: threading.Event | None = None,
    *,
    want_store: bool = False,
) -> tuple[dict[str, Any], Extras]:
    """The ``retro show --json`` document of ``request`` without the digest (one ``read_store``;
    the command adds ``--digest`` from the file store). ``want_store`` as for
    ``retro_list_document``."""
    check = _checker(cancel)

    def read(conn: sqlite3.Connection | None) -> tuple[dict[str, Any], dict[str, Any] | None]:
        if check is not None:
            check()
        try:
            retro_id = resolve_retro(conn, request.retro_id)
        except GrammarError as exc:
            raise errors.from_grammar(exc) from None
        assert conn is not None
        found = load_retro(conn, retro_id)
        if found is None:
            raise not_fit(retro_id)
        fresh = freshness(conn, ctx.settings.harness.records) if want_store else None
        return with_superseded(conn, found), fresh

    document, store = read_store(ctx, read)
    return document, Extras(store=store)
