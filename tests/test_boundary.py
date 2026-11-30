"""The gateway boundary: nothing under ``src/session_audit`` except ``gateway.py`` may start a
process, open or list files outside the store, read the clock or reach the network.

The scan is syntactic (the AST of every module), so it is a guard against the obvious ways around
the gateway, not a sandbox: a module that imports ``subprocess`` or calls ``open`` fails the test
and has to go through ``gateway.py``. The store's own SQLite file is opened by ``sqlite3``, which
is allowed, and so are ``os.stat`` and ``Path.exists`` (reaching the store). Plain import aliases
(``import time as t``, ``from datetime import datetime as dt``) are resolved; an alias of an alias
(``a = time; a.time()``) is not, and reviewers look for it.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

SOURCE_ROOT = Path(__file__).resolve().parent.parent / "src" / "session_audit"
GATEWAY = "gateway.py"

FORBIDDEN_MODULES = frozenset(
    {
        "subprocess",
        "pty",
        "multiprocessing",
        "socket",
        "http.client",
        "http.server",
        "urllib.request",
        "urllib3",
        "requests",
        "httpx",
        "aiohttp",
        "smtplib",
        "ftplib",
        "ctypes",
        "fcntl",
    }
)
FORBIDDEN_OS_CALLS = frozenset(
    {"open", "fdopen", "scandir", "listdir", "walk", "system", "popen", "fork", "forkpty"}
)
FORBIDDEN_OS_PREFIXES = ("exec", "spawn", "posix_spawn")
# The exact call chains of the one sanctioned open method, per file.
SAFE_OPEN_USERS = {
    "commands/ingest.py": [["discovery", "open"]],
    "digest.py": [["self", "discovery", "open"]],
}
FORBIDDEN_METHODS = frozenset(
    {
        "open",
        "read_text",
        "read_bytes",
        "iterdir",
        "glob",
        "rglob",
        "write_text",
        "write_bytes",
        "mkdir",
        "touch",
    }
)
# The one method the gateway has under a forbidden name: ``gateway.mkdir`` or ``<x>.gateway.mkdir``
# (``self.gateway``, ``ctx.gateway``) is the sanctioned route; the gateway has no ``write_text``,
# ``write_bytes`` or ``touch``, so a call to those on anything named ``gateway`` is still flagged.
GATEWAY_METHODS = frozenset({"mkdir"})
# Dotted names (after import aliases are resolved) that are forbidden to call or to import.
FORBIDDEN_NAMES = frozenset(
    {
        "open",
        "builtins.open",
        "io.open",
        "asyncio.create_subprocess_exec",
        "asyncio.create_subprocess_shell",
        "concurrent.futures.ProcessPoolExecutor",
        *(
            f"os.{name}"
            for name in ("fstat", "pread", "link", "unlink", "rename", "kill", "umask", "statvfs")
        ),
        "datetime.datetime.now",
        "datetime.datetime.utcnow",
        "datetime.datetime.today",
        "datetime.datetime.fromtimestamp",
        "datetime.datetime.utcfromtimestamp",
        "datetime.date.today",
        "datetime.date.fromtimestamp",
        *(
            f"shutil.{name}"
            for name in ("copy", "copy2", "copyfile", "copyfileobj", "copytree", "move")
        ),
        *(
            f"time.{name}"
            for name in (
                "time",
                "time_ns",
                "monotonic",
                "monotonic_ns",
                "perf_counter",
                "perf_counter_ns",
                "process_time",
                "process_time_ns",
                "thread_time",
                "sleep",
                "localtime",
                "gmtime",
                "strftime",
                "ctime",
                "asctime",
            )
        ),
    }
)
# Installing or changing a signal disposition belongs to the signal module of the tool only.
SIGNAL_CALLS = frozenset(
    {
        "signal",
        "setitimer",
        "alarm",
        "pthread_sigmask",
        "raise_signal",
        "set_wakeup_fd",
        "siginterrupt",
        "pthread_kill",
    }
)
SIGNAL_USERS = frozenset({"interrupt.py"})
DYNAMIC_IMPORTS = frozenset({"importlib.import_module", "importlib.__import__", "__import__"})


def _chain(node: ast.expr) -> list[str] | None:
    """``a.b.c`` as ``["a", "b", "c"]``; None when the expression is not a plain dotted name."""
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, ast.Attribute):
        head = _chain(node.value)
        return None if head is None else [*head, node.attr]
    return None


def _aliases(tree: ast.AST) -> dict[str, list[str]]:
    """What each imported local name stands for (plain aliases only: ``import time as t``,
    ``from datetime import datetime as dt``; an alias of an alias is not followed)."""
    names: dict[str, list[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    names[alias.asname] = alias.name.split(".")
                else:
                    names[alias.name.split(".")[0]] = [alias.name.split(".")[0]]
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                names[alias.asname or alias.name] = [*node.module.split("."), alias.name]
    return names


def _forbidden(dotted: list[str]) -> str | None:
    """Why the dotted name must not be used outside the gateway, or None."""
    for end in range(1, len(dotted) + 1):
        if ".".join(dotted[:end]) in FORBIDDEN_MODULES:
            return f"uses {'.'.join(dotted[:end])}"
    full = ".".join(dotted)
    if full in FORBIDDEN_NAMES:
        return f"{full}()"
    if len(dotted) == 2 and dotted[0] == "os":
        name = dotted[1]
        if name in FORBIDDEN_OS_CALLS or name.startswith(FORBIDDEN_OS_PREFIXES):
            return f"os.{name}()"
    return None


def _signal_call(dotted: list[str], filename: str) -> str | None:
    if len(dotted) == 2 and dotted[0] == "signal" and dotted[1] in SIGNAL_CALLS:
        return None if filename in SIGNAL_USERS else f"signal.{dotted[1]}()"
    return None


def violations(source: str, filename: str) -> list[str]:
    """What in ``source`` reaches around the gateway, as ``file:line: what`` strings."""
    found: list[str] = []
    tree = ast.parse(source, filename)
    aliases = _aliases(tree)

    def add(node: ast.AST, what: str) -> None:
        found.append(f"{filename}:{getattr(node, 'lineno', 0)}: {what}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in FORBIDDEN_MODULES or alias.name in FORBIDDEN_MODULES:
                    add(node, f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            if node.module in FORBIDDEN_MODULES or node.module.split(".")[0] in FORBIDDEN_MODULES:
                add(node, f"from {node.module} import ...")
            for alias in node.names:
                reason = _forbidden([*node.module.split("."), alias.name])
                if reason:
                    add(node, f"from {node.module} import {alias.name} ({reason})")
        elif isinstance(node, ast.Call):
            chain = _chain(node.func)
            if chain is not None:
                dotted = [*aliases.get(chain[0], [chain[0]]), *chain[1:]]
                reason = _forbidden(dotted) or _signal_call(dotted, filename)
                if reason:
                    add(node, reason)
                elif ".".join(dotted) in DYNAMIC_IMPORTS:
                    target = node.args[0] if node.args else None
                    if not (isinstance(target, ast.Constant) and isinstance(target.value, str)):
                        add(node, f"{'.'.join(dotted)}() with a name that is not a literal")
                    elif _forbidden(target.value.split(".")):
                        add(node, f"{'.'.join(dotted)}({target.value!r})")
            # reader.Discovery.open, the safe open, is called only by the ingest command and the
            # digest (which reads the stored bytes of a transcript through it).
            sanctioned = chain is not None and chain in SAFE_OPEN_USERS.get(filename, [])
            if (
                chain is not None
                and len(chain) in (2, 3)
                and chain[-2] == "gateway"
                and chain[-1] in GATEWAY_METHODS
            ):
                sanctioned = True
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in FORBIDDEN_METHODS
                and not sanctioned
            ):
                add(node, f".{node.func.attr}() call")
    return found


def python_files(root: Path) -> list[Path]:
    """The modules the scan covers: everything under ``root`` except the gateway."""
    return [p for p in sorted(root.rglob("*.py")) if p.relative_to(root).as_posix() != GATEWAY]


def scan(root: Path) -> list[str]:
    found: list[str] = []
    for path in python_files(root):
        found.extend(
            violations(path.read_text(encoding="utf-8"), path.relative_to(root).as_posix())
        )
    return found


def test_the_scan_covers_the_package() -> None:
    names = {p.name for p in python_files(SOURCE_ROOT)}
    assert {"cli.py", "__init__.py"} <= names and GATEWAY not in names


def test_the_package_reaches_the_outside_only_through_the_gateway() -> None:
    assert python_files(SOURCE_ROOT), "the scan found no module to check"
    assert scan(SOURCE_ROOT) == []


def test_a_deliberate_subprocess_import_outside_the_gateway_fails(tmp_path: Path) -> None:
    (tmp_path / "gateway.py").write_text("import subprocess\n", encoding="utf-8")
    (tmp_path / "sneaky.py").write_text("import subprocess\n", encoding="utf-8")
    assert scan(tmp_path) == ["sneaky.py:1: import subprocess"]


def test_the_safe_open_exemption_is_scoped_to_the_ingest_command(tmp_path: Path) -> None:
    call = "discovery.open(candidate)\n"
    assert violations(call, "commands/ingest.py") == []
    assert violations(call, "commands/other.py") == ["commands/other.py:1: .open() call"]
    assert violations(call, "elsewhere.py") == ["elsewhere.py:1: .open() call"]


def test_the_gateway_itself_is_exempt(tmp_path: Path) -> None:
    (tmp_path / "gateway.py").write_text("import subprocess\nopen('x')\n", encoding="utf-8")
    assert scan(tmp_path) == []


@pytest.mark.parametrize(
    "source",
    [
        "import subprocess",
        "import subprocess as sp",
        "from subprocess import run",
        "import urllib.request",
        "from urllib import request\nfrom urllib.request import urlopen",
        "from http import client\nfrom http.client import HTTPSConnection",
        "import socket",
        "import multiprocessing",
        "open('transcript.jsonl')",
        "from pathlib import Path\nPath('t.jsonl').open()",
        "from pathlib import Path\nPath('t.jsonl').read_text()",
        "from pathlib import Path\nPath('t.jsonl').read_bytes()",
        "from pathlib import Path\nlist(Path('.').iterdir())",
        "from pathlib import Path\nPath('t').write_text('x')",
        "from pathlib import Path\nPath('t').write_bytes(b'x')",
        "from pathlib import Path\nPath('t').mkdir()",
        "from pathlib import Path\nPath('t').touch()",
        "from pathlib import Path\nlist(Path('.').rglob('*.jsonl'))",
        "import os\nos.open('t', os.O_RDONLY)",
        "import os\nos.fdopen(3)",
        "import os\nos.scandir('.')",
        "import os\nos.listdir('.')",
        "import os\nos.walk('.')",
        "import os\nos.system('true')",
        "import os\nos.popen('true')",
        "import os\nos.execv('/bin/true', ['true'])",
        "import os\nos.spawnv(0, '/bin/true', ['true'])",
        "import os\nos.posix_spawn('/bin/true', ['true'], {})",
        "import os\nos.fork()",
        "from os import system",
        "import time\ntime.time()",
        "import time\ntime.monotonic()",
        "import time\ntime.sleep(1)",
        "from time import sleep",
        "import datetime\nfrom datetime import datetime\ndatetime.now()",
        "from datetime import datetime\ndatetime.utcnow()",
        "from datetime import date\ndate.today()",
        "import datetime\ndatetime.datetime.now()",
        "import datetime\ndatetime.datetime.utcnow()",
        "import datetime\ndatetime.date.today()",
        "import datetime\ndatetime.datetime.fromtimestamp(0)",
        "from datetime import datetime\ndatetime.fromtimestamp(0)",
        "from datetime import datetime as dt\ndt.now()",
        "import datetime as d\nd.datetime.now()",
        "import datetime as d\nd.date.today()",
        "import time\ntime.localtime()",
        "import time\ntime.strftime('%H')",
        "import time\ntime.process_time()",
        "import time as t\nt.time()",
        "import time as t\nt.sleep(1)",
        "from time import time as now",
        "import os as o\no.system('true')",
        "import os as o\no.listdir('.')",
        "from os import listdir as ls",
        "import subprocess as sp\nsp.run(['true'])",
        "import asyncio\nasyncio.create_subprocess_exec('true')",
        "import asyncio\nasyncio.create_subprocess_shell('true')",
        "import asyncio as a\na.create_subprocess_exec('true')",
        "from asyncio import create_subprocess_exec",
        "import importlib\nimportlib.import_module('subprocess')",
        "import importlib as il\nil.import_module('socket')",
        "from importlib import import_module\nimport_module('http.client')",
        "importlib = None\n__import__('subprocess')",
        "import importlib\nimportlib.import_module(name)",
        "import ctypes",
        "from ctypes import CDLL",
        "import urllib3",
        "import aiohttp",
        "import smtplib",
        "import ftplib",
        "import http.server",
        "from http import server",
        "import urllib\nurllib.request.urlopen('x')",
        "from concurrent.futures import ProcessPoolExecutor",
        "import concurrent.futures\nconcurrent.futures.ProcessPoolExecutor()",
        "import concurrent.futures as cf\ncf.ProcessPoolExecutor()",
        "import shutil\nshutil.copy('a', 'b')",
        "import shutil\nshutil.copy2('a', 'b')",
        "import shutil\nshutil.copyfile('a', 'b')",
        "import shutil\nshutil.copytree('a', 'b')",
        "import shutil\nshutil.move('a', 'b')",
        "import shutil as sh\nsh.move('a', 'b')",
        "from shutil import copy",
        "import builtins\nbuiltins.open('x')",
        "import io\nio.open('x')",
        "import os\nos.fstat(3)",
        "import os\nos.pread(3, 1, 0)",
        "import os\nos.link('a', 'b')",
        "import os\nos.unlink('a')",
        "import os\nos.rename('a', 'b')",
        "import os\nos.kill(1, 0)",
        "import os\nos.umask(0)",
        "import os\nos.statvfs('.')",
        "from os import statvfs",
        "import os as o\no.kill(1, 9)",
        "from os import fstat",
        "import fcntl",
        "from fcntl import flock",
        "import signal\nsignal.signal(2, None)",
        "import signal\nsignal.setitimer(0, 1)",
        "import signal as s\ns.alarm(1)",
        "def f(gateway):\n    gateway.write_text('p', 'x')",
        "def f(gateway):\n    gateway.write_bytes('p', b'x')",
        "def f(gateway):\n    gateway.touch('p')",
        "class C:\n    def f(self):\n        self.gateway.write_text('p', 'x')",
        "def f(a):\n    a.b.gateway.mkdir('d', 0o700)",
        "def f(gateway):\n    gateway.fs.mkdir('d', 0o700)",
    ],
)
def test_each_way_around_the_gateway_is_caught(source: str) -> None:
    assert violations(source, "m.py"), source


@pytest.mark.parametrize(
    "source",
    [
        "import sqlite3\nsqlite3.connect('state.db')",
        "import os\nos.environ.get('HOME')\nos.getpid()\nos.path.join('a', 'b')",
        "from datetime import UTC, datetime\nx = datetime(2026, 1, 1, tzinfo=UTC)",
        "from pathlib import Path\nPath('a') / 'b'",
        "import json, re, hashlib, argparse, sys",
        "from . import gateway",
        "def f(gateway):\n    gateway.mkdir('d', 0o700)",
        "class C:\n    def f(self):\n        self.gateway.mkdir('d', 0o700)",
        "import os\nos.stat('s')\nos.path.exists('s')\nos.lstat('s')",
        "from pathlib import Path\nPath('s').exists()\nPath('s').is_dir()\nPath('s').stat()",
        "import shutil\nshutil.which('git')",
        "import time as t\nt.struct_time",
        "import importlib\nimportlib.import_module('json')",
        "import datetime as d\nd.datetime(2026, 1, 1, tzinfo=d.UTC)",
        "import asyncio\nasyncio.run(main())",
    ],
)
def test_ordinary_code_is_not_flagged(source: str) -> None:
    assert violations(source, "m.py") == []


def test_the_signal_module_may_install_handlers(tmp_path: Path) -> None:
    call = "import signal\nsignal.signal(2, None)\nsignal.SIGINT\nsignal.getsignal(2)\n"
    assert violations(call, "interrupt.py") == []
    assert violations(call, "cli.py") == ["cli.py:2: signal.signal()"]


def test_discovery_open_is_the_one_sanctioned_open_method(tmp_path: Path) -> None:
    (tmp_path / "gateway.py").write_text("", encoding="utf-8")
    (tmp_path / "commands").mkdir()
    allowed = tmp_path / "commands" / "ingest.py"
    allowed.write_text("discovery.open(candidate)\n", encoding="utf-8")
    (tmp_path / "bad.py").write_text("other.open(candidate)\n", encoding="utf-8")
    assert scan(tmp_path) == ["bad.py:1: .open() call"]


def test_the_sanction_is_the_exact_chain_of_each_file(tmp_path: Path) -> None:
    (tmp_path / "gateway.py").write_text("", encoding="utf-8")
    (tmp_path / "commands").mkdir()
    (tmp_path / "commands" / "ingest.py").write_text("self.discovery.open(c)\n", encoding="utf-8")
    (tmp_path / "digest.py").write_text(
        "self.discovery.open(c)\nother.open(c)\nx.y.discovery.open(c)\ndiscovery.open(c)\n",
        encoding="utf-8",
    )
    assert scan(tmp_path) == [
        "commands/ingest.py:1: .open() call",
        "digest.py:2: .open() call",
        "digest.py:3: .open() call",
        "digest.py:4: .open() call",
    ]


# -- the toolkit (``browse``, #41) -------------------------------------------------------------

TOOLKIT_PACKAGES = frozenset({"textual", "rich"})
TOOLKIT_USER = "tui/app.py"
# The one module that may import ``tui.app`` (the toolkit's only user), and only inside a function.
LAZY_USERS = frozenset({"commands/browse.py"})


def _imported(node: ast.AST) -> list[str]:
    """The dotted modules an import statement names (a relative import is resolved against the
    package: ``from ..tui import app`` is ``tui.app``)."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        base = node.module or ""
        return [f"{base}.{alias.name}" if base else alias.name for alias in node.names] + [base]
    return []


def _inside_function(tree: ast.AST) -> set[int]:
    inside: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            inside.update(id(child) for child in ast.walk(node))
    return inside


def toolkit_violations(source: str, filename: str) -> list[str]:
    """Where ``source`` reaches the toolkit or the app module other than as allowed: ``textual``
    and ``rich`` only in ``tui/app.py``; ``tui.app`` only in ``commands/browse.py``, inside a
    function (so importing the CLI never imports the toolkit)."""
    found: list[str] = []
    tree = ast.parse(source, filename)
    inside = _inside_function(tree)
    for node in ast.walk(tree):
        names = list(_imported(node))
        if isinstance(node, ast.Call):
            chain = _chain(node.func)
            target = node.args[0] if node.args else None
            if (
                chain is not None
                and chain[-1] in {"import_module", "__import__"}
                and isinstance(target, ast.Constant)
                and isinstance(target.value, str)
            ):
                names.append(target.value)
        for name in names:
            parts = name.split(".")
            where = f"{filename}:{getattr(node, 'lineno', 0)}: imports {name}"
            if parts[0] in TOOLKIT_PACKAGES and filename != TOOLKIT_USER:
                found.append(where)
            elif parts[-2:] == ["tui", "app"] or parts[:3] == ["session_audit", "tui", "app"]:
                if filename not in LAZY_USERS or id(node) not in inside:
                    found.append(where)
    return found


def test_only_the_app_module_imports_the_toolkit_and_only_browse_imports_the_app() -> None:
    found: list[str] = []
    for path in sorted(SOURCE_ROOT.rglob("*.py")):
        name = path.relative_to(SOURCE_ROOT).as_posix()
        found += toolkit_violations(path.read_text(encoding="utf-8"), name)
    assert found == []
    assert (
        toolkit_violations("import textual.app\nfrom rich.text import Text\n", TOOLKIT_USER) == []
    )
    assert (SOURCE_ROOT / "tui" / "app.py").is_file()


@pytest.mark.parametrize(
    ("source", "filename"),
    [
        ("import textual", "cli.py"),
        ("from textual.app import App", "browsemodel.py"),
        ("import rich.text", "commands/usage.py"),
        ("from rich import text", "tui/__init__.py"),
        ("import importlib\nimportlib.import_module('textual.app')", "commands/browse.py"),
        ("from .tui import app", "cli.py"),
        ("from ..tui import app", "commands/usage.py"),
        ("from ..tui.app import BrowseApp", "commands/browse.py"),  # at module level
        ("import session_audit.tui.app", "commands/browse.py"),
        ("from session_audit.tui.app import BrowseApp", "browsemodel.py"),
        ("def f():\n    from ..tui.app import BrowseApp", "commands/usage.py"),
        (
            "def f():\n    import importlib\n    importlib.import_module('session_audit.tui.app')",
            "cli.py",
        ),
    ],
)
def test_each_way_to_reach_the_toolkit_outside_its_module_is_caught(
    source: str, filename: str
) -> None:
    assert toolkit_violations(source, filename), (source, filename)


@pytest.mark.parametrize(
    ("source", "filename"),
    [
        ("def run():\n    from ..tui.app import BrowseApp", "commands/browse.py"),
        ("def run():\n    from ..tui import app", "commands/browse.py"),
        ("import importlib.util\nimportlib.util.find_spec('textual')", "commands/browse.py"),
        ("from importlib.util import find_spec\nfind_spec('textual')", "commands/browse.py"),
        ("from .browsemodel import Model", "tui/app.py"),
    ],
)
def test_the_lazy_import_and_the_probe_are_allowed(source: str, filename: str) -> None:
    assert toolkit_violations(source, filename) == []
