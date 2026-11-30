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

from session_audit import derive, readdocs, sessionquery, store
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
        lambda: readdocs.UsageRequest(("day",), Filters(model="a\x1b[31m"), UTC_ZONE),
        lambda: readdocs.UsageRequest(("day",), Filters(project=""), UTC_ZONE),
        lambda: readdocs.UsageRequest(("day",), Filters(kind="Not Lower"), UTC_ZONE),
        lambda: readdocs.UsageRequest(("day",), Filters(entrypoint="other"), UTC_ZONE),
        lambda: readdocs.UsageRequest(("day",), Filters(labels=(("a b", "c"),)), UTC_ZONE),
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
        lambda: readdocs.RetroListRequest(limit=5000),
        lambda: readdocs.RetroListRequest(session="1234"),
        lambda: readdocs.RetroListRequest(ListFilters(session_id=S1), session=S2),
    ],
)
def test_a_request_the_cli_would_refuse_is_a_usage_error(build: Any) -> None:
    with pytest.raises(CliError) as caught:
        build()
    assert caught.value.exit_code == 2


def test_a_valid_request_is_normalized_and_immutable() -> None:
    show = readdocs.ShowRequest(S1.upper()[:12])
    assert show.session_id == S1[:12]
    assert readdocs.RetroShowRequest("RA-ABCD").retro_id == "ra-abcd"
    request = readdocs.UsageRequest(("day", "label=team"), Filters(), UTC_ZONE)
    assert request.by == ("day", "label=team")
    with pytest.raises(AttributeError):
        request.limit = 5  # type: ignore[misc]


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
    cases: list[tuple[readdocs.RetroListRequest, list[str]]] = [
        (readdocs.RetroListRequest(), []),
        (
            readdocs.RetroListRequest(ListFilters(states=("failed", "failed"))),
            ["--state", "failed"],
        ),
        (readdocs.RetroListRequest(limit=1), ["--limit", "1"]),
        (readdocs.RetroListRequest(session=S2[:8]), ["--session", S2[:8]]),
        (readdocs.RetroListRequest(session=S1), ["--session", S1]),
        (
            readdocs.RetroListRequest(ListFilters(since_ms=1500)),
            ["--since", "1970-01-01T00:00:01.500Z"],
        ),
    ]
    for request, argv in cases:
        document, extras = readdocs.retro_list_document(ctx, request)
        code, printed = cli(capsys, gw, "retro", "list", *argv)
        assert code == 0, printed
        validate(printed, "session-audit/cli/retro-list.json")
        assert same(document) == printed, argv
        assert not extras.store_missing
        # the row with a bad `warnings` is counted when the filters reach it
        assert extras.unfit == (1 if argv in ([], ["--limit", "1"]) else extras.unfit)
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
    assert extras.store_missing is False  # sessions does not report it; the document is empty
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


def test_readdocs_never_opens_a_connection_of_its_own() -> None:
    tree = ast.parse((SRC / "readdocs.py").read_text(encoding="utf-8"))
    called = {
        node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
    }
    assert not called & {"connect", "open_read_only", "read_consistent", "open_store", "execute"}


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


@pytest.mark.parametrize("name", ["usage", "sessions", "show", "retro list", "retro show"])
def test_a_set_cancel_raises_cancelled_not_a_store_error(
    name: str, gw: TickGateway, ctx: Context, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seeded(capsys, gw, home)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(readdocs.Cancelled):
        all_calls(ctx)[name](cancel)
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
    with pytest.raises(readdocs.Cancelled):
        all_calls(ctx)[name](cancel)
    assert len(batches) == 2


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
