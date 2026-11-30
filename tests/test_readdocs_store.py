"""``readdocs`` and the store's freshness for the retro documents (#41, PR 4).

``retro-list.json`` and ``retro-show.json`` carry no ``store`` object, so the ``browse`` retros
views would show no data age and no last ingest when they are the first thing read (``--focus
ra-...``). The two builders take ``want_store``: with it they also call ``sessionquery.freshness``
in the SAME ``read_store`` and return the object in ``Extras.store``; the documents, and so the
commands' ``--json`` output, never change."""

from __future__ import annotations

from pathlib import Path

import pytest

from session_audit import readdocs
from session_audit.command import Context
from session_audit.sessionquery import freshness

from .digesthelp import make_ctx
from .ingesthelp import TickGateway
from .retrohelp import rid
from .test_readdocs import assert_one_read_and_closed, record_opens
from .test_readdocs_human import seeded
from .test_sessions_show import Corpus


@pytest.fixture
def gw(monkeypatch: pytest.MonkeyPatch) -> TickGateway:
    gateway = TickGateway()
    monkeypatch.setattr(gateway, "machine_time_zone", lambda env: "UTC")
    monkeypatch.setattr(gateway, "sleep", lambda seconds: None)
    return gateway


@pytest.fixture
def home(_private_environment: Path) -> Path:
    return _private_environment


@pytest.fixture
def ctx(gw: TickGateway, home: Path) -> Context:
    return make_ctx(gw, home, Corpus(home))


def usage_store(ctx: Context) -> dict[str, object]:
    document, _ = readdocs.usage_document(
        ctx, readdocs.UsageRequest(("day",), readdocs.Filters(), ctx.settings.zone())
    )
    return document["store"]


def test_the_default_extras_carry_no_store(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    _, listed = readdocs.retro_list_document(ctx, readdocs.RetroListRequest())
    _, shown = readdocs.retro_show_document(ctx, readdocs.RetroShowRequest(rid(1)))
    assert listed.store is None and shown.store is None


def test_want_store_returns_the_freshness_the_usage_document_has(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    expected = usage_store(ctx)
    assert expected["last_ingest_at"] is not None  # the probe is not the null object
    _, listed = readdocs.retro_list_document(ctx, readdocs.RetroListRequest(), want_store=True)
    _, shown = readdocs.retro_show_document(
        ctx, readdocs.RetroShowRequest(rid(1)), want_store=True
    )
    assert listed.store == expected and shown.store == expected


def test_want_store_never_changes_the_documents(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    request = readdocs.RetroListRequest()
    plain, plain_extras = readdocs.retro_list_document(ctx, request)
    wanted, wanted_extras = readdocs.retro_list_document(ctx, request, want_store=True)
    assert wanted == plain and "store" not in wanted
    assert wanted_extras.unfit == plain_extras.unfit == 1
    show = readdocs.RetroShowRequest(rid(2))
    assert readdocs.retro_show_document(ctx, show, want_store=True)[0] == (
        readdocs.retro_show_document(ctx, show)[0]
    )


def test_a_missing_store_with_want_store_is_the_null_object_and_the_missing_flag(
    ctx: Context,
) -> None:
    document, extras = readdocs.retro_list_document(
        ctx, readdocs.RetroListRequest(), want_store=True
    )
    assert extras.store_missing and document == {"retros": [], "truncated": False}
    assert extras.store == freshness(None, ctx.settings.harness.records)
    assert extras.store is not None and extras.store["last_ingest_at"] is None


@pytest.mark.parametrize("name", ["list", "show"])
def test_want_store_is_in_the_same_single_read(
    name: str,
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(capsys, gw, home)
    opened = record_opens(monkeypatch)
    if name == "list":
        readdocs.retro_list_document(ctx, readdocs.RetroListRequest(), want_store=True)
    else:
        readdocs.retro_show_document(ctx, readdocs.RetroShowRequest(rid(1)), want_store=True)
    assert_one_read_and_closed(opened)
