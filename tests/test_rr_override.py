"""The per-slave R:R override: the pure target maths, the setting, and the engine wiring.

What the executors do with the command is pinned in test_executor.py (and the cTrader mirror
shares the arithmetic); what the diff passes along is in test_reconcile.py. Here: the shared
geometry helper, the settings form round trip, and that a dispatch for a real master carries
the override and the copy's resting target onto the wire.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from test_breakeven import BUY, EURUSD_VALUE, TID_MASTER, TID_SLAVE, _Worker
from test_close_guard import _slave_pnl

from mt5copier.breakeven import override_target
from mt5copier.config import AppConfig, Role, TerminalConfig
from mt5copier.engine import Engine
from mt5copier.protocol import (
    ActionKind,
    OrderCommand,
    Position,
    PositionType,
    Snapshot,
    WorkerState,
)
from mt5copier.settings_edit import apply_edits
from mt5copier.store import Copy, CopyKind, MappingStore

# --- the geometry ---------------------------------------------------------------------------------


def test_the_override_is_pure_price_geometry() -> None:
    buy, sell = PositionType.BUY, PositionType.SELL
    assert override_target(1.085, 1.08, 1.095, 1.0, buy, 5) == pytest.approx(1.09)
    assert override_target(1.085, 1.09, 1.079, 2.0, sell, 5) == pytest.approx(1.075)


def test_a_trade_with_no_readable_r_is_left_alone() -> None:
    buy = PositionType.BUY
    assert override_target(1.085, 0.0, 1.095, 1.0, buy, 5) is None, "no stop, no R"
    assert override_target(1.085, 1.08, 0.0, 1.0, buy, 5) is None, "open-ended stays open-ended"
    assert override_target(1.085, 1.085, 1.095, 1.0, buy, 5) is None, "a zero distance"
    assert override_target(1.085, 1.08, 1.095, 0.0, buy, 5) is None, "no override set"


# --- the setting ----------------------------------------------------------------------------------


def _slave_cfg(**kw: object) -> TerminalConfig:
    return TerminalConfig(terminal_id="t-s", label="Slave", role=Role.SLAVE, **kw)  # type: ignore[arg-type]


def test_the_setting_parses_blanks_and_checks_its_range() -> None:
    set_on = apply_edits(_slave_cfg(), {"rr_override": "1.5"})
    assert set_on.config is not None and set_on.config.rr_override == 1.5
    blanked = apply_edits(_slave_cfg(rr_override=1.5), {"rr_override": ""})
    assert blanked.config is not None and blanked.config.rr_override is None
    zero = apply_edits(_slave_cfg(), {"rr_override": "0"})
    assert zero.config is None and "rr_override" in zero.errors


# --- the engine: a real master's target move, on an overridden copy -------------------------------


@pytest.fixture
def riding(tmp_path: Path) -> Engine:
    """A live engine believing in one overridden copy: master #11 on slave 900, the copy's
    own target 1.09000 resting while the master's synced level is 1.09500."""
    exe = tmp_path / "terminal64.exe"
    exe.write_bytes(b"MZ")
    cfg = AppConfig(
        copying_enabled=True,
        dry_run=False,
        terminals={
            TID_MASTER: TerminalConfig(
                terminal_id=TID_MASTER, label="Master", exe_path=exe, role=Role.MASTER
            ),
            TID_SLAVE: TerminalConfig(
                terminal_id=TID_SLAVE,
                label="Slave",
                exe_path=exe,
                role=Role.SLAVE,
                rr_override=1.0,
            ),
        },
    )
    with MappingStore(tmp_path / "mapping.db") as store:
        store.record(
            Copy(
                terminal_id=TID_SLAVE,
                master_ticket=11,
                kind=CopyKind.POSITION,
                slave_symbol="EURUSD",
                direction=BUY,
                master_volume=1.0,
                slave_ticket=900,
                slave_volume=0.5,
                entry=1.08500,
                synced_sl=1.08000,
                synced_tp=1.09500,
                padded_tp=1.09000,
                master_managed=True,
                point=0.00001,
                digits=5,
                risk_distance=0.005,
                price_value=EURUSD_VALUE,
            )
        )
    eng = Engine(cfg, state_path=tmp_path / "dryrun.db", mapping_path=tmp_path / "mapping.db")
    eng._workers[TID_SLAVE] = _Worker()  # type: ignore[assignment]
    return eng


def _master_snap(tp: float) -> Snapshot:
    return Snapshot(
        terminal_id=TID_MASTER,
        state=WorkerState.CONNECTED,
        open_positions=(
            Position(
                ticket=11,
                symbol="EURUSD",
                type=BUY,
                volume=1.0,
                price_open=1.08500,
                sl=1.08000,
                tp=tp,
                time=1_700_000_000,
            ),
        ),
        pending_orders=(),
    )


def test_a_master_target_move_rides_out_with_the_copys_own_target(riding: Engine) -> None:
    _slave_pnl(riding, {900: 10.0})
    riding._received_at[TID_SLAVE] = time.monotonic()
    riding._reconcile(_master_snap(1.09900))
    q = riding._workers[TID_SLAVE].cmd_q  # type: ignore[union-attr]
    (sent,) = [c for c in q.sent if isinstance(c, OrderCommand)]  # type: ignore[attr-defined]
    assert sent.op is ActionKind.MODIFY_SLTP
    assert sent.tp == pytest.approx(1.09900), "belief will sync to the master's level"
    assert sent.padded_tp == pytest.approx(1.09000), "the worker re-sends the copy's own"
    assert sent.rr_override == pytest.approx(1.0)
