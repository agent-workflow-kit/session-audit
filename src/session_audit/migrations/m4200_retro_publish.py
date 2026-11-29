"""Migration 4200 (issue #42): ``retro publish`` (interface, Retro publish, Store).

``retro_publications`` is one row per publication (the claim, the lease, the outcome). It holds
ids, hashes, enums, counts, times and the grammar-checked ``ref`` of the command: never payload
text, argv or a path (the store holds no conversation text). There is no foreign key: a row
outlives its retro, because what was sent stays recorded. The unique partial index is the second
wall (after the ``BEGIN IMMEDIATE`` claim) against two concurrent sends of one pair.
``tests/test_store_schema.py`` pins every column.
"""

from __future__ import annotations

from .base import Migration

MIGRATION = Migration(
    4200,
    "retro_publish",
    (
        """CREATE TABLE retro_publications (
            id TEXT NOT NULL PRIMARY KEY CHECK (length(id) = 11),
            retro_id TEXT NOT NULL CHECK (length(retro_id) = 11),
            retro_key TEXT NOT NULL CHECK (length(retro_key) = 64),
            digest_sha256 TEXT NOT NULL CHECK (length(digest_sha256) = 64),
            target TEXT NOT NULL CHECK (length(target) BETWEEN 1 AND 32),
            target_type TEXT NOT NULL CHECK (target_type IN ('command', 'file')),
            state TEXT NOT NULL
                CHECK (state IN ('sending', 'published', 'failed', 'unknown', 'canceled')),
            reason TEXT CHECK (reason IS NULL OR length(reason) <= 64),
            payload_sha256 TEXT NOT NULL CHECK (length(payload_sha256) = 64),
            payload_bytes INTEGER NOT NULL CHECK (payload_bytes BETWEEN 1 AND 1048576),
            payload_format INTEGER NOT NULL CHECK (payload_format = 1),
            target_sha256 TEXT NOT NULL CHECK (length(target_sha256) = 64),
            include TEXT NOT NULL CHECK (json_valid(include) AND length(include) <= 64),
            actor TEXT NOT NULL CHECK (length(actor) <= 70),
            confirmed TEXT NOT NULL CHECK (confirmed IN ('prompt', 'yes')),
            again_of TEXT CHECK (again_of IS NULL OR length(again_of) = 11),
            ref TEXT CHECK (ref IS NULL OR length(ref) <= 512),
            day TEXT NOT NULL CHECK (length(day) = 10),
            lease_pid INTEGER,
            lease_start TEXT CHECK (lease_start IS NULL OR length(lease_start) <= 64),
            lease_expires_at INTEGER,
            send_started_at INTEGER,
            created_at INTEGER NOT NULL,
            finished_at INTEGER
        )""",
        "CREATE INDEX retro_publications_pair ON retro_publications (retro_id, target, created_at)",
        "CREATE INDEX retro_publications_day ON retro_publications (day)",
        "CREATE UNIQUE INDEX retro_publications_sending ON retro_publications (retro_id, target) "
        "WHERE state = 'sending'",
    ),
)
