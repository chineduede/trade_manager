"""Each trade's history per slave: the store, its wording, and how the day book feeds it."""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path

import pytest
from test_day_book import TID_S1, TID_S2, action, pos, result

from mt5copier.config import AppConfig
from mt5copier.day_book import DayBook, MasterEvent, Outcome, SlaveOutcome
from mt5copier.engine import Engine
from mt5copier.history import (
    NOTE,
    ORPHANED,
    HistoryStore,
    Step,
    Trade,
    describe_step,
    step_for,
)
from mt5copier.protocol import ActionKind
from mt5copier.reconcile import Action

DAY = 86400.0


def step(
    ts: float,
    kind: ActionKind | str = ActionKind.OPEN,
    *,
    ticket: int = 11,
    tid: str = TID_S1,
    outcome: Outcome | str = Outcome.DONE,
    slave: str = "opened 1 lots",
    problem: bool = False,
) -> Step:
    return Step(
        ts, tid, ticket, "BTCUSD", "buy", str(kind), str(outcome), problem, "master did", slave
    )


# --- the store -------------------------------------------------------------------------------


def test_steps_are_grouped_per_trade_and_slave_newest_copy_first(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "h.db")
    store.record(step(100.0, ticket=1), now=100.0)
    store.record(step(200.0, ticket=2), now=200.0)
    store.record(step(300.0, ActionKind.MODIFY_SLTP, ticket=1, slave="stop set"), now=300.0)
    store.record(step(310.0, ticket=1, tid=TID_S2), now=310.0)

    trades = store.trades(TID_S1)
    assert [t.master_ticket for t in trades] == [2, 1], "the trade copied last comes first"
    assert [s.kind for s in trades[1].steps] == ["open", "modify_sltp"]
    assert [t.master_ticket for t in store.trades(TID_S2)] == [1]


def test_it_survives_reopening(tmp_path: Path) -> None:
    HistoryStore(tmp_path / "h.db").record(step(100.0), now=100.0)
    assert len(HistoryStore(tmp_path / "h.db").trades(TID_S1)) == 1


def test_a_step_repeated_back_to_back_is_kept_once(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "h.db")
    store.record(step(100.0), now=100.0)
    store.record(step(500.0), now=500.0)
    assert len(store.trades(TID_S1)[0].steps) == 1


def test_only_trades_copied_to_the_slave_are_read_back(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "h.db")
    store.record(step(100.0, ticket=1, outcome=Outcome.SKIPPED, slave="copy skipped"), now=100.0)
    store.record(step(110.0, ActionKind.CLOSE, ticket=1, slave="closed"), now=110.0)
    store.record(step(200.0, ticket=2), now=200.0)
    assert [t.master_ticket for t in store.trades(TID_S1)] == [2]


def test_steps_older_than_the_days_kept_are_deleted(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "h.db", keep_days=7)
    store.record(step(0.0, ticket=1), now=0.0)
    store.record(step(8 * DAY, ticket=2), now=8 * DAY)
    assert [t.master_ticket for t in store.trades(TID_S1)] == [2]


def test_recent_problems_are_the_plain_failures_only(tmp_path: Path) -> None:
    """The cross-account failure feed: problems with no guard behind them, newest first.
    A fine step is no problem, and a guard-caused one already toasts as a guard action."""
    store = HistoryStore(tmp_path / "h.db")
    store.record(step(1.0, ticket=11), now=1.0)
    store.record(
        step(
            2.0,
            ticket=12,
            outcome=Outcome.REFUSED,
            problem=True,
            slave="computed size is under the symbol's minimum volume",
        ),
        now=2.0,
    )
    store.record(
        replace(
            step(3.0, ticket=13, outcome=Outcome.SKIPPED, problem=True),
            guard="Max lots declined it",
        ),
        now=3.0,
    )
    got = store.recent_problems(since=0.0)
    assert [s.master_ticket for s in got] == [12]
    assert "minimum volume" in got[0].slave
    assert store.recent_problems(since=2.5) == []


def test_a_note_does_not_name_the_trade(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "h.db")
    store.note(TID_S1, 11, "BTCUSD.r", "buy", "breakeven", "reached at 85010", now=50.0)
    store.record(step(10.0), now=60.0)
    [trade] = store.trades(TID_S1)
    assert trade.symbol == "BTCUSD"
    assert [s.kind for s in trade.steps] == ["open", NOTE]


def test_where_a_trade_stands_is_read_from_its_steps() -> None:
    def trade(*steps: Step) -> Trade:
        return Trade(TID_S1, 11, "BTCUSD", "buy", steps)

    assert trade(step(1.0)).status == "open"
    assert trade(step(1.0), step(2.0, ActionKind.CLOSE)).status == "closed"
    assert trade(step(1.0, outcome=Outcome.SKIPPED)).status == "not copied"
    given_up = replace(step(2.0, NOTE, outcome=""), action=ORPHANED)
    assert trade(step(1.0), given_up).status == "orphaned"
    assert trade(step(1.0, outcome=Outcome.REFUSED, problem=True)).problems == 1


# --- wording ---------------------------------------------------------------------------------


def _done(kind: ActionKind, **kw: object) -> SlaveOutcome:
    base: dict[str, object] = {"terminal_id": TID_S1, "outcome": Outcome.DONE, "ts": 1.0}
    base.update(kw)
    return SlaveOutcome(**base)  # type: ignore[arg-type]


def test_a_copy_reads_as_it_is_on_the_slave() -> None:
    a = action(sl=85158.9, tp=86845.2)
    out = _done(ActionKind.OPEN, lots=1.37, price=86019.0, latency_ms=120.0, slippage_points=24.0)
    assert describe_step(ActionKind.OPEN, out, a) == (
        "opened",
        "1.37 lots at 86,019, stop 85,158.9, target 86,845.2 in 120 ms, "
        "24 points worse than the master",
    )
    closed = _done(ActionKind.CLOSE, lots=0.5, price=86048.0)
    assert describe_step(ActionKind.REDUCE, closed, None) == (
        "partly closed",
        "0.5 lots at 86,048",
    )
    moved = action(ActionKind.MODIFY_SLTP, sl=85024.8, tp=85657.8)
    assert describe_step(ActionKind.MODIFY_SLTP, _done(ActionKind.MODIFY_SLTP), moved) == (
        "stop/target moved",
        "stop 85,024.8, target 85,657.8",
    )


def test_a_declined_trade_says_why() -> None:
    out = SlaveOutcome(TID_S1, Outcome.SKIPPED, "copy_sltp is off for this slave", ts=1.0)
    moved = action(ActionKind.MODIFY_SLTP, sl=85024.8, tp=85657.8)
    assert describe_step(ActionKind.MODIFY_SLTP, out, moved) == (
        "stop/target change skipped",
        "copy_sltp is off for this slave (asked for stop 85,024.8, target 85,657.8)",
    )
    gone = _done(ActionKind.CLOSE, target_gone=True)
    assert describe_step(ActionKind.CLOSE, gone, None) == (
        "close",
        "not needed: the copy was already gone from the slave",
    )


# --- fed by the day book ---------------------------------------------------------------------


def _listening() -> tuple[DayBook, list[tuple[MasterEvent, SlaveOutcome, Action | None]]]:
    heard: list[tuple[MasterEvent, SlaveOutcome, Action | None]] = []
    book = DayBook()
    book.listener = lambda head, out, act: heard.append((head, out, act))
    return book, heard


def test_an_outcome_is_told_once_it_settles() -> None:
    book, heard = _listening()
    book.begin_tick(100.0, [pos()], [])
    a = action()
    book.add(a, Outcome.SENDING)
    book.on_sent(a, 7, sent_at=10.0)
    book.add(action(terminal_id=TID_S2), Outcome.SKIPPED, "this slave is paused")
    book.end_tick([], {})
    assert [(o.terminal_id, o.outcome) for _, o, _ in heard] == [(TID_S2, Outcome.SKIPPED)]

    book.on_result(result(7, price=86019.0), now=10.1, ts=10.1)
    head, out, act = heard[-1]
    assert (out.terminal_id, out.outcome, out.price) == (TID_S1, Outcome.DONE, 86019.0)
    assert act is a and head.master_ticket == 11
    kept = step_for(head, out, act)
    assert kept.master == "master 0.78 lots at 84,854"
    assert kept.lots == pytest.approx(3.11)


def test_the_engine_keeps_what_the_day_book_settles(tmp_path: Path) -> None:
    cfg = AppConfig()
    eng = Engine(cfg, history_path=tmp_path / "h.db")
    eng._day.begin_tick(time.time(), [pos()], [])
    eng._day.add(action(), Outcome.DRY_RUN)
    eng._day.add(action(ticket=12), Outcome.SKIPPED, "a guard is holding this slave back")
    eng._day.end_tick([], {})
    [trade] = eng.trade_history(TID_S1)
    assert trade.master_ticket == 11 and trade.status == "open"


# --- the account stamp (shared-terminal installs, spec section 13) -----------------------------


def test_steps_carry_the_account_and_the_trade_reads_it(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "h.db")
    store.record(replace(step(100.0, ticket=1), account="1001@Firm-A"), now=100.0)
    store.record(
        replace(step(200.0, ActionKind.CLOSE, ticket=1, slave="closed"), account="1001@Firm-A"),
        now=200.0,
    )
    store.record(replace(step(300.0, ticket=2), account="2002@Firm-A"), now=300.0)
    trades = store.trades(TID_S1)
    assert {t.master_ticket: t.account for t in trades} == {1: "1001@Firm-A", 2: "2002@Firm-A"}


def test_an_old_file_gains_the_account_column(tmp_path: Path) -> None:
    import sqlite3

    raw = sqlite3.connect(tmp_path / "h.db")
    raw.executescript(
        "CREATE TABLE steps ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, terminal_id TEXT NOT NULL, "
        "master_ticket INTEGER NOT NULL, symbol TEXT NOT NULL, label TEXT NOT NULL, "
        "kind TEXT NOT NULL, outcome TEXT NOT NULL, problem INTEGER NOT NULL, "
        "master TEXT NOT NULL, slave TEXT NOT NULL);"
    )
    raw.execute(
        "INSERT INTO steps (ts, terminal_id, master_ticket, symbol, label, kind, outcome, "
        "problem, master, slave) VALUES (100.0, ?, 1, 'BTCUSD', 'buy', 'open', 'done', 0, "
        "'', 'opened')",
        (TID_S1,),
    )
    raw.commit()
    raw.close()
    store = HistoryStore(tmp_path / "h.db")
    trades = store.trades(TID_S1)
    assert trades and trades[0].account == "", "old steps read as unstamped, never a crash"
    store.record(
        replace(step(200.0, ActionKind.CLOSE, ticket=1, slave="closed"), account="1001@Firm-A"),
        now=200.0,
    )
    assert store.trades(TID_S1)[0].account == "1001@Firm-A"
