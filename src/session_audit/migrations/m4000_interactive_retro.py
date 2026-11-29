"""Migration 4000 (issue #40): the interactive retro (interface, Interactive retro, Store and outputs).

``retros.mode`` says how the retro was launched (every stored row is ``headless``),
``retros.agent_id`` is the agent-spawn agent of an interactive retro, and ``retro_agents`` is the
cleanup record of one agent-spawn agent (its teardown comes after the ``retro_sessions`` row's
forget, see ``retrocleanup.cleanup_agent``). No text column holds anything but an id, a state
word or a time; ``tests/test_store_schema.py`` pins every column.
"""

from __future__ import annotations

from .base import Migration

MIGRATION = Migration(
    4000,
    "interactive_retro",
    (
        "ALTER TABLE retros ADD COLUMN mode TEXT NOT NULL DEFAULT 'headless' "
        "CHECK (mode IN ('headless', 'interactive'))",
        "ALTER TABLE retros ADD COLUMN agent_id TEXT CHECK (agent_id IS NULL OR length(agent_id) = 11)",
        """CREATE TABLE retro_agents (
            agent_id TEXT PRIMARY KEY CHECK (length(agent_id) = 11),
            retro_id TEXT NOT NULL CHECK (length(retro_id) = 11),
            csession_id TEXT CHECK (length(csession_id) <= 128),
            teardown_state TEXT NOT NULL CHECK (teardown_state IN ('pending', 'done', 'skipped')),
            torn_down_at INTEGER,
            created_at INTEGER NOT NULL
        )""",
    ),
)
