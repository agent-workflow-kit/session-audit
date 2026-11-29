"""The review-run version check of the opt-in record collection (interface, Record enrichment,
Sources: ``MIN_RR``).

``review-run --version`` runs through the gateway (10 s timeout, cut to the run budget by the
caller). The first line must be ``review-run `` followed by a ``\\d+.\\d+.\\d+`` version (anything
may follow it); versions compare as integer tuples, as for claude-session and agent-spawn, whose
outcomes this module reuses. ``0.0.0`` is what a source tree prints (unknown), so it counts as too
old. The check creates nothing in review-run's state (only ``list`` does, on first use).

``MIN_RR`` is the review-run release whose ``schemas/cli/list.json`` is pinned under
``tests/schemas/review-run/``.
"""

from __future__ import annotations

import re

from .csversion import VERSION_OUTPUT_LIMIT, VERSION_TIMEOUT, Presence, VersionCheck
from .gateway import CallStatus, Gateway

MIN_RR = (0, 24, 0)
UNKNOWN = (0, 0, 0)  # a source tree
_FIRST_LINE_MAX = 512
_PREFIX = "review-run "
_VERSION = re.compile(r"(?<![0-9])([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})(?![0-9])", re.ASCII)

__all__ = ["MIN_RR", "VERSION_TIMEOUT", "check_version", "parse_version"]


def parse_version(text: str) -> tuple[int, int, int] | None:
    """The version of the first line of ``text``, which must start with ``review-run <version>``,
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
    """Run ``<command> --version`` and classify what came back against ``minimum`` (``MIN_RR``)."""
    floor = MIN_RR if minimum is None else minimum
    result = gateway.run([command, "--version"], timeout=timeout, stdout_limit=VERSION_OUTPUT_LIMIT)
    if result.status is CallStatus.SPAWN_FAILED:
        return VersionCheck(Presence.MISSING, result=result)
    if not result.ok:
        return VersionCheck(Presence.FAILED, result=result)
    version = parse_version(result.stdout)
    if version is None:
        return VersionCheck(Presence.UNPARSABLE)
    if version == UNKNOWN or version < floor:
        return VersionCheck(Presence.TOO_OLD, version)
    return VersionCheck(Presence.OK, version)
