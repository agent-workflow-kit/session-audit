"""``publish.*`` and the two publish hooks of the config (issue #42; interface, Config and Retro
publish, Targets): defaults, the grammar of targets, the refusals, the schema agreeing with the
code, and the example. Nothing here starts a program."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from session_audit.config import (
    CommandTarget,
    FileTarget,
    LoadedConfig,
    Settings,
    load_config,
    validate_document,
)
from session_audit.errors import CliError
from tests.fake_gateway import FakeGateway
from tests.schemas import OWN_SCHEMA_ROOT, validate

ROOT = Path(__file__).resolve().parent.parent
HOME = "/home/u"
CONFIG_DIR = f"{HOME}/.config/session-audit"
CONFIG = f"{CONFIG_DIR}/config.yaml"
ENV = {"HOME": HOME}
SECRET = "SEKRET-VALUE-9f3a"
SCHEMA = json.loads((OWN_SCHEMA_ROOT / "config.json").read_text(encoding="utf-8"))


def tree() -> FakeGateway:
    gw = FakeGateway()
    gw.add_dir("/", uid=0, mode=0o755)
    gw.add_dir("/home", uid=0, mode=0o755)
    gw.add_dir(HOME, mode=0o700)
    gw.add_dir(f"{HOME}/.config", mode=0o700)
    gw.add_dir(CONFIG_DIR, mode=0o700)
    return gw


def load_text(text: str) -> LoadedConfig:
    gw = tree()
    gw.add_file(CONFIG, text)
    return load_config(gw, ENV)


def settings(document: dict[str, Any]) -> Settings:
    return validate_document(document, HOME)


def invalid(document: dict[str, Any]) -> str | None:
    """The ``field`` of the ``config_invalid`` error the document gives."""
    with pytest.raises(CliError) as raised:
        settings(document)
    error = raised.value
    assert error.code == "config_invalid" and error.exit_code == 2
    assert SECRET not in str(error) and SECRET not in json.dumps(error.envelope())
    return error.details.get("field")


def command(**more: Any) -> dict[str, Any]:
    return {"type": "command", "argv": ["/usr/bin/post", "--channel", "retros"], **more}


def publish(**targets: dict[str, Any]) -> dict[str, Any]:
    return {"publish": {"targets": targets}}


# --- defaults and the valid shapes ---------------------------------------------------------------


def test_the_defaults_publish_nothing() -> None:
    s = Settings()
    assert s.publish.targets == {} and s.publish.allow_yes is False and s.publish.per_day == 10
    assert s.hooks.pre_publish == () and s.hooks.post_publish == ()


def test_the_documented_example_loads() -> None:
    text = """
publish:
  allow_yes: false
  per_day: 10
  targets:
    team-chat:
      type: command
      argv: [~/.local/bin/post-to-chat, --channel, retros]
      timeout: 30s
      env_allowlist: [PATH, HOME, LANG, CHAT_TOKEN]
      include: [summary, findings]
      max_bytes: 32KB
    notes:
      type: file
      directory: ~/notes/retros
"""
    loaded = load_text(text)
    assert loaded.error is None
    chat = loaded.settings.publish.targets["team-chat"]
    assert isinstance(chat, CommandTarget)
    assert chat.argv == (f"{HOME}/.local/bin/post-to-chat", "--channel", "retros")
    assert chat.timeout == timedelta(seconds=30) and chat.max_bytes == 32 * 1024
    assert chat.env_allowlist == ("PATH", "HOME", "LANG", "CHAT_TOKEN")
    notes = loaded.settings.publish.targets["notes"]
    assert isinstance(notes, FileTarget) and notes.directory == f"{HOME}/notes/retros"
    assert notes.include == ("summary", "findings") and notes.max_bytes == 64 * 1024


def test_a_command_target_has_the_documented_defaults() -> None:
    target = settings(publish(chat={"type": "command", "argv": ["/bin/x"]})).publish.targets["chat"]
    assert isinstance(target, CommandTarget)
    assert target.timeout == timedelta(seconds=30)
    assert target.env_allowlist == ("PATH", "HOME", "LANG")
    assert target.include == ("summary", "findings") and target.max_bytes == 65536


def test_the_home_is_expanded_only_for_a_leading_tilde_slash_of_argv0_and_directory() -> None:
    s = settings(
        publish(
            a={"type": "command", "argv": ["~/bin/x", "~/not-expanded", "~"]},
            b={"type": "file", "directory": "~/n"},
        )
    )
    assert s.publish.targets["a"].argv == (f"{HOME}/bin/x", "~/not-expanded", "~")  # type: ignore[union-attr]
    assert s.publish.targets["b"].directory == f"{HOME}/n"  # type: ignore[union-attr]


def test_the_limits_are_accepted_at_their_edges() -> None:
    targets = {
        f"t{i}": {"type": "command", "argv": ["/bin/x" + "a" * 4090, *["b" * 4096] * 31]}
        for i in range(16)
    }
    targets["t0"]["timeout"] = "300s"
    targets["t1"]["timeout"] = "5m"
    targets["t2"]["max_bytes"] = "1MB"
    targets["t3"]["max_bytes"] = 1048576
    targets["t4"]["max_bytes"] = "1B"
    targets["t5"]["include"] = ["candidates", "findings", "summary"]
    targets["t6"]["env_allowlist"] = [f"V{i}" for i in range(64)]
    s = settings({"publish": {"targets": targets, "per_day": 1000}})
    assert len(s.publish.targets) == 16 and s.publish.per_day == 1000
    assert settings({"publish": {"per_day": 1}}).publish.per_day == 1


def test_the_target_name_can_be_32_characters_and_start_with_a_digit() -> None:
    names = ["0", "9-a_b", "a" * 32]
    s = settings(publish(**{n: {"type": "file", "directory": "/n"} for n in names}))
    assert set(s.publish.targets) == set(names)


def test_targets_of_two_drop_ins_merge_by_name_and_a_list_is_replaced(tmp_path: Path) -> None:
    gw = tree()
    gw.add_file(
        CONFIG,
        "publish:\n  targets:\n    a:\n      type: command\n      argv: [/bin/a, one]\n"
        "      include: [summary]\n",
    )
    gw.add_dir(f"{CONFIG_DIR}/config.d", mode=0o700)
    gw.add_file(
        f"{CONFIG_DIR}/config.d/10.yaml",
        "publish:\n  targets:\n    a:\n      argv: [/bin/a, two]\n    b:\n      type: file\n"
        "      directory: /n\n",
    )
    loaded = load_config(gw, ENV)
    assert loaded.error is None
    a = loaded.settings.publish.targets["a"]
    assert (
        isinstance(a, CommandTarget) and a.argv == ("/bin/a", "two") and a.include == ("summary",)
    )
    assert set(loaded.settings.publish.targets) == {"a", "b"}


def test_a_drop_in_cannot_remove_a_target_and_the_cap_applies_after_merging() -> None:
    gw = tree()
    gw.add_file(CONFIG, "publish:\n  targets:\n    a:\n      type: file\n      directory: /n\n")
    gw.add_dir(f"{CONFIG_DIR}/config.d", mode=0o700)
    gw.add_file(f"{CONFIG_DIR}/config.d/10.yaml", "publish:\n  targets:\n    a: null\n")
    loaded = load_config(gw, ENV)
    assert loaded.error is not None and loaded.error.code == "config_invalid"
    many = "".join(f"    t{i}:\n      type: file\n      directory: /n\n" for i in range(9))
    more = "".join(f"    u{i}:\n      type: file\n      directory: /n\n" for i in range(8))
    gw = tree()
    gw.add_file(CONFIG, "publish:\n  targets:\n" + many)
    gw.add_dir(f"{CONFIG_DIR}/config.d", mode=0o700)
    gw.add_file(f"{CONFIG_DIR}/config.d/10.yaml", "publish:\n  targets:\n" + more)
    loaded = load_config(gw, ENV)  # 9 + 8 = 17 after merging
    assert loaded.error is not None and loaded.error.details.get("field") == "publish.targets"


def test_a_drop_in_that_changes_the_type_of_a_command_target_is_config_invalid() -> None:
    gw = tree()
    gw.add_file(CONFIG, "publish:\n  targets:\n    a:\n      type: command\n      argv: ['/x']\n")
    gw.add_dir(f"{CONFIG_DIR}/config.d", mode=0o700)
    gw.add_file(
        f"{CONFIG_DIR}/config.d/10.yaml",
        "publish:\n  targets:\n    a:\n      type: file\n      directory: /n\n",
    )
    loaded = load_config(gw, ENV)
    assert loaded.error is not None and loaded.error.code == "config_invalid"
    assert loaded.error.details.get("field") == "publish.targets.a.argv"
    assert "/x" not in str(loaded.error) and "/n" not in str(loaded.error)


def test_the_publish_hooks_append_across_files_like_the_other_hook_lists() -> None:
    gw = tree()
    gw.add_file(CONFIG, 'hooks:\n  pre-publish:\n    - cmd: "gate one"\n')
    gw.add_dir(f"{CONFIG_DIR}/config.d", mode=0o700)
    gw.add_file(
        f"{CONFIG_DIR}/config.d/10.yaml",
        'hooks:\n  pre-publish:\n    - cmd: "gate two"\n      timeout: 5s\n'
        '  post-publish:\n    - cmd: "log"\n      async: true\n',
    )
    hooks = load_config(gw, ENV).settings.hooks
    assert [h.cmd for h in hooks.pre_publish] == ["gate one", "gate two"]
    assert hooks.pre_publish[0].timeout == timedelta(seconds=30)
    assert hooks.pre_publish[1].timeout == timedelta(seconds=5)
    assert hooks.post_publish[0].run_async is True


def test_async_is_only_for_post_publish() -> None:
    assert invalid({"hooks": {"pre-publish": [{"cmd": "x", "async": True}]}}) == "hooks.pre-publish"
    assert invalid({"hooks": {"post-publish": [{"cmd": ""}]}}) == "hooks.post-publish"
    assert invalid({"hooks": {"post-publish": [{"cmd": "x", "timeout": "601s"}]}}) == (
        "hooks.post-publish"
    )


# --- refusals ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "document",
    [
        {"publish": {"bogus": 1}},
        {"publish": []},
        {"publish": {"targets": []}},
        {"publish": {"targets": "chat"}},
        {"publish": {"allow_yes": "yes"}},
        {"publish": {"allow_yes": 1}},
        {"publish": {"allow_yes": None}},
        {"publish": {"per_day": 0}},
        {"publish": {"per_day": 1001}},
        {"publish": {"per_day": "10"}},
        {"publish": {"per_day": True}},
        {"publish": {"per_day": 1.5}},
    ],
)
def test_a_bad_publish_block_names_its_key(document: dict[str, Any]) -> None:
    field = invalid(document)
    assert field is not None and field.startswith("publish")


def test_a_key_under_publish_is_named_by_its_path() -> None:
    assert invalid({"publish": {"bogus": 1}}) == "publish.bogus"
    assert invalid({"publish": {"per_day": 0}}) == "publish.per_day"
    assert invalid({"publish": {"allow_yes": "yes"}}) == "publish.allow_yes"


def test_more_than_16_targets_is_refused() -> None:
    targets = {f"t{i}": {"type": "file", "directory": "/n"} for i in range(17)}
    assert invalid({"publish": {"targets": targets}}) == "publish.targets"


@pytest.mark.parametrize(
    "name", ["", "Chat", "-a", "_a", "a" * 33, "a b", "a.b", "a/b", "é", f"x{SECRET}.", "a\n"]
)
def test_a_target_name_outside_the_grammar_is_refused_without_echo(name: str) -> None:
    assert invalid(publish(**{name: {"type": "file", "directory": "/n"}})) == "publish.targets"


@pytest.mark.parametrize(
    "target",
    [{"type": "webhook"}, {"type": None}, {}, {"argv": ["/bin/x"]}, {"type": 5}, "command", None],
)
def test_a_target_needs_a_known_type(target: object) -> None:
    assert invalid({"publish": {"targets": {"chat": target}}}) == "publish.targets.chat"


def test_a_key_of_the_other_type_is_refused_by_its_path() -> None:
    assert invalid(publish(chat={**command(), "directory": "/n"})) == (
        "publish.targets.chat.directory"
    )
    assert invalid(publish(notes={"type": "file", "directory": "/n", "argv": ["/x"]})) == (
        "publish.targets.notes.argv"
    )
    assert invalid(publish(notes={"type": "file", "directory": "/n", "timeout": "5s"})) == (
        "publish.targets.notes.timeout"
    )
    assert invalid(publish(chat={**command(), "env_allowlist_x": []})) == (
        "publish.targets.chat.env_allowlist_x"
    )


def test_an_unknown_key_with_hostile_text_is_reported_as_its_target() -> None:
    assert invalid(publish(chat={**command(), f"k{SECRET}!": 1})) == "publish.targets.chat"


def test_a_missing_required_key_is_named() -> None:
    assert invalid(publish(chat={"type": "command"})) == "publish.targets.chat.argv"
    assert invalid(publish(notes={"type": "file"})) == "publish.targets.notes.directory"


@pytest.mark.parametrize(
    "argv",
    [
        [],
        "/bin/x",
        None,
        ["bin/x"],
        ["./x"],
        ["x"],
        ["~"],
        ["~user/x"],
        ["~x/y"],
        ["~/"[:1]],
        ["/a/../b"],
        ["/a/./b"],
        ["/.."],
        ["/a/.."],
        ["/."],
        ["~/../x"],
        ["~/./x"],
        [""],
        ["/bin/x", ""],
        ["/bin/x", 5],
        ["/bin/x", None],
        ["/bin/x", "a\nb"],
        ["/bin/x", "a\x00b"],
        ["/bin/x", "a\x07b"],
        ["/bin/x", "a\x7fb"],
        ["/bin/x", "a\x9fb"],
        ["/bin/x", "a" * 4097],
        ["/" + "a" * 4096],
        ["/bin/x\n"],
        ["/bin/x"] + ["a"] * 32,
        ["/bin/x", "\ud800"],
    ],
)
def test_a_bad_argv_is_refused(argv: object) -> None:
    assert invalid(publish(chat={"type": "command", "argv": argv})) == "publish.targets.chat.argv"


def test_argv_arguments_after_the_first_may_be_anything_printable() -> None:
    target = settings(
        publish(chat=command(argv=["/bin/x", "--a=b c", "../rel", "~user", "-", "é", "$(x)"]))
    ).publish.targets["chat"]
    assert isinstance(target, CommandTarget) and target.argv[2] == "../rel"


@pytest.mark.parametrize(
    "directory",
    [
        "",
        "n",
        "./n",
        "~",
        "~user/n",
        "/a/../n",
        "/a/./n",
        "~/../n",
        "/n\n",
        "/n\x00",
        "/" + "a" * 4096,
        None,
        5,
        ["/n"],
    ],
)
def test_a_bad_directory_is_refused(directory: object) -> None:
    field = invalid(publish(notes={"type": "file", "directory": directory}))
    assert field == "publish.targets.notes.directory"


@pytest.mark.parametrize("timeout", [0, "0s", "301s", "5.01m", 301, -1, True, "1h", "x", None, ""])
def test_a_bad_timeout_is_refused(timeout: object) -> None:
    assert invalid(publish(chat=command(timeout=timeout))) == "publish.targets.chat.timeout"


@pytest.mark.parametrize(
    "size", [0, "0", "1MB1", "1.5KB", "2MB", 1048577, "1025KB", "-1", True, None, "", "1 KB"]
)
def test_a_bad_max_bytes_is_refused(size: object) -> None:
    assert invalid(publish(chat=command(max_bytes=size))) == "publish.targets.chat.max_bytes"
    assert invalid(publish(notes={"type": "file", "directory": "/n", "max_bytes": size})) == (
        "publish.targets.notes.max_bytes"
    )


@pytest.mark.parametrize(
    "include",
    [[], ["summary", "summary"], ["bogus"], ["Summary"], "summary", None, ["summary", 1], [None]],
)
def test_a_bad_include_is_refused(include: object) -> None:
    assert invalid(publish(chat=command(include=include))) == "publish.targets.chat.include"


# The names the interface lists, with the pattern each one is refused by (Targets).
DENIED = [
    "SESSION_AUDIT_X",
    "SESSION_AUDIT_",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "LD_",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_",
    "FOO_PRELOAD",
    "_PRELOAD",
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHON",
    "PYTHON3",
    "BASH_ENV",
    "ENV",
    "IFS",
    "NODE_OPTIONS",
    "PERL5LIB",
    "RUBYOPT",
    "RUBYLIB",
    "PERL5OPT",
    "PERLLIB",
    "GLIBC_TUNABLES",
    "JAVA_TOOL_OPTIONS",
    "_JAVA_OPTIONS",
    "JDK_JAVA_OPTIONS",
    "NODE_PATH",
    "GCONV_PATH",
    "LOCPATH",
    "NLSPATH",
    "HOSTALIASES",
    "MALLOC_CONF",
    "MALLOC_",
    "SHELLOPTS",
    "BASHOPTS",
    "PS4",
    "PERL5DB",
    "LUA_INIT",
    "LUA_INIT_5_3",
    "LUA_INIT_",
    "GIT_DIR",
    "GIT_SSH_COMMAND",
    "GIT_",
    "SSH_AUTH_SOCK",
    "http_proxy",
    "https_proxy",
    "HTTPS_PROXY",
    "NO_PROXY",
    "all_Proxy",
    "x_proxy",
    "_PROXY",
]
ALLOWED = [
    "PATH",
    "HOME",
    "LANG",
    "CHAT_TOKEN",
    "GITHUB_TOKEN",
    "GIT",
    "ENVIRONMENT",
    "ENV_FILE",
    "IFS2",
    "LDX",
    "LD",
    "DYLD",
    "PROXY",
    "PROXY_URL",
    "PRELOAD",
    "MY_PRELOADED",
    "PYTHO",
    "SESSION_AUDIT",
    "SESSION_AUDITX",
    "NODE_OPTION",
    "GLIBC_TUNABLESX",
    "PERL5OPTS",
    "MALLOC",
    "XMALLOC_CONF",
    "SHELLOPTSX",
    "BASHOPTS2",
    "PS1",
    "PS40",
    "PERL5DBX",
    "LUA_INITX",
    "LUA_PATH",
    "JAVA_HOME",
    "BASH_ENVX",
    "SSH_AUTH_SOCKS",
    "_X",
    "a",
    "x" * 64,
]


@pytest.mark.parametrize("name", DENIED)
def test_a_denied_environment_name_is_refused(name: str) -> None:
    field = invalid(publish(chat=command(env_allowlist=["PATH", name])))
    assert field == "publish.targets.chat.env_allowlist"


@pytest.mark.parametrize("name", ALLOWED)
def test_an_ordinary_environment_name_is_accepted(name: str) -> None:
    target = settings(publish(chat=command(env_allowlist=[name]))).publish.targets["chat"]
    assert isinstance(target, CommandTarget) and target.env_allowlist == (name,)


@pytest.mark.parametrize(
    "names",
    [
        "PATH",
        None,
        ["PATH", "PATH"],
        ["1X"],
        ["A-B"],
        ["A B"],
        [""],
        ["x" * 65],
        [5],
        [f"V{i}" for i in range(65)],
        ["A\n"],
        ["é"],
    ],
)
def test_a_malformed_env_allowlist_is_refused(names: object) -> None:
    assert invalid(publish(chat=command(env_allowlist=names))) == (
        "publish.targets.chat.env_allowlist"
    )


def test_an_empty_env_allowlist_means_the_command_gets_no_inherited_variable() -> None:
    target = settings(publish(chat=command(env_allowlist=[]))).publish.targets["chat"]
    assert isinstance(target, CommandTarget) and target.env_allowlist == ()


def test_an_invalid_publish_config_fails_the_whole_load_and_never_echoes_a_value() -> None:
    loaded = load_text(
        f"publish:\n  targets:\n    chat:\n      type: command\n      argv: [{SECRET}]\n"
    )
    assert loaded.error is not None and loaded.error.details["field"] == "publish.targets.chat.argv"
    assert SECRET not in loaded.error.message and SECRET not in json.dumps(loaded.error.envelope())
    assert loaded.settings.publish.targets == {}  # the defaults: nothing is configured


# --- the schema agrees with the code -------------------------------------------------------------


def schema_accepts(document: dict[str, Any]) -> bool:
    try:
        validate(document, "session-audit/config.json")
    except Exception:
        return False
    return True


def code_accepts(document: dict[str, Any]) -> bool:
    try:
        settings(document)
    except Exception:
        return False
    return True


def test_the_schema_and_the_code_agree_on_the_environment_names() -> None:
    for name in [*DENIED, *ALLOWED]:
        document = publish(chat=command(env_allowlist=[name]))
        assert schema_accepts(document) == code_accepts(document), name


def test_the_schema_and_the_code_agree_on_argv0_and_directories() -> None:
    paths = [
        "/bin/x",
        "~/x",
        "x",
        "./x",
        "~",
        "~user/x",
        "/a/../b",
        "/a/./b",
        "/..",
        "/.",
        "/a/..b",
        "/a/b..",
        "/.hidden/x",
        "/a/.../b",
        "//a",
        "/",
        "~/",
        "/a\nb",
        "/a\x07",
        "/a\x7f",
        "",
        "~/../x",
        "/a/.",
    ]
    for path in paths:
        for document in (
            publish(chat={"type": "command", "argv": [path]}),
            publish(notes={"type": "file", "directory": path}),
        ):
            assert schema_accepts(document) == code_accepts(document), path


def test_the_schema_and_the_code_agree_on_the_fields_of_a_target() -> None:
    cases: list[dict[str, Any]] = [
        publish(a=command()),
        publish(a=command(timeout="300s")),
        publish(a=command(timeout=301)),  # a string's maximum is not in the schema (as everywhere)
        publish(a=command(timeout=0)),
        publish(a=command(timeout=300)),
        publish(a=command(include=[])),
        publish(a=command(include=["summary", "summary"])),
        publish(a=command(include=["bogus"])),
        publish(a=command(max_bytes="1MB")),
        publish(a=command(max_bytes=1048577)),
        publish(a=command(max_bytes="0")),
        publish(a=command(argv=[])),
        publish(a=command(argv=["/x"] * 33)),
        publish(a={"type": "file", "directory": "/n", "argv": ["/x"]}),
        publish(a={**command(), "directory": "/n"}),
        publish(a={"type": "other"}),
        publish(**{"A": command()}),
        publish(**{f"t{i}": command() for i in range(17)}),
        publish(**{f"t{i}": command() for i in range(16)}),
        {"publish": {"per_day": 0}},
        {"publish": {"per_day": 1000}},
        {"publish": {"allow_yes": True}},
        {"publish": {"allow_yes": "true"}},
        {"publish": {"nope": 1}},
        {"hooks": {"pre-publish": [{"cmd": "x"}]}},
        {"hooks": {"pre-publish": [{"cmd": "x", "async": True}]}},
        {"hooks": {"post-publish": [{"cmd": "x", "async": True, "timeout": 600}]}},
    ]
    for document in cases:
        assert schema_accepts(document) == code_accepts(document), document


def test_the_schema_defaults_are_the_code_defaults() -> None:
    props = SCHEMA["properties"]["publish"]["properties"]
    s = Settings().publish
    assert props["allow_yes"]["default"] is s.allow_yes
    assert props["per_day"]["default"] == s.per_day
    assert props["targets"]["default"] == {}
    command_props = props["targets"]["additionalProperties"]["oneOf"][0]["properties"]
    target = settings(publish(a=command())).publish.targets["a"]
    assert isinstance(target, CommandTarget)
    assert command_props["env_allowlist"]["default"] == list(target.env_allowlist)
    assert command_props["include"]["default"] == list(target.include)
    assert command_props["timeout"]["default"] == "30s" and target.timeout == timedelta(seconds=30)
    assert command_props["max_bytes"]["default"] == "64KB" and target.max_bytes == 64 * 1024


def test_every_publish_key_is_in_the_schema_and_in_the_example() -> None:
    example = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    for key in ("publish:", "allow_yes:", "per_day:", "targets:", "pre-publish:", "post-publish:"):
        assert re.search(rf"^#?\s*{re.escape(key)}", example, re.M), key
    assert set(SCHEMA["properties"]["publish"]["properties"]) == {"targets", "allow_yes", "per_day"}
    assert {"pre-publish", "post-publish"} <= set(SCHEMA["properties"]["hooks"]["properties"])


def test_the_example_enables_nothing_that_publishes() -> None:
    config = yaml.safe_load((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    assert config["publish"]["targets"] == {} and config["publish"]["allow_yes"] is False
    assert config["hooks"] == {}


def test_the_commented_example_targets_are_valid() -> None:
    from tests.test_example_config import uncommented  # the example's own uncommenting

    text = uncommented((ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    merged: dict[str, Any] = {}

    class Merge(yaml.SafeLoader):
        def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
            out: dict[Any, Any] = {}
            for k, v in node.value:
                key = self.construct_object(k, deep=True)
                val = self.construct_object(v, deep=True)
                if isinstance(out.get(key), dict) and isinstance(val, dict):
                    out[key] = {**out[key], **val}
                elif key not in out or val not in ({}, None):
                    out[key] = val
            return out

    merged = yaml.load(text, Loader=Merge)  # noqa: S506
    targets = merged["publish"]["targets"]
    assert set(targets) == {"team-chat", "notes"}
    s = settings({"publish": merged["publish"], "hooks": merged["hooks"]})
    assert isinstance(s.publish.targets["team-chat"], CommandTarget)
    assert [h.cmd for h in s.hooks.pre_publish] == ["my-publish-gate --stdin-json"]
    assert s.hooks.post_publish[0].run_async is True
