"""The target checks of ``retro publish`` (interface, Retro publish, Targets), over the in-memory
file tree: each rule of the command checks and of the directory checks, and the ``validate``
probe."""

from __future__ import annotations

import errno

import pytest

from session_audit.publishtarget import (
    check_command,
    check_directory,
    probe_directory,
    refused_directories,
)

from .fake_gateway import FakeGateway

HOME = "/home/me"
ME = 1000
ROOT = 0
REFUSED = [
    "/home/me/.local/state/session-audit",
    "/home/me/.config/session-audit",
    "/home/me/.claude/projects",
    "/home/me/.claude",
    "/home/me/.ssh",
    "/home/me/.gnupg",
]


def tree() -> FakeGateway:
    """/, /usr, /usr/bin (root); /home, /home/me (the user); a safe program and a safe notes
    directory."""
    gw = FakeGateway()
    gw.add_dir("/", uid=ROOT, mode=0o755)
    for path in ("/usr", "/usr/bin", "/home", "/bin"):
        gw.add_dir(path, uid=ROOT, mode=0o755)
    gw.add_file("/usr/bin/post", b"\x7fELF", uid=ROOT, mode=0o755)
    gw.add_dir("/home/me", uid=ME, mode=0o700)
    for path in REFUSED:
        gw.add_dir(path, uid=ME, mode=0o700)
    gw.add_dir("/home/me/notes", uid=ME, mode=0o700)
    gw.add_dir("/home/me/notes/retros", uid=ME, mode=0o700)
    return gw


# --- command checks ------------------------------------------------------------------------------


def cmd(gw: FakeGateway, *argv: str) -> str | None:
    return check_command(gw, list(argv), HOME)


def test_a_root_owned_program_passes() -> None:
    assert cmd(tree(), "/usr/bin/post", "--channel", "retros") is None


def test_a_program_of_the_user_in_the_users_directory_passes() -> None:
    gw = tree()
    gw.add_dir("/home/me/bin", uid=ME, mode=0o700)
    gw.add_file("/home/me/bin/post", b"x", uid=ME, mode=0o700)
    assert cmd(gw, "/home/me/bin/post") is None


def test_a_missing_program_is_unsafe() -> None:
    assert cmd(tree(), "/usr/bin/nope") == "target_unsafe"


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o777, 0o722, 0o702])
def test_a_program_writable_by_group_or_others_is_unsafe(mode: int) -> None:
    gw = tree()
    gw.files["/usr/bin/post"].mode = mode
    assert cmd(gw, "/usr/bin/post") == "target_unsafe"


def test_a_program_that_is_not_executable_is_unsafe() -> None:
    gw = tree()
    gw.files["/usr/bin/post"].mode = 0o644
    assert cmd(gw, "/usr/bin/post") == "target_unsafe"


def test_a_program_of_another_user_is_unsafe() -> None:
    gw = tree()
    gw.files["/usr/bin/post"].uid = 2000
    assert cmd(gw, "/usr/bin/post") == "target_unsafe"


def test_a_directory_is_not_a_program() -> None:
    assert cmd(tree(), "/usr/bin") == "target_unsafe"


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o777, 0o1777])
def test_a_group_or_world_writable_ancestor_is_unsafe_a_sticky_bit_does_not_excuse_it(
    mode: int,
) -> None:
    gw = tree()
    gw.files["/usr"].mode = mode
    assert cmd(gw, "/usr/bin/post") == "target_unsafe"


def test_an_ancestor_of_another_user_is_unsafe() -> None:
    gw = tree()
    gw.files["/usr/bin"].uid = 2000
    assert cmd(gw, "/usr/bin/post") == "target_unsafe"


def test_a_symlinked_program_into_a_writable_directory_is_unsafe() -> None:
    gw = tree()
    gw.add_dir("/tmp", uid=ROOT, mode=0o1777)
    gw.add_file("/tmp/real", b"x", uid=ME, mode=0o700)
    gw.add_symlink("/usr/bin/link", "/tmp/real", uid=ROOT)
    assert cmd(gw, "/usr/bin/link") == "target_unsafe"


def test_a_symlink_of_the_user_or_root_to_a_safe_program_passes() -> None:
    gw = tree()
    gw.add_symlink("/usr/bin/link", "/usr/bin/post", uid=ROOT)
    assert cmd(gw, "/usr/bin/link") is None


def test_a_symlink_of_another_user_is_unsafe() -> None:
    gw = tree()
    gw.add_symlink("/usr/bin/link", "/usr/bin/post", uid=2000)
    assert cmd(gw, "/usr/bin/link") == "target_unsafe"


def test_a_symlinked_directory_component_into_a_writable_directory_is_unsafe() -> None:
    gw = tree()
    gw.add_dir("/tmp", uid=ROOT, mode=0o1777)
    gw.add_dir("/tmp/d", uid=ME, mode=0o777)
    gw.add_file("/tmp/d/post", b"x", uid=ME, mode=0o700)
    gw.add_symlink("/usr/dirlink", "/tmp/d", uid=ROOT)
    assert cmd(gw, "/usr/dirlink/post") == "target_unsafe"


@pytest.mark.parametrize("argv0", ["post", "./post", "", "~/post", "/", "a\x00b"])
def test_a_path_that_is_not_absolute_or_plain_is_unsafe(argv0: str) -> None:
    assert cmd(tree(), argv0) == "target_unsafe"


def test_a_path_argument_is_checked_too() -> None:
    gw = tree()
    gw.add_file("/usr/bin/script.py", b"print(1)", uid=ROOT, mode=0o644)
    assert cmd(gw, "/usr/bin/post", "/usr/bin/script.py") is None
    gw.files["/usr/bin/script.py"].mode = 0o666
    assert cmd(gw, "/usr/bin/post", "/usr/bin/script.py") == "target_unsafe"


def test_a_home_relative_path_argument_is_expanded_and_checked() -> None:
    gw = tree()
    gw.add_file("/home/me/s.py", b"x", uid=ME, mode=0o600)
    assert cmd(gw, "/usr/bin/post", "~/s.py") is None
    gw.files["/home/me/s.py"].mode = 0o620
    assert cmd(gw, "/usr/bin/post", "~/s.py") == "target_unsafe"


def test_a_path_argument_that_does_not_exist_is_unsafe_and_other_arguments_are_not_checked() -> (
    None
):
    gw = tree()
    assert cmd(gw, "/usr/bin/post", "/nope") == "target_unsafe"
    assert cmd(gw, "/usr/bin/post", "--channel", "/nope", "relative", "~user/x") is None


def test_only_the_first_argument_is_looked_at() -> None:
    assert cmd(tree(), "/usr/bin/post", "retros", "/nope/at/all") is None


def test_the_interpreter_of_a_script_is_checked() -> None:
    gw = tree()
    gw.add_file("/usr/bin/script", b"#!/usr/bin/interp -x\nbody", uid=ROOT, mode=0o755)
    assert cmd(gw, "/usr/bin/script") == "target_unsafe"  # the interpreter does not exist
    gw.add_file("/usr/bin/interp", b"\x7fELF", uid=ROOT, mode=0o755)
    assert cmd(gw, "/usr/bin/script") is None
    gw.files["/usr/bin/interp"].mode = 0o757
    assert cmd(gw, "/usr/bin/script") == "target_unsafe"


def test_a_relative_interpreter_is_unsafe() -> None:
    gw = tree()
    gw.add_file("/usr/bin/script", b"#!python3\n", uid=ROOT, mode=0o755)
    assert cmd(gw, "/usr/bin/script") == "target_unsafe"
    gw.add_file("/usr/bin/script2", b"#!\n", uid=ROOT, mode=0o755)
    assert cmd(gw, "/usr/bin/script2") == "target_unsafe"


def test_a_file_that_is_not_a_script_has_no_interpreter_check() -> None:
    gw = tree()
    gw.add_file("/usr/bin/bin", b"# not a shebang\n#!x", uid=ROOT, mode=0o755)
    assert cmd(gw, "/usr/bin/bin") is None


def test_the_check_runs_nothing() -> None:
    gw = tree()
    cmd(gw, "/usr/bin/post", "x")
    assert gw.calls == []


# --- directory checks ----------------------------------------------------------------------------


def directory(gw: FakeGateway, path: str) -> str | None:
    return check_directory(gw, path, REFUSED, HOME)


def test_a_notes_directory_of_the_user_passes() -> None:
    assert directory(tree(), "/home/me/notes/retros") is None


def test_the_check_closes_every_descriptor_it_opens() -> None:
    gw = tree()
    opened: list[object] = []
    original = gw.open_root

    def spy(path: str | bytes) -> object:
        handle = original(path)
        opened.append(handle)
        return handle

    gw.open_root = spy  # type: ignore[method-assign]
    assert directory(gw, "/home/me/notes/retros") is None
    assert opened and all(h.closed for h in opened)  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "path",
    ["notes", "", "/", "/home/me", "/home/me/notes/../notes", "/home/me/./notes", "/home/me/.."],
)
def test_the_root_the_home_and_plain_malformed_paths_are_refused(path: str) -> None:
    assert directory(tree(), path) == "target_unsafe"


def test_a_missing_directory_is_unsafe() -> None:
    assert directory(tree(), "/home/me/notes/missing") == "target_unsafe"


def test_a_file_is_not_a_directory() -> None:
    gw = tree()
    gw.add_file("/home/me/notes/f", b"x", uid=ME, mode=0o600)
    assert directory(gw, "/home/me/notes/f") == "target_unsafe"


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o777, 0o770, 0o707])
def test_a_directory_writable_by_group_or_others_is_unsafe(mode: int) -> None:
    gw = tree()
    gw.files["/home/me/notes/retros"].mode = mode
    assert directory(gw, "/home/me/notes/retros") == "target_unsafe"


def test_a_directory_of_another_user_or_of_root_is_unsafe() -> None:
    gw = tree()
    gw.files["/home/me/notes/retros"].uid = 2000
    assert directory(gw, "/home/me/notes/retros") == "target_unsafe"
    gw.files["/home/me/notes/retros"].uid = ROOT
    assert (
        directory(gw, "/home/me/notes/retros") == "target_unsafe"
    )  # the target must be the user's


def test_an_ancestor_owned_by_root_is_allowed_and_by_another_user_is_not() -> None:
    gw = tree()
    gw.add_dir("/srv", uid=ROOT, mode=0o755)
    gw.add_dir("/srv/notes", uid=ME, mode=0o700)
    assert directory(gw, "/srv/notes") is None
    gw.files["/srv"].uid = 2000
    assert directory(gw, "/srv/notes") == "target_unsafe"


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o777, 0o1777])
def test_a_writable_ancestor_is_unsafe_even_with_a_sticky_bit(mode: int) -> None:
    gw = tree()
    gw.files["/home/me/notes"].mode = mode
    assert directory(gw, "/home/me/notes/retros") == "target_unsafe"


def test_a_symlink_component_is_unsafe() -> None:
    gw = tree()
    gw.add_symlink("/home/me/link", "/home/me/notes", uid=ME)
    assert directory(gw, "/home/me/link/retros") == "target_unsafe"
    assert directory(gw, "/home/me/link") == "target_unsafe"


@pytest.mark.parametrize("name", [".claude", ".CLAUDE", ".Claude"])
def test_a_claude_component_is_refused_casefolded(name: str) -> None:
    gw = tree()
    gw.add_dir(f"/home/me/{name}x", uid=ME, mode=0o700)
    gw.add_dir(f"/home/me/notes/{name}", uid=ME, mode=0o700)
    gw.add_dir(f"/home/me/notes/{name}/sub", uid=ME, mode=0o700)
    assert directory(gw, f"/home/me/notes/{name}") == "target_unsafe"
    assert directory(gw, f"/home/me/notes/{name}/sub") == "target_unsafe"
    assert directory(gw, f"/home/me/{name}x") is None  # only the whole component counts


@pytest.mark.parametrize("path", REFUSED)
def test_each_refused_location_and_what_is_inside_it_is_refused(path: str) -> None:
    gw = tree()
    assert directory(gw, path) == "target_unsafe"
    gw.add_dir(f"{path}/inside", uid=ME, mode=0o700)
    assert directory(gw, f"{path}/inside") == "target_unsafe"


def test_a_directory_next_to_a_refused_one_is_fine() -> None:
    gw = tree()
    gw.add_dir("/home/me/.ssh2", uid=ME, mode=0o700)
    assert directory(gw, "/home/me/.ssh2") is None


def test_a_refused_directory_reached_through_an_alias_is_refused_by_identity() -> None:
    gw = tree()
    gw.add_dir("/home/me/alias", uid=ME, mode=0o700)
    gw.files["/home/me/alias"].ino = gw.files["/home/me/.ssh"].ino  # a bind mount
    assert directory(gw, "/home/me/alias") == "target_unsafe"


def test_an_alias_of_the_home_directory_is_refused() -> None:
    gw = tree()
    gw.add_dir("/srv", uid=ROOT, mode=0o755)
    gw.add_dir("/srv/h", uid=ME, mode=0o700)
    gw.files["/srv/h"].ino = gw.files["/home/me"].ino
    assert directory(gw, "/srv/h") == "target_unsafe"


def test_a_directory_below_a_bind_mount_of_a_refused_directory_is_refused() -> None:
    gw = tree()
    gw.add_dir("/srv", uid=ROOT, mode=0o755)
    gw.add_dir("/srv/c", uid=ME, mode=0o700)
    gw.files["/srv/c"].ino = gw.files["/home/me/.claude"].ino
    gw.add_dir("/srv/c/deep", uid=ME, mode=0o700)
    assert directory(gw, "/srv/c/deep") == "target_unsafe"


def test_a_missing_refused_location_refuses_nothing() -> None:
    gw = tree()
    del gw.files["/home/me/.gnupg"]
    assert directory(gw, "/home/me/notes/retros") is None


def test_a_swapped_component_is_never_followed() -> None:
    gw = tree()

    def swap(path: str) -> None:
        if path == "/home/me/notes":
            gw.files[path] = type(gw.files[path])("symlink", target="/home/me/.ssh", uid=ME)

    gw.on_open = swap
    assert directory(gw, "/home/me/notes/retros") == "target_unsafe"


def test_the_refused_list_names_every_location_of_the_interface() -> None:
    found = refused_directories(
        {"CLAUDE_CONFIG_DIR": "/cfg"},
        HOME,
        state_directory="/st",
        config_directory="/co",
        transcript_roots=("/r1", "/r2"),
    )
    assert found == [
        "/st",
        "/co",
        "/r1",
        "/r2",
        "/home/me/.claude",
        "/home/me/.ssh",
        "/home/me/.gnupg",
        "/cfg",
    ]
    unset = refused_directories(
        {"CLAUDE_CONFIG_DIR": "relative"},
        HOME,
        state_directory="/st",
        config_directory="/co",
        transcript_roots=(),
    )
    assert "relative" not in unset and "/cfg" not in unset


# --- the validate probe --------------------------------------------------------------------------


def probe(gw: FakeGateway, path: str = "/home/me/notes/retros") -> str | None:
    return probe_directory(gw, path, REFUSED, HOME)


def names(gw: FakeGateway, directory: str) -> list[str]:
    return gw.list_dir(directory)


def test_the_probe_creates_links_and_removes_both_names() -> None:
    gw = tree()
    assert probe(gw) is None
    assert names(gw, "/home/me/notes/retros") == []


def test_the_probe_does_not_write_into_an_unsafe_directory() -> None:
    gw = tree()
    gw.files["/home/me/notes/retros"].mode = 0o777
    assert probe(gw) == "target_unsafe"
    assert names(gw, "/home/me/notes/retros") == []


@pytest.mark.parametrize("code", [errno.EPERM, errno.ENOTSUP, errno.ENOSYS, errno.EXDEV])
def test_a_refused_link_is_link_unsupported_and_the_temporary_name_is_removed(code: int) -> None:
    gw = tree()
    gw.link_errors = [code]
    assert probe(gw) == "link_unsupported"
    assert names(gw, "/home/me/notes/retros") == []


def test_another_link_error_is_unsafe() -> None:
    gw = tree()
    gw.link_errors = [errno.EIO]
    assert probe(gw) == "target_unsafe"
    assert names(gw, "/home/me/notes/retros") == []


# --- review round 1 ------------------------------------------------------------------------------


def test_a_failed_unlink_of_a_probe_name_is_unsafe_even_after_a_refused_link() -> None:
    gw = tree()
    gw.link_errors = [errno.EPERM]
    gw.unlink_errors = [errno.EIO]
    assert probe(gw) == "target_unsafe"


def test_a_failed_unlink_after_a_good_link_is_unsafe() -> None:
    gw = tree()
    gw.unlink_errors = [errno.EIO]
    assert probe(gw) == "target_unsafe"


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o1777])
def test_a_root_owned_group_or_world_writable_ancestor_is_unsafe(mode: int) -> None:
    gw = tree()
    gw.add_dir("/srv", uid=ROOT, mode=mode)
    gw.add_dir("/srv/notes", uid=ME, mode=0o700)
    assert directory(gw, "/srv/notes") == "target_unsafe"


@pytest.mark.parametrize("mode", [0o775, 0o757, 0o1777])
def test_a_writable_filesystem_root_is_unsafe(mode: int) -> None:
    gw = tree()
    gw.files["/"].mode = mode
    assert directory(gw, "/home/me/notes/retros") == "target_unsafe"


@pytest.mark.parametrize("mode", [0o770, 0o1770, 0o707])
def test_a_group_writable_target_is_unsafe_with_or_without_the_sticky_bit(mode: int) -> None:
    gw = tree()
    gw.files["/home/me/notes/retros"].mode = mode
    assert directory(gw, "/home/me/notes/retros") == "target_unsafe"


def test_a_mid_chain_ancestor_that_is_group_writable_is_unsafe_deep_in_the_path() -> None:
    gw = tree()
    gw.add_dir("/home/me/notes/a", uid=ME, mode=0o700)
    gw.add_dir("/home/me/notes/a/b", uid=ME, mode=0o770)
    gw.add_dir("/home/me/notes/a/b/c", uid=ME, mode=0o700)
    assert directory(gw, "/home/me/notes/a/b/c") == "target_unsafe"
    gw.files["/home/me/notes/a/b"].mode = 0o700
    assert directory(gw, "/home/me/notes/a/b/c") is None
