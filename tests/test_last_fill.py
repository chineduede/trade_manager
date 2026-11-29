"""The last-fill clock: the inactivity backstop's one fact.

Only a real fill moves it -- a confirmed market order, or a resting order that became a
position. A pending that merely rests resets nothing, so a days-idle readout is never
friendlier than the strictest firm's reading of "activity".
"""

from __future__ import annotations

from pathlib import Path

from test_guards import KEY, NOW, book_with

from mt5copier import shared_db
from mt5copier.guards.book import last_fills
from mt5copier.shared_db import SharedDb


def test_only_fills_move_the_clock(tmp_path: Path) -> None:
    b = book_with(tmp=tmp_path)
    b.record_open(KEY, pending=True, now=NOW)
    assert last_fills(b._db) == {}, "a resting pending is not activity"
    b.record_open(KEY, pending=False, now=NOW + 60)
    assert last_fills(b._db) == {KEY: NOW + 60}


def test_a_pending_filling_is_the_fill(tmp_path: Path) -> None:
    b = book_with(tmp=tmp_path)
    b.record_open(KEY, pending=True, now=NOW)
    b.record_fill(KEY, now=NOW + 3600)
    assert last_fills(b._db) == {KEY: NOW + 3600}


def test_the_clock_outlives_the_process(tmp_path: Path) -> None:
    b = book_with(tmp=tmp_path)
    b.record_fill(KEY, now=NOW)
    again = SharedDb(tmp_path / "state.db")
    assert last_fills(again) == {KEY: NOW}


def test_junk_rows_read_as_no_clock(tmp_path: Path) -> None:
    db = SharedDb(tmp_path / "state.db")
    with db.change(shared_db.GUARD_STATE):
        db.put("guard_state", "1@a", {"last_fill": {"ts": "yesterday"}})
        db.put("guard_state", "2@b", {"last_fill": "noon"})
    assert last_fills(db) == {}
