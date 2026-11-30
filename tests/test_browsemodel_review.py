"""``browsemodel``, round 1 of the review (#41, PR 2): the cases that pin the refresh policy, the
selection, the drill notes and boundaries, the controls, the head and tail cut of a long list, the
per-view breadcrumb, ``cli_exact``, and every display site against hostile text. Documents are
canned (the store-backed cases are in ``test_browsemodel_store.py``)."""

from __future__ import annotations

import dataclasses
import shlex
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from session_audit import browsemodel, readdocs
from session_audit.browsemodel import Model, Outcome
from session_audit.command import Context
from session_audit.errors import CliError
from session_audit.sessionquery import one_line

from .fake_gateway import FakeClock, FakeGateway
from .test_browsemodel import (
    HOSTILE,
    SID,
    STORE,
    at,
    load,
    make_ctx,
    make_gateway,
    retro_doc,
    rrow,
    srow,
    touch_wal,
    urow,
    usage_doc,
    usage_model,
)


@pytest.fixture
def gw() -> FakeGateway:
    return make_gateway()


@pytest.fixture
def ctx(gw: FakeGateway) -> Context:
    return make_ctx(gw)


def reread(model: Model, document: dict[str, Any]) -> None:
    """A forced read, answered with ``document``."""
    model.force()
    load(model, document)


# --- the refresh policy: mutants the first tests let live ----------------------------------------


def test_a_forced_read_that_has_finished_does_not_force_another(
    ctx: Context, gw: FakeGateway
) -> None:
    model = Model(ctx)
    load(model, usage_doc(("day",)))
    gw.clock.advance(1)
    model.force()
    ticket = model.poll()
    assert ticket is not None
    model.load(ticket, usage_doc(("day",)), readdocs.Extras())
    assert model.poll() is None


def test_a_read_started_by_a_change_clears_the_dirty_flag(ctx: Context, gw: FakeGateway) -> None:
    model = Model(ctx)
    load(model, usage_doc(("day",)))
    touch_wal(gw, 2)
    gw.clock.advance(31)
    ticket = model.poll()
    assert ticket is not None  # started by the change
    model.load(ticket, usage_doc(("day",)), readdocs.Extras())
    for _ in range(2):
        gw.clock.advance(31)
        assert model.poll() is None


def test_a_cancelled_read_is_never_stale_and_keeps_the_last_document(
    ctx: Context,
) -> None:
    model = usage_model(ctx, ("project",), urow("/a"))
    model.force()
    ticket = model.poll()
    assert ticket is not None
    model.switch("sessions")
    assert model.poll() is None and ticket.cancel.is_set()
    model.fail(ticket, readdocs.Cancelled())
    model.switch("usage")  # the slot the cancelled read belonged to
    assert model.stale_text() is None
    assert model.has_data() and [r.key for r in model.rows()] == [("/a",)]
    assert model.poll() is not None  # asked again


def test_the_sessions_sort_is_part_of_the_query(ctx: Context) -> None:
    model = Model(ctx)
    model.switch("sessions")
    load(model, {"sessions": [srow()], "truncated": False, "store": STORE})
    assert model.poll() is None and not model.loading()
    model.cycle_option()
    assert model.loading()
    ticket = model.poll()
    assert ticket is not None
    assert ticket.request == readdocs.SessionsRequest(model.request().filters, "tokens", 1000)  # type: ignore[union-attr]


def test_a_change_of_ctime_alone_is_a_new_stamp(ctx: Context, gw: FakeGateway) -> None:
    ctime = [1]
    real = gw.lstat

    def spy(path: Any) -> Any:
        info = real(path)
        return SimpleNamespace(
            st_ino=info.st_ino,
            st_size=info.st_size,
            st_mtime_ns=info.st_mtime_ns,
            st_ctime_ns=ctime[0],
        )

    gw.lstat = spy  # type: ignore[method-assign]
    model = Model(ctx)
    load(model, usage_doc(("day",)))
    before = model.refresh.stamp()
    gw.clock.advance(31)
    assert model.poll() is None
    ctime[0] = 2
    assert model.refresh.stamp() != before
    assert model.poll() is not None


def test_the_detail_pane_shows_the_new_document_after_a_refresh(ctx: Context) -> None:
    model = Model(ctx)
    model.switch("retros")
    load(model, {"retros": [rrow()], "truncated": False})
    model.activate()
    load(model, {**retro_doc(), "summary": "first"})
    assert "summary: first" in [line.text for line in model.detail_lines()]
    reread(model, {**retro_doc(), "summary": "second"})
    texts = [line.text for line in model.detail_lines()]
    assert "summary: second" in texts and "summary: first" not in texts


def test_a_row_detail_is_rebuilt_after_a_refresh(ctx: Context) -> None:
    model = usage_model(ctx, ("project",), urow("/a", sessions=1))
    assert "sessions: 1" in [line.text for line in model.detail_lines()]
    reread(model, usage_doc(("project",), urow("/a", sessions=7)))
    assert "sessions: 7" in [line.text for line in model.detail_lines()]


# --- selection --------------------------------------------------------------------------------


def test_when_the_last_row_goes_the_selection_moves_to_the_new_last_row(ctx: Context) -> None:
    model = usage_model(ctx, ("project",), urow("/a"), urow("/b"), urow("/c"))
    model.move(2)
    reread(model, usage_doc(("project",), urow("/a"), urow("/b")))
    assert model.cursor() == 1
    assert model.selected().key == ("/b",)  # type: ignore[union-attr]


def test_when_a_middle_row_goes_the_selection_stays_at_its_index(ctx: Context) -> None:
    model = usage_model(ctx, ("project",), urow("/a"), urow("/b"), urow("/c"))
    model.move(1)
    reread(model, usage_doc(("project",), urow("/a"), urow("/c")))
    assert model.cursor() == 1
    assert model.selected().key == ("/c",)  # type: ignore[union-attr]


def test_when_an_early_row_goes_the_selection_does_not_jump_to_the_end(ctx: Context) -> None:
    model = usage_model(ctx, ("project",), urow("/a"), urow("/b"), urow("/c"), urow("/d"))
    model.move(1)
    reread(model, usage_doc(("project",), urow("/a"), urow("/c"), urow("/d")))
    assert model.cursor() == 1
    assert model.selected().key == ("/c",)  # type: ignore[union-attr]


# --- controls --------------------------------------------------------------------------------


def test_switching_a_view_clears_the_text_filter(ctx: Context) -> None:
    model = Model(ctx)
    model.set_text_filter("abc")
    model.switch("sessions")
    assert model.text == ""


def test_escape_clears_the_text_filter_then_the_detail_then_the_drill(ctx: Context) -> None:
    model = usage_model(ctx, ("project",), urow("/work/app"))
    model.activate(("/work/app",))
    load(model, usage_doc(("session",), urow(SID)))
    assert model.activate((SID,)).kind == "session"
    model.set_text_filter("x")
    assert model.back() and model.text == "" and model.view == "session"
    assert model.back() and model.view == "usage" and model.filters.project == "/work/app"
    assert model.back() and model.filters.project is None and model.by == ("project",)
    assert not model.back()


def test_enter_in_a_detail_view_does_nothing(ctx: Context) -> None:
    model = Model(ctx)
    model.switch("sessions")
    load(model, {"sessions": [srow()], "truncated": False, "store": STORE})
    assert model.activate().kind == "session"
    assert model.activate() == Outcome("none")
    assert model.activate(SID) == Outcome("none")
    assert model.view == "session" and not model.note


def test_c_clears_the_retro_session_filter_and_r_resets_the_retro_state(ctx: Context) -> None:
    model = Model(ctx)
    model.retro_state = "failed"
    model.switch("sessions")
    load(model, {"sessions": [srow()], "truncated": False, "store": STORE})
    model.activate()
    assert model.retros_of_session()
    assert (model.retro_session, model.retro_state) == (SID, None)
    model.clear()
    assert model.retro_session is None


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (0, "data 0 s old"),
        (119, "data 119 s old"),
        (120, "data 2 min old"),
        (7199, "data 119 min old"),
        (7200, "data 2 h old"),
        (86400, "data 24 h old"),
    ],
)
def test_age_text_boundaries(seconds: int, text: str) -> None:
    assert browsemodel.age_text(seconds) == text


# --- drill notes and boundaries ------------------------------------------------------------------


def test_a_window_edge_on_a_bucket_edge_is_not_a_clipped_bucket(
    ctx: Context, gw: FakeGateway
) -> None:
    gw.clock = FakeClock(at(2026, 11, 20))  # the 30d window starts 2026-10-21 00:00 UTC exactly
    model = usage_model(ctx, ("day",), urow("2026-10-21"))
    assert model.activate(("2026-10-21",)) == Outcome("drilled", None)


def test_a_frozen_window_edge_on_a_bucket_edge_is_not_a_clipped_bucket(ctx: Context) -> None:
    model = usage_model(ctx, ("week",), urow("2026-W46"))
    model.activate(("2026-W46",))  # frozen 2026-11-09 .. 2026-11-16
    load(model, usage_doc(("day",), urow("2026-11-09"), urow("2026-11-15")))
    assert model.activate(("2026-11-09",)).note is None  # starts on the window's start
    assert model.back()
    assert model.activate(("2026-11-15",)).note is None  # ends on the window's end


def test_buckets_that_only_touch_do_not_overlap(ctx: Context) -> None:
    model = usage_model(ctx, ("week", "day"), urow("2026-W46", "2026-11-16"))
    outcome = model.activate(("2026-W46", "2026-11-16"))
    assert outcome == Outcome("shown", "does not narrow: the buckets do not overlap")
    assert model.window is None and not model.back()
    before = usage_model(ctx, ("week", "day"), urow("2026-W46", "2026-11-08"))
    assert before.activate(("2026-W46", "2026-11-08")).kind == "shown"


def test_the_same_note_twice_is_said_once(ctx: Context) -> None:
    # now 2026-11-20 12:00 UTC: the 30d window starts 2026-10-21 12:00; both buckets are clipped
    model = usage_model(ctx, ("week", "day"), urow("2026-W43", "2026-10-21"))
    outcome = model.activate(("2026-W43", "2026-10-21"))
    assert outcome == Outcome("drilled", "whole bucket, wider than the window")


def test_notes_come_in_the_order_of_the_dimensions(ctx: Context) -> None:
    model = usage_model(ctx, ("project", "model"), urow("/work/app", "claude-x"))
    outcome = model.activate(("/work/app", "claude-x"))
    assert outcome.note == "includes subprojects; all models of these sessions"


@pytest.mark.parametrize(
    ("by", "key", "next_by"),
    [
        (("project", "week"), ("/work/app", "2026-W46"), ("day",)),
        (("project", "month"), ("/work/app", "2026-11"), ("day",)),
        (("project", "day"), ("/work/app", "2026-11-10"), ("session",)),
        (("week", "day"), ("2026-W46", "2026-11-10"), ("session",)),
        (("month", "week"), ("2026-11", "2026-W46"), ("day",)),
        (("project", "model"), ("/work/app", "claude-x"), ("session",)),
    ],
)
def test_the_next_dimension_after_a_two_dimension_drill(
    ctx: Context, by: tuple[str, ...], key: tuple[str, ...], next_by: tuple[str, ...]
) -> None:
    model = usage_model(ctx, by, urow(*key))
    assert model.activate(key).kind == "drilled"
    assert model.by == next_by


def test_a_non_time_drill_keeps_the_window_and_the_t_window_slides(
    ctx: Context, gw: FakeGateway
) -> None:
    model = usage_model(ctx, ("project",), urow("/work/app"))
    model.activate(("/work/app",))
    first = model.request().since  # type: ignore[union-attr]
    gw.clock.advance(86400)
    assert model.window is None
    assert model.request().since == first + timedelta(days=1)  # type: ignore[union-attr, operator]


# --- a bucket that is not contiguous -------------------------------------------------------------


@pytest.mark.parametrize("key", ["2010-11-06", "2010-11-07"])
def test_a_drill_into_a_bucket_split_by_a_clock_change_is_refused(ctx: Context, key: str) -> None:
    model = usage_model(ctx, ("day",), urow(key), zone="America/St_Johns")
    outcome = model.activate((key,))
    assert outcome == Outcome("shown", "does not narrow: day key is not a bucket")
    assert model.window is None and not model.back()  # nothing was pushed


# --- window_rounded ------------------------------------------------------------------------------


def test_window_rounded_reads_the_current_document(ctx: Context) -> None:
    model = Model(ctx)
    assert not model.window_rounded()
    load(model, {**usage_doc(("day",)), "window_rounded": True})
    assert model.window_rounded()
    reread(model, usage_doc(("day",)))
    assert not model.window_rounded()
    model.switch("sessions")
    assert not model.window_rounded()  # a view without the field


# --- a long list: the head and the tail ----------------------------------------------------------


def long_session(count: int) -> dict[str, Any]:
    return {
        "session": {"session_id": SID},
        "usage": [{"day": f"d{i:04d}", "n": i} for i in range(count)],
    }


def test_a_long_usage_list_shows_its_first_and_last_rows_and_says_what_it_cut(
    ctx: Context,
) -> None:
    model = Model(ctx)
    model.switch("sessions")
    load(model, {"sessions": [srow()], "truncated": False, "store": STORE})
    model.activate()
    load(model, long_session(700))
    texts = [line.text for line in model.detail_lines()]
    assert "usage[0].day: d0000" in texts and "usage[249].day: d0249" in texts
    assert "usage[450].day: d0450" in texts and "usage[699].day: d0699" in texts
    assert "usage[249].day: d0249" in texts and "usage[250].day: d0250" not in texts
    assert "usage[449].day: d0449" not in texts
    middle = texts.index("usage: ... 200 more (use the --json form)")
    assert texts.index("usage[249].n: 249") < middle < texts.index("usage[450].day: d0450")
    assert sum(1 for t in texts if t.endswith(".day: d0000") or ".day: d" in t) == 500


def test_the_last_retro_session_ref_past_the_cap_can_be_opened(ctx: Context) -> None:
    model = Model(ctx)
    model.switch("retros")
    load(model, {"retros": [rrow()], "truncated": False})
    model.activate()
    ids = [f"{i:08d}-1111-4111-8111-111111111111" for i in range(700)]
    refs = [{"ref": f"s{i}", "session_id": sid, "csession_id": None} for i, sid in enumerate(ids)]
    load(model, {**retro_doc(), "sessions": refs})
    lines = model.detail_lines()
    opened = [line.session_id for line in lines if line.session_id]
    assert len(opened) == 500 and opened[0] == ids[0] and opened[-1] == ids[699]
    assert any(line.text == "sessions: ... 200 more (use the --json form)" for line in lines)
    assert f"sessions[699]: s699 {ids[699]}" in [line.text for line in lines]
    assert model.open_session(opened[-1]).kind == "session"


def test_the_cap_is_five_hundred_items_of_a_list(ctx: Context) -> None:
    assert browsemodel.MAX_LIST_LINES == 500
    model = Model(ctx)
    model.switch("retros")
    load(model, {"retros": [rrow()], "truncated": False})
    model.activate()
    load(model, {**retro_doc(), "findings": [{"title": f"t{i}"} for i in range(503)]})
    lines = [line.text for line in model.detail_lines()]
    assert sum(1 for t in lines if t.startswith("findings[")) == 500
    assert "findings: ... 3 more (use the --json form)" in lines
    assert "findings[0].title: t0" in lines and "findings[502].title: t502" in lines
    load_exact = {**retro_doc(), "findings": [{"title": f"t{i}"} for i in range(500)]}
    reread(model, load_exact)
    assert not any("more (use" in line.text for line in model.detail_lines())


# --- the breadcrumb per view ---------------------------------------------------------------------


def test_the_retros_view_shows_only_the_filters_it_uses(ctx: Context) -> None:
    model = usage_model(ctx, ("project",), urow("/work/app"))
    model.activate(("/work/app",))
    model.switch("retros")
    assert model.breadcrumb() == ""
    assert model.request() == readdocs.RetroListRequest(limit=1000)
    model.cycle_option()
    assert model.breadcrumb() == "state=digesting"
    model.retro_session = SID
    assert model.breadcrumb() == f"state=digesting | session={SID}"
    model.switch("usage")
    assert model.breadcrumb() == "last 30d | project=/work/app"


def test_the_sessions_view_shows_its_filters_and_a_frozen_window_but_no_t_window(
    ctx: Context,
) -> None:
    model = usage_model(ctx, ("day", "project"), urow("2026-11-10", "/work/app"))
    model.activate(("2026-11-10", "/work/app"))
    model.switch("sessions")
    assert model.breadcrumb() == "2026-11-10T00:00:00Z..2026-11-11T00:00:00Z | project=/work/app"
    other = Model(ctx)
    other.switch("sessions")
    assert other.breadcrumb() == ""


# --- cli_exact --------------------------------------------------------------------------------

ALTERED = ["a\nb", "a\tb", "a\x1bb", "a\u202eb", "a\u2028b", "lone\ud800", "a\u00a0b", "a\u200bb"]


@pytest.mark.parametrize("value", ALTERED)
def test_a_value_that_one_line_changes_makes_the_line_approximate(ctx: Context, value: str) -> None:
    assert one_line(value) != value
    model = usage_model(ctx, ("project",), urow(value))
    assert model.activate((value,)).kind == "drilled"
    assert not model.cli_exact()
    assert model.cli_line().startswith("session-audit usage --by session ")


@pytest.mark.parametrize("value", ["/work/app", "/work/my app's", "$x", "[b", "a;b", "-x"])
def test_plain_values_make_an_exact_line(ctx: Context, value: str) -> None:
    model = usage_model(ctx, ("project",), urow(value))
    assert model.cli_exact()  # no filter yet
    model.activate((value,))
    assert model.cli_exact()
    model.switch("sessions")
    assert model.cli_exact()
    model.switch("retros")
    assert model.cli_exact()


def test_cli_exact_covers_every_value_of_every_view(ctx: Context) -> None:
    model = Model(ctx)
    model.zone = SimpleNamespace(key="Zone\n")  # type: ignore[assignment]
    assert not model.cli_exact()
    model.switch("sessions")
    assert model.cli_exact()  # sessions has no --tz
    model.filters = dataclasses.replace(model.filters, labels=(("k", "v\n"),))
    assert not model.cli_exact()
    model.filters = dataclasses.replace(model.filters, labels=(), kind="k\n")
    assert not model.cli_exact()
    model.filters = dataclasses.replace(model.filters, kind=None, entrypoint="e\n")
    assert not model.cli_exact()
    model.filters = dataclasses.replace(model.filters, entrypoint=None, model="m\n")
    assert not model.cli_exact()
    model.switch("retros")
    assert model.cli_exact()
    model.retro_session = "s\n"
    assert not model.cli_exact()
    model.switch("usage")
    model.by = ("d\n",)
    assert not model.cli_exact()
    model._stack.append(browsemodel._Slot("session", "i\n"))
    assert not model.cli_exact()


# --- every display site against hostile text -----------------------------------------------------


@pytest.mark.parametrize("value", HOSTILE)
def test_hostile_text_at_the_remaining_display_sites(ctx: Context, value: str) -> None:
    safe = one_line(value)
    sessions = Model(ctx)
    sessions.switch("sessions")
    raw = {**srow(value), "started_at": value, "entrypoint": value}
    load(sessions, {"sessions": [raw], "truncated": False, "store": STORE})
    cells = sessions.rows()[0].cells
    assert (cells[0], cells[1], cells[4], cells[5]) == (safe, safe, "/work/app", safe)
    assert sessions.rows()[0].key == value

    retros = Model(ctx)
    retros.switch("retros")
    key = value + "k" * 12
    raw_retro = {**rrow(value, state=value), "created_at": value, "key": key}
    load(retros, {"retros": [raw_retro], "truncated": False})
    cells = retros.rows()[0].cells
    assert (cells[0], cells[1], cells[2], cells[5]) == (safe, safe, safe, one_line(key[:12]))

    document = {
        **retro_doc(),
        value: "v",
        "findings": [{value: "w"}],
        "sessions": [{"ref": value, "session_id": value, "csession_id": None}],
    }
    shown = Model(ctx)
    shown.switch("retros")
    load(shown, {"retros": [rrow()], "truncated": False})
    shown.activate()
    load(shown, document)
    lines = shown.detail_lines()
    texts = [line.text for line in lines]
    assert f"{safe}: v" in texts and f"findings[0].{safe}: w" in texts
    assert f"sessions[0]: {safe} {safe}" in texts
    assert [line.session_id for line in lines if line.session_id] == [value]

    usage = Model(ctx)
    usage.by = (value,)
    usage.filters = dataclasses.replace(usage.filters, model=value, labels=((value, value),))
    usage.zone = SimpleNamespace(key=value)  # type: ignore[assignment]
    line = usage.cli_line()
    assert f"--by {shlex.quote(safe)} " in line
    assert f"--model={shlex.quote(safe)}" in line
    assert f"--label {shlex.quote(f'{safe}={safe}')}" in line
    assert f"--tz={shlex.quote(safe)}" in line
    assert usage.columns()[0] == safe
    assert usage.breadcrumb() == f"last 30d | model={safe} | label {safe}={safe}"
    assert usage.cli_exact() == (safe == value)

    usage.switch("retros")
    usage.retro_session = value
    assert usage.breadcrumb() == f"session={safe}"
    assert usage.cli_line() == (
        f"session-audit retro list --session={shlex.quote(safe)} --limit 1000"
    )
    usage.switch("usage")
    usage._stack.append(browsemodel._Slot("session", value))
    assert usage.cli_line() == f"session-audit show {shlex.quote(safe)}"


@pytest.mark.parametrize("value", HOSTILE)
def test_hostile_text_in_the_status_texts(ctx: Context, value: str) -> None:
    safe = one_line(value)
    model = Model(ctx)
    document = usage_doc(("day",))
    document["store"] = {**STORE, "last_ingest_at": value}
    ticket = model.poll()
    assert ticket is not None
    model.load(ticket, document, readdocs.Extras())
    assert model.last_ingest_text() == safe
    model.force()
    ticket = model.poll()
    assert ticket is not None
    model.fail(ticket, CliError("usage", value))
    assert model.stale_text() == f"STALE: read failed ({safe})"
    try:
        error: BaseException = type(value, (Exception,), {})()
    except UnicodeEncodeError:  # a class name cannot hold a lone surrogate
        return
    model.force()
    ticket = model.poll()
    assert ticket is not None
    model.fail(ticket, error)
    assert model.stale_text() == f"STALE: read failed ({safe})"
