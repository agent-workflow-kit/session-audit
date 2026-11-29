"""Drive the fake review-run (``tests/fakebin/review-run``) from a test.

    fake = FakeReviewRun(tmp_path)
    fake.script("--version", version_step())
    fake.script("list", step(list_doc([run_doc(1)])))
    result = SystemGateway().run([str(fake.program), "list", "--json"], env=fake.env(), timeout=10)

Everything is review-run 0.24.0 (``tests/schemas/review-run``): every scripted document is
validated against the pinned schemas when the step is written, and ``assert_outputs_valid``
validates what the fake actually printed. A step that is deliberately not valid (a hostile or
malformed output a test wants the code to refuse) says so with ``unvalidated=True``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .conftest import FAKEBIN
from .fake_agent_spawn import step
from .schemas import REVIEW_RUN_PINNED_VERSION, validate

FAKE_PROGRAM = FAKEBIN / "review-run"
LIST_SCHEMA = "review-run/cli/list.json"
ERROR_SCHEMA = "review-run/cli/error.json"
RUN_SCHEMA = "review-run/defs.json#/$defs/run"
UNSCRIPTED_EXIT = 99
# ``list`` exits 0, or an error envelope: 2 (usage, config_invalid), 1 (internal), 12 (failed).
LIST_EXITS = frozenset({0, 1, 2, 12})

RUN = "rr-aaaaaaaa"
AGENT = "ag-aaaaaaaa"
CSID = "cs-aaaaaaaa"
REPO = "git.example.com/team/app"
SUMMARY = {
    "verdict": "comment",
    "severity_counts": {
        "blocker": 0,
        "major": 1,
        "minor": 2,
        "nit": 0,
        "info": 1,
        "unspecified": 0,
    },
    "risk": "low",
    "coverage_status": "full",
    "code_run_status": "not_configured",
    "code_run_reason": None,
    "skipped_files": 0,
    "normalized_count": 0,
    "head_moved": False,
}


def run_doc(
    run_id: str = RUN,
    *,
    state: str = "done",
    created_at: str = "2026-01-01T00:00:00Z",
    finished_at: str | None = "2026-01-01T00:10:00Z",
    summary: dict[str, Any] | None = None,
    changes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A valid run object (``$defs/run``): by default a finished (``done``) run with its agent torn
    down. ``state`` other than ``done`` or ``failed`` gives an unfinished run (no ``finished_at``,
    no summary)."""
    final = state in ("done", "failed")
    doc: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "pr": f"{REPO}#42",
        "repo": REPO,
        "state": state,
        "phase": "session" if state == "running" else None,
        "reason": None
        if state in ("done", "running")
        else ("blocked" if state == "escalated" else "timeout"),
        "exit_code": None if state == "running" else (0 if state == "done" else 16),
        "mode": "headless",
        "skill": "review-run:review-pr",
        "labels": ["team=core"],
        "previous_run": None,
        "agent_id": AGENT,
        "csession_id": CSID,
        "draft_id": "0" * 26 if state == "done" else None,
        "anchor": (
            {"head_sha": "0" * 40, "base_ref": "main", "base_sha": None, "merge_base_sha": None}
            if state == "done"
            else None
        ),
        "head_sha": "0" * 40,
        "created_at": created_at,
        "escalated_at": "2026-01-01T00:05:00Z" if state == "escalated" else None,
        "cancel_requested_at": None,
        "finished_at": finished_at if final else None,
        "artifact": (
            {
                "path": "/state/review.json",
                "sha256": "0" * 64,
                "size": 1,
                "original_sha256": "0" * 64,
            }
            if state == "done"
            else None
        ),
        "summary": (summary if summary is not None else dict(SUMMARY)) if state == "done" else None,
        "failure": (
            {
                "tool": None,
                "lower_code": None,
                "lower_reason": None,
                "retryable": False,
                "retry_after_s": None,
                "errors": [],
            }
            if state == "failed"
            else None
        ),
        "warnings": [],
        "teardown": "done" if final else None,
    }
    doc.update(changes or {})
    return doc


def list_doc(
    runs: list[dict[str, Any]] | None = None, *, truncated: bool = False
) -> dict[str, Any]:
    return {"schema_version": 1, "runs": runs if runs is not None else [], "truncated": truncated}


def error_doc(code: str = "failed", message: str = "scripted") -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def version_step(version: str = "0.24.0", *, exit: int = 0) -> dict[str, Any]:  # noqa: A002
    """A ``--version`` call printing what argparse prints for review-run."""
    return step(f"review-run {version}\n", exit=exit)


class FakeReviewRun:
    def __init__(self, directory: Path) -> None:
        self.program = FAKE_PROGRAM
        self.scenario_path = directory / "fake-review-run.scenario.json"
        self.log_path = directory / "fake-review-run.log"
        self._steps: dict[str, list[dict[str, Any]]] = {}
        self._write()

    def env(self) -> dict[str, str]:
        return {
            **os.environ,
            "FAKE_REVIEW_RUN_SCENARIO": str(self.scenario_path),
            "FAKE_REVIEW_RUN_LOG": str(self.log_path),
        }

    def script(self, key: str, *steps: dict[str, Any]) -> None:
        """Script the calls with ``key`` (``list`` or ``--version``), validating every step."""
        for one in steps:
            self._check(key, one)
        self._steps[key] = list(steps)
        self._write()

    def calls(self) -> list[dict[str, Any]]:
        """The calls in the order they started (``printed`` is None for a call killed while it
        slept); a call refused by the grammar has the key ``<usage>``."""
        if not self.log_path.exists():
            return []
        calls: list[dict[str, Any]] = []
        by_id: dict[str, dict[str, Any]] = {}
        for line in self.log_path.read_text("utf-8").splitlines():
            record = json.loads(line)
            if "done" in record:
                by_id[record["done"]]["printed"] = record["printed"]
            else:
                calls.append(record)
                if "id" in record:
                    by_id[record["id"]] = record
        return calls

    def keys(self, *, skip: tuple[str, ...] = ("--version",)) -> list[str]:
        return [c["key"] for c in self.calls() if c["key"] not in skip]

    def assert_outputs_valid(self) -> None:
        """Validate what the fake printed in every logged call against the pinned schemas."""
        counts: dict[str, int] = {}
        for call in self.calls():
            key = call["key"]
            index = counts.get(key, 0)
            counts[key] = index + 1
            steps = self._steps.get(key)
            if not steps or key == "--version" or call["printed"] is None:
                continue
            one = steps[min(index, len(steps) - 1)]
            if one.get("unvalidated"):
                continue
            self._validate(json.loads(call["printed"]["stdout"]), call["printed"]["exit"])

    # -- internals -----------------------------------------------------------------------

    def _write(self) -> None:
        scenario = {
            key: [
                {k: v for k, v in one.items() if k not in ("schema", "unvalidated")}
                for one in steps
            ]
            for key, steps in self._steps.items()
        }
        self.scenario_path.write_text(json.dumps(scenario), encoding="utf-8")

    def _check(self, key: str, one: dict[str, Any]) -> None:
        assert key in ("list", "--version"), key
        if one.get("unvalidated") or key == "--version":
            return
        stdout = one.get("stdout")
        if isinstance(stdout, str):
            raise AssertionError(
                f"step for {key!r} prints text; pass unvalidated=True for a deliberate non-document"
            )
        exit_code = one.get("exit", 0)
        if exit_code not in LIST_EXITS:
            raise AssertionError(
                f"step for {key!r}: exit {exit_code} is not one of {sorted(LIST_EXITS)}"
            )
        self._validate(stdout, exit_code)
        if (exit_code != 0) != (isinstance(stdout, dict) and "error" in stdout):
            raise AssertionError(f"step for {key!r}: a non-zero exit carries an error envelope")

    @staticmethod
    def _validate(document: object, exit_code: int) -> None:
        if exit_code != 0:
            validate(document, ERROR_SCHEMA)
        else:
            validate(document, LIST_SCHEMA)


__all__ = [
    "AGENT",
    "CSID",
    "ERROR_SCHEMA",
    "FAKE_PROGRAM",
    "REPO",
    "REVIEW_RUN_PINNED_VERSION",
    "RUN",
    "FakeReviewRun",
    "error_doc",
    "list_doc",
    "run_doc",
    "step",
    "version_step",
]
