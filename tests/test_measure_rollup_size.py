"""The size guard of the rollup (design, Rollup, Tests): a scaled-down corpus rolled up and
vacuumed stays under 60 bytes per rolled event. A loose guard for the 21 to 23 byte figure, not a
re-measurement (the live measurement on a real store is the release gate)."""

from __future__ import annotations

from pathlib import Path

from .ingesthelp import TickGateway
from .measure_store_size import run


def test_a_rolled_up_and_vacuumed_corpus_is_under_60_bytes_per_event(
    tmp_path: Path, _private_environment: Path
) -> None:
    out = run(4, 1200, tmp_path / "measure", "10m", keep=False, rollup=True, gateway=TickGateway())
    assert out["complete"] is True and out["rollup_complete"] is True
    assert out["rollup_events_left"] == 0
    assert out["rollup_events_rolled"] == out["events"]
    vacuum = out["rollup_vacuum"]
    assert isinstance(vacuum, dict) and vacuum["ran"] is True
    assert vacuum["bytes_after"] < vacuum["bytes_before"]
    per_event = out["rollup_db_bytes_per_rolled_event"]
    assert isinstance(per_event, float) and 0 < per_event < 60, out
