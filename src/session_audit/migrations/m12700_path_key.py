"""Migration 12700 (issue #127): the ``files`` row of a rolled-up file may hold a path key.

A rolled-up file that no event names keeps a 17-byte key in ``files.path`` instead of the
transcript path, and no progress state (``docs/design.md``, D30, Event path and rolled file rows).
No schema change is needed (the column stays); this migration is a fence. An older binary would
read a key as a path below no transcript root (present for ever, so the session is never rolled
again) and would miss the restore of a file that comes back (a second ``files`` row and a double
count), so it must refuse the store (``store_newer``, exit 20) instead of writing to it: a number
in the ledger that it does not know does exactly that. The seed is also a marker for a person
reading the store. It is the key version; nothing is rewritten here (rows are compacted by the
rollup pass, never by a migration).
"""

from __future__ import annotations

from .base import Migration

MIGRATION = Migration(
    12700,
    "path_key",
    ("INSERT OR IGNORE INTO meta (key, value) VALUES ('path_key', 1)",),
)
