"""``readdocs`` (#41, PR 1): one typed request and one function per read command, each returning
exactly that command's ``--json`` document, in one ``read_store`` and with no connection kept."""

from __future__ import annotations

import ast
import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from session_audit import aggregate, derive, readdocs, sessionquery, store
from session_audit.cli import main
from session_audit.command import Context
from session_audit.errors import CliError
from session_audit.migrations import M800
from session_audit.retroquery import ListFilters
from session_audit.sessionquery import Filters
from session_audit.store import open_store

from .digesthelp import make_ctx
from .ingesthelp import S1, S2, S3, TickGateway, state_dir_of
from .retrohelp import rid
from .rolluphelp import SESSIONS, build_store, roll_up
from .schemas import validate
from .storehelp import ClockedGateway
from .test_readdocs_human import seeded
from .test_rollup_query import strip_flag
from .test_sessions_show import Corpus

UTC_ZONE = ZoneInfo("UTC")
SRC = Path(__file__).resolve().parent.parent / "src" / "session_audit"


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


def cli(
    capsys: pytest.CaptureFixture[str], gw: TickGateway, *argv: str
) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    code = main([*argv, "--json"], gateway=gw, stdin_is_tty=False)
    return code, json.loads(capsys.readouterr().out)


def same(document: dict[str, Any]) -> dict[str, Any]:
    """The document as the command prints it (a JSON round trip)."""
    return json.loads(json.dumps(document))  # type: ignore[no-any-return]


# --- request validation ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "build",
    [
        lambda: readdocs.UsageRequest((), Filters(), UTC_ZONE),
        lambda: readdocs.UsageRequest(("day", "week", "model"), Filters(), UTC_ZONE),
        lambda: readdocs.UsageRequest(("day", "day"), Filters(), UTC_ZONE),
        lambda: readdocs.UsageRequest(("nope",), Filters(), UTC_ZONE),
        lambda: readdocs.UsageRequest(("label=",), Filters(), UTC_ZONE),
        lambda: readdocs.UsageRequest(("day,model",), Filters(), UTC_ZONE),
        lambda: readdocs.UsageRequest(("day",), Filters(), UTC_ZONE, limit=0),
        lambda: readdocs.UsageRequest(("day",), Filters(), UTC_ZONE, limit=1001),
        lambda: readdocs.UsageRequest(("day",), Filters(), UTC_ZONE, limit=True),  # type: ignore[arg-type]
        lambda: readdocs.UsageRequest(("day",), Filters(), UTC_ZONE, limit="5"),  # type: ignore[arg-type]
        lambda: readdocs.UsageRequest(("day",), Filters(), UTC_ZONE, since=datetime(2026, 1, 1)),
        lambda: readdocs.UsageRequest(("day",), Filters(), UTC_ZONE, until=datetime(2026, 1, 1)),
        lambda: readdocs.UsageRequest(("day",), Filters(since=datetime(2026, 1, 1)), UTC_ZONE),
        lambda: readdocs.UsageRequest(("day",), Filters(until=datetime(2026, 1, 1)), UTC_ZONE),
        lambda: readdocs.SessionsRequest(Filters(since=datetime(2026, 1, 1))),
        lambda: readdocs.SessionsRequest(Filters(until=datetime(2026, 1, 1))),
        lambda: readdocs.UsageRequest(("day",), Filters(model="a\x1b[31m"), UTC_ZONE),
        lambda: readdocs.UsageRequest(("day",), Filters(project=""), UTC_ZONE),
        lambda: readdocs.UsageRequest(("day",), Filters(kind="Not Lower"), UTC_ZONE),
        lambda: readdocs.UsageRequest(("day",), Filters(entrypoint="other"), UTC_ZONE),
        lambda: readdocs.UsageRequest(("day",), Filters(labels=(("a b", "c"),)), UTC_ZONE),
        # a key with `=` in it would be read back as another label: only a hand-built request can
        lambda: readdocs.UsageRequest(("day",), Filters(labels=(("a=b", "c"),)), UTC_ZONE),
        lambda: readdocs.SessionsRequest(Filters(), sort="cheap"),
        lambda: readdocs.SessionsRequest(Filters(), limit=0),
        lambda: readdocs.ShowRequest("abc"),
        lambda: readdocs.ShowRequest("../../etc/passwd"),
        lambda: readdocs.ShowRequest("1111111١"),
        lambda: readdocs.RetroShowRequest("ra-ab"),
        lambda: readdocs.RetroShowRequest("abcdefgh"),
        lambda: readdocs.RetroListRequest(ListFilters(states=("bogus",))),
        lambda: readdocs.RetroListRequest(ListFilters(key="xyz")),
        lambda: readdocs.RetroListRequest(ListFilters(skill="bare")),
        lambda: readdocs.RetroListRequest(ListFilters(since_ms=2**70)),
        lambda: readdocs.RetroListRequest(ListFilters(since_ms=2**63)),
        lambda: readdocs.RetroListRequest(ListFilters(since_ms=-(2**63) - 1)),
        lambda: readdocs.RetroListRequest(ListFilters(since_ms=True)),  # type: ignore[arg-type]
        lambda: readdocs.RetroListRequest(ListFilters(since_ms="5")),  # type: ignore[arg-type]
        lambda: readdocs.RetroListRequest(ListFilters(session_id="bogus")),
        lambda: readdocs.RetroListRequest(ListFilters(session_id=S1[:8])),
        lambda: readdocs.RetroListRequest(ListFilters(session_id=S1 + "0")),
        lambda: readdocs.RetroListRequest(ListFilters(session_id=5)),  # type: ignore[arg-type]
        lambda: readdocs.RetroListRequest(limit=5000),
        lambda: readdocs.RetroListRequest(session="1234"),
        lambda: readdocs.RetroListRequest(ListFilters(session_id=S1), session=S2),
        lambda: readdocs.SessionsRequest(Filters(labels=(5,))),  # type: ignore[arg-type]
        lambda: readdocs.SessionsRequest(Filters(labels=("ab",))),  # type: ignore[arg-type]
    ],
)
def test_a_request_the_cli_would_refuse_is_a_usage_error(build: Any) -> None:
    with pytest.raises(CliError) as caught:
        build()
    assert caught.value.exit_code == 2


def test_a_retro_list_request_accepts_a_pre_1970_since() -> None:
    since_ms = -315619200000  # 1960-01-01
    request = readdocs.RetroListRequest(ListFilters(since_ms=since_ms))
    assert request.filters.since_ms == since_ms


@pytest.mark.parametrize(
    ("build", "flag"),
    [
        (lambda m: readdocs.UsageRequest(("day",), Filters(), UTC_ZONE, since=m), "--since"),
        (lambda m: readdocs.UsageRequest(("day",), Filters(), UTC_ZONE, until=m), "--until"),
        (lambda m: readdocs.UsageRequest(("day",), Filters(since=m), UTC_ZONE), "--since"),
        (lambda m: readdocs.UsageRequest(("day",), Filters(until=m), UTC_ZONE), "--until"),
        (lambda m: readdocs.SessionsRequest(Filters(since=m)), "--since"),
        (lambda m: readdocs.SessionsRequest(Filters(until=m)), "--until"),
    ],
)
def test_a_naive_time_is_a_usage_error_naming_its_flag(build: Any, flag: str) -> None:
    with pytest.raises(CliError) as caught:
        build(datetime(2026, 1, 1))
    assert caught.value.details["field"] == flag
    build(datetime(2026, 1, 1, tzinfo=UTC))  # aware is fine


def test_a_valid_request_is_normalized_and_immutable() -> None:
    show = readdocs.ShowRequest(S1.upper()[:12])
    assert show.session_id == S1[:12]
    assert readdocs.RetroShowRequest("RA-ABCD").retro_id == "ra-abcd"
    request = readdocs.UsageRequest(("day", "label=team"), Filters(), UTC_ZONE)
    assert request.by == ("day", "label=team")
    with pytest.raises(AttributeError):
        request.limit = 5  # type: ignore[misc]


def test_a_request_owns_its_filters_so_the_caller_cannot_change_it_later() -> None:
    labels = [["team", "x"]]
    states = ["failed"]
    filters = Filters(labels=labels)  # type: ignore[arg-type]
    listed = ListFilters(states=states)  # type: ignore[arg-type]
    usage = readdocs.UsageRequest(("day",), filters, UTC_ZONE)
    sessions = readdocs.SessionsRequest(filters)
    retros = readdocs.RetroListRequest(listed)
    labels.append(["other", "y"])
    labels[0][1] = "changed"
    states.append("done")
    assert usage.filters.labels == (("team", "x"),)
    assert usage.filters._label_texts == frozenset({"team=x"})
    assert retros.filters.states == ("failed",)
    assert len({hash(usage), hash(sessions), hash(retros)}) == 3


def test_the_by_text_of_the_command_is_the_same_validator() -> None:
    assert readdocs.parse_dimensions("day,model") == ["day", "model"]
    with pytest.raises(CliError):
        readdocs.parse_dimensions("day," * 200)


# --- equivalence with the commands ----------------------------------------------------------------


def test_usage_document_is_the_json_of_the_command(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    since = datetime(2021, 5, 6, 7, 0, 30, tzinfo=UTC)
    cases: list[tuple[readdocs.UsageRequest, list[str]]] = [
        (readdocs.UsageRequest(("project",), Filters(), UTC_ZONE), ["--by", "project"]),
        (
            readdocs.UsageRequest(
                ("day", "model"), Filters(project="/a/b"), ZoneInfo("Asia/Kolkata")
            ),
            ["--by", "day,model", "--project", "/a/b", "--tz", "Asia/Kolkata"],
        ),
        (
            readdocs.UsageRequest(("session",), Filters(), UTC_ZONE, since=since, limit=1),
            ["--by", "session", "--since", "2021-05-06T07:00:30Z", "--limit", "1"],
        ),
        (
            readdocs.UsageRequest(
                ("kind", "tool"), Filters(entrypoint="headless", model="model-b"), UTC_ZONE
            ),
            ["--by", "kind,tool", "--entrypoint", "headless", "--model", "model-b"],
        ),
        (
            # time bounds on the Session filters are not the event window: ignored, as the command
            readdocs.UsageRequest(
                ("week",), Filters(since=since, until=since), UTC_ZONE, until=since
            ),
            ["--by", "week", "--until", "2021-05-06T07:00:30Z"],
        ),
    ]
    for request, argv in cases:
        document, extras = readdocs.usage_document(ctx, request)
        code, printed = cli(capsys, gw, "usage", *argv)
        assert code == 0, printed
        validate(printed, "session-audit/cli/usage.json")
        assert same(document) == printed, argv
        assert not extras.store_missing
    truncated, _ = readdocs.usage_document(ctx, cases[2][0])
    assert truncated["truncated"] is True


def test_sessions_document_is_the_json_of_the_command(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    cases: list[tuple[readdocs.SessionsRequest, list[str]]] = [
        (readdocs.SessionsRequest(Filters()), []),
        (readdocs.SessionsRequest(Filters(), "tokens"), ["--sort", "tokens"]),
        (
            readdocs.SessionsRequest(Filters(project="/a/b"), "cost", 2),
            ["--project", "/a/b", "--sort", "cost", "--limit", "2"],
        ),
        (readdocs.SessionsRequest(Filters(), "active", 1), ["--sort", "active", "--limit", "1"]),
    ]
    for request, argv in cases:
        document, extras = readdocs.sessions_document(ctx, request)
        code, printed = cli(capsys, gw, "sessions", *argv)
        assert code == 0, printed
        validate(printed, "session-audit/cli/sessions.json")
        assert same(document) == printed, argv
        assert not extras.store_missing
        assert [v.session_id for v, _ in extras.rows] == [
            s["session_id"] for s in printed["sessions"]
        ]


def test_the_table_path_builds_no_session_object_and_reads_no_records(
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(capsys, gw, home)

    def refused(*args: object, **kwargs: object) -> None:
        raise AssertionError("the table path must not build the document")

    monkeypatch.setattr(readdocs, "session_json", refused)
    monkeypatch.setattr(readdocs, "RecordJoin", refused)
    document, extras = readdocs.sessions_document(
        ctx, readdocs.SessionsRequest(Filters(), limit=2), want_document=False
    )
    assert "sessions" not in document
    assert document["truncated"] is True and len(extras.rows) == 2
    assert set(document["store"]) == {"last_ingest_at", "last_complete_ingest_at", "records"}


def test_show_document_is_the_json_of_the_command(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    for value in (S1, S2[:8], S3[:13]):
        document, _ = readdocs.show_document(ctx, readdocs.ShowRequest(value))
        code, printed = cli(capsys, gw, "show", value)
        assert code == 0, printed
        validate(printed, "session-audit/cli/show.json")
        assert same(document) == printed


def test_show_of_an_unknown_prefix_is_the_exit_10_of_the_command(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    with pytest.raises(CliError) as caught:
        readdocs.show_document(ctx, readdocs.ShowRequest("99999999"))
    assert caught.value.exit_code == cli(capsys, gw, "show", "99999999")[0] == 10


def test_retro_documents_are_the_json_of_the_commands(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    # the third item: the stored retros the filters reach that do not fit (rid(3), created last)
    cases: list[tuple[readdocs.RetroListRequest, list[str], int]] = [
        (readdocs.RetroListRequest(), [], 1),
        (
            readdocs.RetroListRequest(ListFilters(states=("failed", "failed"))),
            ["--state", "failed"],
            0,
        ),
        (readdocs.RetroListRequest(limit=1), ["--limit", "1"], 1),
        (readdocs.RetroListRequest(session=S2[:8]), ["--session", S2[:8]], 0),
        (readdocs.RetroListRequest(session=S1), ["--session", S1], 1),
        (
            readdocs.RetroListRequest(ListFilters(since_ms=1500)),
            ["--since", "1970-01-01T00:00:01.500Z"],
            1,
        ),
    ]
    for request, argv, unfit in cases:
        document, extras = readdocs.retro_list_document(ctx, request)
        code, printed = cli(capsys, gw, "retro", "list", *argv)
        assert code == 0, printed
        validate(printed, "session-audit/cli/retro-list.json")
        assert same(document) == printed, argv
        assert not extras.store_missing
        assert extras.unfit == unfit, argv
    for retro in (rid(1), rid(2)):
        document, _ = readdocs.retro_show_document(ctx, readdocs.RetroShowRequest(retro))
        code, printed = cli(capsys, gw, "retro", "show", retro)
        assert code == 0, printed
        validate(printed, "session-audit/cli/retro-show.json")
        assert same(document) == printed
        assert "digest" not in document
    for retro in (rid(3), "ra-zzzz"):  # does not fit the layout, and unknown
        with pytest.raises(CliError) as caught:
            readdocs.retro_show_document(ctx, readdocs.RetroShowRequest(retro))
        assert caught.value.exit_code == cli(capsys, gw, "retro", "show", retro)[0] == 10


def test_a_missing_store_is_the_empty_document_and_a_flag(
    gw: TickGateway, ctx: Context, capsys: pytest.CaptureFixture[str]
) -> None:
    usage, extras = readdocs.usage_document(
        ctx, readdocs.UsageRequest(("day",), Filters(), UTC_ZONE)
    )
    assert extras.store_missing and usage["rows"] == []
    assert same(usage) == cli(capsys, gw, "usage", "--by", "day")[1]
    sessions, extras = readdocs.sessions_document(ctx, readdocs.SessionsRequest(Filters()))
    assert extras.store_missing  # the document is the empty one
    _, table_extras = readdocs.sessions_document(
        ctx, readdocs.SessionsRequest(Filters()), want_document=False
    )
    assert table_extras.store_missing
    assert same(sessions) == cli(capsys, gw, "sessions")[1] and sessions["sessions"] == []
    retros, extras = readdocs.retro_list_document(ctx, readdocs.RetroListRequest())
    assert extras.store_missing and retros == {"retros": [], "truncated": False}
    assert same(retros) == cli(capsys, gw, "retro", "list")[1]
    for call in (
        lambda: readdocs.show_document(ctx, readdocs.ShowRequest(S1)),
        lambda: readdocs.retro_show_document(ctx, readdocs.RetroShowRequest(rid(1))),
    ):
        with pytest.raises(CliError) as caught:
            call()
        assert caught.value.exit_code == 10


def test_a_store_older_than_the_registry_reads_as_the_commands_do(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = state_dir_of(home)
    directory.parent.mkdir(parents=True, exist_ok=True)
    old = open_store(ClockedGateway(), str(directory), migrations=(M800,))
    old.conn.execute("INSERT INTO files (id, path, dev, inode) VALUES (1, x'01', 1, 1)")
    old.conn.execute(
        "INSERT INTO sessions (session_id, project_dir, main_file_id, first_ingest_at, "
        "last_ingest_at) VALUES (?, 'p', 1, 1, 2)",
        (S1,),
    )
    old.close()
    document, _ = readdocs.sessions_document(ctx, readdocs.SessionsRequest(Filters()))
    code, printed = cli(capsys, gw, "sessions")
    assert code == 0 and same(document) == printed
    assert [s["session_id"] for s in printed["sessions"]] == [S1]
    document, _ = readdocs.usage_document(
        ctx, readdocs.UsageRequest(("session",), Filters(), UTC_ZONE)
    )
    code, printed = cli(capsys, gw, "usage", "--by", "session")
    assert code == 0 and same(document) == printed
    document, _ = readdocs.show_document(ctx, readdocs.ShowRequest(S1))
    assert same(document) == cli(capsys, gw, "show", S1)[1]
    # the read did not migrate it
    conn = sqlite3.connect(directory / "state.db")
    try:
        assert [r[0] for r in conn.execute("SELECT number FROM schema_migrations")] == [800]
    finally:
        conn.close()


def test_a_newer_store_is_exit_20_for_every_document(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    conn = sqlite3.connect(state_dir_of(home) / "state.db")
    conn.execute("INSERT INTO schema_migrations (number, name, applied_at) VALUES (99999, 'x', 0)")
    conn.commit()
    conn.close()
    calls = (
        lambda: readdocs.usage_document(ctx, readdocs.UsageRequest(("day",), Filters(), UTC_ZONE)),
        lambda: readdocs.sessions_document(ctx, readdocs.SessionsRequest(Filters())),
        lambda: readdocs.show_document(ctx, readdocs.ShowRequest(S1)),
        lambda: readdocs.retro_list_document(ctx, readdocs.RetroListRequest()),
        lambda: readdocs.retro_show_document(ctx, readdocs.RetroShowRequest(rid(1))),
    )
    for call in calls:
        with pytest.raises(CliError) as caught:
            call()
        assert caught.value.exit_code == 20
        assert caught.value.details == {"reason": "store_newer"}


def test_a_read_a_writer_keeps_disturbing_is_the_retryable_store_error(
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(capsys, gw, home)
    attempts: list[int] = []

    def torn(conn: sqlite3.Connection) -> Any:
        attempts.append(1)
        raise store.StaleRead

    monkeypatch.setattr(sessionquery, "snapshot_index", torn)
    with pytest.raises(CliError) as caught:
        readdocs.sessions_document(ctx, readdocs.SessionsRequest(Filters()))
    assert caught.value.exit_code == 12
    assert len(attempts) == store.READ_ATTEMPTS


# --- the shape the commands always printed -------------------------------------------------------


def printed_text(capsys: pytest.CaptureFixture[str], gw: TickGateway, *argv: str) -> str:
    capsys.readouterr()
    assert main([*argv, "--json"], gateway=gw, stdin_is_tty=False) == 0
    return capsys.readouterr().out


def test_the_keys_of_every_document_keep_the_order_the_commands_printed(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    retro_keys = list(readdocs.retro_show_document(ctx, readdocs.RetroShowRequest(rid(1)))[0])
    cases: list[tuple[list[str], Any, list[str]]] = [
        (
            ["sessions"],
            lambda: readdocs.sessions_document(ctx, readdocs.SessionsRequest(Filters())),
            ["sessions", "truncated", "store"],
        ),
        (
            ["usage", "--by", "day"],
            lambda: readdocs.usage_document(
                ctx, readdocs.UsageRequest(("day",), Filters(), UTC_ZONE)
            ),
            ["by", "rows", "totals", "truncated", "window_rounded", "store"],
        ),
        (
            ["show", S1],
            lambda: readdocs.show_document(ctx, readdocs.ShowRequest(S1)),
            ["session", "agents", "usage", "truncated", "store"],
        ),
        (
            ["retro", "list"],
            lambda: readdocs.retro_list_document(ctx, readdocs.RetroListRequest()),
            ["retros", "truncated"],
        ),
        (
            ["retro", "show", rid(1)],
            lambda: readdocs.retro_show_document(ctx, readdocs.RetroShowRequest(rid(1))),
            retro_keys,
        ),
    ]
    assert retro_keys[0] == "id" and retro_keys[-1] == "superseded"
    for argv, build, order in cases:
        text = printed_text(capsys, gw, *argv)
        assert list(json.loads(text)) == order, argv
        assert text.startswith('{"' + order[0] + '"'), argv
        assert list(build()[0]) == order, argv


# --- the documents answer what the flags ask ----------------------------------------------------


def test_the_documents_answer_what_the_flags_ask_independently_of_the_commands(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    ids = {S1, S2, S3}
    retros = readdocs.retro_list_document
    assert {r["id"] for r in retros(ctx, readdocs.RetroListRequest())[0]["retros"]} == {
        rid(1),
        rid(2),
    }
    only = retros(ctx, readdocs.RetroListRequest(session=S2[:8]))[0]["retros"]
    assert [r["id"] for r in only] == [rid(2)]
    by_session = readdocs.UsageRequest(("session",), Filters(), UTC_ZONE)
    everything, _ = readdocs.usage_document(ctx, by_session)
    assert {r["key"][0] for r in everything["rows"]} == ids
    assert everything["totals"]["sessions"] == 3
    since = datetime(2021, 5, 6, 7, 0, 30, tzinfo=UTC)
    narrowed, _ = readdocs.usage_document(
        ctx, readdocs.UsageRequest(("session",), Filters(), UTC_ZONE, since=since)
    )
    assert {r["key"][0] for r in narrowed["rows"]} == {S2, S3}
    assert narrowed["totals"]["sessions"] == 2
    # truncated: false at exactly `limit` rows, true at limit + 1
    for limit, expected in ((3, False), (2, True)):
        usage, _ = readdocs.usage_document(
            ctx, readdocs.UsageRequest(("session",), Filters(), UTC_ZONE, limit=limit)
        )
        listed, _ = readdocs.sessions_document(
            ctx, readdocs.SessionsRequest(Filters(), limit=limit)
        )
        assert usage["truncated"] is listed["truncated"] is expected
        assert len(usage["rows"]) == len(listed["sessions"]) == min(limit, 3)
    for limit, expected in ((2, False), (1, True)):
        listed_retros, _ = retros(ctx, readdocs.RetroListRequest(limit=limit))
        assert listed_retros["truncated"] is expected


def test_the_unfit_count_is_the_one_of_the_attempt_that_returned(
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(capsys, gw, home)
    real = readdocs.list_rows
    attempts: list[int] = []

    def torn_once(conn: sqlite3.Connection, filters: Any, limit: int, unfit: list[int]) -> Any:
        attempts.append(1)
        if len(attempts) == 1:
            unfit[0] += 7  # counted by an attempt that is then thrown away
            raise store.StaleRead
        return real(conn, filters, limit, unfit)

    monkeypatch.setattr(readdocs, "list_rows", torn_once)
    _, extras = readdocs.retro_list_document(ctx, readdocs.RetroListRequest())
    assert len(attempts) == 2
    assert extras.unfit == 1


def test_a_retro_list_a_writer_keeps_disturbing_is_the_retryable_store_error(
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(capsys, gw, home)
    attempts: list[int] = []

    def torn(conn: sqlite3.Connection, filters: Any, limit: int, unfit: list[int]) -> Any:
        attempts.append(1)
        raise store.StaleRead

    monkeypatch.setattr(readdocs, "list_rows", torn)
    with pytest.raises(CliError) as caught:
        readdocs.retro_list_document(ctx, readdocs.RetroListRequest())
    assert caught.value.exit_code == 12
    assert len(attempts) == store.READ_ATTEMPTS


# --- rolled-up data -------------------------------------------------------------------------------


def test_the_totals_are_the_same_before_and_after_a_rollup(
    gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    build_store(home, 1)
    window = (datetime(2026, 11, 20, tzinfo=UTC), datetime(2026, 11, 21, 6, 7, tzinfo=UTC))
    requests = [
        readdocs.UsageRequest(("model", "tool"), Filters(), UTC_ZONE, limit=1000),
        readdocs.UsageRequest(
            ("day", "session"), Filters(), ZoneInfo("Asia/Kathmandu"), limit=1000
        ),
        readdocs.UsageRequest(("kind",), Filters(), UTC_ZONE, *window, limit=1000),
    ]
    before = [readdocs.usage_document(ctx, r)[0] for r in requests]
    sessions_before = readdocs.sessions_document(ctx, readdocs.SessionsRequest(Filters()))[0]
    assert roll_up(home, SESSIONS[:3]) > 0
    after = [readdocs.usage_document(ctx, r)[0] for r in requests]
    sessions_after = readdocs.sessions_document(ctx, readdocs.SessionsRequest(Filters()))[0]
    for earlier, later in zip(before, after, strict=True):
        assert strip_flag(later["totals"]) == strip_flag(earlier["totals"])
        assert strip_flag(later["rows"]) == strip_flag(earlier["rows"])
    assert strip_flag(sessions_after["sessions"]) == strip_flag(sessions_before["sessions"])
    assert same(after[0]) == cli(capsys, gw, "usage", "--by", "model,tool", "--limit", "1000")[1]


# --- one read_store per query, no connection kept -------------------------------------------


def test_every_document_is_one_read_store_and_no_connection_outlives_it(
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(capsys, gw, home)
    reads: list[int] = []
    opened: list[Any] = []
    real_read_store = readdocs.read_store
    real_open = store.open_read_only

    def counting_read_store(c: Context, work: Any) -> Any:
        reads.append(1)
        return real_read_store(c, work)

    def recording_open(*args: Any, **kwargs: Any) -> Any:
        conn = real_open(*args, **kwargs)
        if conn is not None:
            opened.append(conn)
        return conn

    monkeypatch.setattr(readdocs, "read_store", counting_read_store)
    monkeypatch.setattr(store, "open_read_only", recording_open)
    calls = (
        lambda: readdocs.usage_document(ctx, readdocs.UsageRequest(("day",), Filters(), UTC_ZONE)),
        lambda: readdocs.sessions_document(ctx, readdocs.SessionsRequest(Filters())),
        lambda: readdocs.show_document(ctx, readdocs.ShowRequest(S1)),
        lambda: readdocs.retro_list_document(ctx, readdocs.RetroListRequest(session=S1[:8])),
        lambda: readdocs.retro_show_document(ctx, readdocs.RetroShowRequest(rid(1))),
    )
    for call in calls:
        reads.clear()
        opened.clear()
        call()
        assert len(reads) == 1
        assert len(opened) == 1
        with pytest.raises(sqlite3.ProgrammingError):  # closed
            opened[0].execute("SELECT 1")


OWN_CONNECTION = frozenset(
    {"connect", "open_read_only", "read_consistent", "open_store", "execute"}
)


def own_connection_uses(source: str) -> list[str]:
    """What in ``source`` could open or use a connection outside ``read_store``: any reference to
    one of the names (a call, an import with or without an alias, a bare attribute) and a
    ``getattr`` on the ``sqlite3`` or ``store`` module (under any alias)."""
    tree = ast.parse(source)
    modules = {"sqlite3", "store"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            for alias in node.names:
                if alias.asname and alias.name.split(".")[-1] in modules:
                    modules.add(alias.asname)
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            found += [f"import {a.name}" for a in node.names if a.name in OWN_CONNECTION]
        elif isinstance(node, ast.Name) and node.id in OWN_CONNECTION:
            found.append(node.id)
        elif isinstance(node, ast.Attribute) and node.attr in OWN_CONNECTION:
            found.append(node.attr)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id in modules
        ):
            found.append("getattr on a module")
    return found


def test_readdocs_never_opens_a_connection_of_its_own() -> None:
    assert own_connection_uses((SRC / "readdocs.py").read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "snippet",
    [
        "import sqlite3\nsqlite3.connect('x')",
        "from sqlite3 import connect as c\nc('x')",
        "from sqlite3 import connect",
        "from .store import open_read_only as o",
        "from .store import read_consistent",
        "from . import store\nstore.open_store",
        "import sqlite3 as s\ngetattr(s, 'conn' + 'ect')('x')",
        "import sqlite3\ngetattr(sqlite3, name)",
        "from . import store as st\ngetattr(st, name)",
        "def f(conn):\n    conn.execute('SELECT 1')",
    ],
)
def test_the_connection_check_flags_every_way_around_it(snippet: str) -> None:
    assert own_connection_uses(snippet)


def test_the_connection_check_leaves_ordinary_code_alone() -> None:
    assert own_connection_uses("import sqlite3\nx: sqlite3.Connection\ngetattr(obj, 'a')") == []


# --- cancellation ---------------------------------------------------------------------------------


def all_calls(ctx: Context) -> dict[str, Any]:
    return {
        "usage": lambda cancel: readdocs.usage_document(
            ctx, readdocs.UsageRequest(("day",), Filters(), UTC_ZONE), cancel
        ),
        "sessions": lambda cancel: readdocs.sessions_document(
            ctx, readdocs.SessionsRequest(Filters()), cancel
        ),
        "show": lambda cancel: readdocs.show_document(ctx, readdocs.ShowRequest(S1), cancel),
        "retro list": lambda cancel: readdocs.retro_list_document(
            ctx, readdocs.RetroListRequest(), cancel
        ),
        "retro show": lambda cancel: readdocs.retro_show_document(
            ctx, readdocs.RetroShowRequest(rid(1)), cancel
        ),
    }


def record_opens(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The connections ``store.open_read_only`` hands out from now on."""
    opened: list[Any] = []
    real_open = store.open_read_only

    def recording_open(*args: Any, **kwargs: Any) -> Any:
        conn = real_open(*args, **kwargs)
        if conn is not None:
            opened.append(conn)
        return conn

    monkeypatch.setattr(store, "open_read_only", recording_open)
    return opened


def assert_one_read_and_closed(opened: list[Any]) -> None:
    assert len(opened) == 1  # one read: a cancel is not retried
    with pytest.raises(sqlite3.ProgrammingError):  # closed
        opened[0].execute("SELECT 1")


@pytest.mark.parametrize("name", ["usage", "sessions", "show", "retro list", "retro show"])
def test_a_set_cancel_raises_cancelled_not_a_store_error(
    name: str,
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(capsys, gw, home)
    opened = record_opens(monkeypatch)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(readdocs.Cancelled):
        all_calls(ctx)[name](cancel)
    assert_one_read_and_closed(opened)
    assert not issubclass(readdocs.Cancelled, (sqlite3.Error, store.StaleRead, CliError))
    cancel.clear()  # an unset event changes nothing
    assert all_calls(ctx)[name](cancel)[0] == all_calls(ctx)[name](None)[0]


@pytest.mark.parametrize("name", ["usage", "sessions"])
def test_cancel_between_derive_batches_stops_before_the_next_batch(
    name: str,
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(capsys, gw, home)
    monkeypatch.setattr(derive, "BATCH", 1)  # three sessions: three batches
    cancel = threading.Event()
    real = derive._derive_batch
    batches: list[int] = []

    def counting(*args: Any, **kwargs: Any) -> Any:
        batches.append(1)
        if len(batches) == 2:
            cancel.set()  # raised before the third batch is read
        return real(*args, **kwargs)

    monkeypatch.setattr(derive, "_derive_batch", counting)
    opened = record_opens(monkeypatch)
    with pytest.raises(readdocs.Cancelled):
        all_calls(ctx)[name](cancel)
    assert len(batches) == 2
    assert_one_read_and_closed(opened)


def test_cancel_before_a_chunk_is_folded_stops_before_that_chunk(
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(capsys, gw, home)
    monkeypatch.setattr(aggregate, "CHUNK", 1)  # every session is its own chunk
    cancel = threading.Event()
    real_meta = aggregate._meta
    real_chunk = aggregate._chunk
    chunks: list[int] = []

    def cancelling(*args: Any, **kwargs: Any) -> Any:
        meta = real_meta(*args, **kwargs)
        cancel.set()  # after the session is taken, before its chunk is folded
        return meta

    def counting(*args: Any, **kwargs: Any) -> Any:
        chunks.append(1)
        return real_chunk(*args, **kwargs)

    monkeypatch.setattr(aggregate, "_meta", cancelling)
    monkeypatch.setattr(aggregate, "_chunk", counting)
    opened = record_opens(monkeypatch)
    with pytest.raises(readdocs.Cancelled):
        all_calls(ctx)["usage"](cancel)
    assert chunks == []
    assert_one_read_and_closed(opened)


def test_cancel_none_runs_the_same_statements_as_an_unset_event(
    gw: TickGateway,
    ctx: Context,
    home: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(capsys, gw, home)
    real_open = store.open_read_only
    statements: list[str] = []

    def tracing_open(*args: Any, **kwargs: Any) -> Any:
        conn = real_open(*args, **kwargs)
        if conn is not None:
            conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(store, "open_read_only", tracing_open)
    calls = all_calls(ctx)
    for name in ("usage", "sessions"):
        statements.clear()
        calls[name](None)
        plain = list(statements)
        statements.clear()
        calls[name](threading.Event())
        assert plain and statements == plain


# --- the commands hold no query logic ------------------------------------------------------

QUERY_NAMES = frozenset(
    {
        "sqlite3",
        "read_store",
        "read_consistent",
        "open_reader",
        "aggregate",
        "heapq",
        "selected",
        "freshness",
        "snapshot_for",
        "usage_rows",
        "resolve_session",
        "resolve_retro",
        "load_retro",
        "with_superseded",
        "list_rows",
        "session_json",
        "RecordJoin",
        "UsageQuery",
        "execute",
        "conn",
    }
)


@pytest.mark.parametrize("name", ["usage", "sessions", "show", "retro_list", "retro_show"])
def test_a_read_command_is_arguments_a_request_and_one_call(name: str) -> None:
    source = (SRC / "commands" / f"{name}.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            used.add(node.id)
        elif isinstance(node, ast.Attribute):
            used.add(node.attr)
        elif isinstance(node, ast.Import):
            used.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            used.update(alias.name for alias in node.names)
    assert not used & QUERY_NAMES, sorted(used & QUERY_NAMES)
    assert "readdocs" in source
    assert source.count("_document(") == 1
