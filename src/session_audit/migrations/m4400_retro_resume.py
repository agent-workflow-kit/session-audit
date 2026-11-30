"""Migration 4400 (issue #44): retro resume (interface, Retro resume, Store and outputs).

``retros.attempt`` numbers the attempt the row describes (every stored row is attempt 1) and
``retros.context_sha256`` anchors the run context ``digests/<id>/context.json`` (null for a retro
written before it). ``retro_attempts`` archives the earlier attempts of a resumed retro and
``retro_resume_starts`` counts the starts of attempts 2 and later in the daily limit
(``retro_starts`` keeps attempt 1: its primary key cannot hold a second start of one retro on one
day). No column holds anything but an id, a state word, a hash, a count, a day or a time;
``tests/test_store_schema.py`` pins every column. Nothing writes ``retro_attempts`` or
``retro_resume_starts`` before ``retro resume`` lands (PR 2 of #44).
"""

from __future__ import annotations

from .base import Migration

MIGRATION = Migration(
    4400,
    "retro_resume",
    (
        "ALTER TABLE retros ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1 "
        "CHECK (attempt BETWEEN 1 AND 20)",
        "ALTER TABLE retros ADD COLUMN context_sha256 TEXT "
        "CHECK (context_sha256 IS NULL OR length(context_sha256) = 64)",
        """CREATE TABLE retro_attempts (
            retro_id TEXT NOT NULL CHECK (length(retro_id) = 11),
            attempt INTEGER NOT NULL CHECK (attempt BETWEEN 1 AND 19),
            state TEXT NOT NULL CHECK (state IN ('failed', 'escalated')),
            reason TEXT NOT NULL CHECK (length(reason) <= 128),
            csession_id TEXT CHECK (length(csession_id) <= 128),
            agent_id TEXT CHECK (agent_id IS NULL OR length(agent_id) = 11),
            outcome TEXT CHECK (length(outcome) <= 128),
            cost_usd REAL,
            turns INTEGER,
            sandbox INTEGER,
            started_at INTEGER,
            finished_at INTEGER,
            archived_at INTEGER NOT NULL,
            PRIMARY KEY (retro_id, attempt)
        )""",
        "CREATE INDEX retro_attempts_csession ON retro_attempts (csession_id)",
        """CREATE TABLE retro_resume_starts (
            day TEXT NOT NULL CHECK (length(day) = 10),
            retro_id TEXT NOT NULL CHECK (length(retro_id) = 11),
            attempt INTEGER NOT NULL CHECK (attempt BETWEEN 2 AND 20),
            PRIMARY KEY (retro_id, attempt)
        )""",
        "CREATE INDEX retro_resume_starts_day ON retro_resume_starts (day)",
    ),
)
