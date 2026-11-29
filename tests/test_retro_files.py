"""Steps 14 and 15's files: exact modes, atomic writes, hostile paths and a full disk (issues #26,
#44)."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from session_audit import retrofiles
from session_audit.errors import CliError
from session_audit.fencing import FencedDigest
from session_audit.gateway import SystemGateway
from session_audit.retrofiles import (
    FilesError,
    delete_local,
    prompt_text,
    remove_digest,
    write_digest_files,
    write_prompt_file,
)

RETRO = "ra-abcdefgh"
TOKEN = "t" * 32
CONTEXT = b'{"v":1}\n'


def fenced(text: bytes = b"digest text\n") -> FencedDigest:
    sha = hashlib.sha256(text).hexdigest()
    manifest = {"retro_id": RETRO, "run_token": TOKEN, "digest_sha256": sha}
    return FencedDigest(
        text, sha, manifest, (json.dumps(manifest) + "\n").encode(), (), "n", "15", 2
    )


def prompt(gateway: Any, state: Path, text: str | None = None) -> str:
    sha = hashlib.sha256(b"digest text\n").hexdigest()
    return write_prompt_file(
        gateway, str(state), RETRO, text if text is not None else prompt_text(RETRO, TOKEN, sha)
    )


@pytest.fixture
def state(tmp_path: Path) -> Path:
    directory = tmp_path / "state"
    directory.mkdir(mode=0o700)
    return directory


def mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def test_the_files_are_written_with_exact_modes_and_the_manifest_hash(state: Path) -> None:
    previous = os.umask(0o022)  # the modes are exact whatever the umask is
    try:
        files = write_digest_files(SystemGateway(), str(state), RETRO, fenced(), CONTEXT)
        prompt_path = prompt(SystemGateway(), state)
    finally:
        os.umask(previous)
    digest, manifest, context = Path(files.digest), Path(files.manifest), Path(files.context)
    assert digest.read_bytes() == b"digest text\n"
    assert context.read_bytes() == CONTEXT
    assert (
        json.loads(manifest.read_text())["digest_sha256"]
        == hashlib.sha256(digest.read_bytes()).hexdigest()
    )
    for directory in (
        state / "digests",
        state / "digests" / RETRO,
        state / "prompts",
        state / "prompts" / RETRO,
        state / "outcomes",
    ):
        assert mode(directory) == 0o700, directory
    for file in (digest, manifest, context, Path(prompt_path)):
        assert mode(file) == 0o600, file
    assert not (state / "outcomes" / f"{RETRO}.json").exists()
    assert sorted(p.name for p in (state / "digests" / RETRO).iterdir()) == [
        "context.json",
        "digest.md",
        "manifest.json",
    ]


def test_the_digest_files_alone_create_no_prompt_or_outcome_directory(state: Path) -> None:
    write_digest_files(SystemGateway(), str(state), RETRO, fenced(), CONTEXT)
    assert sorted(p.name for p in state.iterdir()) == ["digests"]


def test_the_prompt_holds_ids_a_token_a_hash_and_relative_paths_only(state: Path) -> None:
    path = prompt(SystemGateway(), state)
    assert Path(path).read_text() == (
        f"retro_id: {RETRO}\nrun_token: {TOKEN}\n"
        f"digest_sha256: {hashlib.sha256(b'digest text\n').hexdigest()}\n"
        "inputs:\n- inputs/1/digest.md\n- inputs/1/manifest.json\n"
    )


def private_dirs(*paths: Path) -> None:
    """Create each path (parents first) as an explicit 0700 directory, whatever the umask."""
    for path in paths:
        path.mkdir(mode=0o700)
        path.chmod(0o700)


def test_an_existing_retro_directory_is_refused_and_left_alone(state: Path) -> None:
    private_dirs(state / "digests", state / "digests" / RETRO)
    (state / "digests" / RETRO / "mine").write_text("keep")
    with pytest.raises(FilesError, match="already exists"):
        write_digest_files(SystemGateway(), str(state), RETRO, fenced(), CONTEXT)
    assert (state / "digests" / RETRO / "mine").read_text() == "keep"
    assert not (state / "prompts" / RETRO).exists()


def test_an_existing_prompt_directory_is_refused_and_the_digest_directory_kept(
    state: Path,
) -> None:
    write_digest_files(SystemGateway(), str(state), RETRO, fenced(), CONTEXT)
    private_dirs(state / "prompts", state / "prompts" / RETRO)
    (state / "prompts" / RETRO / "mine").write_text("keep")
    with pytest.raises(FilesError, match="already exists"):
        prompt(SystemGateway(), state)
    assert (state / "digests" / RETRO / "context.json").is_file()  # a resume still has its inputs
    assert (state / "prompts" / RETRO / "mine").read_text() == "keep"  # not this call's: left


def test_a_symlink_at_the_retro_directory_is_never_followed(state: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    (state / "digests").mkdir(mode=0o700)
    (state / "digests" / RETRO).symlink_to(target)
    with pytest.raises(FilesError):
        write_digest_files(SystemGateway(), str(state), RETRO, fenced(), CONTEXT)
    assert list(target.iterdir()) == []
    assert (state / "digests" / RETRO).is_symlink()


@pytest.mark.parametrize("parent", ["digests", "prompts", "outcomes"])
def test_a_symlinked_parent_is_refused(state: Path, tmp_path: Path, parent: str) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    (state / parent).symlink_to(target)
    with pytest.raises(FilesError):
        if parent == "digests":
            write_digest_files(SystemGateway(), str(state), RETRO, fenced(), CONTEXT)
        else:
            prompt(SystemGateway(), state)
    assert list(target.iterdir()) == []


@pytest.mark.parametrize("bad", [0o755, 0o770, 0o500, 0o1700])
@pytest.mark.parametrize("parent", ["digests", "prompts"])
def test_a_parent_with_the_wrong_mode_is_refused_and_not_repaired(
    state: Path, bad: int, parent: str
) -> None:
    (state / parent).mkdir()
    (state / parent).chmod(bad)
    with pytest.raises(FilesError):
        if parent == "digests":
            write_digest_files(SystemGateway(), str(state), RETRO, fenced(), CONTEXT)
        else:
            prompt(SystemGateway(), state)
    assert mode(state / parent) == bad


def test_a_parent_that_is_a_file_is_refused(state: Path) -> None:
    (state / "outcomes").write_text("x")
    with pytest.raises(FilesError):
        prompt(SystemGateway(), state)
    (state / "digests").write_text("x")
    with pytest.raises(FilesError):
        write_digest_files(SystemGateway(), str(state), RETRO, fenced(), CONTEXT)


@pytest.mark.parametrize("failing", ["open_private", "replace"])
def test_a_full_disk_in_the_digest_files_removes_what_was_made_and_is_retryable(
    state: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    gateway = SystemGateway()
    real = getattr(gateway, failing)
    calls = {"n": 0}

    def fail(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 3:  # the third file: the first two are already in place
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(*args, **kwargs)

    monkeypatch.setattr(gateway, failing, fail)
    with pytest.raises(FilesError) as caught:
        write_digest_files(gateway, str(state), RETRO, fenced(), CONTEXT)
    assert caught.value.retryable
    assert not (state / "digests" / RETRO).exists()
    assert sorted(p.name for p in (state / "digests").iterdir()) == []


def test_the_directories_are_fsynced_after_the_three_files_exist(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = SystemGateway()
    real_open_root = gateway.open_root
    events: list[tuple[str, list[str]]] = []

    class Spy:
        def __init__(self, inner: Any, path: str) -> None:
            self._inner, self._path = inner, path

        def fsync(self) -> None:
            names = sorted(p.name for p in (state / "digests" / RETRO).iterdir())
            events.append((self._path, names))
            self._inner.fsync()

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    def open_root(path: Any) -> Any:
        return Spy(real_open_root(path), os.fspath(path))

    monkeypatch.setattr(gateway, "open_root", open_root)
    write_digest_files(gateway, str(state), RETRO, fenced(), CONTEXT)
    files = ["context.json", "digest.md", "manifest.json"]
    assert events == [
        (str(state / "digests" / RETRO), files),
        (str(state / "digests"), files),
        (str(state), files),  # the first retro made ``digests``: its entry in the state dir too
    ]


def test_the_state_directory_is_fsynced_only_when_the_digests_directory_was_just_made(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = SystemGateway()
    real_open_root = gateway.open_root
    synced: list[str] = []

    class Spy:
        def __init__(self, inner: Any, path: str) -> None:
            self._inner, self._path = inner, path

        def fsync(self) -> None:
            synced.append(self._path)
            self._inner.fsync()

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    def open_root(path: Any) -> Any:
        return Spy(real_open_root(path), os.fspath(path))

    monkeypatch.setattr(gateway, "open_root", open_root)
    write_digest_files(gateway, str(state), RETRO, fenced(), CONTEXT)
    assert synced.count(str(state)) == 1
    assert synced[-1] == str(state)  # after the digests directory's own sync
    synced.clear()
    write_digest_files(gateway, str(state), "ra-zyxwvuts", fenced(), CONTEXT)
    assert str(state) not in synced


def test_a_failed_state_directory_fsync_removes_only_the_retro_directory(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = SystemGateway()
    real_open_root = gateway.open_root

    class Failing:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def fsync(self) -> None:
            raise OSError(errno.EIO, "I/O error")

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    def open_root(path: Any) -> Any:
        handle = real_open_root(path)
        return Failing(handle) if os.fspath(path) == str(state) else handle

    monkeypatch.setattr(gateway, "open_root", open_root)
    with pytest.raises(FilesError):
        write_digest_files(gateway, str(state), RETRO, fenced(), CONTEXT)
    assert not (state / "digests" / RETRO).exists()
    assert (state / "digests").is_dir()  # not made by the retro: left alone


def test_a_failed_directory_fsync_removes_what_was_made(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = SystemGateway()
    real_open_root = gateway.open_root

    class Failing:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def fsync(self) -> None:
            raise OSError(errno.EIO, "I/O error")

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    def open_root(path: Any) -> Any:
        handle = real_open_root(path)
        return Failing(handle) if os.fspath(path).endswith(RETRO) else handle

    monkeypatch.setattr(gateway, "open_root", open_root)
    with pytest.raises(FilesError):
        write_digest_files(gateway, str(state), RETRO, fenced(), CONTEXT)
    assert not (state / "digests" / RETRO).exists()


def test_a_full_disk_at_the_prompt_removes_the_prompt_and_keeps_the_digest(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = SystemGateway()
    write_digest_files(gateway, str(state), RETRO, fenced(), CONTEXT)

    def full(*args: Any, **kwargs: Any) -> Any:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(gateway, "open_private", full)
    with pytest.raises(FilesError) as caught:
        prompt(gateway, state)
    assert caught.value.retryable
    assert not (state / "prompts" / RETRO).exists()
    assert (state / "digests" / RETRO / "digest.md").is_file()


def test_a_failed_write_leaves_no_temporary_file(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = SystemGateway()

    def boom(source: Any, target: Any) -> None:
        raise OSError(errno.EIO, "I/O error")

    monkeypatch.setattr(gateway, "replace", boom)
    with pytest.raises(FilesError) as caught:
        write_digest_files(gateway, str(state), RETRO, fenced(), CONTEXT)
    assert not caught.value.retryable
    assert [p for p in state.rglob("*") if p.is_file()] == []


def test_a_planted_temporary_file_is_refused(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = SystemGateway()
    monkeypatch.setattr(gateway, "token_hex", lambda n: "00" * n)
    plant = state / "digests" / RETRO
    plant.mkdir(parents=True, mode=0o700)  # the directory exists: refused earlier, so plant after
    plant.rmdir()

    real_mkdir = gateway.mkdir

    def mkdir_and_plant(path: Any, mode_: int) -> None:
        real_mkdir(path, mode_)
        if str(path).endswith(f"digests/{RETRO}"):
            Path(path, ".digest.md.tmp-" + "00" * 8).write_text("planted")

    monkeypatch.setattr(gateway, "mkdir", mkdir_and_plant)
    with pytest.raises(FilesError):
        write_digest_files(gateway, str(state), RETRO, fenced(), CONTEXT)
    assert not (state / "digests" / RETRO).exists()


def test_delete_local_removes_the_prompt_and_the_outcome_and_is_idempotent(state: Path) -> None:
    write_digest_files(SystemGateway(), str(state), RETRO, fenced(), CONTEXT)
    prompt(SystemGateway(), state)
    outcome = Path(retrofiles.outcome_path(str(state), RETRO))
    outcome.write_text("{}")
    assert delete_local(SystemGateway(), str(state), RETRO)
    assert not (state / "prompts" / RETRO).exists() and not outcome.exists()
    assert (state / "digests" / RETRO).is_dir()  # the digest waits for its retention
    assert delete_local(SystemGateway(), str(state), RETRO)


@pytest.mark.parametrize(
    "bad", ["...........", "ra-ABCDEFGH", "ra-abcdefg1", "ra-abcdefgh/", "ra-.."]
)
def test_a_retro_id_that_is_not_an_id_removes_nothing(state: Path, bad: str) -> None:
    gateway = SystemGateway()
    kept = [state / "prompts" / "sibling", state / "digests" / "sibling"]
    for directory in kept:
        directory.mkdir(parents=True, mode=0o700)
        (directory / "keep").write_text("x")
    (state / "outcomes").mkdir(mode=0o700)
    (state / "outcomes" / "sibling.json").write_text("{}")
    (state / "prompts" / bad.strip("/")).mkdir(exist_ok=True, mode=0o700)
    assert delete_local(gateway, str(state), bad) is False
    assert remove_digest(gateway, str(state), bad) is False
    assert (state / "prompts" / bad.strip("/")).is_dir()
    assert all((d / "keep").exists() for d in kept)
    assert (state / "outcomes" / "sibling.json").exists()


def test_delete_local_never_follows_a_symlink(state: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep").write_text("x")
    (state / "prompts").mkdir(mode=0o700)
    (state / "prompts" / RETRO).symlink_to(target)
    assert delete_local(SystemGateway(), str(state), RETRO)
    assert (target / "keep").read_text() == "x"
    assert not (state / "prompts" / RETRO).exists()


def test_the_module_names_the_directories() -> None:
    assert (retrofiles.DIGESTS, retrofiles.PROMPTS, retrofiles.OUTCOMES) == (
        "digests",
        "prompts",
        "outcomes",
    )


def test_a_digest_that_does_not_match_its_hash_creates_nothing(state: Path) -> None:
    good = fenced()
    wrong_bytes = FencedDigest(
        b"tampered\n", good.digest_sha256, good.manifest, good.manifest_bytes, (), "n", "15", 2
    )
    wrong_manifest = FencedDigest(
        good.digest_bytes,
        good.digest_sha256,
        {**good.manifest, "digest_sha256": "0" * 64},
        good.manifest_bytes,
        (),
        "n",
        "15",
        2,
    )
    for candidate in (wrong_bytes, wrong_manifest):
        with pytest.raises(CliError) as caught:
            write_digest_files(SystemGateway(), str(state), RETRO, candidate, CONTEXT)
        assert caught.value.code == "internal"
    assert not (state / "digests").exists() and not (state / "prompts").exists()


@pytest.mark.parametrize("parent", ["prompts", "outcomes"])
def test_delete_local_does_not_enter_a_symlinked_parent(
    state: Path, tmp_path: Path, parent: str
) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / RETRO).mkdir()
    (target / RETRO / "keep").write_text("x")
    (target / f"{RETRO}.json").write_text("x")
    (state / parent).symlink_to(target)
    assert delete_local(SystemGateway(), str(state), RETRO) is False
    assert (target / RETRO / "keep").read_text() == "x"
    assert (target / f"{RETRO}.json").exists()


def test_remove_digest_does_not_enter_a_symlinked_parent(state: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    (target / RETRO).mkdir(parents=True)
    (target / RETRO / "keep").write_text("x")
    (state / "digests").symlink_to(target)
    assert retrofiles.remove_digest(SystemGateway(), str(state), RETRO) is False
    assert (target / RETRO / "keep").read_text() == "x"
