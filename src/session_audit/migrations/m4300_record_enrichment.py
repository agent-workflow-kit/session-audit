"""Migration 4300 (issue #43): record enrichment (interface, Record enrichment; design, Record
enrichment, Migration 4300).

Three tables hold facts copied from agent-spawn's agent records and review-run's run records:
ids, state words, epoch-millisecond times, counts and per-run costs. No column holds
conversation text; ``skill``, ``repo`` and ``pr`` are untrusted identifiers that the collection
checks against the sibling's grammar before it stores them. The CHECKs are length, range and
``IN`` checks only: the character grammars live in code, so a CHECK never rejects a value the
code accepted. ``tests/test_store_schema.py`` pins every column.

The ``meta`` keys of the collection (``records.agent-spawn``, ``records.review-run``,
``records.agent-spawn.failed`` and ``records.agent-spawn.cursor``) need no statement here.
Nothing reads or writes these tables before the collection lands (#43, later pull requests).
"""

from __future__ import annotations

from .base import Migration

MIGRATION = Migration(
    4300,
    "record_enrichment",
    (
        """CREATE TABLE agent_records (
            agent_id TEXT NOT NULL PRIMARY KEY CHECK (length(agent_id) = 11),
            csession_id TEXT CHECK (csession_id IS NULL OR length(csession_id) = 11),
            status TEXT NOT NULL CHECK (length(status) <= 64),
            kind TEXT CHECK (kind IS NULL OR length(kind) <= 64),
            run_kind TEXT CHECK (run_kind IS NULL OR length(run_kind) <= 64),
            placement TEXT CHECK (placement IS NULL OR length(placement) <= 64),
            park_reason TEXT CHECK (park_reason IS NULL OR length(park_reason) <= 64),
            needs_attention TEXT CHECK (needs_attention IS NULL OR length(needs_attention) <= 64),
            last_outcome TEXT CHECK (last_outcome IS NULL OR length(last_outcome) <= 64),
            mode TEXT NOT NULL CHECK (length(mode) <= 64),
            last_end_reason TEXT CHECK (last_end_reason IS NULL OR length(last_end_reason) <= 128),
            run INTEGER CHECK (run IS NULL OR run BETWEEN 1 AND 1000000),
            forked_from TEXT CHECK (forked_from IS NULL OR length(forked_from) = 11),
            ephemeral INTEGER NOT NULL CHECK (ephemeral IN (0, 1)),
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL,
            torn_down_at INTEGER
        )""",
        "CREATE INDEX agent_records_csession ON agent_records (csession_id) "
        "WHERE csession_id IS NOT NULL",
        """CREATE TABLE agent_record_runs (
            agent_id TEXT NOT NULL CHECK (length(agent_id) = 11),
            run INTEGER NOT NULL CHECK (run BETWEEN 1 AND 1000000),
            csession_id TEXT NOT NULL CHECK (length(csession_id) = 11),
            claude_session_id TEXT
                CHECK (claude_session_id IS NULL OR length(claude_session_id) = 36),
            run_kind TEXT CHECK (run_kind IS NULL OR length(run_kind) <= 64),
            outcome TEXT CHECK (outcome IS NULL OR length(outcome) <= 64),
            mode TEXT NOT NULL CHECK (length(mode) <= 64),
            end_reason TEXT CHECK (end_reason IS NULL OR length(end_reason) <= 128),
            promoted INTEGER NOT NULL CHECK (promoted IN (0, 1)),
            auto_resumed INTEGER NOT NULL CHECK (auto_resumed IN (0, 1)),
            exit_code INTEGER CHECK (exit_code IS NULL OR exit_code BETWEEN 0 AND 255),
            cost_usd REAL CHECK (cost_usd IS NULL OR cost_usd >= 0),
            adopted_at INTEGER,
            ended_at INTEGER,
            PRIMARY KEY (agent_id, run)
        )""",
        "CREATE INDEX agent_record_runs_claude ON agent_record_runs (claude_session_id) "
        "WHERE claude_session_id IS NOT NULL",
        """CREATE TABLE review_records (
            run_id TEXT NOT NULL PRIMARY KEY CHECK (length(run_id) = 11),
            agent_id TEXT CHECK (agent_id IS NULL OR length(agent_id) = 11),
            csession_id TEXT CHECK (csession_id IS NULL OR length(csession_id) = 11),
            previous_run TEXT CHECK (previous_run IS NULL OR length(previous_run) = 11),
            state TEXT NOT NULL CHECK (length(state) <= 64),
            mode TEXT NOT NULL CHECK (length(mode) <= 64),
            phase TEXT CHECK (phase IS NULL OR length(phase) <= 64),
            reason TEXT CHECK (reason IS NULL OR length(reason) <= 64),
            verdict TEXT CHECK (verdict IS NULL OR length(verdict) <= 64),
            risk TEXT CHECK (risk IS NULL OR length(risk) <= 64),
            coverage_status TEXT CHECK (coverage_status IS NULL OR length(coverage_status) <= 64),
            teardown TEXT CHECK (teardown IS NULL OR length(teardown) <= 64),
            exit_code INTEGER CHECK (exit_code IS NULL OR exit_code BETWEEN 0 AND 255),
            skill TEXT NOT NULL CHECK (length(skill) <= 128),
            repo TEXT NOT NULL CHECK (length(repo) <= 255),
            pr TEXT NOT NULL CHECK (length(pr) <= 266),
            severity_counts TEXT
                CHECK (severity_counts IS NULL OR (json_valid(severity_counts)
                    AND length(severity_counts) <= 1024)),
            warnings TEXT NOT NULL DEFAULT '[]'
                CHECK (json_valid(warnings) AND length(warnings) <= 4096),
            created_at INTEGER NOT NULL,
            escalated_at INTEGER,
            finished_at INTEGER
        )""",
        "CREATE INDEX review_records_agent ON review_records (agent_id) "
        "WHERE agent_id IS NOT NULL",
        "CREATE INDEX review_records_csession ON review_records (csession_id) "
        "WHERE csession_id IS NOT NULL",
    ),
)
