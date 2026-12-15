"""The last-fill clock: the inactivity backstop's one fact.

Only a real fill moves it -- a confirmed market order, or a resting order that became a
position. A pending that merely rests resets nothing, so a days-idle readout is never
friendlier than the strictest firm's reading of "activity".
"""

from __future__ import annotations

from pathlib import Path

from test_guards import KEY, NOW, book_with

from mt5copier import shared_db
from mt5copier.guards.book import idle_clocks, last_fills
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


def test_history_only_moves_the_clock_forward(tmp_path: Path) -> None:
    """The terminal's own history is the authority on activity, but only with
    evidence: a newer opening fill advances the clock, an older or absent one
    leaves it exactly where it stood."""
    b = book_with(tmp=tmp_path)
    b.note_history(KEY, NOW - 86400, now=NOW)
    assert last_fills(b._db) == {KEY: NOW - 86400}, "history seeds an unknown clock"
    b.note_history(KEY, NOW - 7 * 86400, now=NOW)
    assert last_fills(b._db) == {KEY: NOW - 86400}, "older evidence moves nothing"
    b.note_history(KEY, None, now=NOW)
    assert last_fills(b._db) == {KEY: NOW - 86400}, "thirty quiet days is not evidence"
    b.note_history(KEY, NOW, now=NOW)
    assert last_fills(b._db) == {KEY: NOW}


def test_a_history_check_is_due_daily(tmp_path: Path) -> None:
    b = book_with(tmp=tmp_path)
    assert b.history_due(KEY, now=NOW), "never checked is due"
    b.note_history(KEY, None, now=NOW)
    assert not b.history_due(KEY, now=NOW + 3600)
    assert b.history_due(KEY, now=NOW + 24 * 3600)


def test_a_fill_never_rolls_back_a_history_reading(tmp_path: Path) -> None:
    b = book_with(tmp=tmp_path)
    b.note_history(KEY, NOW - 60, now=NOW)
    b.record_fill(KEY, now=NOW)
    assert last_fills(b._db) == {KEY: NOW}
    assert not b.history_due(KEY, now=NOW + 3600), "the fill keeps the check stamp"


def test_a_never_filled_account_is_idle_since_first_sight(tmp_path: Path) -> None:
    """A just-bought account that has not traded still has an idle clock -- the firm's
    inactivity timer started at purchase -- so the first quiet history reading anchors
    it at first-watched rather than leaving it blank (and ranked least idle)."""
    b = book_with(tmp=tmp_path)
    b.note_history(KEY, None, now=NOW)
    assert last_fills(b._db) == {}, "no fill is still no fill"
    assert idle_clocks(b._db) == {KEY: (NOW, False)}, "but the clock runs from first sight"
    b.note_history(KEY, None, now=NOW + 5 * 86400)
    assert idle_clocks(b._db) == {KEY: (NOW, False)}, "first sight is fixed, not re-stamped"


def test_a_real_fill_takes_over_the_idle_clock(tmp_path: Path) -> None:
    b = book_with(tmp=tmp_path)
    b.note_history(KEY, None, now=NOW)
    b.record_fill(KEY, now=NOW + 86400)
    assert idle_clocks(b._db) == {KEY: (NOW + 86400, True)}


def test_junk_idle_rows_read_as_no_clock(tmp_path: Path) -> None:
    db = SharedDb(tmp_path / "state.db")
    with db.change(shared_db.GUARD_STATE):
        db.put("guard_state", "1@a", {"last_fill": {"ts": "yesterday", "first": "monday"}})
        db.put("guard_state", "2@b", {"last_fill": "noon"})
    assert idle_clocks(db) == {}
