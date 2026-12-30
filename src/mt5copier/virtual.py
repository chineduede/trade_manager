"""The virtual master: the book a direct-trading profile trades against.

In trading mode there is no master terminal. The person places trades from the UI and they
land here, in a persistent synthetic book of open positions and resting orders; the engine
reads this book exactly where it reads a real master's snapshot, so sizing, guards, the news
rule, breakeven, the day book and the history all run unchanged downstream.

The book is **idealized on purpose**: a market order fills at the feed's current bid/ask with
no spread games, a pending fills at exactly its price the moment the feed crosses it, a stop
loss closes at exactly its level. The copies on the slaves live on real brokers and fill
however those brokers fill -- the book only has to be an honest *master*, not a simulated
broker, and the one behaviour it must reproduce faithfully is MT5's fill rule the reconciler
is built on: **a pending order that fills becomes a position carrying the order's own
ticket** (see :func:`mt5copier.reconcile.reconcile_slave_orders`).

Prices come from a feed terminal -- any connected MT5 slave -- via the quotes on its
snapshots. No quote means *unknown*, never zero: with no price for a symbol nothing on that
symbol fills, closes or opens, because guessing a fill price breaks the risk sizing every
slave derives from the master's entry-to-stop distance.

Every mutation is written straight to disk, atomically. Losing this file loses the master
side of every live copy -- the copies would surface as orphans on the next start -- which is
why the book lives beside ``mapping.db`` and not in memory.

Thread-safety is the caller's: the engine mutates and reads the book under its own lock, the
same lock its reconcile tick holds, so a tick never sees half an edit.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, replace
from pathlib import Path

from .json_store import quarantine, write_json
from .logging_setup import get_logger
from .protocol import OrderType, PendingOrder, Position, PositionType

log = get_logger(__name__)

MIN_LOT = 0.01
MAX_LOT = 1000.0
"""The book's own bounds, deliberately loose: each slave sizes from its own risk and the
master's volume only matters as the base of partial-close fractions (and of the opt-in
no-stop lot multiple, which direct mode never uses because a stop is required here)."""

_SL_REQUIRED = (
    "a stop loss is required on every direct trade: the slaves size from the entry-to-stop distance"
)


def _round_lots(lots: float) -> float:
    return round(lots, 2)


class VirtualBook:
    """The synthetic master book, persisted at ``path``.

    All prices are in the instrument's own quote terms; all symbols are clean canonical
    names, upper-cased on the way in -- each slave decorates them through its own symbol
    mapping, which is the exact inverse of how a real master's decoration is stripped.

    Mutators return ``None`` for done, else why not -- the project's usual refusal shape.
    """

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._positions: dict[int, Position] = {}
        self._orders: dict[int, PendingOrder] = {}
        self._be_at: dict[int, float] = {}
        self._partial_at: dict[int, tuple[float, float]] = {}
        self._risk0: dict[int, float] = {}
        self._risk_scale: dict[int, float] = {}
        self._tags: dict[int, set[str]] = {}
        self._next_ticket = 1
        self._load()

    # --- reading ------------------------------------------------------------------------

    def positions(self) -> tuple[Position, ...]:
        return tuple(self._positions[t] for t in sorted(self._positions))

    def orders(self) -> tuple[PendingOrder, ...]:
        return tuple(self._orders[t] for t in sorted(self._orders))

    def symbols(self) -> set[str]:
        """Every symbol the book holds something on: what the feed must watch."""
        return {p.symbol for p in self._positions.values()} | {
            o.symbol for o in self._orders.values()
        }

    def breakevens(self) -> dict[int, float]:
        """Each armed breakeven by ticket: the price that, once the feed touches it, moves
        that position's stop to its entry."""
        return dict(self._be_at)

    def partials_armed(self) -> dict[int, tuple[float, float]]:
        """Each armed partial by ticket: ``(price, percent)`` -- once the feed touches the
        price, that percent of the position closes, every copy mirroring the fraction."""
        return dict(self._partial_at)

    def risk_distance(self, ticket: int) -> float | None:
        """The position's R in price terms: its entry-to-stop distance when it opened.

        Recorded at the open (or the pending's fill). An older position from before that
        was kept falls back to its current stop while that stop still loses; one whose
        stop already sits at or past the entry leaves no honest R to read, and the
        answer is None.
        """
        p = self._positions.get(ticket)
        if p is None:
            return None
        kept = self._risk0.get(ticket)
        if kept is not None and kept > 0:
            return kept
        if p.sl and not _past_entry(p.type, p.price_open, p.sl):
            return abs(p.price_open - p.sl)
        return None

    def r_price(self, ticket: int, r: float) -> float | str:
        """The price ``r`` multiples of the position's R into profit: what an R-worded
        trigger resolves to. A float is the answer; a str is why there is none."""
        p = self._positions.get(ticket)
        if p is None:
            return f"#{ticket} is not an open position in this book"
        if r <= 0:
            return "the R multiple has to be above zero"
        dist = self.risk_distance(ticket)
        if dist is None:
            return (
                f"#{ticket}'s opening stop distance is not on record and its stop has "
                "already moved past the entry, so R cannot be priced; use a price instead"
            )
        sign = 1.0 if p.type is PositionType.BUY else -1.0
        return p.price_open + sign * r * dist

    def risk_scale(self, ticket: int) -> float:
        """The ticket's risk scale: what each slave's own risk budget is multiplied by when
        it sizes a copy of this trade -- 0.5 risks half of every slave's normal amount, cash
        or percent alike. Set on the ticket, kept by the order and the position it fills
        into; 1.0 for anything placed without one."""
        return self._risk_scale.get(ticket, 1.0)

    def risk_scales(self) -> dict[int, float]:
        """Every ticket placed at a risk scale other than 1.0, by ticket."""
        return {
            t: v for t, v in self._risk_scale.items() if t in self._positions or t in self._orders
        }

    def tags(self) -> dict[int, tuple[str, ...]]:
        """What has been done to each open position since it opened, as sorted tags.

        ``partial`` -- a slice was closed; ``be`` -- the stop was put at or past the entry
        (by hand, or by an armed breakeven firing); ``sl`` / ``tp`` -- that level was moved
        by hand somewhere other than breakeven; ``tpbe`` -- the target is parked at the
        entry plus costs as a breakeven exit. Tags accumulate -- a trade that took a partial
        and then went to breakeven carries both -- and die with the position."""
        return {t: tuple(sorted(s)) for t, s in self._tags.items() if s}

    def tp_breakeven(self, ticket: int) -> bool:
        """Whether this position's target is a breakeven exit (see :meth:`modify_position`),
        which is what licenses the workers' close-instead best effort on its copies."""
        return "tpbe" in self._tags.get(ticket, ())

    def _tag(self, ticket: int, add: str, discard: tuple[str, ...] = ()) -> None:
        """Record ``add`` on the ticket, dropping each of ``discard``. The caller saves."""
        tags = self._tags.setdefault(ticket, set())
        tags.add(add)
        for word in discard:
            tags.discard(word)

    # --- trading ------------------------------------------------------------------------

    def open_market(
        self,
        symbol: str,
        direction: PositionType,
        lots: float,
        sl: float,
        tp: float,
        quote: tuple[float, float] | None,
        *,
        now: float,
        risk_scale: float = 1.0,
    ) -> str | None:
        """Open a position at the feed's price: a buy at the ask, a sell at the bid."""
        symbol = symbol.strip().upper()
        problem = _check_symbol(symbol) or _check_lots(lots) or _check_risk_scale(risk_scale)
        if problem is not None:
            return problem
        if quote is None:
            return f"no price for {symbol} from the feed yet, so a fill price cannot be known"
        bid, ask = quote
        fill = ask if direction is PositionType.BUY else bid
        if fill <= 0:
            return f"the feed's price for {symbol} is unusable"
        problem = _check_levels(direction, fill, sl, tp)
        if problem is not None:
            return problem
        ticket = self._take_ticket()
        self._positions[ticket] = Position(
            ticket=ticket,
            symbol=symbol,
            type=direction,
            volume=_round_lots(lots),
            price_open=fill,
            sl=sl,
            tp=tp,
            time=int(now),
        )
        # The trade's R, fixed at the open: later stop moves never redefine it.
        self._risk0[ticket] = abs(fill - sl)
        self._keep_scale(ticket, risk_scale)
        self._save()
        log.info(
            "direct: opened #%s %s %s %g lots at %g (sl %g, tp %s)",
            ticket,
            symbol,
            direction.name.lower(),
            _round_lots(lots),
            fill,
            sl,
            f"{tp:g}" if tp else "none",
        )
        return None

    def place_pending(
        self,
        symbol: str,
        order_type: OrderType,
        lots: float,
        entry: float,
        sl: float,
        tp: float,
        quote: tuple[float, float] | None,
        *,
        expiration_utc: int = 0,
        now: float,
        risk_scale: float = 1.0,
    ) -> str | None:
        """Rest a limit or stop order, to fill when the feed crosses its price."""
        symbol = symbol.strip().upper()
        problem = _check_symbol(symbol) or _check_lots(lots) or _check_risk_scale(risk_scale)
        if problem is not None:
            return problem
        if not order_type.is_pending or order_type.is_stop_limit:
            return "only a plain limit or stop order can be placed here"
        if entry <= 0:
            return "the entry price must be set"
        if quote is None:
            # The same refusal as a market order's, and for a cousin of the reason: with no
            # price there is no telling which side of the market the order would rest on,
            # and a limit placed through the price fills on the spot, which is not what was
            # asked for.
            return f"no price for {symbol} from the feed yet, so the order cannot be placed"
        problem = _check_resting_side(order_type, entry, quote)
        if problem is not None:
            return problem
        problem = _check_levels(order_type.direction, entry, sl, tp)
        if problem is not None:
            return problem
        ticket = self._take_ticket()
        self._orders[ticket] = PendingOrder(
            ticket=ticket,
            symbol=symbol,
            type=order_type,
            volume=_round_lots(lots),
            price_open=entry,
            sl=sl,
            tp=tp,
            time_setup=int(now),
            expiration_utc=expiration_utc,
        )
        # Rides the ticket: the position the order fills into keeps it, so a slave that
        # copies the fill rather than the order still sizes at the scale asked for.
        self._keep_scale(ticket, risk_scale)
        self._save()
        log.info(
            "direct: placed #%s %s %s %g lots at %g (sl %g, tp %s%s)",
            ticket,
            symbol,
            order_type.name.lower().replace("_", " "),
            _round_lots(lots),
            entry,
            sl,
            f"{tp:g}" if tp else "none",
            f", expires {expiration_utc}" if expiration_utc else "",
        )
        return None

    def modify_position(
        self, ticket: int, sl: float, tp: float, *, tp_breakeven: bool = False
    ) -> str | None:
        """Move a position's stop and target. The stop stays required.

        Unlike an opening's levels, a held position's stop may sit AT or PAST its entry:
        that is breakeven, or profit locked in, not a mistake -- the entry-side rule only
        protects the risk distance that sizing needs, and the copies were sized when the
        trade opened. The target keeps the opening rule: one on the losing side of the
        entry would be an instant fill pretending to be a target.

        ``tp_breakeven`` marks the new target as a breakeven exit rather than a level of the
        person's own: the ticket is tagged ``tpbe``, which is what licenses the workers'
        best effort on its copies (close one whose own feed is already past the level). A
        later ordinary target move clears the mark -- the person's price is a price again.
        """
        p = self._positions.get(ticket)
        if p is None:
            return f"#{ticket} is not an open position in this book"
        if sl <= 0:
            return _SL_REQUIRED
        if p.type is PositionType.BUY:
            if tp and tp <= p.price_open:
                return (
                    f"a buy's target must be above its price ({tp:g} is not above {p.price_open:g})"
                )
        elif tp and tp >= p.price_open:
            return f"a sell's target must be below its price ({tp:g} is not below {p.price_open:g})"
        if sl == p.sl and tp == p.tp:
            if tp_breakeven and not self.tp_breakeven(ticket):
                # The target already sat at the level; the *intent* is still new.
                self._tag(ticket, "tpbe", discard=("tp",))
                self._save()
            return None
        if sl != p.sl:
            self._tag(ticket, "be" if _past_entry(p.type, p.price_open, sl) else "sl")
        if tp != p.tp:
            if tp_breakeven:
                self._tag(ticket, "tpbe", discard=("tp",))
            else:
                self._tag(ticket, "tp", discard=("tpbe",))
        self._positions[ticket] = replace(p, sl=sl, tp=tp)
        self._save()
        log.info(
            "direct: #%s %s stop %g, target %s", ticket, p.symbol, sl, f"{tp:g}" if tp else "none"
        )
        return None

    def set_partial_at(self, ticket: int, price: float, percent: float) -> str | None:
        """Arm a partial close on a position, or clear it with a zero price.

        Once the feed touches the price, :meth:`tick` closes that percent of the position
        -- exactly the immediate partial, deferred -- and the arm is spent. The price has
        to sit on the profitable side of the entry, like a breakeven trigger: an armed
        partial banks profit, and a losing price is the stop's job. One armed partial per
        ticket; arming again replaces it.
        """
        p = self._positions.get(ticket)
        if p is None:
            return f"#{ticket} is not an open position in this book"
        if not price:
            if self._partial_at.pop(ticket, None) is not None:
                self._save()
                log.info("direct: #%s %s partial disarmed", ticket, p.symbol)
            return None
        if price < 0:
            return "the price has to be above zero"
        if not 0 < percent < 100:
            return "the percent to close must be between 0 and 100 (use close for all of it)"
        beyond = price > p.price_open if p.type is PositionType.BUY else price < p.price_open
        if not beyond:
            side = "above" if p.type is PositionType.BUY else "below"
            return (
                f"for a {p.type.name.lower()} it has to be {side} the entry "
                f"({p.price_open:g}): an armed partial banks profit, and a losing price "
                "is the stop's job"
            )
        problem = _check_slice(p.volume, percent)
        if problem is not None:
            return problem
        self._partial_at[ticket] = (price, percent)
        self._save()
        log.info("direct: #%s %s partial armed: %g%% at %g", ticket, p.symbol, percent, price)
        return None

    def set_breakeven_at(self, ticket: int, price: float) -> str | None:
        """Arm a breakeven price on a position, or clear it with 0.

        Once the feed touches the price, :meth:`tick` moves the stop to the entry -- exactly
        the table's immediate breakeven, deferred. The price has to sit on the profitable
        side of the entry, or firing would park the stop at or behind the market; one the
        market has already passed is fine -- it fires on the next tick.
        """
        p = self._positions.get(ticket)
        if p is None:
            return f"#{ticket} is not an open position in this book"
        if not price:
            if self._be_at.pop(ticket, None) is not None:
                self._save()
                log.info("direct: #%s %s breakeven disarmed", ticket, p.symbol)
            return None
        if price < 0:
            return "the price has to be above zero"
        if _past_entry(p.type, p.price_open, p.sl):
            return (
                f"#{ticket}'s stop is already at or past its entry ({p.price_open:g}); "
                "there is nothing for a breakeven to do"
            )
        beyond = price > p.price_open if p.type is PositionType.BUY else price < p.price_open
        if not beyond:
            side = "above" if p.type is PositionType.BUY else "below"
            return (
                f"for a {p.type.name.lower()} it has to be {side} the entry ({p.price_open:g}), "
                "or firing would put the stop at or behind the market"
            )
        self._be_at[ticket] = price
        self._save()
        log.info("direct: #%s %s breakeven armed at %g", ticket, p.symbol, price)
        return None

    def breakeven_now(self, ticket: int) -> str | None:
        """Move the position's stop to its entry right now: an armed breakeven's firing,
        without the wait. The virtual fill pays no commission, so the entry *is* this
        book's breakeven; the engine floors each copy at its own cost-covered level. A
        stop already at or past the entry stays where it is -- the copies may still be
        owed their floors, so that is not an error here. Any armed trigger is spent.
        """
        p = self._positions.get(ticket)
        if p is None:
            return f"#{ticket} is not an open position in this book"
        disarmed = self._be_at.pop(ticket, None) is not None
        if _past_entry(p.type, p.price_open, p.sl):
            if disarmed:
                self._save()
            return None
        self._positions[ticket] = replace(p, sl=p.price_open)
        self._tag(ticket, "be")
        self._save()
        log.info(
            "direct: #%s %s breakeven now: the book's stop moved to the entry %g; "
            "each copy holds its own cost-covered level",
            ticket,
            p.symbol,
            p.price_open,
        )
        return None

    def modify_order(
        self, ticket: int, entry: float, sl: float, tp: float, expiration_utc: int
    ) -> str | None:
        """Move a resting order: its entry can change, which no position's can."""
        o = self._orders.get(ticket)
        if o is None:
            return f"#{ticket} is not a resting order in this book"
        if entry <= 0:
            return "the entry price must be set"
        problem = _check_levels(o.type.direction, entry, sl, tp)
        if problem is not None:
            return problem
        moved = replace(o, price_open=entry, sl=sl, tp=tp, expiration_utc=expiration_utc)
        if moved == o:
            return None
        self._orders[ticket] = moved
        self._save()
        log.info(
            "direct: #%s %s moved to %g (sl %g, tp %s)",
            ticket,
            o.symbol,
            entry,
            sl,
            f"{tp:g}" if tp else "none",
        )
        return None

    def close_position(self, ticket: int) -> str | None:
        p = self._positions.pop(ticket, None)
        if p is None:
            return f"#{ticket} is not an open position in this book"
        self._be_at.pop(ticket, None)
        self._partial_at.pop(ticket, None)
        self._risk0.pop(ticket, None)
        self._tags.pop(ticket, None)
        self._save()
        log.info("direct: closed #%s %s", ticket, p.symbol)
        return None

    def partial_close(self, ticket: int, percent: float) -> str | None:
        """Close a percent of a position; every copy mirrors the same fraction."""
        p = self._positions.get(ticket)
        if p is None:
            return f"#{ticket} is not an open position in this book"
        if not 0 < percent < 100:
            return "the percent to close must be between 0 and 100 (use close for all of it)"
        problem = _check_slice(p.volume, percent)
        if problem is not None:
            return problem
        left = _round_lots(p.volume - _round_lots(p.volume * percent / 100.0))
        self._tag(ticket, "partial")
        self._positions[ticket] = replace(p, volume=left)
        self._save()
        log.info("direct: #%s %s reduced by %g%% to %g lots", ticket, p.symbol, percent, left)
        return None

    def cancel_order(self, ticket: int) -> str | None:
        o = self._orders.pop(ticket, None)
        if o is None:
            return f"#{ticket} is not a resting order in this book"
        self._save()
        log.info("direct: cancelled #%s %s", ticket, o.symbol)
        return None

    # --- the market moving --------------------------------------------------------------

    def tick(self, quotes: Mapping[str, tuple[float, float]], now: float) -> list[str]:
        """Let the feed's prices act on the book, as a broker would on a real account.

        Expired orders are deleted, pendings whose price the feed crossed fill into
        positions **keeping their ticket**, and positions whose stop or target the feed
        crossed are closed -- the stop winning when one tick gaps past both, because that is
        the conservative reading of a price that visited both levels unobserved.

        A symbol with no quote is left entirely alone: unknown is not flat.

        Returns one line per event, for the engine to log; the book is already saved.
        """
        events: list[str] = []

        for ticket in sorted(self._orders):
            o = self._orders[ticket]
            if o.expiration_utc and now >= o.expiration_utc:
                del self._orders[ticket]
                events.append(f"order #{ticket} {o.symbol} expired and was deleted")
                continue
            quote = quotes.get(o.symbol)
            if quote is None:
                continue
            if _pending_fills(o.type, o.price_open, quote):
                del self._orders[ticket]
                # The order's own ticket, exactly as MT5 does it: the reconciler reads a
                # departed order ticket reappearing as a position as ORDER_FILLED, and any
                # other ticket here would read as a cancel plus an uncopyable open.
                self._positions[ticket] = Position(
                    ticket=ticket,
                    symbol=o.symbol,
                    type=o.type.direction,
                    volume=o.volume,
                    price_open=o.price_open,
                    sl=o.sl,
                    tp=o.tp,
                    time=int(now),
                )
                # The trade's R, fixed at the fill, off the order's own levels.
                self._risk0[ticket] = abs(o.price_open - o.sl)
                events.append(
                    f"order #{ticket} {o.symbol} "
                    f"{o.type.name.lower().replace('_', ' ')} filled at {o.price_open:g}"
                )

        # Armed partials fire first of all: the flow's doctrine for the immediate pair --
        # the slice leaves before any level moves -- holds for the armed pair too, and
        # firing before the protective levels are read books the slice on a tick that
        # reaches the trigger and the target together. An arm is spent the moment its
        # price is touched, fired or not fireable.
        for ticket in sorted(self._partial_at):
            p = self._positions.get(ticket)
            if p is None:
                del self._partial_at[ticket]
                continue
            at, percent = self._partial_at[ticket]
            quote = quotes.get(p.symbol)
            if quote is None or not _be_fires(p.type, at, quote):
                continue
            del self._partial_at[ticket]
            problem = _check_slice(p.volume, percent)
            if problem is not None:
                events.append(
                    f"#{ticket} {p.symbol} armed partial at {at:g} could not fire: {problem}"
                )
                continue
            left = _round_lots(p.volume - _round_lots(p.volume * percent / 100.0))
            self._tag(ticket, "partial")
            self._positions[ticket] = replace(p, volume=left)
            events.append(
                f"#{ticket} {p.symbol} armed partial fired at {at:g}: {percent:g}% closed, "
                f"{left:g} lots left; every copy mirrors the same fraction"
            )

        # Armed breakevens fire before the protective levels are read, so a tick that
        # touches the trigger and the target together closes with the stop already moved --
        # the same tick on a real broker would have moved the stop first too, the trigger
        # being nearer the entry than the target.
        for ticket in sorted(self._be_at):
            p = self._positions.get(ticket)
            if p is None:
                del self._be_at[ticket]
                continue
            at = self._be_at[ticket]
            quote = quotes.get(p.symbol)
            if quote is None or not _be_fires(p.type, at, quote):
                continue
            del self._be_at[ticket]
            if _past_entry(p.type, p.price_open, p.sl):
                events.append(
                    f"#{ticket} {p.symbol} breakeven at {at:g}: the stop was already at or "
                    f"past the entry, so it stays at {p.sl:g}"
                )
                continue
            # The book's own breakeven is its entry: the virtual fill pays no commission.
            # Each copy goes to its own level instead -- its fill plus its costs -- set by
            # the engine's breakeven pass, which floors this mirrored stop per copy.
            self._positions[ticket] = replace(p, sl=p.price_open)
            self._tag(ticket, "be")
            events.append(
                f"#{ticket} {p.symbol} breakeven at {at:g} fired: the book's stop moved to "
                f"the entry {p.price_open:g}; each copy holds its own cost-covered level"
            )

        for ticket in sorted(self._positions):
            p = self._positions[ticket]
            quote = quotes.get(p.symbol)
            if quote is None:
                continue
            hit = _level_hit(p, quote)
            if hit is not None:
                del self._positions[ticket]
                self._be_at.pop(ticket, None)
                self._partial_at.pop(ticket, None)
                self._risk0.pop(ticket, None)
                self._tags.pop(ticket, None)
                events.append(f"#{ticket} {p.symbol} closed: {hit}")

        if events:
            self._save()
            for line in events:
                log.info("direct: %s", line)
        return events

    # --- persistence ----------------------------------------------------------------------

    def _keep_scale(self, ticket: int, risk_scale: float) -> None:
        if risk_scale != 1.0:
            self._risk_scale[ticket] = risk_scale

    def _take_ticket(self) -> int:
        ticket = self._next_ticket
        self._next_ticket += 1
        return ticket

    def _load(self) -> None:
        if not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            positions = {int(d["ticket"]): _position_from(d) for d in raw.get("positions", ())}
            orders = {int(d["ticket"]): _order_from(d) for d in raw.get("orders", ())}
            be_at = {
                int(t): float(v)
                for t, v in raw.get("breakeven_at", {}).items()
                if int(t) in positions and float(v) > 0
            }
            partial_at = {
                int(t): (float(v[0]), float(v[1]))
                for t, v in raw.get("partial_at", {}).items()
                if int(t) in positions and float(v[0]) > 0 and 0 < float(v[1]) < 100
            }
            risk0 = {
                int(t): float(v)
                for t, v in raw.get("risk0", {}).items()
                if int(t) in positions and float(v) > 0
            }
            risk_scale = {
                int(t): float(v)
                for t, v in raw.get("risk_scale", {}).items()
                if (int(t) in positions or int(t) in orders) and float(v) > 0
            }
            tags = {
                int(t): {str(w) for w in words}
                for t, words in raw.get("tags", {}).items()
                if int(t) in positions and words
            }
            next_ticket = int(raw.get("next_ticket", 1))
        except Exception as exc:
            # Moved aside, never deleted: this file is the master side of live copies, and a
            # parse error must leave the evidence for a human rather than silently starting
            # an empty book whose first tick would close every copy.
            quarantine(self._path, str(exc), "the virtual book")
            return
        self._positions = positions
        self._orders = orders
        self._be_at = be_at
        self._partial_at = partial_at
        self._risk0 = risk0
        self._risk_scale = risk_scale
        self._tags = tags
        highest = max([0, *positions, *orders])
        self._next_ticket = max(next_ticket, highest + 1)

    def _save(self) -> None:
        payload = {
            "next_ticket": self._next_ticket,
            "positions": [asdict(p) for p in self.positions()],
            "orders": [asdict(o) for o in self.orders()],
            "breakeven_at": {str(t): self._be_at[t] for t in sorted(self._be_at)},
            "partial_at": {str(t): list(self._partial_at[t]) for t in sorted(self._partial_at)},
            "risk0": {str(t): self._risk0[t] for t in sorted(self._risk0)},
            # Pruned here rather than at every way a ticket leaves the book: a scale only
            # outlives its trade by being saved, so this is the one place to drop it.
            "risk_scale": {
                str(t): self._risk_scale[t]
                for t in sorted(self._risk_scale)
                if t in self._positions or t in self._orders
            },
            "tags": {str(t): sorted(self._tags[t]) for t in sorted(self._tags) if self._tags[t]},
        }
        write_json(self._path, payload)


# --- pure rules -----------------------------------------------------------------------------


def _check_symbol(symbol: str) -> str | None:
    if not symbol:
        return "the symbol must be set"
    return None


def _check_slice(volume: float, percent: float) -> str | None:
    """Why a partial of ``percent`` cannot leave ``volume`` in two honest pieces, or None:
    the slice and the remainder must each clear the book's minimum lot."""
    slice_lots = _round_lots(volume * percent / 100.0)
    left = _round_lots(volume - slice_lots)
    if slice_lots < MIN_LOT:
        return f"{percent:g}% of {volume:g} lots is under {MIN_LOT:g}, too small a slice"
    if left < MIN_LOT:
        return (
            f"closing {percent:g}% would leave {left:g} lots, under {MIN_LOT:g}; "
            "close the position instead"
        )
    return None


MAX_RISK_SCALE = 3.0
"""The most a ticket may multiply every slave's risk by. Above one is allowed -- a trade
worth more than usual -- but bounded, so a typo cannot turn 1% into 50%."""


def _check_risk_scale(scale: float) -> str | None:
    if not (0 < scale <= MAX_RISK_SCALE):
        return f"the risk scale must be above 0 and at most {MAX_RISK_SCALE:g}"
    return None


def _check_lots(lots: float) -> str | None:
    if not MIN_LOT <= _round_lots(lots) <= MAX_LOT:
        return f"lots must be between {MIN_LOT:g} and {MAX_LOT:g}"
    return None


def _check_levels(direction: PositionType, price: float, sl: float, tp: float) -> str | None:
    """A stop is required and must lose; a target is optional and must win.

    Checked against the entry (or fill) price, not the current quote: the broker-side
    minimum-distance rules live on each slave's broker and are its executor's problem.
    """
    if sl <= 0:
        return _SL_REQUIRED
    if direction is PositionType.BUY:
        if sl >= price:
            return f"a buy's stop loss must be below its price ({sl:g} is not below {price:g})"
        if tp and tp <= price:
            return f"a buy's target must be above its price ({tp:g} is not above {price:g})"
    else:
        if sl <= price:
            return f"a sell's stop loss must be above its price ({sl:g} is not above {price:g})"
        if tp and tp >= price:
            return f"a sell's target must be below its price ({tp:g} is not below {price:g})"
    return None


def _check_resting_side(
    order_type: OrderType, entry: float, quote: tuple[float, float]
) -> str | None:
    """A pending must rest on its side of the quote, as every broker requires: a limit waits
    for the price to come to it, a stop waits for the price to run through it."""
    bid, ask = quote
    if order_type is OrderType.BUY_LIMIT and entry >= ask:
        return f"a buy limit must rest below the ask ({ask:g}); use a buy stop above it"
    if order_type is OrderType.BUY_STOP and entry <= ask:
        return f"a buy stop must rest above the ask ({ask:g}); use a buy limit below it"
    if order_type is OrderType.SELL_LIMIT and entry <= bid:
        return f"a sell limit must rest above the bid ({bid:g}); use a sell stop below it"
    if order_type is OrderType.SELL_STOP and entry >= bid:
        return f"a sell stop must rest below the bid ({bid:g}); use a sell limit above it"
    return None


def _pending_fills(order_type: OrderType, entry: float, quote: tuple[float, float]) -> bool:
    """Whether the feed has crossed a resting order's price. Buys fill off the ask, sells off
    the bid, matching which price a market order of that direction would take."""
    bid, ask = quote
    if order_type is OrderType.BUY_LIMIT:
        return ask <= entry
    if order_type is OrderType.BUY_STOP:
        return ask >= entry
    if order_type is OrderType.SELL_LIMIT:
        return bid >= entry
    if order_type is OrderType.SELL_STOP:
        return bid <= entry
    return False


def _past_entry(direction: PositionType, entry: float, price: float) -> bool:
    """Whether ``price`` sits at or past the entry on the profitable side: a stop there can
    no longer lose, and a breakeven trigger there (or short of it) could never fire soundly."""
    return price >= entry if direction is PositionType.BUY else 0 < price <= entry


def _be_fires(direction: PositionType, at: float, quote: tuple[float, float]) -> bool:
    """Whether the feed has touched an armed breakeven price. Read on the side the close
    would execute at -- a long's bid, a short's ask -- matching :func:`_level_hit`, so the
    position is provably clear of its entry the moment the stop moves there."""
    bid, ask = quote
    return bid >= at if direction is PositionType.BUY else ask <= at


def _level_hit(p: Position, quote: tuple[float, float]) -> str | None:
    """Which protective level the quote has crossed, if either; the stop wins a gap that
    visited both. A long closes on the bid, a short on the ask -- the side its close would
    execute at."""
    bid, ask = quote
    if p.type is PositionType.BUY:
        if p.sl and bid <= p.sl:
            return f"the stop loss at {p.sl:g} was hit (bid {bid:g})"
        if p.tp and bid >= p.tp:
            return f"the target at {p.tp:g} was reached (bid {bid:g})"
    else:
        if p.sl and ask >= p.sl:
            return f"the stop loss at {p.sl:g} was hit (ask {ask:g})"
        if p.tp and ask <= p.tp:
            return f"the target at {p.tp:g} was reached (ask {ask:g})"
    return None


def _position_from(d: dict) -> Position:
    return Position(
        ticket=int(d["ticket"]),
        symbol=str(d["symbol"]),
        type=PositionType(int(d["type"])),
        volume=float(d["volume"]),
        price_open=float(d["price_open"]),
        sl=float(d.get("sl", 0.0)),
        tp=float(d.get("tp", 0.0)),
        time=int(d.get("time", 0)),
        magic=int(d.get("magic", 0)),
        comment=str(d.get("comment", "")),
    )


def _order_from(d: dict) -> PendingOrder:
    return PendingOrder(
        ticket=int(d["ticket"]),
        symbol=str(d["symbol"]),
        type=OrderType(int(d["type"])),
        volume=float(d["volume"]),
        price_open=float(d["price_open"]),
        sl=float(d.get("sl", 0.0)),
        tp=float(d.get("tp", 0.0)),
        price_stoplimit=float(d.get("price_stoplimit", 0.0)),
        time_setup=int(d.get("time_setup", 0)),
        magic=int(d.get("magic", 0)),
        comment=str(d.get("comment", "")),
        expiration_utc=int(d.get("expiration_utc", 0)),
    )
