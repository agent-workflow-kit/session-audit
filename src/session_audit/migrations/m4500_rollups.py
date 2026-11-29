"""Migration 4500 (issue #45): the rollup table and the columns the rollup gate needs.

``rollups`` holds 15-minute totals that replace the counted events of an old session
(``docs/design.md``, Rollup). Like the rest of the store it holds counts, ids, names and
timestamps only, never conversation text. ``events_ref`` is partial (only tool errors and denials
carry a ``ref``), so it costs next to nothing per message. ``files.gone_seq`` and
``sessions.rolled_at`` are written by later parts of the roll-up (the reader and the pass); here
they are only created. Additive: a table, two indexes and two columns.
"""

from __future__ import annotations

from .base import Migration

KINDS = "'message', 'tool_call', 'tool_error', 'denial', 'interruption', 'turn', 'compaction'"

MIGRATION = Migration(
    4500,
    "rollups",
    (
        f"""CREATE TABLE rollups (
            id INTEGER PRIMARY KEY,
            file_id INTEGER NOT NULL,
            session_id TEXT NOT NULL CHECK (length(session_id) <= 128),
            agent_id TEXT CHECK (length(agent_id) <= 128),
            slot INTEGER,
            kind TEXT NOT NULL CHECK (kind IN ({KINDS})),
            model TEXT CHECK (length(model) <= 128),
            tool TEXT CHECK (length(tool) <= 128),
            timed INTEGER NOT NULL CHECK (timed IN (0, 1)),
            events INTEGER NOT NULL CHECK (events >= 1),
            input_tokens INTEGER NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
            output_tokens INTEGER NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
            cache_read_tokens INTEGER NOT NULL DEFAULT 0 CHECK (cache_read_tokens >= 0),
            cache_write_5m_tokens INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_5m_tokens >= 0),
            cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_1h_tokens >= 0),
            seconds_ms INTEGER CHECK (seconds_ms >= 0),
            min_ts INTEGER,
            max_ts INTEGER,
            rolled_at INTEGER NOT NULL,
            CHECK ((timed = 1 AND min_ts IS NOT NULL AND max_ts IS NOT NULL AND min_ts <= max_ts)
                OR (timed = 0 AND min_ts IS NULL AND max_ts IS NULL))
        )""",
        "CREATE INDEX rollups_session_file ON rollups (session_id, file_id)",
        "CREATE INDEX events_ref ON events (ref) WHERE ref IS NOT NULL",
        "ALTER TABLE files ADD COLUMN gone_seq INTEGER",
        "ALTER TABLE sessions ADD COLUMN rolled_at INTEGER",
    ),
)
