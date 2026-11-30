"""The size guard of the rollup (design, Rollup, Tests): a scaled-down corpus rolled up and
vacuumed stays under 60 bytes per rolled event. A loose guard for the 21 to 23 byte figure, not a
re-measurement (the live measurement on a real store is the release gate)."""

from __future__ import annotations

from pathlib import Path

from session_audit.store import open_store

from .ingesthelp import TickGateway
from .measure_store_size import run

FILES, LINES = 4, 1200
SLOTS_PER_FILE = 5  # the corpus spans 3000 s: at most 5 fifteen-minute slots
KEYS_PER_SLOT = 5  # message, tool use, tool error, turn duration, compaction


def test_a_rolled_up_and_vacuumed_corpus_is_under_60_bytes_per_event(
    tmp_path: Path, _private_environment: Path
) -> None:
    out = run(
        FILES, LINES, tmp_path / "measure", "10m", keep=False, rollup=True, gateway=TickGateway()
    )
    assert out["complete"] is True and out["rollup_complete"] is True
    assert out["rollup_events_left"] == 0
    assert out["rollup_events_rolled"] == out["events"]
    vacuum = out["rollup_vacuum"]
    assert isinstance(vacuum, dict) and vacuum["ran"] is True
    assert vacuum["bytes_after"] < vacuum["bytes_before"]
    per_event = out["rollup_db_bytes_per_rolled_event"]
    assert isinstance(per_event, float) and 0 < per_event < 60, out
    # The bound above is dominated by the empty schema: also bound the rows by the corpus
    # (files x slots x keys) and measure the bytes net of a fresh store.
    assert 0 < out["rollup_rows"] <= FILES * SLOTS_PER_FILE * KEYS_PER_SLOT, out  # type: ignore[operator]
    assert out["rollup_rows"] < out["events"] / 10, out  # type: ignore[operator]
    with open_store(TickGateway(), str(tmp_path / "empty")) as store:
        store.checkpoint()
    empty = (tmp_path / "empty" / "state.db").stat().st_size
    net = (out["rollup_db_bytes"] - empty) / out["events"]  # type: ignore[operator]
    assert 0 <= net < per_event < 60, (net, per_event, empty)  # the rows fit the schema pages
