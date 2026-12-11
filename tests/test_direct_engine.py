"""Direct trading through the engine: the virtual master driving the ordinary diff.

The engine is built exactly as the supervisor tests build it -- spawning stubbed, snapshots
seeded by hand -- and ``virtual_tick()`` is called directly instead of letting the tick
thread run, so every test is synchronous. The slave runs in dry-run, which exercises the
whole derivation path without an executor.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fake_workers import FakeWorker

from mt5copier.config import (
    VIRTUAL_MASTER_ID,
    AppConfig,
    AppMode,
    Role,
    TerminalConfig,
    virtual_master,
)
from mt5copier.engine import Engine
from mt5copier.protocol import (
    ActionKind,
    Candle,
    OrderCommand,
    OrderResult,
    OrderType,
    Position,
    PositionLive,
    PositionType,
    Quote,
    RatesRequest,
    RatesResult,
    Snapshot,
    WarmCommand,
    WatchCommand,
    WorkerState,
)
from mt5copier.shared_db import SharedDb

SLAVE = "B" * 32
OTHER = "D" * 32

EURUSD_QUOTE = Quote(symbol="EURUSD", bid=1.08500, ask=1.08520)


@pytest.fixture
def exe(tmp_path: Path) -> Path:
    path = tmp_path / "terminal64.exe"
    path.write_bytes(b"MZ")
    return path


@pytest.fixture
def cfg(exe: Path) -> AppConfig:
    return AppConfig(
        mode=AppMode.TRADING,
        copying_enabled=True,
        dry_run=True,
        terminals={
            SLAVE: TerminalConfig(
                terminal_id=SLAVE,
                label="Beta",
                exe_path=exe,
                role=Role.SLAVE,
                copy_pending=True,
            ),
        },
    )


@pytest.fixture
def engine(cfg: AppConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Engine:
    eng = Engine(
        cfg,
        state_path=tmp_path / "dryrun.db",
        mapping_path=tmp_path / "mapping.db",
        shared_db=SharedDb(tmp_path / "guard_state.db"),
        history_path=tmp_path / "history.db",
        virtual_path=tmp_path / "virtual_master.json",
    )
    monkeypatch.setattr(
        eng,
        "_spawn_worker",
        lambda tcfg: eng._workers.__setitem__(tcfg.terminal_id, FakeWorker(tcfg.terminal_id)),
    )
    eng.sync()
    return eng


def feed(engine: Engine, *quotes: Quote, seq: int = 1) -> None:
    """Seed the slave's snapshot: connected, flat, balanced, quoting the given symbols."""
    engine._snapshots[SLAVE] = Snapshot(
        terminal_id=SLAVE,
        state=WorkerState.CONNECTED,
        seq=seq,
        balance=10_000.0,
        open_positions=(),
        live_positions=(),
        pending_orders=(),
        quotes=tuple(quotes),
    )
    engine._received_at[SLAVE] = time.monotonic()


def kinds(engine: Engine) -> list[ActionKind]:
    return [r.action.kind for r in engine.recent_actions()]


# --- the virtual master standing where a real one stands --------------------------------------


def test_trading_mode_has_the_virtual_master(cfg: AppConfig) -> None:
    master = cfg.master
    assert master is not None
    assert master.terminal_id == VIRTUAL_MASTER_ID
    assert master is virtual_master()
    assert cfg.assigned() == list(cfg.slaves), "the virtual master is not a terminal to spawn"


def test_sync_spawns_only_the_slave(engine: Engine) -> None:
    assert set(engine._workers) == {SLAVE}


def test_set_role_refuses_a_master_in_trading_mode(cfg: AppConfig) -> None:
    with pytest.raises(ValueError, match="trades directly"):
        cfg.set_role(SLAVE, Role.MASTER)


# --- placing direct trades ---------------------------------------------------------------------


def test_market_order_needs_the_feed(engine: Engine) -> None:
    feed(engine)  # connected, but quoting nothing
    engine.virtual_tick()
    why = engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08, 0.0)
    assert why is not None and "no price" in why


def test_market_order_fills_and_copies_to_the_slave(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline: the slave must watch the trade appear
    assert engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 1.09500) is None
    engine.virtual_tick()
    assert ActionKind.OPEN in kinds(engine)
    (copy,) = engine._ledger.believed(SLAVE)
    assert copy.master_ticket == 1
    assert copy.slave_symbol == "EURUSD"
    assert copy.synced_sl == 1.08000


def test_a_direct_trade_without_a_stop_is_refused_at_the_ticket(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    why = engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 0.0, 0.0)
    assert why is not None and "stop loss is required" in why


def test_pending_copies_as_a_place(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    assert (
        engine.place_direct_pending("EURUSD", OrderType.BUY_LIMIT, 1.0, 1.08000, 1.07500, 1.09000)
        is None
    )
    engine.virtual_tick()
    assert ActionKind.PLACE in kinds(engine)
    (order,) = engine._ledger.believed_orders(SLAVE)
    assert order.master_ticket == 1


def test_pending_fill_hands_the_copy_over_to_the_position(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_pending("EURUSD", OrderType.BUY_LIMIT, 1.0, 1.08000, 1.07500, 1.09000)
    engine.virtual_tick()
    assert engine._ledger.believed_orders(SLAVE)
    # The feed crosses the limit's price: the book fills it, same ticket.
    feed(engine, Quote(symbol="EURUSD", bid=1.07980, ask=1.08000), seq=2)
    engine.virtual_tick()
    assert ActionKind.ORDER_FILLED in kinds(engine)
    assert not engine._ledger.believed_orders(SLAVE)
    (copy,) = engine._ledger.believed(SLAVE)
    assert copy.master_ticket == 1


def test_stop_hit_on_the_book_closes_the_copy(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    assert engine._ledger.believed(SLAVE)
    feed(engine, Quote(symbol="EURUSD", bid=1.07990, ask=1.08010), seq=2)
    engine.virtual_tick()
    assert ActionKind.CLOSE in kinds(engine)
    assert not engine._ledger.believed(SLAVE)


def test_partial_close_mirrors_as_a_reduce(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    assert engine.partial_close_direct(1, 50.0) is None
    engine.virtual_tick()
    assert ActionKind.REDUCE in kinds(engine)


def test_modify_mirrors_as_a_modify_sltp(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    assert engine.modify_direct(1, 1.08200, 1.09800) is None
    engine.virtual_tick()
    assert ActionKind.MODIFY_SLTP in kinds(engine)
    (copy,) = engine._ledger.believed(SLAVE)
    assert copy.synced_sl == 1.08200 and copy.synced_tp == 1.09800


def test_an_armed_breakeven_fires_on_the_feed_and_mirrors_to_the_copy(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    assert engine.set_direct_breakeven_at(1, 1.08700) is None
    assert engine.direct_breakevens() == {1: 1.08700}
    engine.virtual_tick()  # still short of the trigger: nothing moves
    assert engine.direct_positions()[0].sl == 1.08000
    feed(engine, Quote(symbol="EURUSD", bid=1.08700, ask=1.08720), seq=2)
    engine.virtual_tick()
    assert engine.direct_positions()[0].sl == 1.08520  # the entry (filled at the ask)
    assert engine.direct_breakevens() == {}
    assert ActionKind.MODIFY_SLTP in kinds(engine)
    (copy,) = engine._ledger.believed(SLAVE)
    assert copy.synced_sl == 1.08520


def test_a_breakeven_armed_in_r_resolves_to_a_price(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    # Filled at the ask 1.08520, stop 1.08000: R is 0.0052, so 1R sits at 1.09040.
    assert engine.direct_risks()[1] == pytest.approx(0.0052)
    assert engine.set_direct_breakeven_r(1, 1.0) is None
    assert engine.direct_breakevens()[1] == pytest.approx(1.09040)
    (copy,) = engine._ledger.believed(SLAVE)
    assert copy.breakeven_at == pytest.approx(1.09040), "fanned out like a typed price"


def test_an_armed_partial_fires_on_the_feed_and_mirrors_as_a_reduce(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    assert engine.set_direct_partial_at(1, 1.08700, 50.0) is None
    assert engine.direct_partials() == {1: (1.08700, 50.0)}
    engine.virtual_tick()  # still short of the trigger: nothing closes
    assert engine.direct_positions()[0].volume == 1.0
    feed(engine, Quote(symbol="EURUSD", bid=1.08700, ask=1.08720), seq=2)
    engine.virtual_tick()
    assert engine.direct_positions()[0].volume == 0.5
    assert engine.direct_partials() == {}
    assert ActionKind.REDUCE in kinds(engine)


def test_a_partial_and_a_breakeven_armed_in_r_on_one_ticket(engine: Engine) -> None:
    """The pair, armed separately on the same trade: half leaves at 1R and the stop goes
    to the entry there, each through its own trigger, on the one tick that reaches it."""
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    assert engine.set_direct_partial_r(1, 1.0, 50.0) is None
    assert engine.set_direct_breakeven_r(1, 1.0) is None
    assert engine.direct_partials()[1][0] == pytest.approx(1.09040)
    feed(engine, Quote(symbol="EURUSD", bid=1.09040, ask=1.09060), seq=2)
    engine.virtual_tick()
    p = engine.direct_positions()[0]
    assert p.volume == 0.5 and p.sl == 1.08520  # half gone, the stop at the entry
    assert ActionKind.REDUCE in kinds(engine) and ActionKind.MODIFY_SLTP in kinds(engine)


def _give_the_copy_costs(engine: Engine) -> None:
    """A dry run's fill reports no costs; give the copy what a real deal would carry."""
    engine._ledger._store.update(
        SLAVE, 1, point=0.00001, digits=5, price_value=100_000.0, commission_per_lot=7.0
    )


def test_exit_at_entry_parks_the_target_past_the_copys_costs(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 1.09500)
    engine.virtual_tick()
    _give_the_copy_costs(engine)
    assert engine.direct_exit_at_entry(1) is None
    p = engine.direct_positions()[0]
    # The entry (filled at the ask) plus the copy's commission as a distance: 7.0 over
    # what a 1.0 move is worth on a lot. The stop has not moved.
    assert p.tp == 1.08527 and p.sl == 1.08000
    engine.virtual_tick()
    assert ActionKind.MODIFY_SLTP in kinds(engine)
    (copy,) = engine._ledger.believed(SLAVE)
    assert copy.synced_tp == 1.08527
    # The price comes back to the entry: the target closes the trade, and the copy with it.
    feed(engine, Quote(symbol="EURUSD", bid=1.08530, ask=1.08550), seq=2)
    engine.virtual_tick()
    assert not engine.direct_positions()
    assert ActionKind.CLOSE in kinds(engine)


def test_exit_at_entry_for_a_sell_sits_below_the_entry(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.SELL, 1.0, 1.09000, 0.0)
    engine.virtual_tick()
    _give_the_copy_costs(engine)
    assert engine.direct_exit_at_entry(1) is None
    p = engine.direct_positions()[0]
    assert p.tp == 1.08493  # the entry (the bid) minus the commission distance


def test_exit_at_entry_needs_a_copy_with_costs(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    why = engine.direct_exit_at_entry(1)  # the dry run's copy carries no point size
    assert why is not None and "costs" in why


def test_exit_at_entry_refuses_a_stop_already_past_the_entry(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    _give_the_copy_costs(engine)
    assert engine.modify_direct(1, 1.08520, 0.0) is None  # breakeven by hand
    why = engine.direct_exit_at_entry(1)
    assert why is not None and "cannot lose" in why


def test_exit_at_entry_past_the_level_closes_at_market_instead(engine: Engine) -> None:
    """Best effort: a feed already at or past the level means the exit the target was for
    is available right now, so the engine takes it rather than refusing -- a target the
    price has passed could never rest anyway."""
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    _give_the_copy_costs(engine)
    feed(engine, Quote(symbol="EURUSD", bid=1.09000, ask=1.09020), seq=2)
    engine.virtual_tick()
    assert engine.direct_exit_at_entry(1) is None
    assert not engine.direct_positions()
    engine.virtual_tick()
    assert ActionKind.CLOSE in kinds(engine)


def test_exit_at_entry_tags_the_ticket_and_flags_the_copies_commands(engine: Engine) -> None:
    """The parked target is intent, not a price of the person's own: the book tags it
    ``tpbe``, the row shows it, and the flag is what licenses each worker's best effort."""
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 1.09500)
    engine.virtual_tick()
    _give_the_copy_costs(engine)
    assert engine.direct_exit_at_entry(1) is None
    assert "tpbe" in engine.direct_tags()[1]
    assert engine._virtual is not None and engine._virtual.tp_breakeven(1)
    # A target the person then moves by hand is a price again: the mark clears.
    assert engine.modify_direct(1, 1.08000, 1.09800) is None
    assert not engine._virtual.tp_breakeven(1)
    tags = engine.direct_tags()[1]
    assert "tp" in tags and "tpbe" not in tags


def test_the_book_tags_partials_and_breakeven(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    assert engine.partial_close_direct(1, 50.0) is None
    assert engine.direct_tags()[1] == ("partial",)
    # A stop moved to the entry reads as breakeven, not as an ordinary stop move.
    assert engine.modify_direct(1, 1.08520, 0.0) is None
    tags = engine.direct_tags()[1]
    assert "be" in tags and "sl" not in tags
    # Tags die with the position.
    assert engine.close_direct(1) is None
    assert engine.direct_tags() == {}


def test_copy_stats_carries_the_live_numbers_for_the_books_dropdown(engine: Engine) -> None:
    """The book row unfolds into its copies' own figures -- side, lots, open, now, R, swap,
    P/L -- derived from the slave's snapshot the same way the detail page derives them."""
    from mt5copier.desktop.api import _copy_stats
    from mt5copier.protocol import PositionLive

    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 1.09500)
    engine.virtual_tick()
    # The dry run's copy never landed on a broker; give it the slave ticket and the
    # snapshot a real fill would have left behind.
    engine._ledger._store.update(SLAVE, 1, slave_ticket=901, slave_volume=0.5)
    engine._snapshots[SLAVE] = Snapshot(
        terminal_id=SLAVE,
        state=WorkerState.CONNECTED,
        seq=3,
        balance=10_000.0,
        open_positions=(
            Position(
                ticket=901,
                symbol="EURUSD",
                type=PositionType.BUY,
                volume=0.5,
                price_open=1.08520,
                sl=1.08000,
                tp=1.09500,
                time=1_700_000_000,
            ),
        ),
        live_positions=(PositionLive(ticket=901, price_current=1.08700, profit=90.0, swap=-1.5),),
        pending_orders=(),
        quotes=(EURUSD_QUOTE,),
    )
    engine._received_at[SLAVE] = time.monotonic()

    stats = _copy_stats(engine)
    row = stats[(SLAVE, 901)]
    assert row["side"] == "buy" and row["lots"] == 0.5
    assert row["open"] == 1.08520 and row["now"] == 1.08700
    assert row["profit"] == 90.0 and row["swap"] == -1.5
    assert row["rNow"] == pytest.approx(0.35) and row["rTarget"] == pytest.approx(1.88)
    assert row["copyOf"] == 1, "named after the master ticket, so the page can group it"
    # And the status the dropdown pairs it with calls the copy live.
    (status,) = engine.direct_copy_status()[1]
    assert status["state"] == "live" and status["ticket"] == 901


# --- breakeven lands on each copy's own fill ---------------------------------------------------
#
# Two live slaves of the one book: fills land apart, so a level measured on anyone else's
# fill books a loss on the copy that filled worse. Live rather than dry-run, because what is
# asserted is the OrderCommand each worker is handed -- its own level, not the book's.


@pytest.fixture
def pair(exe: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Engine:
    cfg = AppConfig(
        mode=AppMode.TRADING,
        copying_enabled=True,
        dry_run=False,
        terminals={
            SLAVE: TerminalConfig(terminal_id=SLAVE, label="Beta", exe_path=exe, role=Role.SLAVE),
            OTHER: TerminalConfig(terminal_id=OTHER, label="Gamma", exe_path=exe, role=Role.SLAVE),
        },
    )
    eng = Engine(
        cfg,
        state_path=tmp_path / "dryrun.db",
        mapping_path=tmp_path / "mapping.db",
        shared_db=SharedDb(tmp_path / "guard_state.db"),
        history_path=tmp_path / "history.db",
        virtual_path=tmp_path / "virtual_master.json",
    )
    monkeypatch.setattr(
        eng,
        "_spawn_worker",
        lambda tcfg: eng._workers.__setitem__(tcfg.terminal_id, FakeWorker(tcfg.terminal_id)),
    )
    eng.sync()
    return eng


def _holds(
    engine: Engine,
    tid: str,
    *,
    ticket: int,
    fill: float,
    current: float,
    quotes: tuple[Quote, ...] = (),
    seq: int = 1,
) -> None:
    """Seed one slave's snapshot: connected, holding its copy at its own fill."""
    engine._snapshots[tid] = Snapshot(
        terminal_id=tid,
        state=WorkerState.CONNECTED,
        seq=seq,
        balance=10_000.0,
        open_positions=(
            Position(
                ticket=ticket,
                symbol="EURUSD",
                type=PositionType.BUY,
                volume=1.0,
                price_open=fill,
                sl=1.08000,
                time=1_700_000_000,
            ),
        ),
        live_positions=(PositionLive(ticket=ticket, price_current=current),),
        pending_orders=(),
        quotes=quotes,
    )
    engine._received_at[tid] = time.monotonic()


def _sent(engine: Engine, tid: str) -> list[OrderCommand]:
    q = engine._workers[tid].cmd_q
    sent = [c for c in q.sent if isinstance(c, OrderCommand)]  # type: ignore[union-attr]
    q.sent.clear()  # type: ignore[union-attr]
    return sent


def _filled(engine: Engine, tid: str, cmd: OrderCommand, *, ticket: int, fill: float) -> None:
    """Answer one slave's OPEN as its broker would: its own fill, its own costs on the deal
    ($3.50 in on 1 lot: $7 a lot there and back, 0.00007 of EURUSD)."""
    engine._on_result(
        OrderResult(
            command_id=cmd.command_id,
            terminal_id=tid,
            op=cmd.op,
            master_ticket=cmd.master_ticket,
            ok=True,
            slave_ticket=ticket,
            price=fill,
            filled_volume=1.0,
            commission=3.5,
            point=0.00001,
            digits=5,
            price_value=100_000.0,
        )
    )


def _ok_modify(engine: Engine, tid: str, cmd: OrderCommand) -> None:
    engine._on_result(
        OrderResult(
            command_id=cmd.command_id,
            terminal_id=tid,
            op=cmd.op,
            master_ticket=cmd.master_ticket,
            ok=True,
            slave_ticket=cmd.slave_ticket,
        )
    )


def _pair_holding(pair: Engine, *, current: float = 1.08520, seq: int = 2) -> None:
    """Both slaves hold their copies: Beta filled 2 points worse than the book's 1.08520,
    Gamma 2 points better. Beta's snapshot stays the feed."""
    quote = Quote(symbol="EURUSD", bid=current - 0.00020, ask=current)
    _holds(pair, SLAVE, ticket=901, fill=1.08540, current=current, quotes=(quote,), seq=seq)
    _holds(pair, OTHER, ticket=902, fill=1.08500, current=current, seq=seq)


def _pair_opens(pair: Engine) -> None:
    """The book buys 1 lot of EURUSD at 1.08520; each slave fills at its own price."""
    for tid, quotes in ((SLAVE, (EURUSD_QUOTE,)), (OTHER, ())):
        pair._snapshots[tid] = Snapshot(
            terminal_id=tid,
            state=WorkerState.CONNECTED,
            seq=1,
            balance=10_000.0,
            open_positions=(),
            live_positions=(),
            pending_orders=(),
            quotes=quotes,
        )
        pair._received_at[tid] = time.monotonic()
    pair.virtual_tick()  # baseline
    assert pair.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 1.09500) is None
    pair.virtual_tick()
    (open_b,) = _sent(pair, SLAVE)
    (open_g,) = _sent(pair, OTHER)
    _filled(pair, SLAVE, open_b, ticket=901, fill=1.08540)
    _filled(pair, OTHER, open_g, ticket=902, fill=1.08500)
    _pair_holding(pair)


def test_a_fired_breakeven_moves_each_copy_to_its_own_fill_plus_costs(pair: Engine) -> None:
    """The book's stop goes to its entry -- the virtual fill pays nothing -- and each copy is
    floored at its own fill plus its own costs. Beta filled worse: the bare entry would book
    2 points plus its whole commission as a loss; its floor holds above the mirror. Gamma
    filled better: the mirrored entry already locks more than its costs and wins as the
    tighter stop."""
    _pair_opens(pair)
    assert pair.set_direct_breakeven_at(1, 1.08700) is None
    for tid in (SLAVE, OTHER):
        copy = pair._ledger.get_position(tid, 1)
        assert copy is not None and copy.breakeven_at == 1.08700, "the one price, fanned out"
    _pair_holding(pair, current=1.08720, seq=3)  # the bid, 2 points under, touches 1.08700
    pair.virtual_tick()
    assert pair.direct_positions()[0].sl == 1.08520, "the book's own breakeven is its entry"
    for _ in range(3):  # floors, mirrors and answers settle over a few ticks
        for tid in (SLAVE, OTHER):
            for cmd in _sent(pair, tid):
                if cmd.op is ActionKind.MODIFY_SLTP:
                    _ok_modify(pair, tid, cmd)
        pair.virtual_tick()
    beta = pair._ledger.get_position(SLAVE, 1)
    gamma = pair._ledger.get_position(OTHER, 1)
    assert beta is not None and gamma is not None
    assert beta.breakeven_sl == pytest.approx(1.08547), "its own fill 1.08540 + 7 points"
    assert beta.synced_sl == pytest.approx(1.08547)
    assert gamma.synced_sl == pytest.approx(1.08520), "the mirror, tighter than its 1.08507"


def test_breakeven_now_moves_each_copy_to_its_own_fill_plus_costs(pair: Engine) -> None:
    """Breakeven now is a fired armed breakeven without the wait, not a hand stop-move:
    the book's stop goes to its entry, and each copy is floored at its own fill plus its
    own costs -- the live failure was the bare entry mirrored verbatim, a stop that still
    lost each copy's slippage and commission."""
    _pair_opens(pair)
    _pair_holding(pair, current=1.08720, seq=3)
    pair.virtual_tick()
    assert pair.direct_breakeven_now(1) is None
    assert pair.direct_positions()[0].sl == 1.08520, "the book's own breakeven is its entry"
    for tid in (SLAVE, OTHER):
        copy = pair._ledger.get_position(tid, 1)
        assert copy is not None and copy.breakeven_at == 1.08520, "the entry, fanned as spent"
    for _ in range(3):  # floors, mirrors and answers settle over a few ticks
        for tid in (SLAVE, OTHER):
            for cmd in _sent(pair, tid):
                if cmd.op is ActionKind.MODIFY_SLTP:
                    _ok_modify(pair, tid, cmd)
        pair.virtual_tick()
    beta = pair._ledger.get_position(SLAVE, 1)
    gamma = pair._ledger.get_position(OTHER, 1)
    assert beta is not None and gamma is not None
    assert beta.breakeven_sl == pytest.approx(1.08547), "its own fill 1.08540 + 7 points"
    assert beta.synced_sl == pytest.approx(1.08547)
    assert gamma.synced_sl == pytest.approx(1.08520), "the mirror, tighter than its 1.08507"


def test_breakeven_now_inside_a_copys_costs_is_refused_naming_it(pair: Engine) -> None:
    """At 1.08520 the feed's bid is 1.08500: short of Beta's 1.08547 cost level, so a stop
    there would book Beta's spread and commission as a loss. Refused, and nothing moves."""
    _pair_opens(pair)
    why = pair.direct_breakeven_now(1)
    assert why is not None and "Beta" in why and "1.08547" in why
    assert pair.direct_positions()[0].sl == 1.08000, "the book's stop stays"
    copy = pair._ledger.get_position(SLAVE, 1)
    assert copy is not None and copy.breakeven_at == 0.0, "nothing fanned anywhere"


def test_arming_a_breakeven_inside_a_copys_costs_is_refused_naming_it(pair: Engine) -> None:
    _pair_opens(pair)
    why = pair.set_direct_breakeven_at(1, 1.08530)
    assert why is not None and "Beta" in why and "1.08547" in why
    copy = pair._ledger.get_position(SLAVE, 1)
    assert copy is not None and copy.breakeven_at == 0.0, "nothing armed anywhere"
    assert pair.direct_breakevens() == {}


def test_exit_at_entry_rests_each_copy_at_its_own_level(pair: Engine) -> None:
    """Each copy's exit is its own fill plus its own costs; the book's target sits at the
    farthest of them, so its close can never cut the dearer copy short. The ticket's target
    is what belief records, so the resting own-level is not fought on the next tick; a
    target then moved by hand goes out as written and clears the exits."""
    _pair_opens(pair)
    assert pair.direct_exit_at_entry(1) is None
    assert pair.direct_positions()[0].tp == pytest.approx(1.08547), "the farthest copy's level"
    pair.virtual_tick()
    (to_beta,) = [c for c in _sent(pair, SLAVE) if c.op is ActionKind.MODIFY_SLTP]
    (to_gamma,) = [c for c in _sent(pair, OTHER) if c.op is ActionKind.MODIFY_SLTP]
    assert to_beta.tp == pytest.approx(1.08547), "its own fill 1.08540 + 7 points"
    assert to_gamma.tp == pytest.approx(1.08507), "its own fill 1.08500 + 7 points"
    _ok_modify(pair, SLAVE, to_beta)
    _ok_modify(pair, OTHER, to_gamma)
    pair.virtual_tick()
    assert _sent(pair, SLAVE) == [] and _sent(pair, OTHER) == [], "resting levels are at peace"
    gamma = pair._ledger.get_position(OTHER, 1)
    assert gamma is not None
    assert gamma.synced_tp == pytest.approx(1.08547), "belief holds the ticket's target"
    assert gamma.breakeven_tp == pytest.approx(1.08507)

    assert pair.modify_direct(1, 1.08000, 1.09000) is None
    pair.virtual_tick()
    (moved_b,) = [c for c in _sent(pair, SLAVE) if c.op is ActionKind.MODIFY_SLTP]
    (moved_g,) = [c for c in _sent(pair, OTHER) if c.op is ActionKind.MODIFY_SLTP]
    assert moved_b.tp == moved_g.tp == pytest.approx(1.09000), "a moved target goes as written"
    _ok_modify(pair, SLAVE, moved_b)
    _ok_modify(pair, OTHER, moved_g)
    gamma = pair._ledger.get_position(OTHER, 1)
    assert gamma is not None and gamma.breakeven_tp == 0.0, "the exit is cleared with it"


def test_cancel_mirrors_as_a_cancel(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_pending("EURUSD", OrderType.BUY_LIMIT, 1.0, 1.08000, 1.07500, 0.0)
    engine.virtual_tick()
    assert engine.cancel_direct(1) is None
    engine.virtual_tick()
    assert ActionKind.CANCEL in kinds(engine)
    assert not engine._ledger.believed_orders(SLAVE)


def test_flatten_closes_everything(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.place_direct_pending("EURUSD", OrderType.BUY_LIMIT, 1.0, 1.08000, 1.07500, 0.0)
    assert engine.flatten_direct() == 2
    assert not engine.direct_positions() and not engine.direct_orders()


# --- the feed ----------------------------------------------------------------------------------


def test_the_feed_is_watched_for_the_books_symbols(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    watches = [c for c in engine._workers[SLAVE].cmd_q.sent if isinstance(c, WatchCommand)]
    assert watches and watches[-1].symbols == ("EURUSD",)


def test_the_ticket_preview_symbol_is_watched_too(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.watch_direct("xauusd")
    engine.virtual_tick()
    watches = [c for c in engine._workers[SLAVE].cmd_q.sent if isinstance(c, WatchCommand)]
    assert watches and watches[-1].symbols == ("XAUUSD",)


def test_the_ticket_symbol_warms_every_slave_once(engine: Engine) -> None:
    """Choosing a symbol on the ticket selects it on every connected MT5 slave right away,
    so its first tick has usually started before an order lands on it."""
    feed(engine, EURUSD_QUOTE)
    engine.watch_direct("xauusd")
    warms = [c for c in engine._workers[SLAVE].cmd_q.sent if isinstance(c, WarmCommand)]
    assert warms and warms[-1].symbols == ("XAUUSD",)
    engine.watch_direct("xauusd")
    warms = [c for c in engine._workers[SLAVE].cmd_q.sent if isinstance(c, WarmCommand)]
    assert len(warms) == 1, "the same symbol is not re-warmed"


def test_an_unchanged_watch_is_not_resent(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.watch_direct("EURUSD")
    engine.virtual_tick()
    engine.virtual_tick()
    watches = [c for c in engine._workers[SLAVE].cmd_q.sent if isinstance(c, WatchCommand)]
    assert len(watches) == 1


def test_the_watch_strip_is_watched_and_warmed_as_one_set(engine: Engine) -> None:
    """The ticket's symbol and the starred ones travel together: one watch to the feed, one
    warm per slave, re-sent only when the set changes -- so stalking two symbols keeps both
    quoting and both warm on every slave the whole time."""
    feed(engine, EURUSD_QUOTE)
    engine.watch_direct(("usdjpy", "EURJPY", " usdjpy "))
    engine.virtual_tick()
    watches = [c for c in engine._workers[SLAVE].cmd_q.sent if isinstance(c, WatchCommand)]
    assert watches and watches[-1].symbols == ("EURJPY", "USDJPY")
    warms = [c for c in engine._workers[SLAVE].cmd_q.sent if isinstance(c, WarmCommand)]
    assert warms and warms[-1].symbols == ("EURJPY", "USDJPY")
    engine.watch_direct(("EURJPY", "USDJPY"))
    warms = [c for c in engine._workers[SLAVE].cmd_q.sent if isinstance(c, WarmCommand)]
    assert len(warms) == 1, "the same set is not re-warmed"
    engine.watch_direct(("EURJPY", "USDJPY", "GBPUSD"))
    warms = [c for c in engine._workers[SLAVE].cmd_q.sent if isinstance(c, WarmCommand)]
    assert len(warms) == 2, "a grown set re-warms once, carrying the whole set"
    assert warms[-1].symbols == ("EURJPY", "GBPUSD", "USDJPY")


def test_the_watch_set_joins_the_books_symbols_on_the_feed(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.watch_direct(("USDJPY", "EURJPY"))
    engine.virtual_tick()
    watches = [c for c in engine._workers[SLAVE].cmd_q.sent if isinstance(c, WatchCommand)]
    assert watches[-1].symbols == ("EURJPY", "EURUSD", "USDJPY")


def test_an_emptied_watch_falls_back_to_the_books_symbols(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.watch_direct(("USDJPY",))
    engine.virtual_tick()
    engine.watch_direct(None)
    engine.virtual_tick()
    watches = [c for c in engine._workers[SLAVE].cmd_q.sent if isinstance(c, WatchCommand)]
    assert watches[-1].symbols == ("EURUSD",)


def test_desktop_state_answers_the_watch_quotes(engine: Engine) -> None:
    """The page restates its watch strip on every poll, comma-joined; the answer carries a
    quote row per watched symbol, null while the feed has none, in the strip's own order."""
    from mt5copier.desktop.api import DesktopApi

    feed(engine, EURUSD_QUOTE, Quote(symbol="USDJPY", bid=155.742, ask=155.747))
    engine.virtual_tick()
    api = DesktopApi(engine._cfg, engine)
    out = api.state("EURUSD", "M5", "usdjpy, xauusd")
    assert [r["symbol"] for r in out["watch"]] == ["USDJPY", "XAUUSD"]
    rows = {r["symbol"]: r for r in out["watch"]}
    assert rows["USDJPY"]["bid"] == 155.742 and rows["USDJPY"]["ask"] == 155.747
    assert rows["XAUUSD"]["bid"] is None, "no quote yet reads as unknown, never zero"
    assert engine._watch_extra == ("EURUSD", "USDJPY", "XAUUSD")


def test_direct_quote_reads_the_feed(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()
    quote = engine.direct_quote("EURUSD")
    assert quote is not None and quote.bid == 1.08500
    assert engine.direct_feed() == SLAVE


def test_no_connected_slave_means_no_feed(engine: Engine) -> None:
    engine.virtual_tick()
    assert engine.direct_feed() is None
    why = engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08, 0.0)
    assert why is not None and "no price" in why


def test_the_first_connected_slave_keeps_the_feed(
    engine: Engine, cfg: AppConfig, exe: Path
) -> None:
    """Unpinned, the feed is first-come-keeps-it: a slave connecting later never takes the
    job over mid-session, even one that sorts ahead -- only losing the feed re-picks."""
    cfg.terminals[OTHER] = TerminalConfig(
        terminal_id=OTHER, label="Alpha", exe_path=exe, role=Role.SLAVE
    )
    engine.sync()
    feed(engine, EURUSD_QUOTE)  # Beta connects first and starts feeding
    engine.virtual_tick()
    assert engine.direct_feed() == SLAVE
    # Alpha connects later; it sorts before Beta, but Beta is already feeding.
    engine._snapshots[OTHER] = Snapshot(
        terminal_id=OTHER, state=WorkerState.CONNECTED, seq=1, open_positions=(), pending_orders=()
    )
    engine._received_at[OTHER] = time.monotonic()
    engine.virtual_tick()
    assert engine.direct_feed() == SLAVE, "the feed does not change hands while it works"
    # Beta drops: now Alpha takes over -- and keeps it when Beta returns.
    del engine._snapshots[SLAVE]
    del engine._received_at[SLAVE]
    engine.virtual_tick()
    assert engine.direct_feed() == OTHER
    feed(engine, EURUSD_QUOTE, seq=2)
    engine.virtual_tick()
    assert engine.direct_feed() == OTHER, "a returning slave does not grab the feed back"


def test_a_pinned_feed_wins_and_fails_over(engine: Engine, cfg: AppConfig, exe: Path) -> None:
    cfg.terminals[OTHER] = TerminalConfig(
        terminal_id=OTHER, label="Alpha", exe_path=exe, role=Role.SLAVE
    )
    engine.sync()
    feed(engine, EURUSD_QUOTE)
    engine._snapshots[OTHER] = Snapshot(
        terminal_id=OTHER, state=WorkerState.CONNECTED, seq=1, open_positions=(), pending_orders=()
    )
    engine._received_at[OTHER] = time.monotonic()
    cfg.feed_terminal_id = SLAVE
    engine.virtual_tick()
    assert engine.direct_feed() == SLAVE
    # The pin drops off: auto picks the other connected slave rather than going blind.
    del engine._snapshots[SLAVE]
    del engine._received_at[SLAVE]
    engine.virtual_tick()
    assert engine.direct_feed() == OTHER


# --- switching modes -----------------------------------------------------------------------------


def test_mode_switch_is_refused_with_open_copies(engine: Engine, cfg: AppConfig) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    why = engine.set_mode(AppMode.COPY)
    assert why is not None and "still open" in why
    assert cfg.mode is AppMode.TRADING


def test_mode_switch_works_when_flat(engine: Engine, cfg: AppConfig) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    engine.close_direct(1)
    engine.virtual_tick()
    assert engine.set_mode(AppMode.COPY) is None
    assert cfg.mode is AppMode.COPY
    assert cfg.master is None
    assert not engine.direct_mode()
    assert engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08, 0.0) is not None


def test_switching_to_trading_demotes_the_real_master(tmp_path: Path, exe: Path) -> None:
    cfg = AppConfig(
        terminals={
            OTHER: TerminalConfig(terminal_id=OTHER, label="M", exe_path=exe, role=Role.MASTER),
            SLAVE: TerminalConfig(terminal_id=SLAVE, label="S", exe_path=exe, role=Role.SLAVE),
        }
    )
    eng = Engine(
        cfg,
        state_path=tmp_path / "dryrun.db",
        mapping_path=tmp_path / "mapping.db",
        shared_db=SharedDb(tmp_path / "guard_state.db"),
        history_path=tmp_path / "history.db",
        virtual_path=tmp_path / "virtual_master.json",
    )
    assert eng.set_mode(AppMode.TRADING) is None
    assert cfg.terminals[OTHER].role is Role.UNASSIGNED
    assert cfg.terminals[SLAVE].role is Role.SLAVE, "the slaves keep their roles"
    assert cfg.master is not None and cfg.master.terminal_id == VIRTUAL_MASTER_ID
    assert eng.direct_mode()


def test_the_book_survives_a_restart_through_the_engine(
    engine: Engine, cfg: AppConfig, tmp_path: Path
) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    eng2 = Engine(
        cfg,
        state_path=tmp_path / "dryrun.db",
        mapping_path=tmp_path / "mapping.db",
        shared_db=SharedDb(tmp_path / "guard_state.db"),
        history_path=tmp_path / "history2.db",
        virtual_path=tmp_path / "virtual_master.json",
    )
    assert [p.ticket for p in eng2.direct_positions()] == [1]


# --- the minichart's bars ---------------------------------------------------------------


def test_direct_rates_asks_the_feed_worker_once_per_key(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    assert engine.direct_rates("EURUSD", 5) is None, "nothing has landed yet"
    worker = engine._workers[SLAVE]
    asked = [c for c in worker.cmd_q.sent if isinstance(c, RatesRequest)]
    assert len(asked) == 1 and (asked[0].symbol, asked[0].timeframe) == ("EURUSD", 5)
    engine.direct_rates("EURUSD", 5)
    asked = [c for c in worker.cmd_q.sent if isinstance(c, RatesRequest)]
    assert len(asked) == 1, "an unchanged ask inside the refresh window is not resent"
    engine.direct_rates("EURUSD", 15)
    asked = [c for c in worker.cmd_q.sent if isinstance(c, RatesRequest)]
    assert len(asked) == 2, "a new timeframe asks at once"


def test_direct_rates_answers_the_feeds_bars(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    bars = RatesResult(
        terminal_id=SLAVE,
        symbol="EURUSD",
        timeframe=5,
        candles=(Candle(ts=1, open=1.08, high=1.09, low=1.07, close=1.085),),
    )
    engine._rates = bars  # what the drain thread would have filed
    assert engine.direct_rates("EURUSD", 5) is bars
    assert engine.direct_rates("EURUSD", 1) is None, "another timeframe waits for its own"
    assert engine.direct_rates("XAUUSD", 5) is None, "so does another symbol"


def test_direct_rates_needs_a_feed(engine: Engine) -> None:
    assert engine.direct_rates("EURUSD", 5) is None
    worker = engine._workers[SLAVE]
    assert not any(isinstance(c, RatesRequest) for c in worker.cmd_q.sent)


# --- what still stands behind a ticket on the slaves -------------------------------------------


def test_copy_status_reads_the_slaves_snapshots(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    (copy,) = engine._ledger.believed(SLAVE)

    # A dry-run copy's ticket is synthetic (the master's negated), so no broker can
    # vouch for it: unknown, not live and not closed.
    assert copy.slave_ticket == -1
    assert engine.direct_copy_status() == {
        1: [{"name": "Beta", "state": "unknown", "tid": SLAVE, "ticket": None}]
    }

    # As if it had filled live as #777. In the slave's snapshot: live.
    engine._ledger._store.update(SLAVE, copy.master_ticket, slave_ticket=777)

    def snap(*positions: Position, seq: int) -> None:
        engine._snapshots[SLAVE] = Snapshot(
            terminal_id=SLAVE,
            state=WorkerState.CONNECTED,
            seq=seq,
            balance=10_000.0,
            open_positions=positions,
            live_positions=(),
            pending_orders=(),
            quotes=(EURUSD_QUOTE,),
        )
        engine._received_at[SLAVE] = time.monotonic()

    held = Position(
        ticket=777,
        symbol="EURUSD",
        type=PositionType.BUY,
        volume=0.1,
        price_open=1.08520,
        sl=1.08000,
        tp=0.0,
    )
    snap(held, seq=2)
    assert engine.direct_copy_status() == {
        1: [{"name": "Beta", "state": "live", "tid": SLAVE, "ticket": 777}]
    }

    # Gone from a readable snapshot: closed on the slave on its own.
    snap(seq=3)
    assert engine.direct_copy_status() == {
        1: [{"name": "Beta", "state": "closed", "tid": SLAVE, "ticket": 777}]
    }

    # A stale snapshot proves nothing either way; the ticket is still worth naming.
    engine._received_at[SLAVE] = time.monotonic() - engine._cfg.heartbeat_timeout_s - 1.0
    assert engine.direct_copy_status() == {
        1: [{"name": "Beta", "state": "unknown", "tid": SLAVE, "ticket": 777}]
    }


# --- the feed broker's decoration never reaches the book ---------------------------------------


def test_a_symbol_typed_as_the_feed_lists_it_is_cleaned(engine: Engine, cfg: AppConfig) -> None:
    """The feed broker decorates (EURUSD.FX); the book and every copy start from EURUSD,
    or every other slave refuses the trade as a symbol it does not list."""
    cfg.terminals[SLAVE].symbol_suffix = ".FX"
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # baseline, and the feed is picked
    assert engine.place_direct_market("EURUSD.FX", PositionType.BUY, 1.0, 1.08000, 0.0) is None
    (position,) = engine.direct_positions()
    assert position.symbol == "EURUSD"
    engine.virtual_tick()
    opened = [r.action for r in engine.recent_actions() if r.action.kind is ActionKind.OPEN]
    assert opened and opened[-1].master_symbol == "EURUSD"
    (copy,) = engine._ledger.believed(SLAVE)
    assert copy.slave_symbol == "EURUSD.FX", "this slave is the feed, and decorates it back on"


def test_a_decorated_pending_and_its_watch_are_cleaned_too(engine: Engine, cfg: AppConfig) -> None:
    cfg.terminals[SLAVE].symbol_suffix = ".FX"
    feed(engine, EURUSD_QUOTE)
    engine.virtual_tick()  # the feed is picked, so its decoration is known
    assert (
        engine.place_direct_pending("EURUSD.FX", OrderType.BUY_LIMIT, 1.0, 1.08000, 1.07500, 0.0)
        is None
    )
    (order,) = engine.direct_orders()
    assert order.symbol == "EURUSD"
    engine.watch_direct("XAUUSD.FX")
    engine.virtual_tick()
    watches = [c for c in engine._workers[SLAVE].cmd_q.sent if isinstance(c, WatchCommand)]
    assert watches and watches[-1].symbols == ("EURUSD", "XAUUSD")


def test_an_explicit_feed_mapping_is_reversed_at_the_ticket(engine: Engine, cfg: AppConfig) -> None:
    """The feed maps clean XAUUSD to its own GOLD; GOLD typed on the ticket is XAUUSD."""
    cfg.terminals[SLAVE].symbol_map = {"XAUUSD": "GOLD"}
    feed(engine, Quote(symbol="XAUUSD", bid=2400.0, ask=2400.5))
    engine.virtual_tick()
    quote = engine.direct_quote("GOLD")
    assert quote is not None and quote.bid == 2400.0


# --- a decorated feed the person never configured: its catalog says what it decorates with ----

PSUFFIXED = ("EURUSDp", "GBPUSDp", "USDJPYp", "XAUUSDp", "US30")
"""A BlackBull-shaped catalog: everything takes p, indices go bare, and p is not on
base_name's common list, so only the catalog's own reading can take it off."""


def test_the_feeds_decoration_is_read_off_its_own_catalog(engine: Engine) -> None:
    feed(engine, EURUSD_QUOTE)
    engine._symbol_lists[SLAVE] = PSUFFIXED
    engine.virtual_tick()  # the feed is picked
    assert engine.feed_clean_names() == ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "US30")


def test_an_unconfigured_suffix_never_reaches_the_slaves(engine: Engine) -> None:
    """The reported bug: with the feed's p unconfigured, EURUSDp went out as the master
    symbol and every other slave refused it as a name it does not list."""
    feed(engine, EURUSD_QUOTE)
    engine._symbol_lists[SLAVE] = PSUFFIXED
    engine.virtual_tick()  # baseline, and the feed is picked
    assert engine.place_direct_market("EURUSDp", PositionType.BUY, 1.0, 1.08000, 0.0) is None
    (position,) = engine.direct_positions()
    assert position.symbol == "EURUSD"
    engine.virtual_tick()
    opened = [r.action for r in engine.recent_actions() if r.action.kind is ActionKind.OPEN]
    assert opened and opened[-1].master_symbol == "EURUSD"


def test_the_feeds_own_watch_carries_the_inferred_suffix(engine: Engine) -> None:
    """Stripping alone is not enough: the feed must find its own p-name again to quote the
    clean symbol, so the watch goes out with the inferred decoration."""
    feed(engine, EURUSD_QUOTE)
    engine._symbol_lists[SLAVE] = PSUFFIXED
    engine.virtual_tick()
    engine.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 0.0)
    engine.virtual_tick()
    watches = [c for c in engine._workers[SLAVE].cmd_q.sent if isinstance(c, WatchCommand)]
    assert watches and watches[-1].symbol_suffix.upper() == "P"


def test_a_configured_decoration_outranks_the_catalogs_reading(
    engine: Engine, cfg: AppConfig
) -> None:
    """p dominates this catalog, but .r is configured and genuinely carried by a name:
    the person's word wins over the reading."""
    cfg.terminals[SLAVE].symbol_suffix = ".r"
    feed(engine, EURUSD_QUOTE)
    engine._symbol_lists[SLAVE] = (*PSUFFIXED, "AUDUSD.r")
    engine.virtual_tick()
    with engine._lock:
        assert engine._decor_of(SLAVE) == ("", ".r")


def test_a_suffix_typed_into_the_prefix_field_is_honored_as_the_suffix(
    engine: Engine, cfg: AppConfig
) -> None:
    """The live 50_ks failure: SignaturePrime's .fx entered in the prefix field, so taken
    literally it stripped nothing and GBPCAD.FX went to every slave. The value is placed on
    the side the broker's own names carry it — for stripping and for resolving alike."""
    cfg.terminals[SLAVE].symbol_prefix = ".fx"
    feed(engine, EURUSD_QUOTE)
    engine._symbol_lists[SLAVE] = ("EURUSD.FX", "GBPUSD.FX", "USDJPY.FX", "GBPCAD.FX")
    engine.virtual_tick()
    assert engine.feed_clean_names() == ("EURUSD", "GBPUSD", "USDJPY", "GBPCAD")
    assert engine.place_direct_market("EURUSD.FX", PositionType.BUY, 1.0, 1.08000, 0.0) is None
    (position,) = engine.direct_positions()
    assert position.symbol == "EURUSD"
    engine.virtual_tick()
    opened = [r.action for r in engine.recent_actions() if r.action.kind is ActionKind.OPEN]
    assert opened and opened[-1].master_symbol == "EURUSD"
    engine.watch_direct("GBPUSD")
    warms = [c for c in engine._workers[SLAVE].cmd_q.sent if isinstance(c, WarmCommand)]
    assert warms and (warms[-1].symbol_prefix, warms[-1].symbol_suffix) == ("", ".fx")


def test_a_decoration_no_name_carries_gives_way_to_the_catalogs_reading(
    engine: Engine, cfg: AppConfig
) -> None:
    cfg.terminals[SLAVE].symbol_suffix = ".q"
    feed(engine, EURUSD_QUOTE)
    engine._symbol_lists[SLAVE] = PSUFFIXED
    engine.virtual_tick()
    assert engine.feed_clean_names() == ("EURUSD", "GBPUSD", "USDJPY", "XAUUSD", "US30")


def test_a_broker_listing_both_spellings_is_not_guessed_between(engine: Engine) -> None:
    """Bare and decorated side by side split the catalog's own vote, so nothing is inferred:
    the bare names already match exactly, and which p-name is which product is not ours to
    guess. The decorated spellings stay listed as themselves."""
    feed(engine, EURUSD_QUOTE)
    engine._symbol_lists[SLAVE] = (
        "EURUSD",
        "EURUSDp",
        "GBPUSD",
        "GBPUSDp",
        "USDJPY",
        "USDJPYp",
    )
    engine.virtual_tick()
    names = engine.feed_clean_names()
    assert "EURUSD" in names and "EURUSDP" in names


def test_a_known_index_name_is_never_read_as_decorated(engine: Engine) -> None:
    """USTEC ends in base_name's common c, but the catalog lists it whole: it must survive
    the cleaning as itself, not as USTE."""
    feed(engine, EURUSD_QUOTE)
    engine._symbol_lists[SLAVE] = ("USTEC", "EURUSD")
    engine.virtual_tick()
    assert engine.feed_clean_names() == ("USTEC", "EURUSD")


def test_a_parked_slave_is_never_the_feed(engine: Engine, cfg: AppConfig) -> None:
    feed(engine, EURUSD_QUOTE)
    cfg.terminals[SLAVE].hidden = True
    engine.virtual_tick()
    assert engine.direct_feed() is None
