"""Flat by the close: copies closed before the day's end or the weekend, on the broker's clock.

The deadline arithmetic is pinned first -- it is the whole rule -- then what the verdict
carries, then the engine honouring the resting-copies choice when it flattens.
"""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from test_breakeven import BUY, EURUSD_VALUE, TID_MASTER, TID_SLAVE, _Worker, master_pos
from test_close_guard import _slave_pnl
from test_guards import KEY, snap

from mt5copier.config import AppConfig, Role, TerminalConfig
from mt5copier.engine import Engine
from mt5copier.guards import AccountGuards, GuardBook, GuardRule, GuardsDoc, Verdict
from mt5copier.guards.account import AccountView
from mt5copier.guards.book import CloseAct
from mt5copier.guards.params import resolve
from mt5copier.guards.rules.session_close import SessionClose, next_deadline
from mt5copier.protocol import COPIER_MAGIC, OrderType, PendingOrder, Snapshot, WorkerState
from mt5copier.shared_db import SharedDb
from mt5copier.store import Copy, CopyKind, MappingStore

OFFSET = 2 * 3600.0
"""A UTC+2 broker, the common case."""


def utc(y: int, mo: int, d: int, h: int, mi: int) -> float:
    return datetime(y, mo, d, h, mi, tzinfo=UTC).timestamp()


WED_2350 = utc(2026, 12, 9, 21, 50)
"""Wednesday 23:50 on the server's wall (21:50 UTC)."""


# --- the deadline arithmetic ----------------------------------------------------------------------


def test_the_day_scope_finds_the_coming_server_midnight() -> None:
    assert next_deadline(WED_2350, OFFSET, "00:00", "day") == WED_2350 + 10 * 60


def test_a_day_deadline_already_past_rolls_to_tomorrow() -> None:
    # 21:00 was 2h50m ago on the server, so the next one is tomorrow's.
    assert next_deadline(WED_2350, OFFSET, "21:00", "day") == WED_2350 + (21 * 3600 + 10 * 60)


def test_the_week_scope_at_midnight_ends_friday() -> None:
    # Wednesday 23:50 to Saturday 00:00 server time: two days and ten minutes.
    assert next_deadline(WED_2350, OFFSET, "00:00", "week") == WED_2350 + 2 * 86400 + 600


def test_a_week_deadline_before_midnight_lands_on_friday_itself() -> None:
    assert next_deadline(WED_2350, OFFSET, "21:00", "week") == WED_2350 + 45 * 3600 + 600


def test_on_saturday_the_week_deadline_is_next_weeks() -> None:
    sat_10 = utc(2026, 12, 12, 8, 0)  # Saturday 10:00 server
    assert next_deadline(sat_10, OFFSET, "00:00", "week") == sat_10 + 6 * 86400 + 14 * 3600


# --- the rule's measure ---------------------------------------------------------------------------


def _view(now: float, offset: float | None) -> AccountView:
    return AccountView(
        now=now,
        balance=100_000.0,
        equity=100_000.0,
        margin_free=90_000.0,
        margin=None,
        currency="USD",
        positions=(),
        live={},
        deals=(),
        deals_since=None,
        initial_balance=100_000.0,
        server_offset_s=offset,
    )


class _Memory:
    def day_start_equity(self, rule_id: str, day: str) -> float | None:
        return None

    def opens_today(self, day: str) -> tuple[int, int]:
        return (0, 0)


def _measure(now: float, offset: float | None, **given: Any):
    params, problems = resolve(SessionClose.params, given)
    assert problems == []
    return SessionClose().measure(_view(now, offset), params, "sc", _Memory())


def test_without_a_tick_the_clock_is_unknown_and_nothing_happens() -> None:
    found = _measure(WED_2350, None)
    assert found.unknown is not None and "clock" in found.unknown


def test_outside_the_window_it_says_when_it_will_act() -> None:
    found = _measure(WED_2350, OFFSET)
    assert found.level is not None and found.level.value == "ok"
    assert found.detail == "closes copies at 23:55 server time"


def test_inside_the_window_it_acts_and_names_the_deadline() -> None:
    found = _measure(utc(2026, 12, 9, 21, 58), OFFSET)
    assert found.level is not None and found.level.value == "near"
    assert found.detail == "flat by Thu 00:00 server time"


def test_the_sentence_reads_as_set() -> None:
    params, _ = resolve(SessionClose.params, {})
    assert SessionClose().sentence(params, "USD") == (
        "Hold nothing past every day at midnight, server time: 5 min before it, "
        "every copy is closed and resting copies cancelled."
    )
    params, _ = resolve(SessionClose.params, {"scope": "week", "pendings": "keep"})
    assert SessionClose().sentence(params, "USD") == (
        "Hold nothing past the weekend, from Friday midnight, server time: "
        "5 min before it, every copy is closed."
    )


# --- the verdict ----------------------------------------------------------------------------------


def _book(tmp: Path, **given: Any) -> GuardBook:
    rule = GuardRule(id="sc", type="session_close", params=given)
    doc = GuardsDoc(accounts={KEY: AccountGuards(initial_balance=100_000.0, rules=(rule,))})
    return GuardBook(doc, SharedDb(tmp / "state.db"))


def _snap() -> Snapshot:
    return replace(snap(), server_offset_s=int(OFFSET))


def test_in_the_window_the_verdict_flattens_and_holds_new_trades(tmp_path: Path) -> None:
    v = _book(tmp_path).verdict(KEY, _snap(), utc(2026, 12, 9, 21, 58))
    (act,) = v.close_acts
    assert (act.rule_id, act.title, act.mode) == ("sc", "Flat by the close", "flatten")
    assert act.why == "flat by Thu 00:00 server time"
    assert act.pendings is True
    assert v.held_back == ("Flat by the close",)


def test_resting_copies_may_be_left_and_warn_only_warns(tmp_path: Path) -> None:
    when = utc(2026, 12, 9, 21, 58)
    (act,) = _book(tmp_path, pendings="keep").verdict(KEY, _snap(), when).close_acts
    assert act.pendings is False
    warned = _book(tmp_path, on_breach="warn").verdict(KEY, _snap(), when)
    assert warned.close_acts == () and warned.warnings


def test_outside_the_window_it_lets_go(tmp_path: Path) -> None:
    v = _book(tmp_path).verdict(KEY, _snap(), WED_2350)
    assert v.close_acts == () and v.held_back == ()


# --- the engine honouring the resting-copies choice -----------------------------------------------


@pytest.fixture
def mixed(tmp_path: Path) -> Engine:
    """A live engine believing in one open copy (#11 on 900) and one resting copy (#13 on 901)."""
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
                terminal_id=TID_SLAVE, label="Slave", exe_path=exe, role=Role.SLAVE
            ),
        },
    )
    with MappingStore(tmp_path / "mapping.db") as store:
        for master_ticket, slave_ticket, kind in (
            (11, 900, CopyKind.POSITION),
            (13, 901, CopyKind.ORDER),
        ):
            store.record(
                Copy(
                    terminal_id=TID_SLAVE,
                    master_ticket=master_ticket,
                    kind=kind,
                    slave_symbol="EURUSD",
                    direction=BUY,
                    master_volume=1.0,
                    slave_ticket=slave_ticket,
                    slave_volume=0.5,
                    synced_sl=1.08000,
                    point=0.00001,
                    digits=5,
                    risk_distance=0.005,
                    price_value=EURUSD_VALUE,
                )
            )
    eng = Engine(cfg, state_path=tmp_path / "dryrun.db", mapping_path=tmp_path / "mapping.db")
    eng._workers[TID_SLAVE] = _Worker()  # type: ignore[assignment]
    return eng


def _act(eng: Engine, pendings: bool) -> None:
    eng._verdicts[TID_SLAVE] = Verdict(
        close_acts=(
            CloseAct("sc", "Flat by the close", "flatten", "flat by 00:00 server time", pendings),
        )
    )


def _go(eng: Engine) -> None:
    eng._reconcile(
        Snapshot(
            terminal_id=TID_MASTER,
            state=WorkerState.CONNECTED,
            open_positions=(master_pos(11),),
            pending_orders=(),
        )
    )


def _resting(eng: Engine) -> None:
    """The slave's snapshot shows the resting copy, so the ledger keeps believing in it."""
    _slave_pnl(eng, {900: -10.0})
    snap = eng._snapshots[TID_SLAVE]
    eng._snapshots[TID_SLAVE] = replace(
        snap,
        pending_orders=(
            PendingOrder(
                ticket=901,
                symbol="EURUSD",
                type=OrderType.BUY_LIMIT,
                volume=0.5,
                price_open=1.07000,
                sl=1.06500,
                magic=COPIER_MAGIC,
            ),
        ),
    )
    eng._received_at[TID_SLAVE] = time.monotonic()


def test_flatten_flags_open_and_resting_copies_alike(mixed: Engine) -> None:
    _resting(mixed)
    _act(mixed, pendings=True)
    _go(mixed)
    assert all(c.guard_close for c in mixed._ledger.believed(TID_SLAVE))
    orders = mixed._ledger.believed_orders(TID_SLAVE)
    assert orders and all(o.guard_close for o in orders)


def test_flatten_leaves_resting_copies_when_told_to(mixed: Engine) -> None:
    _resting(mixed)
    _act(mixed, pendings=False)
    _go(mixed)
    assert all(c.guard_close for c in mixed._ledger.believed(TID_SLAVE))
    orders = mixed._ledger.believed_orders(TID_SLAVE)
    assert orders and not any(o.guard_close for o in orders)
