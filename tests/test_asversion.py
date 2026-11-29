"""The agent-spawn version check with a floor argument (``MIN_AS_RECORDS`` for the record
collection, ``MIN_AS`` by default)."""

from __future__ import annotations

import pytest

from session_audit import asversion
from session_audit.csversion import Presence
from session_audit.gateway import CallResult, CallStatus

from .fake_gateway import FakeGateway


def gateway_printing(text: str, *, code: int = 0) -> FakeGateway:
    gateway = FakeGateway()
    gateway.on(["agent-spawn", "--version"], CallResult(CallStatus.EXITED, code, stdout=text))
    return gateway


def test_the_records_floor_is_the_first_release_with_no_liveness() -> None:
    assert asversion.MIN_AS_RECORDS == (0, 38, 0)


@pytest.mark.parametrize(
    ("text", "presence"),
    [
        ("agent-spawn 0.38.0\n", Presence.OK),
        ("agent-spawn 0.100.0\n", Presence.OK),  # integer tuples, not text
        ("agent-spawn 0.37.9\n", Presence.TOO_OLD),
        ("agent-spawn 0.0.0\n", Presence.TOO_OLD),  # a source tree
        ("other-tool 9.9.9\n", Presence.UNPARSABLE),
        ("agent-spawn\n", Presence.UNPARSABLE),
        ("", Presence.UNPARSABLE),
    ],
)
def test_the_floor_argument_decides(text: str, presence: Presence) -> None:
    check = asversion.check_version(
        gateway_printing(text), "agent-spawn", asversion.MIN_AS_RECORDS
    )
    assert check.presence is presence


def test_a_failed_and_a_missing_program_are_distinct() -> None:
    failed = asversion.check_version(gateway_printing("", code=3), "agent-spawn", (0, 1, 0))
    assert failed.presence is Presence.FAILED
    gateway = FakeGateway()
    gateway.on(["agent-spawn", "--version"], CallResult(CallStatus.SPAWN_FAILED))
    assert asversion.check_version(gateway, "agent-spawn", (0, 1, 0)).presence is Presence.MISSING


def test_without_a_floor_argument_min_as_decides_and_must_be_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gateway = gateway_printing("agent-spawn 0.50.0\n")
    with pytest.raises(ValueError, match="MIN_AS"):
        asversion.check_version(gateway, "agent-spawn")
    monkeypatch.setattr(asversion, "MIN_AS", (0, 99, 0))
    assert asversion.check_version(gateway, "agent-spawn").presence is Presence.TOO_OLD
    monkeypatch.setattr(asversion, "MIN_AS", (0, 50, 0))
    assert asversion.check_version(gateway, "agent-spawn").presence is Presence.OK
