"""The virtual master's book: the master side of a profile that trades directly.

Everything here is pure against a temp file -- no engine, no feed, just the book and a
handful of quotes. The one rule that matters above all others is MT5's own: a pending that
fills becomes a position carrying the order's ticket, because that identity is how the
reconciler tells a fill from a cancellation.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mt5copier.protocol import OrderType, PositionType
from mt5copier.virtual import VirtualBook

EURUSD = ("EURUSD", (1.08500, 1.08520))
NOW = 1_700_000_000.0


@pytest.fixture
def book(tmp_path: Path) -> VirtualBook:
    return VirtualBook(tmp_path / "virtual_master.json")


def quote() -> tuple[float, float]:
    return EURUSD[1]


# --- market orders ---------------------------------------------------------------------------


def test_buy_fills_at_the_ask(book: VirtualBook) -> None:
    assert book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, 1.09, quote(), now=NOW) is None
    (p,) = book.positions()
    assert p.price_open == 1.08520
    assert p.type is PositionType.BUY
    assert p.ticket == 1


def test_sell_fills_at_the_bid(book: VirtualBook) -> None:
    assert book.open_market("EURUSD", PositionType.SELL, 1.0, 1.09, 1.08, quote(), now=NOW) is None
    (p,) = book.positions()
    assert p.price_open == 1.08500


def test_market_order_needs_a_quote(book: VirtualBook) -> None:
    why = book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, 0.0, None, now=NOW)
    assert why is not None and "no price" in why
    assert not book.positions()


def test_stop_loss_is_required(book: VirtualBook) -> None:
    why = book.open_market("EURUSD", PositionType.BUY, 1.0, 0.0, 0.0, quote(), now=NOW)
    assert why is not None and "stop loss is required" in why


def test_stop_must_be_on_the_losing_side(book: VirtualBook) -> None:
    why = book.open_market("EURUSD", PositionType.BUY, 1.0, 1.09, 0.0, quote(), now=NOW)
    assert why is not None and "below" in why
    why = book.open_market("EURUSD", PositionType.SELL, 1.0, 1.08, 0.0, quote(), now=NOW)
    assert why is not None and "above" in why


def test_target_must_be_on_the_winning_side(book: VirtualBook) -> None:
    why = book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, 1.0810, quote(), now=NOW)
    assert why is not None and "target" in why


def test_lots_are_bounded(book: VirtualBook) -> None:
    assert book.open_market("EURUSD", PositionType.BUY, 0.004, 1.08, 0.0, quote(), now=NOW)
    assert book.open_market("EURUSD", PositionType.BUY, 1001.0, 1.08, 0.0, quote(), now=NOW)


def test_symbol_is_cleaned_and_upper_cased(book: VirtualBook) -> None:
    assert book.open_market(" eurusd ", PositionType.BUY, 1.0, 1.08, 0.0, quote(), now=NOW) is None
    assert book.positions()[0].symbol == "EURUSD"


# --- pending orders ---------------------------------------------------------------------------


def test_pending_rests_and_keeps_its_side_of_the_quote(book: VirtualBook) -> None:
    assert (
        book.place_pending(
            "EURUSD", OrderType.BUY_LIMIT, 1.0, 1.08000, 1.07500, 0.0, quote(), now=NOW
        )
        is None
    )
    (o,) = book.orders()
    assert o.ticket == 1 and o.type is OrderType.BUY_LIMIT


@pytest.mark.parametrize(
    ("otype", "entry", "hint"),
    [
        (OrderType.BUY_LIMIT, 1.09, "below the ask"),
        (OrderType.BUY_STOP, 1.08, "above the ask"),
        (OrderType.SELL_LIMIT, 1.08, "above the bid"),
        (OrderType.SELL_STOP, 1.09, "below the bid"),
    ],
)
def test_pending_on_the_wrong_side_is_refused(
    book: VirtualBook, otype: OrderType, entry: float, hint: str
) -> None:
    sl = entry - 0.005 if otype.direction is PositionType.BUY else entry + 0.005
    why = book.place_pending("EURUSD", otype, 1.0, entry, sl, 0.0, quote(), now=NOW)
    assert why is not None and hint in why


def test_stop_limit_is_refused(book: VirtualBook) -> None:
    why = book.place_pending(
        "EURUSD", OrderType.BUY_STOP_LIMIT, 1.0, 1.09, 1.08, 0.0, quote(), now=NOW
    )
    assert why is not None and "limit or stop" in why


def test_pending_needs_a_quote_too(book: VirtualBook) -> None:
    why = book.place_pending("EURUSD", OrderType.BUY_LIMIT, 1.0, 1.08, 1.075, 0.0, None, now=NOW)
    assert why is not None and "no price" in why


# --- the market moving on the book ------------------------------------------------------------


def seed_buy_limit(book: VirtualBook) -> int:
    assert (
        book.place_pending(
            "EURUSD", OrderType.BUY_LIMIT, 0.5, 1.08000, 1.07500, 1.09000, quote(), now=NOW
        )
        is None
    )
    return book.orders()[0].ticket


def test_a_filled_pending_becomes_a_position_with_the_same_ticket(book: VirtualBook) -> None:
    """MT5's fill rule, reproduced on purpose: the reconciler reads a departed order ticket
    reappearing as a position as ORDER_FILLED, and anything else as a cancel."""
    ticket = seed_buy_limit(book)
    events = book.tick({"EURUSD": (1.07980, 1.08000)}, NOW + 60)
    assert any("filled at 1.08" in e for e in events)
    assert not book.orders()
    (p,) = book.positions()
    assert p.ticket == ticket
    assert p.price_open == 1.08000
    assert p.sl == 1.07500 and p.tp == 1.09000
    assert p.volume == 0.5


def test_a_pending_does_not_fill_until_the_price_crosses(book: VirtualBook) -> None:
    seed_buy_limit(book)
    assert book.tick({"EURUSD": (1.08480, 1.08500)}, NOW + 60) == []
    assert book.orders() and not book.positions()


def test_an_unquoted_symbol_is_left_alone(book: VirtualBook) -> None:
    seed_buy_limit(book)
    assert book.tick({}, NOW + 60) == []
    assert book.orders()


def test_an_expired_order_is_deleted(book: VirtualBook) -> None:
    assert (
        book.place_pending(
            "EURUSD",
            OrderType.BUY_LIMIT,
            1.0,
            1.08,
            1.075,
            0.0,
            quote(),
            expiration_utc=int(NOW + 300),
            now=NOW,
        )
        is None
    )
    assert book.tick({}, NOW + 299) == []
    events = book.tick({}, NOW + 300)
    assert any("expired" in e for e in events)
    assert not book.orders()


def test_a_long_closes_on_its_stop_at_the_bid(book: VirtualBook) -> None:
    book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 1.09000, quote(), now=NOW)
    events = book.tick({"EURUSD": (1.07990, 1.08010)}, NOW + 60)
    assert any("stop loss at 1.08" in e for e in events)
    assert not book.positions()


def test_a_long_closes_on_its_target(book: VirtualBook) -> None:
    book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08000, 1.09000, quote(), now=NOW)
    events = book.tick({"EURUSD": (1.09000, 1.09020)}, NOW + 60)
    assert any("target at 1.09" in e for e in events)
    assert not book.positions()


def test_a_short_closes_on_its_stop_at_the_ask(book: VirtualBook) -> None:
    book.open_market("EURUSD", PositionType.SELL, 1.0, 1.09000, 1.07000, quote(), now=NOW)
    events = book.tick({"EURUSD": (1.08980, 1.09000)}, NOW + 60)
    assert any("stop loss" in e for e in events)
    assert not book.positions()


def test_a_gap_past_both_levels_takes_the_stop(book: VirtualBook) -> None:
    """The conservative reading of a price that visited both levels unobserved."""
    book.open_market("EURUSD", PositionType.SELL, 1.0, 1.09000, 1.08000, quote(), now=NOW)
    events = book.tick({"EURUSD": (1.09500, 1.09520)}, NOW + 60)
    assert any("stop loss" in e for e in events)


# --- managing what is open ---------------------------------------------------------------------


def test_partial_close_reduces_the_volume(book: VirtualBook) -> None:
    book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, 0.0, quote(), now=NOW)
    assert book.partial_close(1, 50.0) is None
    assert book.positions()[0].volume == 0.5


def test_partial_close_refuses_a_dust_slice_or_remainder(book: VirtualBook) -> None:
    book.open_market("EURUSD", PositionType.BUY, 0.02, 1.08, 0.0, quote(), now=NOW)
    assert book.partial_close(1, 10.0) is not None  # 0.002 lots: too small a slice
    book2_why = book.partial_close(1, 99.0)
    assert book2_why is not None and "close the position instead" in book2_why


def test_modify_position_moves_the_levels(book: VirtualBook) -> None:
    book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, 0.0, quote(), now=NOW)
    assert book.modify_position(1, 1.0820, 1.0950) is None
    p = book.positions()[0]
    assert p.sl == 1.0820 and p.tp == 1.0950


def test_modify_position_keeps_the_stop_required(book: VirtualBook) -> None:
    book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, 0.0, quote(), now=NOW)
    why = book.modify_position(1, 0.0, 1.0950)
    assert why is not None and "stop loss is required" in why


def test_modify_position_allows_breakeven_and_locked_profit(book: VirtualBook) -> None:
    """A held position's stop may sit at or past its entry: breakeven and profit locking
    are trade management, not mistakes -- only an opening needs a losing-side stop."""
    book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, 0.0, quote(), now=NOW)
    fill = book.positions()[0].price_open
    assert book.modify_position(1, fill, 0.0) is None  # breakeven: stop at the entry
    assert book.modify_position(1, fill + 0.0020, 0.0) is None  # profit locked past it
    assert book.positions()[0].sl == fill + 0.0020


def test_modify_position_still_keeps_the_target_on_the_winning_side(book: VirtualBook) -> None:
    book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, 0.0, quote(), now=NOW)
    fill = book.positions()[0].price_open
    why = book.modify_position(1, 1.08, fill - 0.0010)
    assert why is not None and "must be above" in why


def test_modify_order_can_move_the_entry(book: VirtualBook) -> None:
    seed_buy_limit(book)
    assert book.modify_order(1, 1.07800, 1.07300, 1.08800, 0) is None
    o = book.orders()[0]
    assert o.price_open == 1.07800 and o.sl == 1.07300 and o.tp == 1.08800
    assert o.expiration_utc == 0


def test_close_and_cancel_remove_their_targets(book: VirtualBook) -> None:
    book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, 0.0, quote(), now=NOW)
    seed_ticket = book.positions()[0].ticket
    assert book.close_position(seed_ticket) is None
    assert book.close_position(seed_ticket) is not None  # already gone
    seed_buy_limit(book)
    order_ticket = book.orders()[0].ticket
    assert book.cancel_order(order_ticket) is None
    assert not book.orders()


# --- armed breakevens -------------------------------------------------------------------------


def seed_buy(book: VirtualBook, tp: float = 0.0) -> int:
    """A buy filled at the ask, 1.08520, stop 1.08."""
    assert book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, tp, quote(), now=NOW) is None
    return book.positions()[-1].ticket


def test_breakeven_arms_only_on_an_open_position(book: VirtualBook) -> None:
    why = book.set_breakeven_at(99, 1.08700)
    assert why is not None and "not an open position" in why


def test_breakeven_price_must_be_past_the_entry(book: VirtualBook) -> None:
    t = seed_buy(book)
    why = book.set_breakeven_at(t, 1.08400)  # below a buy's entry
    assert why is not None and "above the entry" in why
    assert book.set_breakeven_at(t, 1.08520) is not None  # exactly at it is as useless
    assert not book.breakevens()
    assert book.set_breakeven_at(t, -1.0) is not None
    assert book.set_breakeven_at(t, 1.08700) is None
    assert book.breakevens() == {t: 1.08700}


def test_breakeven_refused_once_the_stop_is_past_the_entry(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert book.modify_position(t, 1.08520, 0.0) is None  # already at breakeven by hand
    why = book.set_breakeven_at(t, 1.08700)
    assert why is not None and "already at or past" in why


def test_breakeven_now_moves_the_stop_to_the_entry(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert book.breakeven_now(t) is None
    assert book.positions()[0].sl == 1.08520  # the entry: the virtual fill pays nothing
    assert "be" in book.tags()[t]
    assert book.breakeven_now(t) is None, "already there is nothing to do, not an error"
    assert book.breakeven_now(99) is not None


def test_breakeven_now_spends_an_armed_trigger(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert book.set_breakeven_at(t, 1.08700) is None
    assert book.breakeven_now(t) is None
    assert not book.breakevens(), "now beat the trigger to it; firing later would be a no-op"


def test_breakeven_clears_with_zero(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert book.set_breakeven_at(t, 1.08700) is None
    assert book.set_breakeven_at(t, 0.0) is None
    assert not book.breakevens()
    assert book.set_breakeven_at(t, 0.0) is None  # clearing nothing is fine


def test_breakeven_fires_when_the_bid_touches_it(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert book.set_breakeven_at(t, 1.08700) is None
    assert book.tick({"EURUSD": (1.08600, 1.08620)}, NOW) == []  # short of the trigger
    events = book.tick({"EURUSD": (1.08700, 1.08720)}, NOW)
    assert any("breakeven" in e and "fired" in e for e in events)
    assert book.positions()[0].sl == 1.08520  # the entry
    assert not book.breakevens()


def test_breakeven_fires_for_a_sell_on_the_ask(book: VirtualBook) -> None:
    assert book.open_market("EURUSD", PositionType.SELL, 1.0, 1.09, 0.0, quote(), now=NOW) is None
    t = book.positions()[0].ticket  # filled at the bid, 1.08500
    why = book.set_breakeven_at(t, 1.08600)  # above a sell's entry
    assert why is not None and "below the entry" in why
    assert book.set_breakeven_at(t, 1.08300) is None
    assert book.tick({"EURUSD": (1.08280, 1.08300)}, NOW)
    assert book.positions()[0].sl == 1.08500


def test_breakeven_stays_put_when_the_stop_moved_past_entry_meanwhile(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert book.set_breakeven_at(t, 1.08700) is None
    assert book.modify_position(t, 1.08600, 0.0) is None  # profit locked in by hand
    events = book.tick({"EURUSD": (1.08700, 1.08720)}, NOW)
    assert any("stays" in e for e in events)
    assert book.positions()[0].sl == 1.08600  # never loosened back to the entry
    assert not book.breakevens()


def test_breakeven_fires_before_the_target_in_the_same_tick(book: VirtualBook) -> None:
    t = seed_buy(book, tp=1.08800)
    assert book.set_breakeven_at(t, 1.08700) is None
    events = book.tick({"EURUSD": (1.08800, 1.08820)}, NOW)
    assert any("breakeven" in e for e in events)
    assert any("target" in e for e in events)
    assert not book.positions() and not book.breakevens()


def test_a_closed_position_drops_its_armed_breakeven(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert book.set_breakeven_at(t, 1.08700) is None
    assert book.close_position(t) is None
    assert not book.breakevens()
    t2 = seed_buy(book)
    assert book.set_breakeven_at(t2, 1.08700) is None
    assert book.tick({"EURUSD": (1.07990, 1.08010)}, NOW)  # the stop at 1.08 is hit
    assert not book.breakevens()


def test_armed_breakevens_survive_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "virtual_master.json"
    book = VirtualBook(path)
    t = seed_buy(book)
    assert book.set_breakeven_at(t, 1.08700) is None
    reopened = VirtualBook(path)
    assert reopened.breakevens() == {t: 1.08700}


# --- R, and triggers worded in it --------------------------------------------------------------


def test_risk_distance_is_fixed_at_the_open(book: VirtualBook) -> None:
    t = seed_buy(book)  # fill 1.08520, stop 1.08
    assert book.risk_distance(t) == pytest.approx(0.0052)
    # Later stop moves never redefine it: a stop at breakeven leaves R where the open put it.
    assert book.modify_position(t, 1.08520, 0.0) is None
    assert book.risk_distance(t) == pytest.approx(0.0052)


def test_risk_distance_is_recorded_at_a_pendings_fill(book: VirtualBook) -> None:
    t = seed_buy_limit(book)  # entry 1.08, stop 1.075
    book.tick({"EURUSD": (1.07980, 1.08000)}, NOW + 60)
    assert book.risk_distance(t) == pytest.approx(0.005)


def test_r_price_prices_profit_in_multiples_of_r(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert book.r_price(t, 1.0) == pytest.approx(1.08520 + 0.0052)
    assert book.r_price(t, 2.0) == pytest.approx(1.08520 + 0.0104)


def test_r_price_for_a_sell_points_down(book: VirtualBook) -> None:
    assert book.open_market("EURUSD", PositionType.SELL, 1.0, 1.09, 0.0, quote(), now=NOW) is None
    t = book.positions()[-1].ticket  # fill 1.08500, stop 1.09
    assert book.r_price(t, 1.0) == pytest.approx(1.08500 - 0.0050)


def test_r_price_refuses_nonsense(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert isinstance(book.r_price(99, 1.0), str)
    assert isinstance(book.r_price(t, 0.0), str)
    assert isinstance(book.r_price(t, -1.0), str)


# --- armed partials ----------------------------------------------------------------------------


def test_partial_arms_only_on_an_open_position(book: VirtualBook) -> None:
    why = book.set_partial_at(99, 1.08700, 50.0)
    assert why is not None and "not an open position" in why


def test_partial_price_must_be_past_the_entry(book: VirtualBook) -> None:
    t = seed_buy(book)
    why = book.set_partial_at(t, 1.08400, 50.0)  # below a buy's entry
    assert why is not None and "above the entry" in why
    assert book.set_partial_at(t, -1.0, 50.0) is not None
    assert not book.partials_armed()
    assert book.set_partial_at(t, 1.08700, 50.0) is None
    assert book.partials_armed() == {t: (1.08700, 50.0)}


def test_partial_percent_is_checked_at_arm_time(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert book.set_partial_at(t, 1.08700, 0.0) is not None
    assert book.set_partial_at(t, 1.08700, 100.0) is not None
    why = book.set_partial_at(t, 1.08700, 99.9)  # the remainder would be dust
    assert why is not None and "close the position instead" in why
    assert not book.partials_armed()


def test_partial_clears_with_a_zero_price(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert book.set_partial_at(t, 1.08700, 50.0) is None
    assert book.set_partial_at(t, 0.0, 0.0) is None
    assert not book.partials_armed()
    assert book.set_partial_at(t, 0.0, 0.0) is None  # clearing nothing is fine


def test_arming_a_partial_again_replaces_it(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert book.set_partial_at(t, 1.08700, 50.0) is None
    assert book.set_partial_at(t, 1.08800, 25.0) is None
    assert book.partials_armed() == {t: (1.08800, 25.0)}


def test_armed_partial_fires_when_the_bid_touches_it(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert book.set_partial_at(t, 1.08700, 50.0) is None
    assert book.tick({"EURUSD": (1.08690, 1.08710)}, NOW + 60) == []
    events = book.tick({"EURUSD": (1.08700, 1.08720)}, NOW + 120)
    assert any("armed partial fired" in e for e in events)
    assert book.positions()[0].volume == 0.5
    assert not book.partials_armed()  # spent
    assert "partial" in book.tags()[t]


def test_armed_partial_fires_before_the_target_in_the_same_tick(book: VirtualBook) -> None:
    t = seed_buy(book, tp=1.09000)
    assert book.set_partial_at(t, 1.08700, 50.0) is None
    events = book.tick({"EURUSD": (1.09000, 1.09020)}, NOW + 60)
    assert any("armed partial fired" in e for e in events)
    assert any("target" in e for e in events)
    assert not book.positions()


def test_armed_partial_too_small_to_fire_is_spent_not_stuck(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert book.set_partial_at(t, 1.08700, 10.0) is None  # 0.1 lots of the 1.0 open now
    assert book.partial_close(t, 98.0) is None  # 0.02 lots left: 10% of it is dust now
    events = book.tick({"EURUSD": (1.08700, 1.08720)}, NOW + 60)
    assert any("could not fire" in e for e in events)
    assert not book.partials_armed()
    assert book.positions()[0].volume == 0.02


def test_a_closed_position_drops_its_armed_partial(book: VirtualBook) -> None:
    t = seed_buy(book)
    assert book.set_partial_at(t, 1.08700, 50.0) is None
    assert book.close_position(t) is None
    assert not book.partials_armed()
    t2 = seed_buy(book)
    assert book.set_partial_at(t2, 1.08700, 50.0) is None
    assert book.tick({"EURUSD": (1.07990, 1.08010)}, NOW)  # the stop at 1.08 is hit
    assert not book.partials_armed()


def test_partial_and_breakeven_arm_together_and_fire_together(book: VirtualBook) -> None:
    """The two arms are independent records on one ticket: the slice leaves first, then
    the stop moves, on the same tick that touches both triggers."""
    t = seed_buy(book)
    assert book.set_partial_at(t, 1.08700, 50.0) is None
    assert book.set_breakeven_at(t, 1.08700) is None
    events = book.tick({"EURUSD": (1.08700, 1.08720)}, NOW + 60)
    assert any("armed partial fired" in e for e in events)
    assert any("breakeven at" in e for e in events)
    p = book.positions()[0]
    assert p.volume == 0.5 and p.sl == p.price_open
    assert not book.partials_armed() and not book.breakevens()


def test_armed_partials_and_risk_survive_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "virtual_master.json"
    book = VirtualBook(path)
    t = seed_buy(book)
    assert book.set_partial_at(t, 1.08700, 50.0) is None
    reopened = VirtualBook(path)
    assert reopened.partials_armed() == {t: (1.08700, 50.0)}
    assert reopened.risk_distance(t) == pytest.approx(0.0052)


# --- persistence ------------------------------------------------------------------------------


def test_the_book_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "virtual_master.json"
    book = VirtualBook(path)
    book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, 1.09, quote(), now=NOW)
    book.place_pending(
        "XAUUSD", OrderType.SELL_STOP, 0.5, 1990.0, 2001.0, 0.0, (2000.0, 2000.5), now=NOW
    )

    reopened = VirtualBook(path)
    assert [p.ticket for p in reopened.positions()] == [1]
    assert [o.ticket for o in reopened.orders()] == [2]
    assert reopened.orders()[0].type is OrderType.SELL_STOP
    # The counter carries on rather than reusing ticket ids the ledger may still know.
    reopened.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, 0.0, quote(), now=NOW)
    assert reopened.positions()[-1].ticket == 3


def test_a_corrupt_book_is_moved_aside_not_deleted(tmp_path: Path) -> None:
    path = tmp_path / "virtual_master.json"
    path.write_text("{not json", encoding="utf-8")
    book = VirtualBook(path)
    assert not book.positions() and not book.orders()
    bad = list(tmp_path.glob("virtual_master.bad-*.json"))
    assert len(bad) == 1


def test_symbols_lists_everything_the_book_holds(book: VirtualBook) -> None:
    book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, 0.0, quote(), now=NOW)
    book.place_pending(
        "XAUUSD", OrderType.SELL_STOP, 0.5, 1990.0, 2001.0, 0.0, (2000.0, 2000.5), now=NOW
    )
    assert book.symbols() == {"EURUSD", "XAUUSD"}


def test_saved_file_is_valid_json(tmp_path: Path) -> None:
    path = tmp_path / "virtual_master.json"
    book = VirtualBook(path)
    book.open_market("EURUSD", PositionType.BUY, 1.0, 1.08, 0.0, quote(), now=NOW)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["next_ticket"] == 2
    assert raw["positions"][0]["symbol"] == "EURUSD"
