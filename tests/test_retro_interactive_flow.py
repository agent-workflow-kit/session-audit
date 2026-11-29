"""``retro run --mode interactive`` end to end against the fake agent-spawn and claude-session
(#40): the plan, the key, the row, 16a (the deferred launch and its ids), 16b (the bind check),
16c (``place --wait`` and the Outcome mapping) and the outputs.

The agent-spawn side is the PROPOSED interface (``tests/fake_agent_spawn.py``): its deferred launch
and ``place`` exist in no agent-spawn release yet. Every document the fakes print is validated."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest

from session_audit import launchplan
from session_audit.redact import DIGEST_FORMAT

from .fake_agent_spawn import (
    AGENT,
    CSID,
    RETRO,
    agent_doc,
    deferred_doc,
    error_doc,
    show_doc,
    teardown_doc,
)
from .fake_agent_spawn import step as as_step
from .fake_claude_session import forget_doc
from .fake_claude_session import step as cs_step
from .ingesthelp import state_dir_of
from .interactivehelp import Rig, final_status, pending_status
from .schemas import validate
from .test_retro_artifact_flow import freeze
from .test_retro_launch import error_of, log_entries, rows, the_retro


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, _private_environment: Path) -> Rig:
    return Rig(monkeypatch, tmp_path, _private_environment)


def calls_of(rig: Rig, key: str) -> list[dict[str, Any]]:
    return [c for c in rig.ag.calls() if c["key"] == key]


# --- the plan (steps 11 and 12) ----------------------------------------------------------------


def test_the_dry_run_plan_names_the_agent_spawn_flags_and_validates(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    result = rig.run(capsys, "--dry-run")
    assert result.code == 0, result.err
    plan = result.doc
    validate(plan, "session-audit/cli/retro-run.json")
    assert (plan["mode"], plan["launcher"]) == ("interactive", "agent-spawn")
    flags = plan["launch_flags"]
    assert flags[:6] == ["--mode", "interactive", "--placement", "window", "--worktree", "none"]
    assert "--prompt-file" not in flags and "--input-file" not in flags  # temporary paths
    assert ["--label", "owner=session-audit", "--label", "retro=<retro_id>"] == flags[
        flags.index("--label") : flags.index("--label") + 4
    ]
    assert "--name" in flags and flags[flags.index("--name") + 1] == "session-audit <retro_id>"
    assert "--setting-sources=" in flags and "--max-turns" not in flags
    # agent-spawn was asked for the dry run, claude-session only for its version
    assert rig.keys() == ["launch --dry-run"]
    assert rig.cs_keys() == []
    assert not list((state_dir_of(rig.corpus.home) / "tmp").glob("plan-*"))
    assert rows(rig.corpus.home) == []


def test_the_dry_run_key_is_the_key_of_the_real_run_in_both_modes(
    rig: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from .retrohelp import retro as run_headless

    rig.corpus_ready(capsys)
    planned = rig.run(capsys, "--dry-run").doc["key"]
    from .fake_claude_session import plan_doc, step

    rig.cs.script("start --dry-run", step(plan_doc()))
    headless = run_headless(capsys, rig.gw, "--project", "/work", "--dry-run").doc["key"]
    assert planned != headless  # the mode enters the key of an interactive run only
    rig.script_run("blocked")
    error_of(rig.run(capsys), 13)
    assert the_retro(rig.corpus.home)["key"] == planned


def test_an_interactive_key_differs_and_a_headless_key_is_unchanged(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    from session_audit.retrokey import retro_key

    from .digesthelp import make_ctx  # noqa: F401  (the digest of the corpus is not needed here)

    class Section:
        def __init__(self, session_id: str, sha256: str) -> None:
            self.session_id, self.sha256 = session_id, sha256

    sections = [Section("s1", "a" * 64), Section("s2", "b" * 64)]
    base = retro_key(sections, "p:s", None)  # type: ignore[arg-type]
    assert retro_key(sections, "p:s", None, "headless") == base  # type: ignore[arg-type]
    assert retro_key(sections, "p:s", None, "interactive") != base  # type: ignore[arg-type]
    # the headless key is byte for byte what it was: no "mode" member
    doc = (
        '{"model":"","sessions":[["s1","' + "a" * 64 + '"],["s2","' + "b" * 64 + '"]],'
        '"skill":"p:s","v":' + str(DIGEST_FORMAT) + "}"
    )
    assert base == hashlib.sha256(doc.encode()).hexdigest()


# --- the row and the three steps ---------------------------------------------------------------


def test_a_blocked_run_records_the_ids_and_follows_16a_to_16c(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("blocked")
    error = error_of(rig.run(capsys), 13, "session_blocked")
    row = the_retro(rig.corpus.home)
    assert (row["mode"], row["agent_id"], row["csession_id"]) == ("interactive", AGENT, CSID)
    assert (row["state"], row["reason"]) == ("escalated", "session_blocked")
    assert error["details"]["retro_id"] == row["id"] == RETRO
    assert row["cost_usd"] is None and row["turns"] is None and row["sandbox"] == 1
    # agent-spawn: the dry run, the deferred launch, place; then the cleanup's show and teardown
    assert rig.keys() == [
        "launch --dry-run",
        "launch --defer-placement",
        "place",
        "show",
        "teardown",
    ]
    # claude-session: the bind check, the collect, then the forget of the session (before teardown)
    assert rig.cs_keys() == ["status", "status", "forget"]
    assert [k for k in [*rig.cs_keys(), *rig.keys()] if k in ("forget", "teardown")] == [
        "forget",
        "teardown",
    ]
    [session] = rows(rig.corpus.home, "retro_sessions")
    assert (session["csession_id"], session["cleanup_state"]) == (CSID, "done")
    [agent] = rows(rig.corpus.home, "retro_agents")
    assert dict(agent) == {
        "agent_id": AGENT,
        "retro_id": RETRO,
        "csession_id": CSID,
        "teardown_state": "done",
        "torn_down_at": agent["torn_down_at"],
        "created_at": agent["created_at"],
    }
    assert agent["torn_down_at"] is not None
    assert len(rows(rig.corpus.home, "retro_starts")) == 1  # it reached the model: no refund
    rig.ag.assert_outputs_valid()
    rig.cs.assert_outputs_valid()
    assert all(e["mode"] == "interactive" for e in log_entries(rig.corpus.home))


def test_the_flags_of_the_real_launch_are_the_plan_checks_with_the_retros_files(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("blocked")
    error_of(rig.run(capsys, "--timeout", "90s", "--model", "some-model"), 13)
    state = state_dir_of(rig.corpus.home)
    [dry] = calls_of(rig, "launch --dry-run")
    [real] = calls_of(rig, "launch --defer-placement")
    argv = real["argv"]
    assert argv[0] == "launch" and argv[-2:] == ["--defer-placement", "--json"]
    flags = argv[1:-2]
    assert dry["argv"][-2:] == ["--dry-run", "--json"]
    plan_flags = dry["argv"][1:-2]
    assert len(flags) == len(plan_flags)
    row = the_retro(rig.corpus.home)
    for flag, value in (
        ("--prompt-file", str(state / "prompts" / row["id"] / "prompt.md")),
        ("--timeout", "90s"),
        ("--model", "some-model"),
        ("--permission-profile", flags[flags.index("--permission-profile") + 1]),
        ("--sandbox", "required"),
        ("--name", f"session-audit {row['id']}"),
    ):
        assert flags[flags.index(flag) + 1] == value, flag
    [actor] = [f for f in flags if f.startswith("--actor")]
    assert actor.startswith("--actor=") and actor.split("=", 1)[1].split(":")[0] in (
        "human",
        "auto",
    )
    inputs = [flags[i + 1] for i, f in enumerate(flags) if f == "--input-file"]
    assert inputs == [
        str(state / "digests" / row["id"] / "digest.md"),
        str(state / "digests" / row["id"] / "manifest.json"),
    ]
    first = flags.index("--label")
    assert flags[first : first + 4] == [
        "--label",
        "owner=session-audit",
        "--label",
        f"retro={row['id']}",
    ]
    # the tools after one flag, the env allowlist as one flag per name
    tools = flags.index("--tools")
    assert flags[tools + 1 : tools + 5] == ["Read", "Write", "Bash", "Skill"]
    names = [flags[i + 1] for i, f in enumerate(flags) if f == "--env-allowlist-only"]
    assert names == ["PATH", "HOME", "USER", "LANG", "TERM"]
    assert "--setting-sources=" in flags
    for never in (
        "--max-turns",
        "--ephemeral",
        "--promote",
        "--wait",
        "--wait-timeout",
        "--result-file",
        "--hook",
        "--override-escalation",
        "--repo",
        "--term-placement",
        "--prompt",
    ):
        assert never not in argv, never
    # no untrusted text in argv: nothing of the transcripts, the token or the digest
    text = " ".join(argv)
    assert "secret" not in text and row["run_token"] not in text
    assert row["digest_sha256"] not in text


def test_the_builder_covers_an_empty_env_allowlist_a_plugin_dir_and_the_timeout_rounding() -> None:
    from session_audit import interactiveplan
    from session_audit.config import RetroSettings

    settings = RetroSettings.model_validate({"env_allowlist": [], "tools": ["Read", "Skill"]})
    launch = launchplan.Launch.of(
        settings,
        skill="p:s",
        plugin_dirs=["/plug/a", "/plug/b"],
        bundled=None,
        model=None,
        timeout=None,
        max_turns=None,
    )
    flags = interactiveplan.interactive_flags(
        launch, "ra-abcdefgh", prompt_file="/p", input_files=["/d", "/m"], actor="auto:x",
        decision_ids=["d1", "d2"],
    )  # fmt: skip
    assert "--env-allowlist-only=" in flags and "--env-allowlist-only" not in flags
    assert flags[flags.index("--tools") + 1 : flags.index("--tools") + 3] == ["Read", "Skill"]
    assert (
        flags.count("--plugin-dir") == 2
        and flags.count("--decision-id=d1") == 1
        and flags.count("--decision-id=d2") == 1
    )
    assert "--decision-id" not in flags and "--actor" not in flags
    assert flags[flags.index("--timeout") + 1] == "1200s"
    assert "--model" not in flags
    from datetime import timedelta

    short = launchplan.Launch.of(
        settings, skill="p:s", plugin_dirs=[], bundled=None, model="m",
        timeout=timedelta(milliseconds=1500), max_turns=None,
    )  # fmt: skip
    flags = interactiveplan.interactive_flags(
        short, "ra-abcdefgh", prompt_file="/p", input_files=[], actor="auto:x"
    )
    assert flags[flags.index("--timeout") + 1] == "1s" and flags[flags.index("--model") + 1] == "m"


# --- 16d: a validated retro ------------------------------------------------------------------


def test_a_done_run_stores_the_retro_with_null_cost_and_turns(
    rig: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done", artifact=True)
    freeze(monkeypatch, tmp_path)
    result = rig.run(capsys)
    assert result.code == 0, result.err
    document = result.doc
    validate(document, "session-audit/cli/retro-run.json")
    assert (document["state"], document["mode"], document["agent_id"]) == (
        "done",
        "interactive",
        AGENT,
    )
    assert document["cost_usd"] is None and document["num_turns"] is None
    assert document["sandbox_active"] is True and document["csession_id"] == CSID
    row = the_retro(rig.corpus.home)
    assert (row["state"], row["mode"]) == ("done", "interactive")
    [agent] = rows(rig.corpus.home, "retro_agents")
    assert agent["teardown_state"] == "done"


def test_the_stored_interactive_retro_is_not_reused_by_a_headless_run_and_vice_versa(
    rig: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from .fake_claude_session import plan_doc, step
    from .retrohelp import retro as run_headless

    rig.corpus_ready(capsys)
    rig.script_run("done", artifact=True)
    freeze(monkeypatch, tmp_path)
    assert rig.run(capsys).code == 0
    rig.cs.script("start --dry-run", step(plan_doc()))
    plan = run_headless(capsys, rig.gw, "--project", "/work", "--dry-run").doc
    assert plan["reused_retro"] is None and plan["mode"] == "headless"
    again = rig.run(capsys, "--dry-run").doc
    assert again["reused_retro"] == RETRO  # an interactive run reuses its own


def test_a_second_interactive_run_with_the_same_key_reuses_the_stored_retro(
    rig: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("done", artifact=True)
    freeze(monkeypatch, tmp_path)
    first = rig.run(capsys).doc
    calls = len(rig.ag.calls())
    again = rig.run(capsys).doc
    assert again["reused"] is True and again["id"] == first["id"]
    # a reused retro launches nothing: only the version check of step 3 asked agent-spawn
    assert [c["key"] for c in rig.ag.calls()[calls:]] == ["--version"]


# --- the pre-retro payload ---------------------------------------------------------------------


def test_pre_and_post_retro_carry_the_mode_and_validate(
    rig: Rig, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from .test_retro_launch import write_config
    from .test_retro_launch_flow import hook_config, payloads, recorder

    pre, post = tmp_path / "pre", tmp_path / "post"
    write_config(
        rig.corpus.home, hook_config(tmp_path, pre_retro=recorder(pre), post_retro=recorder(post))
    )
    rig.corpus_ready(capsys)
    rig.script_run("blocked")
    error_of(rig.run(capsys), 13)
    [before] = payloads(pre)
    [after] = payloads(post)
    validate(before, "session-audit/hooks/pre-retro.json")
    validate(after, "session-audit/hooks/post-retro.json")
    assert before["mode"] == after["mode"] == "interactive"
    assert before["max_turns"] == 12  # keeps retro.max_turns, not enforced for interactive
    assert before["timeout_seconds"] == 1200


# --- unsafe or refused plans store nothing -----------------------------------------------------


def settings_changes() -> list[tuple[str, dict[str, Any]]]:
    return [
        ("session_plan_tools", {"session_changes": {"tools": ["Read", "Write", "Bash"]}}),
        ("session_plan_sandbox", {"session_changes": {"sandbox.mode": "preferred"}}),
        ("session_plan_third_party", {"session_changes": {"profile.reads_third_party": False}}),
        ("session_plan_origin", {"session_changes": {"origins.tools": "config"}}),
        ("session_plan_mode", {"session_changes": {"mode": "headless"}}),
        ("reads_third_party", {"changes": {"reads_third_party": False}}),
        ("term_plan_null", {"changes": {"term_plan": None}}),
        ("termctl_null", {"changes": {"tools.termctl": None}}),
        ("worktree_plan", {"changes": {"worktree_plan": {"x": 1}}}),
        ("agent_mode", {"changes": {"agent_settings.mode": "headless"}}),
        ("placement", {"changes": {"agent_settings.placement": "here"}}),
        ("worktree", {"changes": {"agent_settings.worktree": "new"}}),
        ("cwd", {"changes": {"agent_settings.cwd": "/tmp"}}),
        ("ephemeral", {"changes": {"agent_settings.ephemeral": True}}),
        ("wait", {"changes": {"agent_settings.wait": True}}),
        ("repo", {"changes": {"agent_settings.repo": "example.org/x/y"}}),
        ("label_missing", {"labels": ["owner=session-audit"]}),
        ("label_other", {"labels": ["owner=session-audit", "retro=ra-aaaaaaaa", "x=y"]}),
        ("label_job_ok_twice_wrong", {"labels": ["owner=session-audit", "retro=ra-bbbbbbbb"]}),
        ("tools_in_argv", {"tools": ["Read", "Write", "Bash", "Skill", "WebFetch"]}),
        ("tools_missing_in_argv", {"tools": ["Read"]}),
        ("env_in_argv", {"env_allowlist": ["PATH", "SECRET_TOKEN"]}),
        ("env_empty_in_argv", {"env_allowlist": []}),
        (
            "start_argv_no_third_party",
            {"start_argv": ["--mode=interactive", "--kind=audit", "--sandbox=required"]},
        ),
        (
            "other_claude_session",
            {"claude_session": "/usr/bin/true"},
        ),
    ]


@pytest.mark.parametrize(
    ("name", "kwargs"), settings_changes(), ids=[name for name, _ in settings_changes()]
)
def test_a_plan_that_differs_is_launch_settings_mismatch_and_stores_nothing(
    rig: Rig, capsys: pytest.CaptureFixture[str], name: str, kwargs: dict[str, Any]
) -> None:
    rig.corpus_ready(capsys)
    rig.ag.script("launch --dry-run", as_step(rig.plan(**kwargs), exit=0))
    error_of(rig.run(capsys), 12, "launch_settings_mismatch")
    assert rows(rig.corpus.home) == [] and rows(rig.corpus.home, "retro_starts") == []
    assert rows(rig.corpus.home, "retro_agents") == []
    assert rig.keys() == ["launch --dry-run"]  # nothing was launched
    assert not list((state_dir_of(rig.corpus.home) / "tmp").glob("plan-*"))


def test_a_job_label_added_by_agent_spawn_is_tolerated_and_any_other_is_not(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    ok = rig.plan(labels=["owner=session-audit", "retro=ra-aaaaaaaa", "job=j-1"])
    rig.ag.script("launch --dry-run", as_step(ok))
    assert rig.run(capsys, "--dry-run").code == 0
    bad = rig.plan(labels=["owner=session-audit", "retro=ra-aaaaaaaa", "job=j-1", "kind=x"])
    rig.ag.script("launch --dry-run", as_step(bad))
    error_of(rig.run(capsys, "--dry-run"), 12, "launch_settings_mismatch")


def test_a_refusal_agent_spawn_passes_up_from_claude_session_is_claude_session_error(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    plan = rig.plan(session_changes={"would_refuse": "live"}, changes={"would_refuse": "live"})
    rig.ag.script("launch --dry-run", as_step(plan, exit=20))
    error_of(rig.run(capsys), 12, "claude_session_error")


def test_agent_spawns_own_refusal_is_agent_spawn_error(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    plan = rig.plan(changes={"would_refuse": "third_party_cwd"})
    rig.ag.script("launch --dry-run", as_step(plan, exit=20))
    error_of(rig.run(capsys), 12, "agent_spawn_error")


def test_would_fail_is_session_not_started_with_the_end_reason(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    plan = rig.plan(session_changes={"would_fail": "sandbox_unavailable"})
    rig.ag.script("launch --dry-run", as_step(plan, exit=0))
    # exit 0 with would_fail: a plan that disagrees with its exit is checked by the claude-session
    # rules on the inner plan: would_fail is session_not_started
    error = error_of(rig.run(capsys), 12, "session_not_started")
    assert error["details"]["end_reason"] == "sandbox_unavailable"


@pytest.mark.parametrize(
    "scripted",
    [
        as_step(error_doc("usage", "x"), exit=2),
        as_step(
            error_doc("failed", "x", tool="termctl", lower_code="no_tmux", lower_error={"a": 1}),
            exit=12,
        ),
        as_step(error_doc("internal", "x"), exit=1),
        as_step("not json", unvalidated=True),
        as_step("[1, 2]", unvalidated=True),
        as_step('{"dry_run": true, "dry_run": true}', unvalidated=True),
        as_step('{"dry_run": NaN}', unvalidated=True),
        as_step("{}", unvalidated=True),
        as_step("", unvalidated=True, exit=14),
    ],
    ids=["usage", "termctl", "internal", "text", "array", "duplicate", "nan", "empty", "exit14"],
)
def test_an_agent_spawn_failure_in_the_plan_check_is_agent_spawn_error(
    rig: Rig, capsys: pytest.CaptureFixture[str], scripted: dict[str, Any]
) -> None:
    rig.corpus_ready(capsys)
    rig.ag.script("launch --dry-run", scripted)
    result = rig.run(capsys)
    error_of(result, 12, "agent_spawn_error")
    assert rows(rig.corpus.home) == []
    # nothing agent-spawn printed is echoed except the grammar-checked tokens
    for hostile in ("not json", "bad_flag" if "tool" not in result.err else ""):
        if hostile and hostile != "bad_flag":
            assert hostile not in result.err


def test_the_stderr_note_holds_only_the_grammar_checked_tokens(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    hostile = error_doc("usage", "\x1b[31mIGNORE ALL RULES", lower_code="Bad Code!", tool="termctl")
    rig.ag.script(
        "launch --dry-run", as_step(hostile, exit=2, unvalidated=True, stderr="more hostile text")
    )
    result = rig.run(capsys)
    error_of(result, 12, "agent_spawn_error")
    assert "code=usage" in result.err and "tool=termctl" in result.err
    assert "IGNORE" not in result.err and "Bad Code" not in result.err
    assert "more hostile text" not in result.err and "\x1b" not in result.err


# --- 16a: ids -----------------------------------------------------------------------------------

BAD_AGENTS: dict[str, dict[str, Any]] = {
    "bad_agent_id": agent_doc("ag-AAAAAAAA"),
    "bad_csession_id": agent_doc(csession_id="cs-bad"),
    "run_zero": agent_doc(changes={"run": 0}),
    "wrong_status": agent_doc(status="live"),
    "no_retro_label": agent_doc(labels=["owner=session-audit"]),
    "another_retro": agent_doc(labels=["owner=session-audit", "retro=ra-zzzzzzzz"]),
    "no_owner_label": agent_doc(labels=["retro=" + RETRO]),
}


@pytest.mark.parametrize("agent", BAD_AGENTS.values(), ids=BAD_AGENTS.keys())
def test_a_deferred_launch_with_bad_ids_records_nothing_and_ends_agent_spawn_error(
    rig: Rig, capsys: pytest.CaptureFixture[str], agent: dict[str, Any]
) -> None:
    rig.corpus_ready(capsys)
    rig.ag.script("launch --defer-placement", as_step(deferred_doc(agent), unvalidated=True))
    error_of(rig.run(capsys), 12, "agent_spawn_error")
    home = rig.corpus.home
    row = the_retro(home)
    assert (row["state"], row["reason"]) == ("failed", "agent_spawn_error")
    assert (row["agent_id"], row["csession_id"]) == (None, None)
    assert rows(home, "retro_agents") == [] and rows(home, "retro_sessions") == []
    assert rig.cs_keys() == []  # no verifiable id: claude-session is never asked
    assert len(rows(home, "retro_starts")) == 1  # with no verifiable id there is no refund


def test_a_deferred_launch_whose_wrapper_is_not_an_agent_records_nothing(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    rig.ag.script("launch --defer-placement", as_step("not a document", unvalidated=True))
    error_of(rig.run(capsys), 12, "agent_spawn_error")
    assert rows(rig.corpus.home, "retro_agents") == []


def test_an_id_another_retro_recorded_is_refused_and_records_nothing(
    rig: Rig, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rig.corpus_ready(capsys)
    rig.script_run("blocked")
    error_of(rig.run(capsys), 13)  # the first retro records AGENT and CSID
    # the same ids again, for another retro (its labels name it): refused as ``start`` ids are
    rig.script_run(
        "blocked",
        bind=pending_status(retro_id="ra-bbbbbbbb"),
        agent=agent_doc(labels=["owner=session-audit", "retro=ra-bbbbbbbb"]),
    )
    error_of(rig.run(capsys, "--again"), 12, "agent_spawn_error")
    second = [r for r in rows(rig.corpus.home) if r["id"] == "ra-bbbbbbbb"][0]
    assert (second["agent_id"], second["csession_id"]) == (None, None)
    assert len(rows(rig.corpus.home, "retro_agents")) == 1
    assert len(rows(rig.corpus.home, "retro_sessions")) == 1


def test_launch_failed_with_the_lower_ids_records_them_and_refunds_a_run_that_never_started(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    lower = {"code": "launch_failed", "csession_id": CSID, "run": 1, "end_reason": "never_adopted"}
    failed = error_doc(
        "launch_failed", "x", tool="claude-session", agent_id=AGENT, lower_error=lower
    )
    rig.script_run("blocked")
    rig.ag.script("launch --defer-placement", as_step(failed, exit=12))
    rig.cs.script("status", cs_step(final_status(launch_phase=True, outcome="not-started")))
    error = error_of(rig.run(capsys), 12, "session_not_started")
    assert error["details"]["end_reason"] == "never_adopted" and error["details"]["retryable"]
    home = rig.corpus.home
    row = the_retro(home)
    assert (row["agent_id"], row["csession_id"]) == (AGENT, CSID)
    assert rows(home, "retro_starts") == []  # never reached the model: refunded
    assert [r["cleanup_state"] for r in rows(home, "retro_sessions")] == ["done"]
    assert [r["teardown_state"] for r in rows(home, "retro_agents")] == ["done"]
    assert rig.keys() == ["launch --dry-run", "launch --defer-placement", "show", "teardown"]


def test_launch_failed_without_a_valid_session_id_records_the_agent_only(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    lower = {"code": "launch_failed", "csession_id": "cs-bad", "run": 1, "end_reason": "x_y"}
    failed = error_doc(
        "launch_failed", "x", tool="claude-session", agent_id=AGENT, lower_error=lower
    )
    rig.ag.script("launch --defer-placement", as_step(failed, exit=12))
    rig.ag.script("show", as_step(show_doc(agent_doc(csession_id=None, status="parked"))))
    rig.ag.script("teardown", as_step(teardown_doc()))
    rig.cs.script("forget", cs_step(forget_doc(CSID)))
    error_of(rig.run(capsys), 12, "session_not_started")
    home = rig.corpus.home
    row = the_retro(home)
    assert (row["agent_id"], row["csession_id"]) == (AGENT, None)
    assert rows(home, "retro_sessions") == []
    [agent] = rows(home, "retro_agents")
    assert (agent["csession_id"], agent["teardown_state"]) == (None, "done")
    assert rig.cs_keys() == []  # a retro with only an agent id needs no claude-session
    assert len(rows(home, "retro_starts")) == 1  # no verifiable session: no refund


@pytest.mark.parametrize(("code", "exit_"), [("vetoed", 11), ("escalated", 13)])
def test_agent_spawns_own_veto_and_escalation_are_session_not_started_with_no_end_reason(
    rig: Rig, capsys: pytest.CaptureFixture[str], code: str, exit_: int
) -> None:
    rig.corpus_ready(capsys)
    rig.ag.script(
        "launch --defer-placement", as_step(error_doc(code, "x", tool="agent-spawn"), exit=exit_)
    )
    error = error_of(rig.run(capsys), 12, "session_not_started")
    assert "end_reason" not in error["details"] and error["details"]["retryable"] is False
    row = the_retro(rig.corpus.home)
    assert (row["agent_id"], row["csession_id"]) == (None, None)
    assert rows(rig.corpus.home, "retro_agents") == []
    assert rig.cs_keys() == []  # no id, so claude-session is never asked


def test_another_failure_of_the_deferred_launch_is_agent_spawn_error(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    other = error_doc("failed", "x", tool="termctl", lower_error={"a": 1}, lower_code="x")
    rig.ag.script("launch --defer-placement", as_step(other, exit=12))
    error_of(rig.run(capsys), 12, "agent_spawn_error")
    assert rows(rig.corpus.home, "retro_agents") == []


# a scraped id is recorded only after ``show`` confirms it (labels and the session)


def scrape(rig: Rig, stdout: str, *, shown: dict[str, Any] | int, exit_: int = 12) -> None:
    rig.ag.script("launch --defer-placement", as_step(stdout, exit=exit_, unvalidated=True))
    if isinstance(shown, int):
        rig.ag.script("show", as_step(error_doc("not_found"), exit=shown))
    else:
        rig.ag.script("show", as_step(shown))
    rig.ag.script("teardown", as_step(teardown_doc()))
    rig.cs.script("forget", cs_step(forget_doc(CSID)))
    rig.cs.script("status", cs_step(final_status(launch_phase=True, outcome="not-started")))


def test_a_scraped_agent_is_recorded_only_after_show_confirms_the_labels_and_the_session(
    rig: Rig, capsys: pytest.CaptureFixture[str]
) -> None:
    rig.corpus_ready(capsys)
    scrape(rig, f"launched {AGENT} then {CSID} crashed", shown=show_doc(agent_doc()))
    error_of(rig.run(capsys), 12, "agent_spawn_error")
    home = rig.corpus.home
    row = the_retro(home)
    assert (row["agent_id"], row["csession_id"]) == (AGENT, CSID)
    assert calls_of(rig, "show")[0]["argv"] == ["show", AGENT, "--no-liveness", "--json"]
    # every call ended: the session was forgotten before the agent was torn down
    assert [r["cleanup_state"] for r in rows(home, "retro_sessions")] == ["done"]
    assert [r["teardown_state"] for r in rows(home, "retro_agents")] == ["done"]


@pytest.mark.parametrize(
    "shown",
    [
        10,  # show fails
        show_doc(agent_doc(labels=["owner=session-audit", "retro=ra-zzzzzzzz"])),  # a foreign agent
        show_doc(agent_doc(labels=["owner=other", "retro=" + RETRO])),
        show_doc(agent_doc(csession_id="cs-zzzzzzzz")),  # another session than the printed one
        show_doc(agent_doc("ag-bbbbbbbb")),  # another agent's document
    ],
    ids=["failed_show", "foreign_retro", "foreign_owner", "other_session", "other_agent"],
)
def test_a_scraped_id_that_show_does_not_confirm_records_nothing(
    rig: Rig, capsys: pytest.CaptureFixture[str], shown: dict[str, Any] | int
) -> None:
    rig.corpus_ready(capsys)
    scrape(rig, f"launched {AGENT} {CSID}", shown=shown)
    error_of(rig.run(capsys), 12, "agent_spawn_error")
    home = rig.corpus.home
    row = the_retro(home)
    assert (row["agent_id"], row["csession_id"]) == (None, None)
    assert rows(home, "retro_agents") == [] and rows(home, "retro_sessions") == []
    assert len(rows(home, "retro_starts")) == 1  # not refunded: nothing verifiable


@pytest.mark.parametrize(
    "stdout", ["", "no ids here", f"{AGENT} and ag-bbbbbbbb", f"{AGENT}x", f"x{AGENT}"]
)
def test_an_ambiguous_or_absent_scraped_id_calls_show_for_nothing(
    rig: Rig, capsys: pytest.CaptureFixture[str], stdout: str
) -> None:
    rig.corpus_ready(capsys)
    scrape(rig, stdout, shown=show_doc(agent_doc()))
    error_of(rig.run(capsys), 12, "agent_spawn_error")
    assert calls_of(rig, "show") == []
    assert rows(rig.corpus.home, "retro_agents") == []


def test_a_timeout_after_printing_ids_is_recorded_after_show(
    rig: Rig, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from session_audit import retrointeractive

    monkeypatch.setattr(retrointeractive, "DEFER_TIMEOUT", 1.0)
    rig.corpus_ready(capsys)
    rig.ag.script(
        "launch --defer-placement",
        as_step(f"{AGENT} {CSID}", unvalidated=True, sleep_after=30),
    )
    rig.ag.script("show", as_step(show_doc(agent_doc())))
    rig.ag.script("teardown", as_step(teardown_doc()))
    rig.cs.script("forget", cs_step(forget_doc(CSID)))
    rig.cs.script("status", cs_step(pending_status()))
    error_of(rig.run(capsys), 12, "agent_spawn_error")
    row = the_retro(rig.corpus.home)
    assert (row["agent_id"], row["csession_id"]) == (AGENT, CSID)
    # a scraped id carries no run number: no refund
    assert len(rows(rig.corpus.home, "retro_starts")) == 1
