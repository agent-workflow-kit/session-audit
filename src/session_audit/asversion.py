"""The agent-spawn version check (interface, Interactive retro, Availability: ``MIN_AS``).

``agent-spawn --version`` runs through the gateway (10 s timeout). The first line must be
``agent-spawn `` followed by a ``\\d+.\\d+.\\d+`` version (anything may follow it); versions compare
as integer tuples, as for claude-session (``csversion``, whose outcomes this module reuses).
``0.0.0`` is what a source tree prints (unknown), so it counts as too old.

``MIN_AS`` is the first agent-spawn release that ships both asks of the design (``--tools``
pass-through and the deferred launch). It is ``None`` until then: ``available()`` is false and
every ``--mode interactive`` exits 2 ``mode_unsupported`` before this module is asked anything.
Tests reach the later steps through a monkeypatched ``MIN_AS`` (the one seam).
"""

from __future__ import annotations

import re

from . import errors
from .csversion import VERSION_OUTPUT_LIMIT, VERSION_TIMEOUT, Presence, VersionCheck
from .gateway import CallStatus, Gateway

MIN_AS: tuple[int, int, int] | None = None
# The first agent-spawn release with ``list --no-liveness`` and ``show --no-liveness`` (0.38.0): the
# floor of the opt-in record collection (``records``), separate from ``MIN_AS`` (interface, Record
# enrichment, Sources).
MIN_AS_RECORDS = (0, 38, 0)
UNKNOWN = (0, 0, 0)  # a source tree
_FIRST_LINE_MAX = 512
_PREFIX = "agent-spawn "
_VERSION = re.compile(r"(?<![0-9])([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})(?![0-9])", re.ASCII)

INSTALL_HINT = (
    "Install it with: uv tool install --link-mode=copy "
    "git+https://github.com/agent-workflow-kit/agent-spawn"
)

__all__ = [
    "MIN_AS",
    "MIN_AS_RECORDS",
    "VERSION_TIMEOUT",
    "available",
    "check_version",
    "parse_version",
    "unavailable",
]


def available() -> bool:
    """Whether this build can offer the interactive mode (a qualifying release is named)."""
    return MIN_AS is not None


def parse_version(text: str) -> tuple[int, int, int] | None:
    """The version of the first line of ``text``, which must start with ``agent-spawn <version>``,
    or None."""
    first = text.split("\n", 1)[0][:_FIRST_LINE_MAX]
    if not first.startswith(_PREFIX):
        return None
    found = _VERSION.match(first, len(_PREFIX))
    if found is None:
        return None
    return (int(found.group(1)), int(found.group(2)), int(found.group(3)))


def check_version(
    gateway: Gateway,
    command: str,
    minimum: tuple[int, int, int] | None = None,
    *,
    timeout: float = VERSION_TIMEOUT,
) -> VersionCheck:
    """Run ``<command> --version`` and classify what came back against ``minimum``, which defaults
    to ``MIN_AS`` (and is then required to be set); the record collection passes
    ``MIN_AS_RECORDS`` and the smaller of its own timeout and what is left of the run budget."""
    if minimum is None:
        minimum = MIN_AS
    if minimum is None:
        raise ValueError("MIN_AS is not set: the interactive mode is not offered")
    result = gateway.run([command, "--version"], timeout=timeout, stdout_limit=VERSION_OUTPUT_LIMIT)
    if result.status is CallStatus.SPAWN_FAILED:
        return VersionCheck(Presence.MISSING, result=result)
    if not result.ok:
        return VersionCheck(Presence.FAILED, result=result)
    version = parse_version(result.stdout)
    if version is None:
        return VersionCheck(Presence.UNPARSABLE)
    if version == UNKNOWN or version < minimum:
        return VersionCheck(Presence.TOO_OLD, version)
    return VersionCheck(Presence.OK, version)


def unavailable(check: VersionCheck) -> errors.CliError:
    """The exit 12 error of an agent-spawn that is required and not usable: ``agent_spawn_missing``
    for a program that could not be started, ``agent_spawn_too_old`` for everything else (a first
    line that is not ``agent-spawn X.Y.Z``, a failed call, ``0.0.0`` or a version below
    ``MIN_AS``). Nothing agent-spawn printed is echoed."""
    if check.presence is Presence.OK:
        raise ValueError("agent-spawn is usable; there is nothing to map")
    if check.presence is Presence.MISSING:
        return errors.CliError(
            "failed",
            "agent-spawn is not installed",
            details={"reason": "agent_spawn_missing", "retryable": False},
            hint=INSTALL_HINT,
        )
    return errors.CliError(
        "failed",
        "agent-spawn is missing a capability the interactive mode needs or is not recognized",
        details={"reason": "agent_spawn_too_old", "retryable": False},
        hint=INSTALL_HINT,
    )
