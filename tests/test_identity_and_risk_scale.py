"""A terminal's own order identity (magic number, comment) and the direct ticket's risk scale.

Identity: the magic and comment stamped on a slave's orders are its own when set, the
copier's otherwise, and a magic change never turns open copies into someone else's trades.

Risk scale: the ticket multiplies every slave's own risk budget for that trade alone -- half
of a $500 account's is $250, half of a 1% one's is 0.5% -- and the scale rides the ticket
through a pending's fill and a restart.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fake_workers import FakeWorker
from pydantic import ValidationError
from test_reconcile import pos, slave

from mt5copier.config import AppConfig, AppMode, Role, SizingMode, TerminalConfig
from mt5copier.engine import Engine
from mt5copier.guards.book import Cap, Verdict
from mt5copier.protocol import (
    COPIER_MAGIC,
    ActionKind,
    OrderCommand,
    OrderType,
    PositionType,
    Quote,
    Snapshot,
    WorkerState,
)
from mt5copier.reconcile import GuardGate, SkipReason, reconcile_slave
from mt5copier.settings_edit import apply_edits
from mt5copier.shared_db import SharedDb
from mt5copier.store import MappingStore, find_orphans
from mt5copier.virtual import VirtualBook

SLAVE = "B" * 32
CASH = "C" * 32
QUOTE = (1.08500, 1.08520)


def _cfg(**kw: object) -> TerminalConfig:
    return TerminalConfig(terminal_id=SLAVE, **kw)  # type: ignore[arg-type]


# --- identity: the model ---------------------------------------------------------------------


def test_unset_identity_is_the_copiers_own() -> None:
    cfg = _cfg()
    assert cfg.magic == COPIER_MAGIC
    assert cfg.comment_for(42) == "c42"
    assert cfg.our_magics == {COPIER_MAGIC}


def test_a_terminals_own_magic_and_comment_template() -> None:
    cfg = _cfg(order_magic=123456, order_comment="FTMO {ticket}")
    assert cfg.magic == 123456
    assert cfg.comment_for(42) == "FTMO 42"
    assert cfg.our_magics == {COPIER_MAGIC, 123456}


def test_a_comment_without_the_placeholder_is_sent_as_written() -> None:
    assert _cfg(order_comment="my copier").comment_for(42) == "my copier"


def test_an_expanded_comment_is_cut_where_mt5_cuts_it() -> None:
    cfg = _cfg(order_comment="x" * 22 + "{ticket}")
    assert cfg.comment_for(123456789012) == "x" * 22 + "123456789"


@pytest.mark.parametrize("bad", ["a {name}", "a }", "tab\there", "naïve"])
def test_a_comment_with_a_stray_brace_or_odd_character_is_refused(bad: str) -> None:
    with pytest.raises(ValidationError):
        _cfg(order_comment=bad)


@pytest.mark.parametrize("bad", [0, -5, 2**63])
def test_a_magic_out_of_range_is_refused(bad: int) -> None:
    with pytest.raises(ValidationError):
        _cfg(order_magic=bad)


# --- identity: the settings form ---------------------------------------------------------------


def test_the_form_sets_and_clears_the_magic() -> None:
    set_ = apply_edits(_cfg(), {"order_magic": "777"})
    assert set_.config is not None and set_.config.order_magic == 777
    cleared = apply_edits(set_.config, {"order_magic": ""})
    assert cleared.config is not None and cleared.config.order_magic is None
    bad = apply_edits(_cfg(), {"order_magic": "1.5"})
    assert bad.config is None and "order_magic" in bad.errors


def test_the_form_takes_a_comment_with_spaces() -> None:
    out = apply_edits(_cfg(), {"order_comment": "  desk A {ticket} "})
    assert out.config is not None and out.config.order_comment == "desk A {ticket}"


def test_a_changed_magic_stays_recognised_as_ours() -> None:
    first = apply_edits(_cfg(), {"order_magic": "111"}).config
    assert first is not None
    assert first.retired_magics == [], "the copier's own is always ours; nothing to keep"
    second = apply_edits(first, {"order_magic": "222"}).config
    assert second is not None
    assert second.retired_magics == [111]
    assert second.our_magics == {COPIER_MAGIC, 111, 222}
    back = apply_edits(second, {"order_magic": ""}).config
    assert back is not None
    assert back.retired_magics == [111, 222]
    again = apply_edits(back, {"order_magic": "111"}).config
    assert again is not None and again.retired_magics == [111, 222], "kept once"


def test_orphans_are_read_against_every_magic_of_ours(tmp_path: Path) -> None:
    store = MappingStore()
    live = [(1, "EURUSD", 1.0, COPIER_MAGIC), (2, "EURUSD", 1.0, 111), (3, "EURUSD", 1.0, 999)]
    found = find_orphans(store, SLAVE, live, {COPIER_MAGIC, 111})
    assert [o.slave_ticket for o in found] == [1, 2]


# --- risk scale: the book ----------------------------------------------------------------------


def test_the_book_keeps_a_tickets_scale_through_the_fill_and_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "book.json"
    book = VirtualBook(path)
    assert (
        book.place_pending(
            "EURUSD",
            OrderType.BUY_LIMIT,
            1.0,
            1.08000,
            1.07500,
            1.09000,
            QUOTE,
            now=1.0,
            risk_scale=0.5,
        )
        is None
    )
    assert (
        book.open_market("GBPUSD", PositionType.BUY, 1.0, 1.2, 0.0, (1.25, 1.2501), now=1.0) is None
    )
    assert book.risk_scale(1) == 0.5
    assert book.risk_scale(2) == 1.0
    book.tick({"EURUSD": (1.07980, 1.08000)}, now=2.0)
    assert book.positions()[0].ticket == 1
    assert VirtualBook(path).risk_scale(1) == 0.5, "the fill and a restart both keep it"
    assert VirtualBook(path).risk_scales() == {1: 0.5}


def test_a_closed_trade_takes_its_scale_with_it(tmp_path: Path) -> None:
    path = tmp_path / "book.json"
    book = VirtualBook(path)
    book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, 0.0, QUOTE, now=1.0, risk_scale=2.0)
    assert book.close_position(1) is None
    assert book.risk_scales() == {}
    assert "1" not in VirtualBook(path)._risk_scale


@pytest.mark.parametrize("bad", [0.0, -1.0, 3.01, float("nan"), float("inf")])
def test_the_book_refuses_a_scale_out_of_range(tmp_path: Path, bad: float) -> None:
    book = VirtualBook(tmp_path / "book.json")
    why = book.open_market(
        "EURUSD", PositionType.BUY, 1.0, 1.08, 0.0, QUOTE, now=1.0, risk_scale=bad
    )
    assert why is not None and "risk scale" in why
    assert book.positions() == ()


# --- risk scale and identity: what the engine sends ---------------------------------------------


@pytest.fixture
def live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Engine:
    """Direct trading, not dry-run: two slaves, one at 1% of a 10k balance, one at $500 cash,
    the first stamping its own magic and comment."""
    exe = tmp_path / "terminal64.exe"
    exe.write_bytes(b"MZ")
    cfg = AppConfig(
        mode=AppMode.TRADING,
        copying_enabled=True,
        dry_run=False,
        terminals={
            SLAVE: TerminalConfig(
                terminal_id=SLAVE,
                label="Pct",
                exe_path=exe,
                role=Role.SLAVE,
                risk_percent=1.0,
                order_magic=4242,
                order_comment="desk {ticket}",
            ),
            CASH: TerminalConfig(
                terminal_id=CASH,
                label="Cash",
                exe_path=exe,
                role=Role.SLAVE,
                sizing_mode=SizingMode.FIXED_CASH_RISK,
                risk_cash=500.0,
                copy_pending=True,
            ),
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
    for tid in (SLAVE, CASH):
        eng._snapshots[tid] = Snapshot(
            terminal_id=tid,
            state=WorkerState.CONNECTED,
            seq=1,
            balance=10_000.0,
            open_positions=(),
            live_positions=(),
            pending_orders=(),
            quotes=(Quote(symbol="EURUSD", bid=QUOTE[0], ask=QUOTE[1]),),
        )
        eng._received_at[tid] = time.monotonic()
    eng.virtual_tick()  # baseline
    return eng


def _opens(engine: Engine, tid: str) -> list[OrderCommand]:
    q = engine._workers[tid].cmd_q  # type: ignore[union-attr]
    return [
        c
        for c in q.sent  # type: ignore[attr-defined]
        if isinstance(c, OrderCommand) and c.op in (ActionKind.OPEN, ActionKind.PLACE)
    ]


def test_the_ticket_scales_every_slaves_own_risk(live: Engine) -> None:
    why = live.place_direct_market(
        "EURUSD", PositionType.BUY, 1.0, 1.08000, 1.09500, risk_scale=0.5
    )
    assert why is None
    live.virtual_tick()
    (pct,) = _opens(live, SLAVE)
    (cash,) = _opens(live, CASH)
    assert pct.risk_amount == pytest.approx(50.0), "half of 1% of 10k"
    assert cash.risk_amount == pytest.approx(250.0), "half of $500"


def test_an_unscaled_ticket_risks_the_normal_amount(live: Engine) -> None:
    live.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 1.09500)
    live.virtual_tick()
    (pct,) = _opens(live, SLAVE)
    (cash,) = _opens(live, CASH)
    assert pct.risk_amount == pytest.approx(100.0)
    assert cash.risk_amount == pytest.approx(500.0)


def test_a_scaled_pending_sizes_at_the_scale(live: Engine) -> None:
    live.place_direct_pending(
        "EURUSD", OrderType.BUY_LIMIT, 1.0, 1.08000, 1.07500, 1.09000, risk_scale=0.25
    )
    live.virtual_tick()
    (cash,) = _opens(live, CASH)
    assert cash.op is ActionKind.PLACE
    assert cash.risk_amount == pytest.approx(125.0)


def test_each_slave_stamps_its_own_identity(live: Engine) -> None:
    live.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 1.09500)
    live.virtual_tick()
    (own,) = _opens(live, SLAVE)
    (plain,) = _opens(live, CASH)
    assert (own.magic, own.comment) == (4242, "desk 1")
    assert (plain.magic, plain.comment) == (COPIER_MAGIC, "c1")


# --- risk scale against a guard's decline cap ---------------------------------------------------


def _skip(gate: GuardGate, ticket: int = 7) -> SkipReason | None:
    (action,) = reconcile_slave([pos(ticket=ticket)], [], slave(), gate=gate)
    return action.skip_reason


def test_the_cap_is_judged_at_each_trades_own_scale() -> None:
    """A $500 budget under a $300 decline cap: room 0.6. A ticket at x0.5 fits, x1 and x0.75
    do not, and the unscaled flag no longer decides once the room is known."""
    gate = GuardGate(over_risk=True, risk_room=0.6, risk_scales={7: 0.5, 8: 0.75})
    assert _skip(gate, 7) is None
    assert _skip(gate, 8) is SkipReason.GUARD_RISK
    assert _skip(gate, 9) is SkipReason.GUARD_RISK, "unscaled is x1"


def test_a_scale_above_one_can_push_a_fitting_budget_over() -> None:
    gate = GuardGate(over_risk=False, risk_room=1.5, risk_scales={7: 2.0})
    assert _skip(gate, 7) is SkipReason.GUARD_RISK
    assert _skip(gate, 8) is None


def test_without_a_room_the_slave_wide_flag_still_rules() -> None:
    assert _skip(GuardGate(over_risk=True)) is SkipReason.GUARD_RISK
    assert _skip(GuardGate(over_risk=False)) is None


def _decline_at(engine: Engine, tid: str, amount: float) -> None:
    engine._verdicts[tid] = Verdict(max_risk=Cap(amount, "decline", "Risk cap"))


def test_a_scaled_ticket_reaches_a_slave_whose_full_budget_breaks_the_cap(live: Engine) -> None:
    _decline_at(live, CASH, 300.0)
    live.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 1.09500, risk_scale=0.5)
    live.virtual_tick()
    (cash,) = _opens(live, CASH)
    assert cash.risk_amount == pytest.approx(250.0)


def test_an_unscaled_ticket_is_still_declined_by_the_cap(live: Engine) -> None:
    _decline_at(live, CASH, 300.0)
    live.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 1.09500)
    live.virtual_tick()
    assert _opens(live, CASH) == []
    assert len(_opens(live, SLAVE)) == 1, "the 1% slave's $100 is under no cap"


def test_a_scale_that_still_breaks_the_cap_is_declined(live: Engine) -> None:
    _decline_at(live, CASH, 300.0)
    live.place_direct_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 1.09500, risk_scale=0.75)
    live.virtual_tick()
    assert _opens(live, CASH) == []
