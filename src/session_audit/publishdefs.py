"""The closed vocabulary of ``retro publish`` (issue #42; interface, Retro publish): the states of a
publication, the reasons of its final states, the parts a target may include and the target types.
Pure constants: ``tests/test_publish_defs.py`` pins ``schemas/defs.json`` to them."""

from __future__ import annotations

PAYLOAD_FORMAT = "session-audit.publish/1"
PAYLOAD_FORMAT_NUMBER = 1  # ``retro_publications.payload_format``
STATES = ("sending", "published", "failed", "unknown", "canceled")
FINAL_STATES = ("published", "failed", "unknown", "canceled")

# Idempotency: the reason tokens each final state may carry (``published`` has none).
REASONS_BY_STATE: dict[str, tuple[str, ...]] = {
    "failed": (
        "not_sent",
        "spawn_failed",
        "write_failed",
        "target_exists",
        "link_unsupported",
        "runner_lost",
    ),
    "unknown": (
        "command_failed",
        "command_timeout",
        "command_signaled",
        "output_limit",
        "stdin_incomplete",
        "interrupted",
        "runner_lost",
    ),
    "canceled": (
        "hook_vetoed",
        "hook_escalated",
        "interrupted",
        "audit_failed",
        "target_unsafe",
        "lease_lost",
        "runner_lost",
    ),
}
# The order of ``schemas/defs.json#publication_reason`` (each token once).
REASONS = tuple(dict.fromkeys(r for reasons in REASONS_BY_STATE.values() for r in reasons))

TARGET_TYPES = ("command", "file")
INCLUDE_PARTS = ("summary", "findings", "candidates")
DEFAULT_INCLUDE = ("summary", "findings")
