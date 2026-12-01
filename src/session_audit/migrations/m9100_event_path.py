"""Migration 9100 (issue #91): the transcript path is stored once per file, not on every event.

New ``events`` rows leave ``file_path`` NULL and the owner order reads ``files.path`` through
``file_id`` (``docs/design.md``, D30, Event path and rolled file rows). No schema change is
needed (the column stays, nullable, because migrations are additive); this migration is a fence.
An older binary would read a NULL ``file_path`` as an empty path and could pick another owner in
a tie, so it must refuse the store (``store_newer``, exit 20) instead of writing to it: a number
in the ledger that it does not know does exactly that. The seed is also a marker for a person
reading the store. No ``events`` row is rewritten: rows written before keep their path.
"""

from __future__ import annotations

from .base import Migration

MIGRATION = Migration(
    9100,
    "event_path",
    ("INSERT OR IGNORE INTO meta (key, value) VALUES ('event_path', 'files')",),
)
