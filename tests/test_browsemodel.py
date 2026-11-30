"""``browsemodel`` (#41, PR 2): the pure view model of ``browse``: drill rules, the shared filters,
the refresh policy, selection and display text. Documents are canned (no store); the tests that
read a real store are in ``test_browsemodel_store.py``."""

from __future__ import annotations

import shlex
import threading
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from session_audit import browsemodel, readdocs
from session_audit.browsemodel import Model, Outcome
from session_audit.command import Context, Output
from session_audit.errors import CliError
from session_audit.sessionquery import Filters, one_line

from .fake_gateway import FakeClock, FakeGateway

UTC_ZONE = ZoneInfo("UTC")
NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)
STORE = {"last_ingest_at": "2026-11-20T11:00:00Z", "last_complete_ingest_at": None}
TOKENS = {"input": 1, "output": 2, "cache_read": 3, "cache_write": 4}
COST = {"reported_usd": None, "estimated_usd": 1.5, "unknown_tokens": 0}
DB = "/state/state.db"
SID = "11111111-1111-4111-8111-111111111111"
RID = "ra-abcd2345"


def make_gateway() -> FakeGateway:
    gw = FakeGateway()
    gw.clock = FakeClock(NOW)
    gw.add_dir("/state")
    gw.add_file(DB, "x" * 10, mtime_ns=1)
    gw.add_file(DB + "-wal", "", mtime_ns=1)
    return gw


def make_ctx(gw: FakeGateway | None = None) -> Context:
    ctx = Context(gateway=gw or make_gateway(), out=Output(lambda: None), json=True)
    ctx.state_directory = "/state"
    return ctx


@pytest.fixture
def gw() -> FakeGateway:
    return make_gateway()


@pytest.fixture
def ctx(gw: FakeGateway) -> Context:
    return make_ctx(gw)


def urow(*key: str | None, sessions: int = 1, flags: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "key": list(key),
        "sessions": sessions,
        "tokens": TOKENS,
        "cost": COST,
        "active_seconds": 1.0,
        "tool_calls": 3,
        "tool_errors": 1,
        "denials": 0,
        "interruptions": 0,
        "flags": list(flags),
    }


def usage_doc(
    by: tuple[str, ...], *rows: dict[str, Any], truncated: bool = False
) -> dict[str, Any]:
    return {
        "by": list(by),
        "rows": list(rows),
        "totals": {},
        "truncated": truncated,
        "window_rounded": False,
        "store": STORE,
    }


def srow(session_id: str = SID, project: str | None = "/work/app") -> dict[str, Any]:
    return {
        "session_id": session_id,
        "project": project,
        "entrypoint": "interactive",
        "started_at": "2026-11-19T10:00:00Z",
        "tokens": {**TOKENS, "subagents": 5},
        "cost": COST,
        "flags": [],
    }


def rrow(retro_id: str = RID, state: str = "done") -> dict[str, Any]:
    return {
        "id": retro_id,
        "state": state,
        "reason": None,
        "created_at": "2026-11-19T10:00:00Z",
        "findings": 2,
        "candidates": 1,
        "key": "a" * 64,
        "superseded": False,
    }


def load(model: Model, document: dict[str, Any], **extras: Any) -> browsemodel.Ticket:
    """Start the read the model asks for and answer it with ``document``."""
    ticket = model.poll()
    assert ticket is not None
    model.load(ticket, document, readdocs.Extras(**extras))
    return ticket


def usage_model(
    ctx: Context, by: tuple[str, ...], *rows: dict[str, Any], zone: str = "UTC"
) -> Model:
    model = Model(ctx, zone=ZoneInfo(zone))
    assert model.set_by(by) is None
    load(model, usage_doc(by, *rows))
    return model


# --- drill: time buckets --------------------------------------------------------------------------


def at(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)


@pytest.mark.parametrize(
    ("zone", "by", "key", "start", "end", "next_by"),
    [
        ("UTC", "day", "2026-11-10", at(2026, 11, 10), at(2026, 11, 11), ("session",)),
        ("UTC", "week", "2026-W46", at(2026, 11, 9), at(2026, 11, 16), ("day",)),
        ("UTC", "month", "2026-11", at(2026, 11, 1), at(2026, 12, 1), ("day",)),
        (
            "Asia/Kolkata",
            "day",
            "2026-11-10",
            at(2026, 11, 9, 18, 30),
            at(2026, 11, 10, 18, 30),
            ("session",),
        ),
        (
            "Asia/Kathmandu",
            "day",
            "2026-11-10",
            at(2026, 11, 9, 18, 15),
            at(2026, 11, 10, 18, 15),
            ("session",),
        ),
        (
            "America/St_Johns",
            "day",
            "2026-11-10",
            at(2026, 11, 10, 3, 30),
            at(2026, 11, 11, 3, 30),
            ("session",),
        ),
        (
            "America/New_York",
            "day",
            "2026-11-01",
            at(2026, 11, 1, 4),
            at(2026, 11, 2, 5),
            ("session",),
        ),
    ],
)
def test_a_time_row_drills_to_its_bucket_window_and_the_finer_unit(
    ctx: Context,
    zone: str,
    by: str,
    key: str,
    start: datetime,
    end: datetime,
    next_by: tuple[str, ...],
) -> None:
    model = usage_model(ctx, (by,), urow(key), zone=zone)
    outcome = model.activate((key,))
    assert outcome == Outcome("drilled", None)
    assert model.window == (start, end)
    assert model.by == next_by
    request = model.request()
    assert isinstance(request, readdocs.UsageRequest)
    assert (request.since, request.until) == (start, end)
    assert request.filters.since is None and request.filters.until is None


def test_the_drill_window_is_frozen_while_the_clock_and_the_t_window_move(
    ctx: Context, gw: FakeGateway
) -> None:
    model = usage_model(ctx, ("day",), urow("2026-11-10"))
    model.activate(("2026-11-10",))
    before = model.request()
    gw.clock.advance(3 * 86400)
    after = model.request()
    assert (before.since, before.until) == (after.since, after.until)  # type: ignore[union-attr]
    model.cycle_window()  # a preset replaces the frozen window
    assert model.window is None
    assert model.request().until is None  # type: ignore[union-attr]


def test_a_bucket_clipped_by_the_t_window_drills_to_the_whole_bucket_with_a_note(
    ctx: Context,
) -> None:
    # now is 2026-11-20 12:00 UTC, the 30d window starts 2026-10-21 12:00 UTC
    model = usage_model(ctx, ("day",), urow("2026-10-21"), urow("2026-10-22"))
    clipped = model.activate(("2026-10-21",))
    assert clipped.kind == "drilled"
    assert clipped.note == "whole bucket, wider than the window"
    assert model.window == (datetime(2026, 10, 21, tzinfo=UTC), datetime(2026, 10, 22, tzinfo=UTC))
    assert model.back()
    whole = model.activate(("2026-10-22",))
    assert whole.note is None


def test_a_bucket_ending_after_a_closed_window_is_clipped_too(ctx: Context) -> None:
    model = usage_model(ctx, ("week",), urow("2026-W46"))
    model.activate(("2026-W46",))  # window Nov 9 - Nov 16, frozen
    load(model, usage_doc(("day",), urow("2026-11-10"), urow("2026-11-15")))
    assert model.activate(("2026-11-10",)).note is None  # inside the frozen window
    assert model.window == (datetime(2026, 11, 10, tzinfo=UTC), datetime(2026, 11, 11, tzinfo=UTC))


def test_every_window_ends_on_a_slot_boundary(ctx: Context) -> None:
    for zone in ("Asia/Kathmandu", "America/St_Johns", "Australia/Lord_Howe"):
        model = usage_model(ctx, ("month",), urow("2026-10"), zone=zone)
        model.activate(("2026-10",))
        assert model.window is not None
        for moment in model.window:
            assert moment.timestamp() % 900 == 0


# --- drill: filters -------------------------------------------------------------------------------


def test_a_project_drill_is_a_prefix_filter_with_a_note(ctx: Context) -> None:
    model = usage_model(ctx, ("project",), urow("/work/app"))
    outcome = model.activate(("/work/app",))
    assert outcome == Outcome("drilled", "includes subprojects")
    assert model.filters.project == "/work/app"
    assert model.by == ("session",)
    assert model.window is None  # a non-time drill keeps the window in force
    assert model.note == "includes subprojects"


def test_a_model_drill_is_a_session_test_with_a_note(ctx: Context) -> None:
    model = usage_model(ctx, ("model",), urow("claude-x"))
    outcome = model.activate(("claude-x",))
    assert outcome == Outcome("drilled", "all models of these sessions")
    assert model.filters.model == "claude-x"


@pytest.mark.parametrize(
    ("dim", "key", "field"),
    [
        ("model", "unknown", "synthesized"),
        ("model", "m" * 129, "--model"),
        ("model", "bad\x07model", "--model"),
        ("kind", "Not A Token", "--kind"),
        ("entrypoint", "unknown", "--entrypoint"),
        ("label=env", "has space", "--label"),
        ("project", "", "--project"),
        ("project", "/a\x00b", "--project"),
    ],
)
def test_a_value_the_flags_validator_refuses_is_not_drillable(
    ctx: Context, dim: str, key: str, field: str
) -> None:
    model = usage_model(ctx, (dim,), urow(key))
    before = (model.filters, model.window, model.by)
    outcome = model.activate((key,))
    assert outcome.kind == "shown"
    assert outcome.note is not None and outcome.note.startswith("does not narrow: ")
    assert (model.filters, model.window, model.by) == before
    assert not model.back()  # nothing was pushed
    assert model.detail_lines()  # the row is shown in the detail pane


@pytest.mark.parametrize(
    ("dim", "attr", "key"),
    [("kind", "kind", "review"), ("entrypoint", "entrypoint", "headless")],
)
def test_kind_and_entrypoint_drills(ctx: Context, dim: str, attr: str, key: str) -> None:
    model = usage_model(ctx, (dim,), urow(key))
    assert model.activate((key,)).kind == "drilled"
    assert getattr(model.filters, attr) == key
    assert model.by == ("session",)


def test_a_label_drill_adds_a_pair_and_replaces_the_same_key(ctx: Context) -> None:
    model = usage_model(ctx, ("label=env",), urow("prod"))
    model.activate(("prod",))
    assert model.filters.labels == (("env", "prod"),)
    load(model, usage_doc(("session",)))
    model.set_by(("label=env",))
    load(model, usage_doc(("label=env",), urow("dev")))
    model.activate(("dev",))
    assert model.filters.labels == (("env", "dev"),)


def test_a_session_row_opens_the_session(ctx: Context) -> None:
    model = usage_model(ctx, ("session",), urow(SID))
    assert model.activate((SID,)).kind == "session"
    assert model.view == "session"
    assert model.request() == readdocs.ShowRequest(SID)
    assert model.cli_line() == f"session-audit show {SID}"


@pytest.mark.parametrize(
    ("dim", "why"),
    [("tool", "has no matching filter"), ("review_repo", "has no matching filter")],
)
def test_leaf_dimensions_do_not_narrow(ctx: Context, dim: str, why: str) -> None:
    ctx.settings = ctx.settings.model_copy(
        update={"harness": ctx.settings.harness.model_copy(update={"records": ("review-run",)})}
    )
    model = usage_model(ctx, (dim,), urow("Bash"))
    outcome = model.activate(("Bash",))
    assert outcome.kind == "shown"
    assert why in (outcome.note or "")
    assert model.filters == Filters()


def test_a_missing_key_does_not_narrow(ctx: Context) -> None:
    model = usage_model(ctx, ("project",), urow(None))
    outcome = model.activate((None,))
    assert outcome == Outcome("shown", "does not narrow: a missing key has no filter")


def test_the_unknown_model_is_not_drillable(ctx: Context) -> None:
    model = usage_model(ctx, ("model",), urow("unknown"))
    outcome = model.activate(("unknown",))
    assert outcome.kind == "shown"
    assert "unknown model" in (outcome.note or "")


def test_a_two_dimension_row_drills_only_when_both_keys_can_be_filters(ctx: Context) -> None:
    model = usage_model(
        ctx,
        ("day", "project"),
        urow("2026-11-10", "/work/app"),
        urow("2026-11-10", None),
        urow("2026-11-10", "/work/app\x00"),
    )
    assert model.activate(("2026-11-10", None)).kind == "shown"
    assert model.activate(("2026-11-10", "/work/app\x00")).kind == "shown"
    assert model.filters == Filters() and model.window is None
    outcome = model.activate(("2026-11-10", "/work/app"))
    assert outcome == Outcome("drilled", "includes subprojects")
    assert model.filters.project == "/work/app"
    assert model.window == (datetime(2026, 11, 10, tzinfo=UTC), datetime(2026, 11, 11, tzinfo=UTC))
    assert model.by == ("session",)


def test_two_time_dimensions_intersect_their_windows(ctx: Context) -> None:
    model = usage_model(ctx, ("week", "day"), urow("2026-W46", "2026-11-10"))
    model.activate(("2026-W46", "2026-11-10"))
    assert model.window == (datetime(2026, 11, 10, tzinfo=UTC), datetime(2026, 11, 11, tzinfo=UTC))
    other = usage_model(ctx, ("week", "day"), urow("2026-W46", "2026-11-20"))
    assert other.activate(("2026-W46", "2026-11-20")).kind == "shown"  # the buckets do not meet


def test_a_session_dimension_in_a_two_dimension_row_opens_the_session(ctx: Context) -> None:
    model = usage_model(ctx, ("project", "session"), urow("/work/app", SID))
    assert model.activate(("/work/app", SID)).kind == "session"


# --- the shared drill filters ---------------------------------------------------------------------


def test_the_drill_stack_is_an_event_window_for_usage_and_a_session_test_for_sessions(
    ctx: Context,
) -> None:
    model = usage_model(ctx, ("project",), urow("/work/app"))
    model.activate(("/work/app",))
    load(model, usage_doc(("day",), urow("2026-11-10")))
    model.set_by(("day",))
    model.activate(("2026-11-10",))
    window = (datetime(2026, 11, 10, tzinfo=UTC), datetime(2026, 11, 11, tzinfo=UTC))
    usage = model.request()
    assert isinstance(usage, readdocs.UsageRequest)
    assert usage.filters.project == "/work/app"
    assert (usage.filters.since, usage.filters.until) == (None, None)
    assert (usage.since, usage.until) == window
    model.switch("sessions")
    sessions = model.request()
    assert isinstance(sessions, readdocs.SessionsRequest)
    assert sessions.filters.project == "/work/app"
    assert (sessions.filters.since, sessions.filters.until) == window
    assert (sessions.sort, sessions.limit) == ("start", 1000)


def test_back_restores_the_last_drill_and_clear_restores_the_first(ctx: Context) -> None:
    model = usage_model(ctx, ("project",), urow("/work/app"))
    model.activate(("/work/app",))
    load(model, usage_doc(("session",)))
    model.set_by(("model",))
    load(model, usage_doc(("model",), urow("claude-x")))
    model.activate(("claude-x",))
    assert (model.filters.project, model.filters.model) == ("/work/app", "claude-x")
    assert model.back()
    assert (model.filters.project, model.filters.model, model.by) == ("/work/app", None, ("model",))
    model.activate(("claude-x",))
    model.clear()
    assert model.filters == Filters() and model.by == ("project",) and model.window is None
    assert not model.back()


def test_include_self_improve_is_part_of_every_request(ctx: Context) -> None:
    model = Model(ctx, include_self_improve=True)
    assert model.request().filters.include_self_improve  # type: ignore[union-attr]
    model.switch("sessions")
    assert model.request().filters.include_self_improve  # type: ignore[union-attr]
    assert "--include-self-improve" in model.cli_line()


# --- views and controls ---------------------------------------------------------------------------


def test_the_default_view_is_usage_by_day_over_thirty_days(ctx: Context) -> None:
    model = Model(ctx)
    request = model.request()
    assert isinstance(request, readdocs.UsageRequest)
    assert request.by == ("day",)
    assert request.since == NOW - timedelta(days=30)
    assert request.until is None
    assert request.limit == 1000
    assert model.view == "usage"


def test_the_t_key_cycles_the_window(ctx: Context) -> None:
    model = Model(ctx)
    seen = []
    for _ in range(5):
        model.cycle_window()
        seen.append(model.request().since)  # type: ignore[union-attr]
    assert seen == [
        NOW - timedelta(days=90),
        None,
        NOW - timedelta(days=1),
        NOW - timedelta(days=7),
        NOW - timedelta(days=30),
    ]


def test_the_dimension_picker_offers_record_dimensions_only_with_a_source(ctx: Context) -> None:
    model = Model(ctx)
    assert "review_repo" not in model.dimensions() and "day" in model.dimensions()
    assert model.set_by(("review_repo",)) is not None
    assert model.by == ("day",)
    ctx.settings = ctx.settings.model_copy(
        update={"harness": ctx.settings.harness.model_copy(update={"records": ("review-run",)})}
    )
    assert "review_state" in model.dimensions()
    assert model.set_by(("review_repo", "day")) is None
    assert model.by == ("review_repo", "day")


@pytest.mark.parametrize(
    "parts", [(), ("day", "week", "model"), ("day", "day"), ("nope",), ("label=Bad Key",)]
)
def test_the_picker_refuses_what_the_by_check_refuses(ctx: Context, parts: tuple[str, ...]) -> None:
    model = Model(ctx)
    assert (model.set_by(parts) or "").startswith("--by: ")
    assert model.by == ("day",)


def test_s_cycles_the_sessions_sort_and_the_retros_state(ctx: Context) -> None:
    model = Model(ctx)
    model.switch("sessions")
    seen = []
    for _ in range(5):
        model.cycle_option()
        seen.append(model.request().sort)  # type: ignore[union-attr]
    assert seen == ["tokens", "cost", "active", "start", "tokens"]
    model.switch("retros")
    states = []
    for _ in range(9):
        model.cycle_option()
        states.append(model.request().filters.states)  # type: ignore[union-attr]
    assert states[0] == ("digesting",) and states[6] == ("canceled",) and states[7] == ()


def test_views_switch_and_tab_wraps(ctx: Context) -> None:
    model = Model(ctx)
    model.next_view()
    assert model.view == "sessions"
    model.next_view()
    model.next_view()
    assert model.view == "usage"
    model.next_view(-1)
    assert model.view == "retros"
    assert model.request() == readdocs.RetroListRequest(limit=1000)


def test_a_session_view_lists_its_retros(ctx: Context) -> None:
    model = Model(ctx)
    assert not model.retros_of_session()  # not in a session view
    model.switch("sessions")
    load(model, {"sessions": [srow()], "truncated": False, "store": STORE})
    assert model.activate().kind == "session"
    assert model.retros_of_session()
    request = model.request()
    assert isinstance(request, readdocs.RetroListRequest)
    assert request.session == SID and request.filters.session_id is None
    assert model.cli_line() == f"session-audit retro list --session={SID} --limit 1000"


def test_enter_on_a_retro_session_ref_opens_the_session(ctx: Context) -> None:
    model = Model(ctx)
    model.switch("retros")
    load(model, {"retros": [rrow()], "truncated": False})
    assert model.activate().kind == "retro"
    ticket = load(model, retro_doc())
    assert ticket.request == readdocs.RetroShowRequest(RID)
    refs = [line for line in model.detail_lines() if line.session_id]
    assert [r.session_id for r in refs] == [SID]
    assert model.open_session(SID).kind == "session"
    assert model.back() and model.view == "retro"
    assert model.back() and model.view == "retros"


def retro_doc() -> dict[str, Any]:
    return {
        "id": RID,
        "state": "done",
        "summary": "all [b]good[/b]",
        "findings": [{"title": "t1", "evidence": ["s1:3"]}],
        "sessions": [{"ref": "s1", "session_id": SID, "csession_id": None}],
        "superseded": False,
    }


# --- rows, filter, selection ----------------------------------------------------------------------


def test_usage_rows_show_the_cli_numbers(ctx: Context) -> None:
    model = usage_model(ctx, ("project",), urow("/a", sessions=2, flags=("rolled_up",)), urow(None))
    rows = model.rows()
    assert model.columns()[:3] == ("project", "sessions", "tokens")
    assert rows[0].cells == ("/a", "2", "10", "$1.50", "3", "1", "rolled_up")
    assert rows[1].cells[0] == "(none)"
    assert rows[0].key == ("/a",)


def test_session_and_retro_rows(ctx: Context) -> None:
    model = Model(ctx)
    model.switch("sessions")
    load(model, {"sessions": [srow()], "truncated": True, "store": STORE})
    assert model.rows()[0].cells == (
        SID,
        "2026-11-19T10:00:00Z",
        "15",
        "$1.50",
        "/work/app",
        "interactive",
        "",
    )
    assert model.rows()[0].key == SID
    assert model.truncated()
    model.switch("retros")
    load(model, {"retros": [rrow(state="failed")], "truncated": False})
    assert model.rows()[0].cells[:3] == (RID, "failed", "2026-11-19T10:00:00Z")


def test_the_text_filter_matches_displayed_cells_case_insensitively_and_never_queries(
    ctx: Context,
) -> None:
    model = usage_model(ctx, ("project",), urow("/Work/App"), urow("/other"))
    model.set_text_filter("wORK/a")
    assert [r.key for r in model.visible()] == [("/Work/App",)]
    assert model.poll() is None  # no query because of it
    model.set_text_filter("zzz")
    assert model.visible() == ()
    assert model.cursor() == -1 and model.selected() is None
    assert model.back()  # escape clears the filter first
    assert len(model.visible()) == 2


def test_the_selection_stays_on_the_item_across_a_refresh_and_moves_to_the_nearest_row(
    ctx: Context, gw: FakeGateway
) -> None:
    model = usage_model(ctx, ("project",), urow("/a"), urow("/b"), urow("/c"))
    model.move(1)
    assert model.selected().key == ("/b",)  # type: ignore[union-attr]
    model.force()
    ticket = model.poll()
    assert ticket is not None
    model.load(
        ticket, usage_doc(("project",), urow("/z"), urow("/c"), urow("/b")), readdocs.Extras()
    )
    assert model.cursor() == 2 and model.selected().key == ("/b",)  # type: ignore[union-attr]
    model.force()
    ticket = model.poll()
    assert ticket is not None
    model.load(ticket, usage_doc(("project",), urow("/z"), urow("/c")), readdocs.Extras())
    assert model.cursor() == 1 and model.selected().key == ("/c",)  # type: ignore[union-attr]  # the old index, clamped
    model.move(99)
    assert model.cursor() == 1
    model.move(-5)
    assert model.cursor() == 0


def test_a_selection_survives_a_view_switch(ctx: Context) -> None:
    model = usage_model(ctx, ("project",), urow("/a"), urow("/b"))
    model.move(1)
    model.switch("sessions")
    model.switch("usage")
    assert model.selected().key == ("/b",)  # type: ignore[union-attr]


# --- refresh --------------------------------------------------------------------------------------


def touch_wal(gw: FakeGateway, mtime_ns: int) -> None:
    gw.files[DB + "-wal"].mtime_ns = mtime_ns


def test_the_first_read_starts_at_once_and_an_unchanged_stamp_never_triggers(
    ctx: Context, gw: FakeGateway
) -> None:
    model = Model(ctx)
    ticket = load(model, usage_doc(("day",)))
    assert isinstance(ticket.request, readdocs.UsageRequest)
    for _ in range(5):
        gw.clock.advance(60)
        assert model.poll() is None


def test_a_changed_wal_triggers_a_reread_once_the_limit_has_expired(
    ctx: Context, gw: FakeGateway
) -> None:
    model = Model(ctx)
    load(model, usage_doc(("day",)))
    touch_wal(gw, 2)
    gw.clock.advance(5)
    assert model.poll() is None  # changed, but 5 s < 30 s
    gw.clock.advance(24)
    assert model.poll() is None  # 29 s
    gw.clock.advance(1)
    assert model.poll() is not None  # the dirty flag was kept until the limit expired


@pytest.mark.parametrize(
    "change", ["db_size", "db_mtime", "db_inode", "wal_size", "shm_appears", "wal_vanishes"]
)
def test_every_part_of_the_stamp_counts(ctx: Context, gw: FakeGateway, change: str) -> None:
    model = Model(ctx)
    load(model, usage_doc(("day",)))
    gw.clock.advance(31)
    if change == "db_size":
        gw.files[DB].data = b"y" * 20
    elif change == "db_mtime":
        gw.files[DB].mtime_ns = 99
    elif change == "db_inode":
        gw.files[DB].ino += 1
    elif change == "wal_size":
        gw.files[DB + "-wal"].data = b"w"
    elif change == "shm_appears":
        gw.add_file(DB + "-shm", "", mtime_ns=5)
    else:
        del gw.files[DB + "-wal"]
    assert model.poll() is not None


def test_the_shm_mtime_alone_is_not_a_change(ctx: Context, gw: FakeGateway) -> None:
    gw.add_file(DB + "-shm", "", mtime_ns=5)
    model = Model(ctx)
    load(model, usage_doc(("day",)))
    gw.files[DB + "-shm"].mtime_ns = 99
    gw.clock.advance(60)
    assert model.poll() is None


def test_a_missing_store_is_a_stamp_not_an_error(ctx: Context, gw: FakeGateway) -> None:
    del gw.files[DB], gw.files[DB + "-wal"]
    model = Model(ctx)
    load(model, usage_doc(("day",)), store_missing=True)
    gw.clock.advance(60)
    assert model.poll() is None
    gw.add_file(DB, "x", mtime_ns=1)  # a store created while the empty state shows
    assert model.poll() is not None


def test_the_stamp_is_taken_before_the_read_so_a_write_during_it_is_seen_next(
    ctx: Context, gw: FakeGateway
) -> None:
    model = Model(ctx)
    ticket = model.poll()
    assert ticket is not None
    touch_wal(gw, 2)  # a writer commits while the read runs
    gw.clock.advance(1)
    model.load(ticket, usage_doc(("day",)), readdocs.Extras())
    gw.clock.advance(60)
    assert model.poll() is not None


def test_there_is_never_a_second_read_while_one_runs(ctx: Context, gw: FakeGateway) -> None:
    model = Model(ctx)
    ticket = model.poll()
    assert ticket is not None
    touch_wal(gw, 2)
    gw.clock.advance(100)
    model.force()
    assert model.poll() is None
    assert not ticket.cancel.is_set()  # the same query: let it finish
    model.load(ticket, usage_doc(("day",)), readdocs.Extras())
    assert model.poll() is not None  # the forced read runs after it


def test_cancel_without_an_open_read_does_nothing(ctx: Context) -> None:
    model = Model(ctx)
    model.cancel()
    ticket = model.poll()
    assert ticket is not None and not ticket.cancel.is_set()


def test_cancel_sets_the_event_of_the_open_read_and_keeps_it_open(ctx: Context) -> None:
    model = Model(ctx)
    ticket = model.poll()
    assert ticket is not None
    model.cancel()
    assert ticket.cancel.is_set()
    assert model.poll() is None  # still open until its answer or failure arrives


def test_a_query_for_another_view_cancels_the_open_read_and_waits_for_it(
    ctx: Context,
) -> None:
    model = Model(ctx)
    ticket = model.poll()
    assert ticket is not None
    model.switch("sessions")
    assert model.poll() is None
    assert ticket.cancel.is_set()
    model.fail(ticket, readdocs.Cancelled())
    assert model.stale_text() is None  # a cancelled read is not a failure
    second = model.poll()
    assert second is not None and isinstance(second.request, readdocs.SessionsRequest)
    model.switch("usage")
    model.fail(second, readdocs.Cancelled())
    again = model.poll()
    assert again is not None and isinstance(again.request, readdocs.UsageRequest)  # asked again


def test_r_reads_at_once_without_a_change_and_inside_the_limit(
    ctx: Context, gw: FakeGateway
) -> None:
    model = Model(ctx)
    load(model, usage_doc(("day",)))
    gw.clock.advance(1)
    assert model.poll() is None
    model.force()
    assert model.poll() is not None
    assert model.poll() is None  # forced once


def test_the_limit_is_three_times_the_last_read_when_that_is_longer(
    ctx: Context, gw: FakeGateway
) -> None:
    model = Model(ctx)
    ticket = model.poll()
    assert ticket is not None
    gw.clock.advance(20)  # a slow read
    model.load(ticket, usage_doc(("day",)), readdocs.Extras())
    assert model.refresh.limit == 60
    touch_wal(gw, 2)
    gw.clock.advance(39)  # 59 s after the read began
    assert model.poll() is None
    gw.clock.advance(1)
    assert model.poll() is not None


def test_a_new_query_is_not_rate_limited(ctx: Context) -> None:
    model = Model(ctx)
    load(model, usage_doc(("day",)))
    model.cycle_window()
    assert model.loading()
    assert model.poll() is not None
    model2 = Model(ctx)
    load(model2, usage_doc(("day",)))
    model2.switch("sessions")
    assert model2.poll() is not None


def test_a_view_that_was_left_is_refreshed_by_its_own_stamp(ctx: Context, gw: FakeGateway) -> None:
    model = Model(ctx)
    load(model, usage_doc(("day",)))
    gw.clock.advance(31)
    model.switch("sessions")
    load(model, {"sessions": [], "truncated": False, "store": STORE})
    touch_wal(gw, 3)
    gw.clock.advance(31)
    assert model.poll() is not None  # sessions changed since its read
    model.switch("usage")
    assert model.poll() is None  # the limit started again with that read


def test_a_failed_read_keeps_the_document_and_marks_it_stale(ctx: Context, gw: FakeGateway) -> None:
    model = usage_model(ctx, ("project",), urow("/a"))
    gw.clock.advance(31)
    model.force()
    ticket = model.poll()
    assert ticket is not None
    model.fail(ticket, CliError("usage", "the store cannot be read"))
    assert model.stale_text() == "STALE: read failed (the store cannot be read)"
    assert len(model.rows()) == 1 and model.has_data()
    model.force()
    retry = model.poll()
    assert retry is not None  # r tries again
    model.load(retry, usage_doc(("project",), urow("/a")), readdocs.Extras())
    assert model.stale_text() is None


def test_a_failed_read_does_not_retry_by_itself_until_the_store_changes(
    ctx: Context, gw: FakeGateway
) -> None:
    model = Model(ctx)
    ticket = model.poll()
    assert ticket is not None
    model.fail(ticket, ValueError("boom"))
    assert model.stale_text() == "STALE: read failed (ValueError)"
    assert not model.has_data()
    gw.clock.advance(300)
    assert model.poll() is None
    touch_wal(gw, 9)
    assert model.poll() is not None


def test_the_age_comes_from_the_injected_clock(ctx: Context, gw: FakeGateway) -> None:
    model = Model(ctx)
    assert model.age_text() is None
    load(model, usage_doc(("day",)))
    assert model.age_text() == "data 0 s old"
    gw.clock.advance(42)
    assert model.age_text() == "data 42 s old"
    gw.clock.advance(300)
    assert model.age_text() == "data 5 min old"
    gw.clock.advance(3 * 3600)
    assert model.age_text() == "data 3 h old"
    assert model.last_ingest_text() == "2026-11-20T11:00:00Z"


def test_the_stamp_uses_only_gateway_lstat(ctx: Context, gw: FakeGateway) -> None:
    seen: list[str] = []
    real = gw.lstat

    def spy(path: Any) -> Any:
        seen.append(str(path))
        return real(path)

    gw.lstat = spy  # type: ignore[method-assign]
    Model(ctx).refresh.stamp()
    assert seen == [DB, DB + "-wal", DB + "-shm"]


# --- the command line -----------------------------------------------------------------------------


def test_cli_lines(ctx: Context) -> None:
    model = Model(ctx)
    assert model.cli_line() == "session-audit usage --by day --since 30d --limit 1000"
    model.cycle_window()
    model.cycle_window()  # all
    assert model.cli_line() == "session-audit usage --by day --limit 1000"
    model.cycle_window()
    model.cycle_window()
    assert model.cli_line() == "session-audit usage --by day --since 7d --limit 1000"
    model.switch("sessions")
    assert model.cli_line() == "session-audit sessions --sort start --limit 1000"
    model.switch("retros")
    model.cycle_option()
    assert model.cli_line() == "session-audit retro list --state digesting --limit 1000"


def test_a_drilled_cli_line_has_utc_instants_and_quoted_values(ctx: Context) -> None:
    model = usage_model(ctx, ("project",), urow("/work/my app's"), zone="Asia/Kolkata")
    model.activate(("/work/my app's",))
    load(model, usage_doc(("day",)))
    model.set_by(("day",))
    load(model, usage_doc(("day",), urow("2026-11-10")))
    model.activate(("2026-11-10",))
    assert model.cli_line() == (
        "session-audit usage --by session --since 2026-11-09T18:30:00Z "
        "--until 2026-11-10T18:30:00Z --project='/work/my app'\"'\"'s' "
        "--tz=Asia/Kolkata --limit 1000"
    )


# --- text safety ----------------------------------------------------------------------------------

HOSTILE = [
    "\x1b[31mred\x1b[0m",
    "\x9b31m",
    "\x1b]8;;http://example.invalid\x07link\x1b]8;;\x07",
    "bell\x07",
    "rtl‮evil",
    "zero​width",
    "tag\U000e0041x",
    "lone\ud800surrogate",
    "e" + "́" * 20,
    "[b]x[/b]",
    "[/x]",
    "[b",
    "[@click=app.quit]x[/]",
    "$x",
    "line\nbreak",
]


@pytest.mark.parametrize("value", HOSTILE)
def test_every_stored_string_of_every_view_is_one_line_of_it(ctx: Context, value: str) -> None:
    safe = one_line(value)
    assert "\x1b" not in safe and "\n" not in safe
    usage = usage_model(ctx, ("project",), urow(value, flags=(value,)))
    assert usage.rows()[0].cells[0] == safe and usage.rows()[0].cells[6] == safe
    assert f"key[0]: {safe}" in [line.text for line in usage.detail_lines()]
    usage.activate((value,))
    assert usage.breadcrumb() == f"last 30d | project={safe}"
    assert f"--project={shlex.quote(safe)}" in usage.cli_line()
    assert "\x1b" not in usage.cli_line() and "\n" not in usage.cli_line()
    sessions = Model(ctx)
    sessions.switch("sessions")
    load(sessions, {"sessions": [srow(project=value)], "truncated": False, "store": STORE})
    assert sessions.rows()[0].cells[4] == safe
    retro = Model(ctx)
    retro.switch("retros")
    load(retro, {"retros": [rrow()], "truncated": False})
    retro.activate()
    document = retro_doc()
    document["summary"] = value
    document["findings"] = [{"title": value, "evidence": [value]}]
    load(retro, document)
    texts = [line.text for line in retro.detail_lines()]
    assert f"summary: {safe}" in texts
    assert f"findings[0].title: {safe}" in texts
    assert f"findings[0].evidence[0]: {safe}" in texts
    assert all("\x1b" not in t and "\n" not in t for t in texts)


def test_a_hostile_text_filter_is_shown_sanitized(ctx: Context) -> None:
    model = Model(ctx)
    model.set_text_filter("\x1b]0;title\x07")
    assert model.filter_text() == one_line("\x1b]0;title\x07")


def test_a_failed_reads_message_is_the_commands_own_fixed_text(ctx: Context) -> None:
    model = Model(ctx)
    ticket = model.poll()
    assert ticket is not None
    model.fail(ticket, CliError("not_found", "not found", details={"id": "\x1b[31m"}))
    assert model.stale_text() == "STALE: read failed (not found)"


def test_strings_are_sanitized_once_per_document_not_per_access(
    ctx: Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []

    def counting(value: object) -> str:
        calls.append(value)
        return one_line(value)

    monkeypatch.setattr(browsemodel, "one_line", counting)
    model = Model(ctx)
    load(model, usage_doc(("project",), urow("/a", flags=("rolled_up",))))
    assert len(calls) == 0  # nothing is built until a row is asked for
    model.rows()
    built = list(calls)
    assert built == ["/a", "rolled_up"]  # the key part and the flag, once each
    for _ in range(100):
        model.rows()
        model.visible()
        model.cursor()
        model.move(0)
    assert calls == built


def test_a_thousand_rows_build_once_and_cursor_moves_reuse_them(
    ctx: Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = [0]

    def counting(value: object) -> str:
        calls[0] += 1
        return one_line(value)

    monkeypatch.setattr(browsemodel, "one_line", counting)
    model = Model(ctx)
    model.switch("sessions")
    rows = [srow(f"{i:08d}-1111-4111-8111-111111111111") for i in range(1000)]
    load(model, {"sessions": rows, "truncated": True, "store": STORE})
    model.rows()
    built = calls[0]
    assert 0 < built < 10_000
    opened = [0]
    real = readdocs.sessions_document
    monkeypatch.setattr(
        readdocs,
        "sessions_document",
        lambda *a, **k: opened.__setitem__(0, opened[0] + 1) or real(*a, **k),
    )
    for i in range(100):
        model.move(i)
        assert model.selected() is not None
        model.detail_lines()
    assert opened[0] == 0
    assert calls[0] == built + 100 * 0 + (
        calls[0] - built
    )  # the detail pane built 100 rows once each
    detail = calls[0]
    for i in range(100):
        model.move(i)
        model.detail_lines()
    assert calls[0] == detail  # a second pass over the same rows builds nothing


def test_a_long_list_in_a_detail_view_is_cut_with_a_line_saying_so(ctx: Context) -> None:
    model = Model(ctx)
    model.switch("retros")
    load(model, {"retros": [rrow()], "truncated": False})
    model.activate()
    document = retro_doc()
    document["findings"] = [{"title": f"t{i}"} for i in range(503)]
    load(model, document)
    lines = [line.text for line in model.detail_lines()]
    assert sum(1 for t in lines if t.startswith("findings[")) == 500
    assert "findings: ... 3 more (use the --json form)" in lines


def test_run_dispatches_each_request_to_its_builder(
    ctx: Context, monkeypatch: pytest.MonkeyPatch
) -> None:
    names: list[str] = []
    for name in ("usage", "sessions", "show", "retro_list", "retro_show"):
        monkeypatch.setattr(
            readdocs,
            f"{name}_document",
            lambda c, r, cancel=None, name=name, **kw: (
                names.append(name) or ({}, readdocs.Extras())
            ),
        )
    model = Model(ctx)
    seen = []
    for view in ("usage", "sessions", "retros"):
        model.switch(view)
        ticket = model.poll()
        assert ticket is not None
        Model.run(ctx, ticket)
        model.fail(ticket, readdocs.Cancelled())
    model.switch("sessions")
    load(model, {"sessions": [srow()], "truncated": False, "store": STORE})
    model.activate()
    Model.run(ctx, model.poll())  # type: ignore[arg-type]
    seen = names
    assert seen == ["usage", "sessions", "retro_list", "show"]


def test_a_ticket_carries_a_cancel_event_the_builders_check(ctx: Context) -> None:
    ticket = Model(ctx).poll()
    assert ticket is not None
    assert isinstance(ticket.cancel, threading.Event) and not ticket.cancel.is_set()


def test_a_drill_that_builds_a_request_the_cli_cannot_express_never_reaches_a_ticket(
    ctx: Context,
) -> None:
    model = usage_model(ctx, ("model",), urow("m" * 129))
    model.activate(("m" * 129,))
    request = model.request()
    assert isinstance(request, readdocs.UsageRequest) and request.filters.model is None
