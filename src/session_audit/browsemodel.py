"""The view model of ``browse`` (design.md, Browse TUI, D29): no Textual, no terminal.

Everything the TUI decides lives here as plain data and pure functions, so it is tested without a
terminal: the views and the typed requests they stand for (``readdocs``), the drill rules that turn
a ``usage`` row into a narrower request, the refresh policy, the display text and the equivalent
command line. The only outside inputs are the injected gateway (the clock and ``lstat``) and the
documents ``readdocs`` returns; the model reads nothing itself.

Every string that came from the store and is meant to be shown (``Row.cells``, ``DetailLine.text``,
``breadcrumb()``, ``cli_line()``, ``stale_text()`` and the ``*_text()`` methods) went through
``one_line`` once and is plain text, never markup: the front end wraps it in a text object. The
raw fields (``Row.key``, ``Row.raw``, ``DetailLine.session_id``, ``Model.store``, ``Model.filters``,
``Model.retro_session`` and ``Model.current``) are identifiers and documents for the model's own
use and for requests: they must never be displayed, nor passed to a widget as ``str`` content.
"""

from __future__ import annotations

import dataclasses
import os
import re
import shlex
import threading
from collections.abc import Hashable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any, Literal

from . import args as a
from . import derive, errors, readdocs
from .command import Context
from .gateway import Gateway
from .grammar import (
    GrammarError,
    format_timestamp,
    parse_retro_prefix,
    parse_session_prefix,
    parse_when,
)
from .retroquery import ListFilters
from .sessionquery import Filters, one_line
from .store import DB_NAME

VIEWS = ("usage", "sessions", "retros")
DETAIL_VIEWS = ("session", "retro")
LIMIT = 1000  # every list asks for the most the commands allow
WINDOWS: tuple[int | None, ...] = (1, 7, 30, 90, None)  # the `t` key: days back, None for all
DEFAULT_WINDOW_DAYS = 30
TIME_DIMENSIONS = ("day", "week", "month")
RECORD_DIMENSIONS = ("review_repo", "review_state")
FINER: dict[str, str] = {"month": "day", "week": "day", "day": "session"}
MIN_REFRESH_SECONDS = 30.0
REFRESH_FACTOR = 3.0
MAX_LIST_LINES = 500  # items of one list shown in a detail view
MAX_LINE_TEXT = 2000  # characters of one detail line shown; `retro show` / `show` have it whole
CUT_MARK = "…"  # the end of a detail line that was cut

_DAY = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_WEEK = re.compile(r"(\d{4})-W(\d{2})")
_MONTH = re.compile(r"(\d{4})-(\d{2})")
_NEIGHBOURS = 24 * 4  # slots checked on each side of a bucket for slots of its key
_SEARCH = 4 * 24 * 4  # slots looked at around a wall-clock boundary: far more than any zone shifts


def _local_span(key: str, unit: str) -> tuple[date, date]:
    """The first local date of the bucket and of the next one (calendar arithmetic only)."""
    try:
        if unit == "day" and (m := _DAY.fullmatch(key)):
            first = date(int(m[1]), int(m[2]), int(m[3]))
            return first, first + timedelta(days=1)
        if unit == "week" and (m := _WEEK.fullmatch(key)):
            first = date.fromisocalendar(int(m[1]), int(m[2]), 1)
            return first, first + timedelta(days=7)
        if unit == "month" and (m := _MONTH.fullmatch(key)):
            first = date(int(m[1]), int(m[2]), 1)
            following = date(first.year + (first.month == 12), first.month % 12 + 1, 1)
            return first, following
    except (ValueError, OverflowError):
        pass
    raise ValueError(f"not a {unit} bucket")


def _slot_of(moment: datetime) -> int:
    return int(moment.timestamp()) // derive.SLOT_SECONDS


def bucket_window(key: str, unit: derive.Unit, zone: tzinfo) -> tuple[datetime, datetime]:
    """The UTC window ``[start, end)`` of a ``day`` (``2026-11-20``), ISO ``week`` (``2026-W47``)
    or ``month`` (``2026-11``) key in ``zone``. The wall-clock boundaries are the local midnights
    of the bucket and of the next one; the result is then settled on the 15-minute slots, so
    ``start`` is the first slot whose ``derive.bucket_key`` is ``key`` and ``end`` the first slot
    after it whose key differs. That holds across a DST change, a midnight that does not exist and
    a 30- or 45-minute zone, where ``start + 86,400 s`` would not. ``ValueError`` for a key that is
    not a bucket of that unit, and for one whose slots are not one run (a clock change put a slot
    of another key inside it: ``America/St_Johns``, 2010-11-06)."""
    first, following = _local_span(key, unit)

    def candidate(day: date) -> int:
        try:
            return _slot_of(datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(UTC))
        except (ValueError, OverflowError, OSError):
            raise ValueError(f"not a {unit} bucket") from None

    def inside(slot: int) -> bool:
        return derive.bucket_key(slot, unit, zone) == key

    start = candidate(first)
    for _ in range(_SEARCH):
        if not inside(start - 1):
            break
        start -= 1
    for _ in range(_SEARCH):
        if inside(start):
            break
        start += 1
    if not inside(start) or inside(start - 1):
        raise ValueError(f"not a {unit} bucket")
    end = max(candidate(following), start + 1)
    for _ in range(_SEARCH):
        if inside(end - 1) or end - 1 <= start:
            break
        end -= 1
    for _ in range(_SEARCH):
        if not inside(end):
            break
        end += 1
    if inside(end) or not inside(end - 1):
        raise ValueError(f"not a {unit} bucket")
    around = (*range(start - _NEIGHBOURS, start), *range(end, end + _NEIGHBOURS))
    if not all(inside(slot) for slot in range(start, end)) or any(inside(s) for s in around):
        raise ValueError(f"not a {unit} bucket")  # a clock change split the bucket
    return derive.slot_start(start), derive.slot_start(end)


# --- display text ---------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True, eq=False)
class Row:
    """One row of a list view: ``key`` identifies the item across refreshes (the usage key tuple,
    a session id, a retro id), ``cells`` are the displayed strings (each stored string went
    through ``one_line`` once), ``search`` is what ``/`` matches, ``raw`` the document's row."""

    key: Hashable
    cells: tuple[str, ...]
    search: str
    raw: dict[str, Any]


@dataclass(frozen=True, slots=True)
class DetailLine:
    """One line of a detail pane. ``session_id`` is set on a retro's session ref line, so that
    ``enter`` on it can open that session."""

    text: str
    session_id: str | None = None

    def __post_init__(self) -> None:
        """The display text is cut at ``MAX_LINE_TEXT`` with a visible mark; ``session_id`` is the
        raw identifier and is never cut."""
        if len(self.text) > MAX_LINE_TEXT:
            object.__setattr__(self, "text", self.text[: MAX_LINE_TEXT - len(CUT_MARK)] + CUT_MARK)


def _text(value: object) -> str:
    return "(none)" if value is None else one_line(value)


def _number(value: object) -> str:
    return "-" if value is None else str(value)


def _tokens(value: object) -> str:
    if not isinstance(value, dict):
        return "-"
    return str(sum(v for v in value.values() if isinstance(v, int)))


def _cost(value: object) -> str:
    if not isinstance(value, dict):
        return "-"
    note = f" +{value['unknown_tokens']} unpriced" if value.get("unknown_tokens") else ""
    return f"${value['estimated_usd']:.2f}{note}"


def _flags(value: object) -> str:
    return ",".join(one_line(f) for f in value) if isinstance(value, list) else ""


def _scalar(value: object) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, str):
        return one_line(value)
    return str(value)


def flatten(value: object, path: str, out: list[DetailLine], *, session_refs: bool = False) -> None:
    """A JSON value as ``path: value`` lines (every string through ``one_line`` once). A list longer
    than ``MAX_LIST_LINES`` shows its first and its last half of that many items with one line
    between them saying how many were left out, so the newest rows stay reachable. With
    ``session_refs`` the items of a top-level ``sessions`` list become one line each that opens
    that session."""
    if isinstance(value, dict):
        if not value:
            out.append(DetailLine(f"{path}: {{}}" if path else "{}"))
        for name, item in value.items():
            where = one_line(name) if not path else f"{path}.{one_line(name)}"
            flatten(item, where, out, session_refs=session_refs and not path and name == "sessions")
    elif isinstance(value, list):
        if not value:
            out.append(DetailLine(f"{path}: []"))
        half = MAX_LIST_LINES // 2
        cut = len(value) > MAX_LIST_LINES
        for number, item in enumerate(value):
            if cut and number == half:
                more = len(value) - 2 * half
                out.append(DetailLine(f"{path}: ... {more} more (use the --json form)"))
            if cut and half <= number < len(value) - half:
                continue
            where = f"{path}[{number}]"
            if session_refs and path == "sessions" and isinstance(item, dict):
                ref, sid = item.get("ref"), item.get("session_id")
                if isinstance(sid, str):
                    out.append(DetailLine(f"{where}: {_scalar(ref)} {one_line(sid)}", sid))
                    continue
            flatten(item, where, out)
    else:
        out.append(DetailLine(f"{path}: {_scalar(value)}"))


def age_text(seconds: int) -> str:
    if seconds < 120:
        return f"data {seconds} s old"
    if seconds < 7200:
        return f"data {seconds // 60} min old"
    return f"data {seconds // 3600} h old"


# --- refresh --------------------------------------------------------------------------------------


class Refresh:
    """The change check and the rate limit. The stamp is ``state.db`` (inode, size, mtime and
    ctime in nanoseconds), ``state.db-wal`` (size and mtime) and whether ``state.db-shm`` exists,
    taken with ``gateway.lstat`` (never a SQLite open). A read starts at most every
    ``max(30 s, 3 x the last read's duration)``."""

    def __init__(self, gateway: Gateway, state_dir: str) -> None:
        self._gateway = gateway
        self._db = os.path.join(state_dir, DB_NAME)
        self.last_start: float | None = None
        self.last_duration = 0.0

    def stamp(self) -> tuple[object, ...]:
        def look(path: str, *names: str) -> object:
            try:
                info = self._gateway.lstat(path)
            except FileNotFoundError:
                return None
            except OSError as exc:
                return ("error", exc.errno)
            return tuple(getattr(info, name) for name in names)

        db = look(self._db, "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        wal = look(self._db + "-wal", "st_size", "st_mtime_ns")
        shm = look(self._db + "-shm", "st_size")
        return (db, wal, shm is not None)

    @property
    def limit(self) -> float:
        return max(MIN_REFRESH_SECONDS, REFRESH_FACTOR * self.last_duration)

    def expired(self) -> bool:
        if self.last_start is None:
            return True
        return self._gateway.monotonic() - self.last_start >= self.limit

    def started(self) -> float:
        self.last_start = self._gateway.monotonic()
        return self.last_start

    def finished(self, started: float) -> None:
        self.last_duration = max(0.0, self._gateway.monotonic() - started)


# --- the model ------------------------------------------------------------------------------------


@dataclass(eq=False)
class _Slot:
    """One view's state: what was loaded (``key`` is the query it answered), what was last asked
    (``attempted``), the stamp taken before that read, and the selection (kept by item)."""

    kind: str
    ident: str | None = None
    key: Hashable = None
    attempted: Hashable = None
    stamp: object = None
    dirty: bool = False
    document: dict[str, Any] | None = None
    extras: readdocs.Extras | None = None
    read_at: datetime | None = None
    stale: str | None = None
    selected: Hashable = None
    index: int = 0
    line: int = 0  # the line cursor of a retro view (the session refs can be opened)
    rows: tuple[Row, ...] | None = None
    lines: dict[Hashable, tuple[DetailLine, ...]] = field(default_factory=dict)
    shown: tuple[str, tuple[Row, ...], tuple[Row, ...], dict[Hashable, int]] | None = None


@dataclass(eq=False)
class Ticket:
    """One read to run: ``request`` is the ``readdocs`` request (``Model.run`` calls its builder).
    ``cancel`` is set when the view moved on; ``stamp`` was taken before the read began."""

    slot: _Slot
    key: Hashable
    request: Any
    stamp: object
    started: float
    cancel: threading.Event
    want_store: bool = False  # a retro read also reads the store's freshness (same transaction)


@dataclass(frozen=True)
class Frame:
    """What a drill replaced, so that ``back`` can restore it."""

    filters: Filters
    window: tuple[datetime, datetime] | None
    by: tuple[str, ...]


@dataclass(frozen=True)
class Outcome:
    """What ``activate`` did: ``drilled`` (a narrower usage request), ``session`` or ``retro``
    (a detail view was pushed), ``shown`` (nothing to narrow: the row is in the detail pane; the
    ``note`` says why) or ``none`` (no row). ``note`` is fixed text for the status line."""

    kind: Literal["drilled", "session", "retro", "shown", "none"]
    note: str | None = None


def _focus_error(exc: GrammarError) -> errors.CliError:
    return errors.from_grammar(exc)


class Model:
    """The state of one ``browse`` run. See the module docstring and design.md (D29)."""

    def __init__(
        self, ctx: Context, *, zone: tzinfo | None = None, include_self_improve: bool = False
    ) -> None:
        self.ctx = ctx
        self.gateway: Gateway = ctx.gateway
        self.zone: tzinfo = zone if zone is not None else ctx.settings.zone()
        self.refresh = Refresh(ctx.gateway, ctx.state_path())
        self.by: tuple[str, ...] = ("day",)
        self.days: int | None = DEFAULT_WINDOW_DAYS
        self.filters = Filters(include_self_improve=include_self_improve)
        self.window: tuple[datetime, datetime] | None = None  # frozen by a time drill
        self.sort = readdocs.SORTS[0]
        self.retro_state: str | None = None
        self.retro_session: str | None = None
        self.text = ""
        self.note: str | None = None
        self.store: dict[str, Any] | None = None
        self._frames: list[Frame] = []
        self._base = {name: _Slot(name) for name in VIEWS}
        self._stack: list[_Slot] = [self._base["usage"]]
        self._inflight: Ticket | None = None
        self._forced = False

    # -- focus ------------------------------------------------------------------------------------

    @classmethod
    def focused(
        cls,
        ctx: Context,
        value: str,
        *,
        zone: tzinfo | None = None,
        include_self_improve: bool = False,
    ) -> Model:
        """A model that opens on one retro (``ra-`` in any case and 4 or more characters) or one
        session (a prefix of 8 or more), resolved and read in ONE ``read_store`` (the detail
        document's own).
        A malformed value is exit 2 with ``details.field: --focus``; unknown is exit 10 and
        ambiguous exit 21, as for ``show`` and ``retro show``."""
        model = cls(ctx, zone=zone, include_self_improve=include_self_improve)
        request = cls.parse_focus(value)
        is_retro = isinstance(request, readdocs.RetroShowRequest)
        stamp = model.refresh.stamp()
        started = model.refresh.started()
        if is_retro:
            document, extras = readdocs.retro_show_document(ctx, request, want_store=True)
            slot = _Slot("retro", document["id"])
        else:
            document, extras = readdocs.show_document(ctx, request)
            slot = _Slot("session", document["session"]["session_id"])
        model.refresh.finished(started)
        slot.key = slot.attempted = (slot.kind, slot.ident)
        slot.stamp = stamp
        model._apply(slot, document, extras)
        model._stack.append(slot)
        return model

    @staticmethod
    def parse_focus(value: str) -> readdocs.RetroShowRequest | readdocs.ShowRequest:
        """The request a ``--focus`` value stands for (``ra-`` in any case: a retro, else a session
        prefix). A malformed value is exit 2 with ``details.field: --focus``; nothing is read."""
        try:
            if isinstance(value, str) and value.lower().startswith("ra-"):  # as `retro show`
                return readdocs.RetroShowRequest(parse_retro_prefix(value, field="--focus"))
            return readdocs.ShowRequest(parse_session_prefix(value, field="--focus"))
        except GrammarError as exc:
            raise _focus_error(exc) from None

    # -- the current view -------------------------------------------------------------------------

    @property
    def current(self) -> _Slot:
        return self._stack[-1]

    @property
    def view(self) -> str:
        return self.current.kind

    @property
    def base_view(self) -> str:
        return self._stack[0].kind

    def _changed(self) -> None:
        self.note = None

    def switch(self, view: str) -> None:
        """``1``, ``2``, ``3``: a base view (details are dropped)."""
        if view not in VIEWS:
            raise ValueError(f"not a view: {view}")
        self._stack = [self._base[view]]
        self.text = ""
        self._changed()

    def next_view(self, step: int = 1) -> None:
        """``tab`` and ``shift+tab``."""
        self.switch(VIEWS[(VIEWS.index(self.base_view) + step) % len(VIEWS)])

    def back(self) -> bool:
        """``escape``: the text filter, then a detail view, then the last drill. False when there
        is nothing to go back to."""
        self._changed()
        if self.text:
            self.text = ""
            return True
        if len(self._stack) > 1:
            self._stack.pop()
            return True
        if self.base_view == "usage" and self._frames:
            frame = self._frames.pop()
            self.filters, self.window, self.by = frame.filters, frame.window, frame.by
            return True
        return False

    def clear(self) -> None:
        """``c``: the drill filters (and the retros' session filter) are cleared."""
        self._changed()
        if self._frames:
            first = self._frames[0]
            self.filters, self.window, self.by = first.filters, first.window, first.by
            self._frames.clear()
        self.retro_session = None

    def set_text_filter(self, text: str) -> None:
        self.text = text

    # -- usage controls ---------------------------------------------------------------------------

    def dimensions(self) -> tuple[str, ...]:
        """What ``b`` offers: every ``usage`` dimension (the record ones only when
        ``harness.records`` lists a source); ``label=<key>`` is asked for separately."""
        records = bool(self.ctx.settings.harness.records)
        return tuple(d for d in readdocs.DIMENSIONS if records or d not in RECORD_DIMENSIONS)

    def set_by(self, parts: Sequence[str]) -> str | None:
        """Choose one or two dimensions (the ``--by`` check). Returns a refusal note or None."""
        self._changed()
        try:
            dims = tuple(readdocs.check_dimensions(list(parts)))
        except errors.CliError as exc:
            return f"--by: {exc.message}"
        if not self.ctx.settings.harness.records and any(d in RECORD_DIMENSIONS for d in dims):
            return "--by: review_repo and review_state need harness.records"
        self.by = dims
        return None

    def cycle_window(self) -> None:
        """``t``: 1d, 7d, 30d, 90d, all. A frozen drill window is dropped for the next preset."""
        self._changed()
        if self.window is not None:
            self.window = None
        else:
            self.days = WINDOWS[(WINDOWS.index(self.days) + 1) % len(WINDOWS)]

    def cycle_option(self) -> None:
        """``s``: the sessions sort, or the retros state filter."""
        self._changed()
        if self.base_view == "sessions":
            sorts = readdocs.SORTS
            self.sort = sorts[(sorts.index(self.sort) + 1) % len(sorts)]
        elif self.base_view == "retros":
            states: tuple[str | None, ...] = (None, *a.RETRO_STATES)
            self.retro_state = states[(states.index(self.retro_state) + 1) % len(states)]

    def retros_of_session(self) -> bool:
        """``R`` in a session view: the retros whose digest holds that session."""
        top = self.current
        if top.kind != "session" or top.ident is None:
            return False
        self._changed()
        self.retro_session = top.ident
        self.retro_state = None
        self.switch("retros")
        return True

    # -- requests ---------------------------------------------------------------------------------

    def _since(self, days: int | None) -> datetime | None:
        if days is None:
            return None
        return parse_when(
            f"{days}d",
            field="--since",
            now=self.gateway.now(),
            time_zone=self.ctx.settings.zone(),
        )

    def usage_window(self) -> tuple[datetime | None, datetime | None]:
        """The event window the usage view asks for now: the frozen drill window, else ``t``."""
        if self.window is not None:
            return self.window
        return self._since(self.days), None

    def _session_filters(self) -> Filters:
        if self.window is None:
            return self.filters
        return dataclasses.replace(self.filters, since=self.window[0], until=self.window[1])

    def _key_of(self, slot: _Slot) -> Hashable:
        if slot.kind == "usage":
            return ("usage", self.by, self.filters, self.window, self.days, self.zone)
        if slot.kind == "sessions":
            return ("sessions", self._session_filters(), self.sort)
        if slot.kind == "retros":
            return ("retros", self.retro_state, self.retro_session)
        return (slot.kind, slot.ident)

    def request(self) -> Any:
        """The ``readdocs`` request of the current view (its own validator is the contract)."""
        return self._request_of(self.current)

    def _request_of(self, slot: _Slot) -> Any:
        if slot.kind == "usage":
            since, until = self.usage_window()
            return readdocs.UsageRequest(self.by, self.filters, self.zone, since, until, LIMIT)
        if slot.kind == "sessions":
            return readdocs.SessionsRequest(self._session_filters(), self.sort, LIMIT)
        if slot.kind == "retros":
            states = () if self.retro_state is None else (self.retro_state,)
            return readdocs.RetroListRequest(
                ListFilters(states=states), LIMIT, session=self.retro_session
            )
        assert slot.ident is not None
        if slot.kind == "session":
            return readdocs.ShowRequest(slot.ident)
        return readdocs.RetroShowRequest(slot.ident)

    @staticmethod
    def run(ctx: Context, ticket: Ticket) -> tuple[dict[str, Any], readdocs.Extras]:
        """The read of a ticket (the worker thread's body): one ``readdocs`` call."""
        request, cancel = ticket.request, ticket.cancel
        if isinstance(request, readdocs.UsageRequest):
            return readdocs.usage_document(ctx, request, cancel)
        if isinstance(request, readdocs.SessionsRequest):
            return readdocs.sessions_document(ctx, request, cancel)
        if isinstance(request, readdocs.RetroListRequest):
            return readdocs.retro_list_document(ctx, request, cancel, want_store=ticket.want_store)
        if isinstance(request, readdocs.ShowRequest):
            return readdocs.show_document(ctx, request, cancel)
        return readdocs.retro_show_document(ctx, request, cancel, want_store=ticket.want_store)

    # -- the refresh policy -----------------------------------------------------------------------

    def cancel(self) -> None:
        """Ask the read that runs, if any, to stop (the app is ending)."""
        if self._inflight is not None:
            self._inflight.cancel.set()

    def force(self) -> None:
        """``r``: read now, whatever the rate limit says (after the read that runs, if one does)."""
        self._forced = True

    def loading(self) -> bool:
        """True while the document shown is not the answer to the current query (a read is due or
        running, or it failed: the old document then stays, with ``stale_text()`` set, under the
        new query's columns, and must not be presented as fresh)."""
        slot = self.current
        return slot.key != self._key_of(slot)

    def poll(self) -> Ticket | None:
        """What to start now, if anything. Call it on the timer, after a view or filter change and
        after a result. Never returns a ticket while one is open (a read that no longer matches the
        view is asked to cancel instead). A read starts when the view asks something new, when
        ``force`` was called, or when the store's stamp changed since the view's last read and the
        rate limit has expired (a change seen earlier waits, as ``dirty``, for the limit)."""
        slot = self.current
        key = self._key_of(slot)
        open_ticket = self._inflight
        if open_ticket is not None:
            if open_ticket.key != key:
                open_ticket.cancel.set()
            return None
        if slot.attempted != key or self._forced:
            return self._begin(slot, key)
        if self.refresh.stamp() != slot.stamp:
            slot.dirty = True
        if slot.dirty and self.refresh.expired():
            return self._begin(slot, key)
        return None

    def _begin(self, slot: _Slot, key: Hashable) -> Ticket:
        stamp = self.refresh.stamp()  # before the read: a write during it is seen at the next poll
        ticket = Ticket(
            slot,
            key,
            self._request_of(slot),
            stamp,
            self.refresh.started(),
            threading.Event(),
            want_store=slot.kind in ("retros", "retro"),
        )
        slot.dirty = False
        slot.stamp = stamp
        slot.attempted = key
        self._forced = False
        self._inflight = ticket
        return ticket

    def load(self, ticket: Ticket, document: dict[str, Any], extras: readdocs.Extras) -> None:
        """A read finished: show its document, clear the stale mark."""
        self._finish(ticket)
        self._apply(ticket.slot, document, extras)
        ticket.slot.key = ticket.key

    def fail(self, ticket: Ticket, error: BaseException) -> None:
        """A read failed: the last document stays, marked ``STALE`` with the command's own fixed
        message (the exception's type name for anything else). A cancelled read is not a failure:
        the view is simply asked again when it is current."""
        self._finish(ticket)
        slot = ticket.slot
        if isinstance(error, readdocs.Cancelled):
            slot.attempted = None
            return
        if isinstance(error, errors.CliError):
            slot.stale = one_line(error.message)
        else:
            slot.stale = one_line(type(error).__name__)

    def _finish(self, ticket: Ticket) -> None:
        self.refresh.finished(ticket.started)
        if self._inflight is ticket:
            self._inflight = None

    def _apply(self, slot: _Slot, document: dict[str, Any], extras: readdocs.Extras) -> None:
        slot.document, slot.extras = document, extras
        slot.read_at = self.gateway.now()
        slot.stale = None
        slot.rows = slot.shown = None
        slot.lines = {}
        store = document.get("store")
        if not isinstance(store, dict):
            store = extras.store  # the retro documents carry none: it came with the same read
        if isinstance(store, dict):
            self.store = store

    # -- status -----------------------------------------------------------------------------------

    def has_data(self) -> bool:
        return self.current.document is not None

    def stale_text(self) -> str | None:
        reason = self.current.stale
        return None if reason is None else f"STALE: read failed ({reason})"

    def age_seconds(self) -> int | None:
        read_at = self.current.read_at
        if read_at is None:
            return None
        return max(0, int((self.gateway.now() - read_at).total_seconds()))

    def age_text(self) -> str | None:
        seconds = self.age_seconds()
        return None if seconds is None else age_text(seconds)

    def last_ingest_text(self) -> str | None:
        if self.store is None:
            return None
        return _text(self.store.get("last_ingest_at"))

    def store_missing(self) -> bool:
        extras = self.current.extras
        return extras is not None and extras.store_missing

    def truncated(self) -> bool:
        document = self.current.document
        return bool(document and document.get("truncated"))

    def window_rounded(self) -> bool:
        """``usage``'s ``window_rounded`` note: a window bound fell inside a rolled-up slot."""
        document = self.current.document
        return bool(document and document.get("window_rounded"))

    def breadcrumb(self) -> str:
        """The filters the current base view really asks for, as one line of display text: usage
        the window (frozen, else the ``t`` preset) and the drill filters, sessions the frozen
        window and the drill filters, retros the state and the session filter."""
        kind = self.base_view
        parts: list[str] = []
        if self.current.kind == "retro":  # a retro uses none of the list filters
            return ""
        if kind == "retros":
            if self.retro_state is not None:
                parts.append(f"state={one_line(self.retro_state)}")
            if self.retro_session is not None:
                parts.append(f"session={one_line(self.retro_session)}")
            return " | ".join(parts)
        if self.window is not None:
            parts.append(f"{format_timestamp(self.window[0])}..{format_timestamp(self.window[1])}")
        elif kind == "usage" and self.days is not None:
            parts.append(f"last {self.days}d")
        f = self.filters
        for name in ("project", "kind", "entrypoint", "model"):
            value = getattr(f, name)
            if value is not None:
                parts.append(f"{name}={one_line(value)}")
        parts += [f"label {one_line(k)}={one_line(v)}" for k, v in f.labels]
        return " | ".join(parts)

    def filter_text(self) -> str:
        """The text filter as typed, sanitized for display."""
        return one_line(self.text)

    # -- rows -------------------------------------------------------------------------------------

    def columns(self) -> tuple[str, ...]:
        """The column headers of the base view. They follow the query at once (``by``), while the
        rows stay those of the last document until the read answers: after a query change
        followed by a failed read, the old document remains under the new columns, flagged by
        ``loading()`` and ``stale_text()``; the front end must not present it as fresh."""
        kind = self.base_view
        if kind == "usage":
            by = " / ".join(one_line(d) for d in self.by)
            return (by, "sessions", "tokens", "cost", "calls", "errors", "flags")
        if kind == "sessions":
            return ("session", "started", "tokens", "cost", "project", "entry", "flags")
        return ("retro", "state", "created", "findings", "candidates", "key")

    def _rows(self, slot: _Slot) -> tuple[Row, ...]:
        if slot.rows is not None:
            return slot.rows
        document = slot.document
        rows: list[Row] = []
        if document is not None and slot.kind == "usage":
            for raw in document["rows"]:
                key = tuple(raw["key"])
                cells = (
                    " / ".join(_text(k) for k in key),
                    _number(raw["sessions"]),
                    _tokens(raw["tokens"]),
                    _cost(raw["cost"]),
                    _number(raw["tool_calls"]),
                    _number(raw["tool_errors"]),
                    _flags(raw["flags"]),
                )
                rows.append(self._row(key, cells, raw))
        elif document is not None and slot.kind == "sessions":
            for raw in document["sessions"]:
                tokens = raw["tokens"]
                cells = (
                    one_line(raw["session_id"]),
                    _text(raw["started_at"]) if raw["started_at"] else "-",
                    _tokens(tokens),
                    _cost(raw["cost"]),
                    _text(raw["project"]) if raw["project"] else "-",
                    one_line(raw["entrypoint"]),
                    _flags(raw["flags"]),
                )
                rows.append(self._row(raw["session_id"], cells, raw))
        elif document is not None and slot.kind == "retros":
            for raw in document["retros"]:
                state = raw["state"] if raw["reason"] is None else f"{raw['state']}/{raw['reason']}"
                cells = (
                    one_line(raw["id"]),
                    one_line(state) + (" superseded" if raw["superseded"] else ""),
                    one_line(raw["created_at"]),
                    _number(raw["findings"]),
                    _number(raw["candidates"]),
                    one_line(raw["key"][:12]),
                )
                rows.append(self._row(raw["id"], cells, raw))
        slot.rows = tuple(rows)
        return slot.rows

    @staticmethod
    def _row(key: Hashable, cells: tuple[str, ...], raw: dict[str, Any]) -> Row:
        return Row(key, cells, " ".join(cells).casefold(), raw)

    def rows(self) -> tuple[Row, ...]:
        """Every row of the current list view, display strings built once per document."""
        slot = self.current
        return () if slot.kind in DETAIL_VIEWS else self._rows(slot)

    def _view(self) -> tuple[tuple[Row, ...], dict[Hashable, int]]:
        slot = self.current
        rows = self.rows()
        needle = self.text.casefold()
        shown = slot.shown
        if shown is None or shown[0] != needle or shown[1] is not rows:
            kept = tuple(r for r in rows if needle in r.search) if needle else rows
            shown = (needle, rows, kept, {r.key: i for i, r in enumerate(kept)})
            slot.shown = shown
        return shown[2], shown[3]

    def visible(self) -> tuple[Row, ...]:
        """The rows the text filter keeps: a case-insensitive substring of the displayed cells.
        It never queries."""
        return self._view()[0]

    # -- selection --------------------------------------------------------------------------------

    def cursor(self) -> int:
        """The index of the selected row in ``visible()`` (-1 when there is none). The selection
        is the item, not the index: after a refresh or a filter change it stays on the same key,
        and when the key is gone it moves to the nearest row."""
        slot = self.current
        rows, positions = self._view()
        if not rows:
            return -1
        at = positions.get(slot.selected)
        if at is None:
            at = min(max(slot.index, 0), len(rows) - 1)
            slot.selected = rows[at].key
        slot.index = at
        return at

    def move(self, index: int) -> None:
        rows = self.visible()
        if rows:
            at = min(max(index, 0), len(rows) - 1)
            self.current.selected, self.current.index = rows[at].key, at

    def line(self) -> int:
        """The line cursor of a retro view (0 elsewhere): the line ``enter`` acts on."""
        slot = self.current
        count = len(self.detail_lines()) if slot.kind == "retro" else 0
        slot.line = min(max(slot.line, 0), max(count - 1, 0))
        return slot.line

    def move_line(self, index: int) -> None:
        slot = self.current
        count = len(self.detail_lines()) if slot.kind == "retro" else 0
        slot.line = min(max(index, 0), max(count - 1, 0))
        self.note = None

    def selected(self) -> Row | None:
        at = self.cursor()
        return None if at < 0 else self.visible()[at]

    def detail_lines(self) -> tuple[DetailLine, ...]:
        """The detail pane: the whole document of a session or retro view, else the selected
        row's fields. Built once per document (or row) and cached."""
        slot = self.current
        if slot.kind in DETAIL_VIEWS:
            source, key = slot.document, None
        else:
            row = self.selected()
            source, key = (None, None) if row is None else (row.raw, row.key)
        if source is None:
            return ()
        found = slot.lines.get(key)
        if found is None:
            out: list[DetailLine] = []
            flatten(source, "", out, session_refs=slot.kind == "retro")
            found = slot.lines[key] = tuple(out)
        return found

    # -- navigation -------------------------------------------------------------------------------

    def _find(self, key: Hashable) -> Row | None:
        return next((r for r in self.rows() if r.key == key), None)

    def activate(self, key: Hashable = None) -> Outcome:
        """``enter`` on a row (the selected one, or the row with ``key``): a usage row drills, a
        session or retro row opens its detail view. A row that cannot narrow is shown in the
        detail pane and the note says why."""
        self._changed()
        slot = self.current
        if slot.kind == "retro":
            lines = self.detail_lines()
            found = lines[self.line()].session_id if lines else None
            if found is None:
                self.note = "no session ref on this line"
                return Outcome("shown", self.note)
            return self.open_session(found)
        if slot.kind in DETAIL_VIEWS:
            return Outcome("none")
        row = self.selected() if key is None else self._find(key)
        if row is None:
            return Outcome("none")
        if slot.kind == "usage":
            return self._drill(row)
        return self._open("session" if slot.kind == "sessions" else "retro", str(row.key))

    def open_session(self, session_id: str) -> Outcome:
        """``enter`` on a session ref of a retro view."""
        self._changed()
        return self._open("session", session_id)

    def _open(self, kind: Literal["session", "retro"], ident: str) -> Outcome:
        try:
            (readdocs.ShowRequest if kind == "session" else readdocs.RetroShowRequest)(ident)
        except errors.CliError as exc:
            return self._refuse(f"cannot open: {exc.message}")
        self._stack.append(_Slot(kind, ident))
        return Outcome(kind)

    def _refuse(self, why: str) -> Outcome:
        self.note = f"does not narrow: {why}"
        return Outcome("shown", self.note)

    def _drill(self, row: Row) -> Outcome:
        keys = tuple(row.key)  # type: ignore[arg-type]
        if "session" in self.by:  # a session row is the session itself
            found = keys[self.by.index("session")]
            if found is None:
                return self._refuse("a missing key has no filter")
            return self._open("session", found)
        filters = self.filters
        window: tuple[datetime, datetime] | None = None
        since, until = self.usage_window()
        notes: list[str] = []
        finer: list[str] = []
        for dim, key in zip(self.by, keys, strict=True):
            if key is None:
                return self._refuse("a missing key has no filter")
            if dim in TIME_DIMENSIONS:
                try:
                    start, end = bucket_window(key, dim, self.zone)  # type: ignore[arg-type]
                except ValueError:
                    return self._refuse(f"{dim} key is not a bucket")
                if (since is not None and since > start) or (until is not None and until < end):
                    notes.append("whole bucket, wider than the window")
                if window is not None:
                    start, end = max(window[0], start), min(window[1], end)
                    if start >= end:
                        return self._refuse("the buckets do not overlap")
                window = (start, end)
                finer.append(FINER[dim])
            elif dim == "project":
                filters = dataclasses.replace(filters, project=key)
                notes.append("includes subprojects")
            elif dim == "model":
                if key == derive.UNKNOWN_MODEL:
                    return self._refuse("the unknown model matches no session")
                filters = dataclasses.replace(filters, model=key)
                notes.append("all models of these sessions")
            elif dim in ("kind", "entrypoint"):
                filters = dataclasses.replace(filters, **{dim: key})
            elif dim.startswith("label="):
                name = dim.partition("=")[2]
                kept = tuple(p for p in filters.labels if p[0] != name)
                filters = dataclasses.replace(filters, labels=(*kept, (name, key)))
            else:
                return self._refuse(f"{dim} has no matching filter")
        by_next = ("day",) if finer and "session" not in finer else ("session",)
        since, until = window if window is not None else (since, until)
        try:
            readdocs.UsageRequest(by_next, filters, self.zone, since, until, LIMIT)
        except errors.CliError as exc:
            where = exc.details.get("field", "filter")
            return self._refuse(f"{where}: {exc.message}")
        self._frames.append(Frame(self.filters, self.window, self.by))
        self.filters, self.by = filters, by_next
        if window is not None:
            self.window = window
        self.note = "; ".join(dict.fromkeys(notes)) or None
        return Outcome("drilled", self.note)

    # -- the command line of the view -------------------------------------------------------------

    def _filter_words(self, line: _Line) -> list[str]:
        f = self.filters
        words: list[str] = []
        for flag, value in (("--project", f.project), ("--kind", f.kind)):
            if value is not None:
                words.append(line.attached(flag, value))
        for key, value in f.labels:
            words += ["--label", shlex.quote(f"{line.safe(key)}={line.safe(value)}")]
        for flag, value in (("--entrypoint", f.entrypoint), ("--model", f.model)):
            if value is not None:
                words.append(line.attached(flag, value))
        if f.include_self_improve:
            words.append("--include-self-improve")
        return words

    def cli_exact(self) -> bool:
        """True when ``cli_line()`` holds every value as it is in the request. False when
        ``one_line`` had to change one (a line break, a control or bidi character, a lone
        surrogate, a Unicode space): the line is then an approximation, and the widget shows it
        as such."""
        return self._compose()[1]

    def cli_line(self) -> str:
        """The command that gives the current view's document: display text, never run. Times are
        UTC instants; every value is sanitized and shell-quoted, and a filter value is attached
        to its flag (``--project=<value>``) so that a value that starts with ``-`` is still a
        value. The line can differ from a stored value (a Unicode space separator becomes a plain
        space): see ``cli_exact``."""
        return self._compose()[0]

    def _compose(self) -> tuple[str, bool]:
        slot = self.current
        line = _Line()
        words = ["session-audit"]
        if slot.kind == "usage":
            words += ["usage", "--by", shlex.quote(",".join(line.safe(d) for d in self.by))]
            if self.window is not None:
                words += ["--since", format_timestamp(self.window[0])]
                words += ["--until", format_timestamp(self.window[1])]
            elif self.days is not None:
                words += ["--since", f"{self.days}d"]
            words += self._filter_words(line)
            name = getattr(self.zone, "key", None)
            if name is not None and name != self.ctx.settings.time_zone:
                words.append(line.attached("--tz", name))
        elif slot.kind == "sessions":
            words += ["sessions", "--sort", self.sort]
            if self.window is not None:
                words += ["--since", format_timestamp(self.window[0])]
                words += ["--until", format_timestamp(self.window[1])]
            words += self._filter_words(line)
        elif slot.kind == "retros":
            words += ["retro", "list"]
            if self.retro_state is not None:
                words += ["--state", self.retro_state]
            if self.retro_session is not None:
                words.append(line.attached("--session", self.retro_session))
        else:
            assert slot.ident is not None
            words += ["show"] if slot.kind == "session" else ["retro", "show"]
            words.append(shlex.quote(line.safe(slot.ident)))
            return " ".join(words), line.exact
        words += ["--limit", str(LIMIT)]
        return " ".join(words), line.exact


class _Line:
    """The values of one command line: each is sanitized, and ``exact`` drops to False when
    ``one_line`` changed one."""

    def __init__(self) -> None:
        self.exact = True

    def safe(self, value: str) -> str:
        text = one_line(value)
        if text != value:
            self.exact = False
        return text

    def attached(self, flag: str, value: str) -> str:
        return f"{flag}={shlex.quote(self.safe(value))}"
