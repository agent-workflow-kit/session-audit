"""The size guard of the rollup (design, Rollup, Tests): a scaled-down corpus rolled up and
vacuumed stays under 60 bytes per rolled event (schema-dominated at this scale: 44) and every file row of
the rolled sessions is a path key (D30, #127). The per-event figure at the live shape (about 34
bytes, 45.2 before the compaction) comes from ``measure_store_size --files 400 --lines 40
--rollup`` by hand, not from this scaled-down guard (the live measurement on a real store is the release gate)."""

from __future__ import annotations

from pathlib import Path

from session_audit.store import open_store

from .ingesthelp import TickGateway
from .measure_store_size import run

FILES, LINES = 4, 1200
SLOTS_PER_FILE = 5  # the corpus spans 3000 s: at most 5 fifteen-minute slots
KEYS_PER_SLOT = 5  # message, tool use, tool error, turn duration, compaction


def test_a_rolled_up_and_vacuumed_corpus_is_under_60_bytes_per_event_with_every_file_row_a_key(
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
    assert out["rollup_file_rows"] == out["rollup_key_rows"] == FILES, out  # every file is a key
    assert out["rollup_rows"] < out["events"] / 10, out  # type: ignore[operator]
    with open_store(TickGateway(), str(tmp_path / "empty")) as store:
        store.checkpoint()
    empty = (tmp_path / "empty" / "state.db").stat().st_size
    net = (out["rollup_db_bytes"] - empty) / out["events"]  # type: ignore[operator]
    assert 0 <= net < per_event < 60, (net, per_event, empty)  # the rows fit the schema pages


def test_a_corpus_of_the_live_shape_rolls_up_to_about_34_bytes_per_event(
    tmp_path: Path, _private_environment: Path
) -> None:
    """400 files of 48 events (the live shape: 40.6 events per file): 33.9 bytes per rolled event
    with every file row compacted to a key, 45.2 before (D30, #127). The bound has a margin of two
    bytes for the SQLite page layout."""
    out = run(400, 40, tmp_path / "measure", "10m", keep=False, rollup=True, gateway=TickGateway())
    assert out["rollup_complete"] is True and out["rollup_key_rows"] == 400, out
    per_event = out["rollup_db_bytes_per_rolled_event"]
    assert isinstance(per_event, float) and 25 < per_event < 36, out
