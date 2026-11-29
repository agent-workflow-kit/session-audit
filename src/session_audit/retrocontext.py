"""The run context of a retro: ``digests/<retro_id>/context.json`` (interface, Retro resume, Run
files; issue #44).

Written at step 14 beside ``digest.md`` and ``manifest.json``, never rewritten, and anchored by
``retros.context_sha256`` (the row anchors the context, the context anchors the other two files).
It holds what the artifact check needs and the transcripts can no longer give once the digest is
frozen: the per-session metrics and the skipped rows, the section hashes the key is built from,
and the hash of the marker the check expects. Ids, hashes, counts and enums only (the store holds
no conversation text); one line of compact ASCII JSON and a newline, with no key beyond those of
``KEYS``.

``retro resume`` (PR 2 of #44) reads it back; this module only builds it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .fencing import FencedDigest

__all__ = ["CONTEXT_NAME", "CONTEXT_VERSION", "KEYS", "RunContext", "build_context", "marker_hash"]

CONTEXT_NAME = "context.json"
CONTEXT_VERSION = 1
KEYS = (
    "v",
    "retro_id",
    "digest_format",
    "digest_bytes",
    "digest_sha256",
    "manifest_bytes",
    "manifest_sha256",
    "marker_sha256",
    "sections",
    "skipped",
    "metrics",
)


@dataclass(frozen=True)
class RunContext:
    data: bytes  # the bytes of ``context.json``
    sha256: str  # their SHA-256: ``retros.context_sha256``


def marker_hash(marker: str | None) -> str | None:
    """The SHA-256 of the marker the artifact check expects for this retro (an empty string for an
    unreadable bundled marker, which no artifact can equal), None when no marker is expected."""
    return None if marker is None else hashlib.sha256(marker.encode("utf-8")).hexdigest()


def build_context(
    retro_id: str,
    fenced: FencedDigest,
    *,
    marker: str | None,
    metrics: Mapping[str, int | float],
    skipped: Sequence[Mapping[str, str]],
) -> RunContext:
    document: dict[str, Any] = {
        "v": CONTEXT_VERSION,
        "retro_id": retro_id,
        "digest_format": fenced.digest_format,
        "digest_bytes": len(fenced.digest_bytes),
        "digest_sha256": fenced.digest_sha256,
        "manifest_bytes": len(fenced.manifest_bytes),
        "manifest_sha256": hashlib.sha256(fenced.manifest_bytes).hexdigest(),
        "marker_sha256": marker_hash(marker),
        "sections": [
            {"ref": h.ref, "session_id": h.session_id, "sha256": h.sha256}
            for h in fenced.section_hashes
        ],
        "skipped": [{"session_id": s["session_id"], "reason": s["reason"]} for s in skipped],
        "metrics": dict(metrics),
    }
    data = (
        json.dumps(document, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n"
    ).encode("ascii")
    return RunContext(data, hashlib.sha256(data).hexdigest())
