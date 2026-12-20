"""The JS bridge: everything the desktop window may ask of the engine.

The window is a view, exactly like the TUI screens -- every method here is a thin
translation between JSON-friendly dicts and the engine's own calls, and the rules stay
where they live: the virtual book validates orders, the workers pad targets, the guards
gate copies. Nothing here decides anything about trading.

pywebview calls these from its own worker threads; the engine is lock-guarded, so that is
the same contract the TUI's timer thread already exercises.
"""

from __future__ import annotations

import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from .. import (
    __version__,
    account_switch,
    binner,
    ownership,
    release_notes,
    role_actions,
    shared_data,
    shared_db,
    winfocus,
)
from .. import bins as bins_mod
from .. import config as config_mod
from .. import profiles as profiles_mod
from ..catalog import LISTED, CatalogStore
from ..config import (
    AppMode,
    BreakevenMode,
    Management,
    NoStopPolicy,
    Role,
    SizingMode,
    TerminalClosing,
    TerminalConfig,
    account_key,
    record_login,
)
from ..copy_stats import TerminalStats
from ..ctrader import auth as ctrader_auth
from ..day_book import MasterEvent, Outcome
from ..discovery import discover_terminals, find_terminal_pid
from ..general_edit import (
    APPLIES_ON_CONNECT,
    DRY_RUN,
    GENERAL,
    apply_general,
    commit_general,
    initial_general,
)
from ..guards import REGISTRY, GuardRule, GuardsDoc, Level
from ..guards import book as guards_book
from ..guards import model as guards_model
from ..guards.base import money
from ..guards.params import ZONE_HINT, ParamKind, ParamValue
from ..history import NOTE
from ..log_entries import (
    LogEntry,
    event_entries,
    file_entries,
    merge,
    search,
    search_words,
    select,
    terminal_names,
)
from ..logging_setup import get_logger
from ..news import HIGH, MEDIUM, symbol_currencies
from ..paths import active_profile, is_frozen, log_dir
from ..presentation import read_log_tail, row_info, slave_badge
from ..prop_accounts import PHASE_FUNDED, Facts, FactsStore
from ..protocol import (
    ACCOUNT_TRADE_MODE_DEMO,
    CHART_TIMEFRAMES,
    COPIER_MAGIC,
    ActionKind,
    OrderType,
    PendingOrder,
    Position,
    PositionType,
    Snapshot,
)
from ..settings_edit import (
    BY_NAME,
    advisories,
    apply_edits,
    copies_word,
    describe_changes,
    initial_text,
    initial_values,
    rename,
)
from ..settings_example import MasterTrade, PriceValue, pick, work
from ..symbols import undecorate
from ..terminal_detail import (
    PositionRow,
    breakeven_rule,
    exposure,
    format_duration,
    format_ping,
    held_by_counts,
    margin_gauge,
    position_rows,
    price_digits,
)
from . import winframe

if TYPE_CHECKING:
    import webview

    from ..config import AppConfig
    from ..engine import Engine, TerminalView
    from ..guards import RuleStatus
    from ..history import GuardAction, Step, Trade
    from ..news import NewsEvent
    from ..reconcile import OpenCopy

log = get_logger(__name__)

_TIMEFRAMES = dict(CHART_TIMEFRAMES)

IDLE_AMBER_DAYS = 21
"""Days without a fill at which an account's idle badge turns amber -- a safety margin
under the prop firms' common 30-day inactivity rule."""

IDLE_RED_DAYS = 27
"""Days without a fill at which the badge turns red: the clock is nearly out."""

IDLE_WARN_DAYS = 24
"""Days without a fill at which the startup warning names the account out loud."""

_WAKE_GRACE_S = bins_mod.WAKE_GRACE_S
"""How long a two-phase activation waits for a waking bin's terminals before going
live with whoever connected; a straggler is named and anchored on first sight."""

_ORDER_TYPES: dict[tuple[str, str], OrderType] = {
    ("buy", "limit"): OrderType.BUY_LIMIT,
    ("buy", "stop"): OrderType.BUY_STOP,
    ("sell", "limit"): OrderType.SELL_LIMIT,
    ("sell", "stop"): OrderType.SELL_STOP,
}

_LOG_LINES = 500
"""How much of ``copier.log`` the log dock reads: the TUI log page's own depth."""

_LOG_SHOWN = 300
"""The most recent entries a poll answers with; the dock says when it held more back."""

_NOMINAL_LOTS = 1.0
"""What the virtual master's book records per ticket. The ticket has no lots field --
every slave sizes from its own risk budget off the stop distance, and a stop is required
on every direct trade, so the master's volume never reaches a slave's sizing. One lot
keeps partials legible: close 50% and the book row reads 0.50, the fraction left."""


def _no(message: str) -> dict[str, Any]:
    """A refusal, in the one shape every endpoint answers with: ``{ok, message}``. The pair
    used to be spelled out at every return; these two say it once."""
    return {"ok": False, "message": message}


def _ok(message: str) -> dict[str, Any]:
    return {"ok": True, "message": message}


def _position_row(
    p: Position,
    bid: float | None,
    ask: float | None,
    copies: list[dict[str, Any]],
    be_at: float,
    tags: tuple[str, ...] = (),
    partial_at: tuple[float, float] | None = None,
    risk0: float = 0.0,
) -> dict[str, Any]:
    now = None
    if bid is not None and ask is not None:
        now = bid if p.type is PositionType.BUY else ask
    return {
        "ticket": p.ticket,
        "open": True,
        "symbol": p.symbol,
        "side": p.type.name.lower(),
        "kind": "market",
        "lots": p.volume,
        "entry": p.price_open,
        "sl": p.sl,
        "tp": p.tp,
        "now": now,
        # An armed breakeven: the price that, once touched, moves the stop to the entry.
        "beAt": be_at,
        # An armed partial: once the price is touched, that percent closes and every copy
        # mirrors the fraction. 0/0 when nothing is armed.
        "partialAt": partial_at[0] if partial_at else 0.0,
        "partialPct": partial_at[1] if partial_at else 0.0,
        # The trade's R in price terms -- its opening entry-to-stop distance -- for the
        # page's own xR arithmetic; 0 when the book can no longer tell it.
        "risk0": risk0,
        # What the trade has been through since it opened -- partial, be, sl, tp, tpbe --
        # from the book's own record, rendered as tag chips beside the armed breakeven.
        "tags": list(tags),
        # The ticket is intent; this is what still stands behind it on the slaves,
        # from engine.direct_copy_status: per copy, live / closed / unknown.
        "copies": copies,
    }


def _copy_stats(engine: Engine) -> dict[tuple[str, int], dict[str, Any]]:
    """Per ``(terminal id, slave ticket)``: one live copy's numbers for the book's dropdown
    -- side, lots, open, now, levels, R, swap, P/L, breakeven -- derived exactly as the
    terminal detail page derives its positions table (:func:`_ov_position_row`), so the
    dropdown under a book row and that page tell one story. Only slaves with a readable
    snapshot contribute; a closed or unverifiable copy is simply absent, and the dropdown
    says what it can from the copy's state alone."""
    out: dict[tuple[str, int], dict[str, Any]] = {}
    masters = engine.direct_positions()
    for view in engine.views():
        tcfg = view.cfg
        if tcfg.role is not Role.SLAVE or view.snapshot is None:
            continue
        copies = engine.open_copies(tcfg.terminal_id)
        if not copies:
            continue
        rows = position_rows(
            view.snapshot,
            is_master=False,
            copies=copies,
            master_positions=masters,
        )
        if rows is None:
            continue
        by_ticket = {
            c.slave_ticket: c for c in copies if c.slave_ticket is not None and not c.resting
        }
        for r in rows:
            if r.master_ticket is None:
                continue
            out[(tcfg.terminal_id, r.ticket)] = _ov_position_row(
                r, by_ticket.get(r.ticket), tcfg, is_slave=True
            )
    return out


def _order_row(o: PendingOrder, now: float) -> dict[str, Any]:
    left = None
    if o.expiration_utc:
        left = max(0, int((o.expiration_utc - now) // 60))
    return {
        "ticket": o.ticket,
        "open": False,
        "symbol": o.symbol,
        "side": o.type.direction.name.lower(),
        "kind": o.type.name.lower().replace("buy_", "").replace("sell_", ""),
        "lots": o.volume,
        "entry": o.price_open,
        "sl": o.sl,
        "tp": o.tp,
        "expiresMin": left,
    }


class DesktopApi:
    """One instance per window, handed to ``webview.create_window(js_api=...)``."""

    def __init__(
        self,
        cfg: AppConfig,
        engine: Engine,
        guards: GuardsDoc | None = None,
    ) -> None:
        self._cfg = cfg
        self._engine = engine
        # The same document the engine enforces from (see desktop.run): edits here are one
        # assignment into it, and the file is written after.
        self._guards_doc = guards if guards is not None else GuardsDoc()
        self._catalog_store = CatalogStore()
        """The shared symbol catalog, for the settings card. Its own instance beside the
        engine's: both read the same file, and an mtime check folds either's save into the
        other."""
        self._prop_store = FactsStore()
        """Each account's prop facts -- the designation, company, phase, fee and
        predecessor the Account tab edits and the Prop page rolls up. Constructing it
        folds any retired container chains into facts, once per database."""
        self._bin_store = bins_mod.BinStore()
        """The slave bins and their rotation, for the Rotation page and the cards'
        RESTING pill. Its own instance beside the engine's, stamp-folded the same way."""
        self._window: webview.Window | None = None
        self._maximized = False
        self._logging_in: set[str] = set()
        """Terminals an account login is running for, each blocking its own bridge thread;
        asking for a second login on one is refused while the first still runs."""
        self._ctrader_cancel: threading.Event | None = None
        """Set while a cTrader login waits for the browser, blocking its bridge thread.
        Logging in again gives that one up first, the TUI t key's own behaviour."""
        self._log_cache: tuple[object, list[LogEntry]] = (None, [])
        """``copier.log`` as entries, with what the file looked like when it was read."""
        self._switchable: dict[str, tuple[float, bool]] = {}
        """Per terminal, (when it was checked, whether another saved account exists).
        Reading the account list walks the terminal's data folder; the cards poll every
        second, so the walk is paced here and dropped after a login changes the answer."""
        self._running: dict[str, tuple[float, bool]] = {}
        """Per unassigned terminal, (when it was checked, whether its process runs).
        The answer costs a psutil sweep, so it is paced the way _switchable is; an
        open_terminal primes it, so the card says 'open' without waiting a sweep."""
        self._busy_lock = threading.Lock()
        self._guards_stamp: int | None = None
        """The guards store's stamp as last read here. The store is shared by every
        profile, so a poll can tell an edit made in another window from nothing by one
        SELECT."""
        self._policies_stamp: int | None = None
        """The account-settings bank's stamp as last folded in here. A save in any window
        bumps it, and every window's next poll adopts the account's new settings -- one
        memory for the machine, never a per-profile copy."""
        self._fills_stamp: int | None = None
        self._idle_clocks: dict[str, tuple[float, bool]] = {}
        """Each account's idle anchor (the guard state's ``last_fill`` section): the
        newest fill and True, or first-watched and False for an account that has never
        filled. Re-read when any profile saves guard state: what the days-idle badges
        and the startup inactivity warning count from."""
        self._idle_from: float | None = None
        """When the first state poll ran: the startup inactivity warning rides the poll
        for its first two minutes, then the badges alone carry the story."""

    def attach(self, window: webview.Window) -> None:
        self._window = window

    def _refresh_shared(self) -> None:
        """Fold in what another profile's window saved since the last poll: account names
        (into the config) and guard rules (into the live doc, the file winning per key --
        every local edit saves at once, so memory never holds anything newer than the file).
        Called from the polls that read them."""
        shared_data.refresh_names(self._cfg)
        self._refresh_policies()
        self._refresh_last_fills()
        try:
            stamp = shared_db.get().stamp(shared_db.GUARDS)
        except sqlite3.Error:
            return
        if stamp == self._guards_stamp:
            return
        self._guards_stamp = stamp
        fresh = guards_model.load()
        self._guards_doc.accounts.update(fresh.accounts)
        # Wholesale, not update(): a template edit always saves at once, so memory never
        # holds one the file lacks -- except one another window just deleted, which this
        # replacement is what lets go of.
        self._guards_doc.templates = dict(fresh.templates)

    def _refresh_policies(self) -> None:
        """Adopt account settings banked since the last poll -- by another window, or by
        this one, whose own save then reads back as already current and changes nothing.

        An account's settings are one memory for the whole machine, so a terminal here
        holding that account takes the newest save. The swap goes through the engine like
        any other settings edit, so open copies stay managed; only the policy block moves,
        and the broker facts and the live-trading consent stay the terminal's own, exactly
        as on an account switch."""
        try:
            stamp = shared_db.get().stamp(shared_db.POLICIES)
        except sqlite3.Error:
            return
        if stamp == self._policies_stamp:
            return
        self._policies_stamp = stamp
        changed = False
        for tcfg in list(self._cfg.terminals.values()):
            restored, hit = config_mod.restore_policy(tcfg)
            if not hit:
                continue
            if config_mod.snapshot_policy(restored) == config_mod.snapshot_policy(tcfg):
                continue
            if self._engine.apply_settings(restored) is None:
                log.info(
                    "settings for %s (%s) caught up with the account's newest save",
                    self._cfg.display_name(tcfg.terminal_id),
                    tcfg.terminal_id[:8],
                )
                changed = True
        if changed:
            self._persist()

    def _refresh_last_fills(self) -> None:
        """Adopt the newest fill times when any profile's save moved the guard state --
        one cheap SELECT against the stamp, the way every shared store is polled."""
        try:
            stamp = shared_db.get().stamp(shared_db.GUARD_STATE)
        except sqlite3.Error:
            return
        if stamp == self._fills_stamp:
            return
        self._fills_stamp = stamp
        self._idle_clocks = guards_book.idle_clocks()

    def _idle_of(self, key: str | None, now: float) -> tuple[int | None, str, bool]:
        """How many whole days this account has sat idle, the tier the badge earns for
        it ('' while quiet, 'yellow' from IDLE_AMBER_DAYS, 'red' from IDLE_RED_DAYS),
        and whether the clock counts from a real fill (False: never filled, counting
        from first sight -- the firm's timer started at purchase, so the badge must
        not stay blank). An account the copier has never watched has no clock."""
        if key is None:
            return None, "", True
        held = self._idle_clocks.get(key)
        if held is None:
            return None, "", True
        anchor, filled = held
        days = max(0, int((now - anchor) // 86400.0))
        tier = "red" if days >= IDLE_RED_DAYS else "yellow" if days >= IDLE_AMBER_DAYS else ""
        return days, tier, filled

    def _idle_events(self, now: float) -> list[dict[str, Any]]:
        """A once-per-start warning for accounts drifting toward a 30-day inactivity
        rule -- the rotation backstop's loud half. Carried by the state poll for its
        first two minutes and toasted once by the page (the problem-events pattern);
        after that the cards' idle badges carry it quietly."""
        if self._idle_from is None:
            self._idle_from = now
        if now - self._idle_from > 120.0:
            return []
        self._refresh_last_fills()
        said: list[str] = []
        for key, (anchor, filled) in sorted(self._idle_clocks.items()):
            days = int((now - anchor) // 86400.0)
            if days >= IDLE_WARN_DAYS:
                said.append(
                    f"{self._account_name(key)} ({days}d{'' if filled else ', no fill yet'})"
                )
        if not said:
            return []
        count = len(said)
        return [
            {
                "key": "idle|" + ",".join(said),
                "text": f"{count} account{'' if count == 1 else 's'} idle "
                f"{IDLE_WARN_DAYS}+ days: {', '.join(said)}",
            }
        ]

    # --- window chrome ----------------------------------------------------------------------

    def _hwnd(self) -> int | None:
        try:
            if self._window is None:
                return None
            # ``native`` is the WinForms form; pywebview types it as None until shown.
            return int(self._window.native.Handle.ToInt64())  # type: ignore[attr-defined]
        except Exception:
            return None

    def win_minimize(self) -> None:
        if self._window is not None:
            self._window.minimize()

    def _on_ui(self, fn: Callable[[], None]) -> None:
        """Run ``fn`` on the thread that owns the window. The bridge calls arrive on
        worker threads, and both ReleaseCapture and the modal move loop belong to the UI
        thread; BeginInvoke rather than Invoke, so a drag's whole move loop does not hold
        a bridge worker hostage."""
        try:
            from System import Action  # pythonnet, loaded with webview

            self._window.native.BeginInvoke(Action(fn))  # type: ignore[union-attr]
        except Exception:
            log.debug("could not reach the UI thread", exc_info=True)

    def win_drag(self) -> None:
        """The title bar's drag, as a native move loop: fluid, and it snaps at edges."""
        hwnd = self._hwnd()
        if hwnd is not None:
            self._on_ui(lambda: winframe.begin_drag(hwnd))

    def win_resize(self, edge: str) -> None:
        hwnd = self._hwnd()
        edge = str(edge)
        if hwnd is not None:
            self._on_ui(lambda: winframe.begin_resize(hwnd, edge))

    def _is_maximized(self) -> bool:
        """The window's real state: a drag to the top edge maximizes natively, so a flag
        of our own would go stale the first time that happens."""
        try:
            from System.Windows.Forms import FormWindowState  # pythonnet, loaded with webview

            return bool(self._window.native.WindowState == FormWindowState.Maximized)  # type: ignore[union-attr]
        except Exception:
            return self._maximized

    def win_toggle_max(self) -> None:
        if self._window is None:
            return
        if self._is_maximized():
            self._window.restore()
            self._maximized = False
        else:
            self._fit_maximized_bounds()
            self._window.maximize()
            self._maximized = True

    def _fit_maximized_bounds(self) -> None:
        """Make maximize behave like a titled window's, taskbar and all.

        pywebview's Windows backend is a borderless WinForms form, and a borderless form
        maximizes over the whole screen rather than the working area. The shell then treats
        it as a fullscreen app and suppresses the taskbar -- even an auto-hidden one stops
        revealing on hover. Capping ``MaximizedBounds`` at the monitor's working area
        restores the normal behaviour; with an auto-hidden taskbar the working area IS the
        whole screen, so a two-pixel seam is left at the bottom to keep the shell from
        calling it fullscreen. Recomputed on every maximize, because the window may have
        been dragged to another monitor since the last one.
        """
        try:
            from System import Action  # pythonnet namespaces, importable once webview is up
            from System.Drawing import Rectangle
            from System.Windows.Forms import Screen

            form = self._window.native if self._window is not None else None
            if form is None:
                return

            def apply() -> None:
                screen = Screen.FromControl(form)
                area = screen.WorkingArea
                if area == screen.Bounds:
                    area = Rectangle(area.X, area.Y, area.Width, area.Height - 2)
                form.MaximizedBounds = area

            form.Invoke(Action(apply))
        except Exception as exc:
            log.debug("could not fit the maximized bounds: %r", exc)

    def win_close(self) -> None:
        if self._window is not None:
            self._window.destroy()

    # --- reading ----------------------------------------------------------------------------

    def state(self, symbol: str, _timeframe: str = "", watch: str = "") -> dict[str, Any]:
        """Everything the page redraws from, in one call per poll.

        Asking is part of reading, exactly as with the engine's own accessors: the ticket's
        symbol and the watch strip's are put on the feed's watch here, so their quotes start
        flowing while the person is still typing (or stalking). ``watch`` is the strip,
        comma-joined -- the page owns the list and restates it per poll, exactly as it does
        the ticket's symbol.
        """
        engine = self._engine
        cfg = self._cfg
        symbol = (symbol or "").strip().upper()
        watched = [w for w in (s.strip().upper() for s in (watch or "").split(",")) if w]
        engine.watch_direct(([symbol] if symbol else []) + watched or None)
        quote = engine.direct_quote(symbol) if symbol else None
        watch_rows = []
        for name in watched:
            wq = engine.direct_quote(name)
            watch_rows.append(
                {
                    "symbol": name,
                    "bid": wq.bid if wq is not None else None,
                    "ask": wq.ask if wq is not None else None,
                }
            )

        feed_tid = engine.direct_feed()
        now = time.time()
        quotes: dict[str, Any] = {}
        positions = engine.direct_positions()
        for p in positions:
            if p.symbol not in quotes:
                quotes[p.symbol] = engine.direct_quote(p.symbol)
        statuses = engine.direct_copy_status()
        # Each live copy's own numbers ride on its status entry, for the dropdown the
        # book row unfolds into; a copy without them shows its state and dashes.
        copy_stats = _copy_stats(engine)
        for entries in statuses.values():
            for s in entries:
                if s["state"] == "live" and s["ticket"] is not None:
                    detail = copy_stats.get((s["tid"], s["ticket"]))
                    if detail is not None:
                        s["stats"] = detail
        breakevens = engine.direct_breakevens()
        partials = engine.direct_partials()
        risks = engine.direct_risks()
        tag_map = engine.direct_tags()
        rows = [
            _position_row(
                p,
                quotes[p.symbol].bid if quotes[p.symbol] else None,
                quotes[p.symbol].ask if quotes[p.symbol] else None,
                statuses.get(p.ticket, []),
                breakevens.get(p.ticket, 0.0),
                tag_map.get(p.ticket, ()),
                partials.get(p.ticket),
                risks.get(p.ticket, 0.0),
            )
            for p in positions
        ]
        rows += [_order_row(o, now) for o in engine.direct_orders()]

        health = engine.health()
        # Hidden slaves are never spawned, so the denominator is the cards', not the
        # config's -- the bar and the Terminals page must tell one story.
        receiving, assigned = self._receiving_count()
        sizing_rows, sizing_resting = self._sizing()
        return {
            "profile": active_profile(),
            "direct": engine.direct_mode(),
            "copying": cfg.copying_enabled,
            "dryRun": cfg.dry_run,
            "slaves": assigned,
            "receiving": receiving,
            "feed": cfg.display_name(feed_tid) if feed_tid is not None else None,
            "quote": {"bid": quote.bid, "ask": quote.ask} if quote is not None else None,
            "watch": watch_rows,
            "book": rows,
            "sizing": sizing_rows,
            "sizingResting": sizing_resting,
            "guardEvents": self._guard_events(now),
            "problemEvents": self._problem_events(now),
            "idleEvents": self._idle_events(now),
            "workersLive": health["live"],
            "workersTotal": health["supervised"],
        }

    def _guard_events(self, now: float) -> list[dict[str, Any]]:
        """The last couple of minutes of guard actions on any account, so the page can
        toast each one as it happens: a declined copy must say so where the trade was
        placed, not wait on the Guards page until the person goes looking."""
        out: list[dict[str, Any]] = []
        for a in self._engine.recent_guard_actions(now - 120.0):
            out.append(
                {
                    "key": f"{a.ts:.3f}|{a.terminal_id}|{a.rule_id}|{a.action}|{a.master_ticket}",
                    "slave": self._cfg.display_name(a.terminal_id),
                    "rule": a.rule,
                    "action": a.action,
                    "trade": f"#{a.master_ticket} {a.symbol} {a.label}".strip()
                    if a.master_ticket is not None
                    else "",
                    "detail": a.detail,
                }
            )
        return out

    def _problem_events(self, now: float) -> list[dict[str, Any]]:
        """The last couple of minutes of plain per-slave failures -- a broker refusal, a
        link failure, a copy never answered -- with no guard behind them, so each one
        toasts where the person is instead of only reaching the log. (A minimum-lot
        sizing refusal was the live case that only the log saw.)"""
        out: list[dict[str, Any]] = []
        for s in self._engine.recent_problems(now - 120.0):
            out.append(
                {
                    "key": f"{s.ts:.3f}|{s.terminal_id}|{s.master_ticket}|{s.action}|{s.outcome}",
                    "slave": self._cfg.display_name(s.terminal_id),
                    "did": s.action,
                    "trade": f"#{s.master_ticket} {s.symbol} {s.label}".strip(),
                    "detail": s.slave,
                }
            )
        return out

    def _sizing(self) -> tuple[list[dict[str, Any]], int]:
        """Each enabled slave's name and risk budget, for the ticket's sizing line --
        and how many slaves sit this order out because their bin rests.

        The budget is exact -- it is the same arithmetic the engine sizes with. The lots the
        page derives from it are an estimate (the slave's own terminal prices the stop
        distance and adds commission), and the page says so. A resting slave gets no row:
        sizing an order it will never take would be the counts' lie all over again.
        """
        out: list[dict[str, Any]] = []
        resting = 0
        bins_doc = self._bin_store.current()
        for view in self._engine.views():
            tcfg = view.cfg
            if tcfg.role is not Role.SLAVE or not tcfg.enabled or tcfg.hidden:
                continue
            if bins_doc.resting(account_key(tcfg.last_login, tcfg.last_server)):
                resting += 1
                continue
            budget: float | None
            if tcfg.sizing_mode is SizingMode.FIXED_CASH_RISK:
                budget = tcfg.risk_cash
                said = f"{tcfg.risk_cash:g} cash"
            else:
                balance = view.snapshot.balance if view.snapshot is not None else None
                budget = None if balance is None else balance * tcfg.risk_percent / 100.0
                said = f"{tcfg.risk_percent:g}%"
            out.append(
                {
                    "name": self._cfg.display_name(tcfg.terminal_id),
                    "budget": budget,
                    "risk": said,
                }
            )
        return out, resting

    def rates(self, symbol: str, timeframe: str) -> dict[str, Any]:
        symbol = (symbol or "").strip().upper()
        tf = _TIMEFRAMES.get(timeframe, CHART_TIMEFRAMES[1][1])
        if not symbol:
            return {"candles": [], "error": None, "waiting": False}
        result = self._engine.direct_rates(symbol, tf)
        if result is None:
            return {"candles": [], "error": None, "waiting": True}
        if result.error is not None:
            return {"candles": [], "error": result.error, "waiting": False}
        meta = result.meta
        return {
            "candles": [
                {"time": c.ts, "open": c.open, "high": c.high, "low": c.low, "close": c.close}
                for c in result.candles
            ],
            "meta": {
                "digits": meta.digits,
                "point": meta.point,
                "valuePerUnit": meta.value_per_unit,
            }
            if meta is not None
            else None,
            "error": None,
            "waiting": False,
        }

    # --- acting -----------------------------------------------------------------------------

    def place(self, ticket: dict[str, Any]) -> dict[str, Any]:
        """Write the page's ticket into the book. The book rules on it, not the page: the
        page's own validation only keeps the button honest, and anything it missed comes
        back here as the refusal to show."""
        try:
            symbol = str(ticket["symbol"]).strip().upper()
            side = str(ticket["side"])
            kind = str(ticket["kind"])
            sl = float(ticket["sl"])
            tp = float(ticket.get("tp") or 0.0)
            entry = float(ticket.get("entry") or 0.0)
            expiry_min = float(ticket.get("expiryMinutes") or 0.0)
        except (KeyError, TypeError, ValueError):
            return _no("the ticket did not read; check its numbers")
        direction = PositionType.BUY if side == "buy" else PositionType.SELL
        if kind == "market":
            why = self._engine.place_direct_market(symbol, direction, _NOMINAL_LOTS, sl, tp)
        else:
            order_type = _ORDER_TYPES.get((side, kind))
            if order_type is None:
                return _no(f"unknown order kind {kind!r}")
            expiration = int(time.time() + expiry_min * 60) if expiry_min > 0 else 0
            why = self._engine.place_direct_pending(
                symbol, order_type, _NOMINAL_LOTS, entry, sl, tp, expiration
            )
        if why is not None:
            return _no(why)
        what = "Opened" if kind == "market" else "Resting"
        return _ok(f"{what} {symbol}; copies follow on the next tick.")

    def symbol_search(self, query: str) -> dict[str, Any]:
        """Symbols matching what is typed, from the feed broker's own catalog (pushed once
        per connection by its worker), as clean base names: what every slave resolves from.
        Prefix matches first, then anywhere-in-the-name; a dozen at most. The engine does
        the cleaning, with the same pipeline the ticket's own names go through, so a pick
        here and a typed name land on the same book key."""
        q = str(query).strip().upper()
        names = list(self._engine.feed_clean_names())
        if not q:
            return {"symbols": names[:12], "known": len(names)}
        starts = [n for n in names if n.startswith(q)]
        contains = [n for n in names if q in n and not n.startswith(q)]
        return {"symbols": (starts + contains)[:12], "known": len(names)}

    def close(self, ticket: int) -> dict[str, Any]:
        return self._did(self._engine.close_direct(int(ticket)), f"Closed #{ticket}")

    def cancel(self, ticket: int) -> dict[str, Any]:
        return self._did(self._engine.cancel_direct(int(ticket)), f"Cancelled #{ticket}")

    def partial_close(self, ticket: int, percent: Any) -> dict[str, Any]:
        try:
            pct = float(percent)
        except (TypeError, ValueError):
            return _no("give the percent to close, such as 50")
        why = self._engine.partial_close_direct(int(ticket), pct)
        return self._did(why, f"Closed {pct:g}% of #{ticket}")

    def breakeven_at(self, ticket: int, price: Any) -> dict[str, Any]:
        """Arm a breakeven price on a direct position -- once the feed touches it, each copy
        moves its stop to its own fill plus its own costs -- or clear it with 0."""
        try:
            at = float(price)
        except (TypeError, ValueError):
            return _no("give the price that should trigger the breakeven")
        ticket = int(ticket)
        why = self._engine.set_direct_breakeven_at(ticket, at)
        if why is not None:
            return _no(why)
        if not at:
            return _ok(f"Disarmed #{ticket}'s breakeven.")
        return _ok(
            f"Armed #{ticket}: once the price touches {at:g}, "
            "each copy's stop moves to its own fill plus its own costs."
        )

    def breakeven_at_r(self, ticket: int, r: Any) -> dict[str, Any]:
        """Arm a breakeven at a profit of ``r`` R: the multiple is priced off the trade's
        opening stop distance and armed as the price it resolves to."""
        try:
            mult = float(r)
        except (TypeError, ValueError):
            return _no("give the R multiple that should trigger the breakeven, such as 1")
        ticket = int(ticket)
        why = self._engine.set_direct_breakeven_r(ticket, mult)
        if why is not None:
            return _no(why)
        at = self._engine.direct_breakevens().get(ticket, 0.0)
        return _ok(
            f"Armed #{ticket}: once the price touches {at:g} ({mult:g}R), "
            "each copy's stop moves to its own fill plus its own costs."
        )

    def breakeven_now(self, ticket: int) -> dict[str, Any]:
        """Move a direct position's stop to breakeven right now: the book's to its entry,
        and each copy's to its own fill plus its own costs -- never the bare entry, which
        on a copy that filled worse would still lose, commissions included."""
        ticket = int(ticket)
        why = self._engine.direct_breakeven_now(ticket)
        if why is not None:
            return _no(why)
        return _ok(
            f"#{ticket} is at breakeven: the book's stop at its entry, and each copy's "
            "moves to its own fill plus its own costs."
        )

    def partial_at(self, ticket: int, price: Any, percent: Any) -> dict[str, Any]:
        """Arm a partial close at a price on a direct position -- once the feed touches
        it, that percent closes and every copy mirrors the fraction -- or clear the arm
        with a zero price."""
        try:
            at = float(price)
            pct = float(percent or 0.0)
        except (TypeError, ValueError):
            return _no("give the trigger price and the percent to close, such as 50")
        ticket = int(ticket)
        why = self._engine.set_direct_partial_at(ticket, at, pct)
        if why is not None:
            return _no(why)
        if not at:
            return _ok(f"Disarmed #{ticket}'s partial.")
        return _ok(
            f"Armed #{ticket}: once the price touches {at:g}, {pct:g}% closes "
            "and every copy mirrors the same fraction."
        )

    def partial_at_r(self, ticket: int, r: Any, percent: Any) -> dict[str, Any]:
        """Arm a partial close at a profit of ``r`` R, priced like the breakeven's R."""
        try:
            mult = float(r)
            pct = float(percent or 0.0)
        except (TypeError, ValueError):
            return _no("give the R multiple and the percent to close, such as 1 and 50")
        ticket = int(ticket)
        why = self._engine.set_direct_partial_r(ticket, mult, pct)
        if why is not None:
            return _no(why)
        at = self._engine.direct_partials().get(ticket, (0.0, 0.0))[0]
        return _ok(
            f"Armed #{ticket}: once the price touches {at:g} ({mult:g}R), {pct:g}% closes "
            "and every copy mirrors the same fraction."
        )

    def exit_at_entry(self, ticket: int) -> dict[str, Any]:
        """Move a direct position's target to a breakeven exit: the way out of a trade
        whose reason has gone -- a price that comes back to the entry takes it out at
        nothing lost. Each copy rests at its own fill plus its own costs; the ticket's
        target sits at the farthest of those levels. The stop stays. Best effort all
        the way down: a feed already at or past the farthest level means the engine
        closes the position outright, and a copy whose own broker's price is past its
        level is closed at market by its worker."""
        ticket = int(ticket)
        why = self._engine.direct_exit_at_entry(ticket)
        if why is not None:
            return _no(why)
        p = next((p for p in self._engine.direct_positions() if p.ticket == ticket), None)
        if p is None:
            # The feed had already reached the level, so the engine took the exit the
            # target was for: closed, at breakeven or better.
            return _ok(
                f"#{ticket} was already at its breakeven level, so it was closed at "
                "market -- out at nothing lost. Every copy follows."
            )
        at = f" at {p.tp:g}" if p.tp else ""
        return _ok(
            f"#{ticket}'s target now waits{at}: back to the entry and it is "
            "out at nothing lost, each copy at its own cost-covered level."
        )

    def flatten(self) -> dict[str, Any]:
        """Close every position and cancel every resting order; the page confirms first."""
        count = self._engine.flatten_direct()
        if count == 0:
            return _no("nothing was open or resting")
        return _ok(
            f"closed everything: {count} position(s) and order(s); copies follow on the next tick."
        )

    def modify_position(self, ticket: int, sl: float, tp: float) -> dict[str, Any]:
        why = self._engine.modify_direct(int(ticket), float(sl), float(tp or 0.0))
        return self._did(why, f"Moved #{ticket}")

    def modify_order(self, ticket: int, entry: float, sl: float, tp: float) -> dict[str, Any]:
        ticket = int(ticket)
        order = next((o for o in self._engine.direct_orders() if o.ticket == ticket), None)
        expiry = order.expiration_utc if order is not None else 0
        why = self._engine.modify_direct_order(
            ticket, float(entry), float(sl), float(tp or 0.0), expiry
        )
        return self._did(why, f"Moved #{ticket}")

    def toggle_halt(self) -> dict[str, Any]:
        """The title bar's one button: stop everything copying, or let it again."""
        cfg = self._cfg
        if not cfg.copying_enabled:
            if not cfg.slaves:
                return _no("no slaves to copy to; assign one first")
            if cfg.mode is not AppMode.TRADING and cfg.master is None:
                return _no("no master designated; this profile copies one")
            cfg.copying_enabled = True
        else:
            cfg.copying_enabled = False
        try:
            config_mod.save(cfg)
        except OSError as exc:
            log.exception("config save failed")
            cfg.copying_enabled = not cfg.copying_enabled
            return _no(f"could not save config: {exc}")
        self._engine.sync()
        return _ok("Copying resumed." if cfg.copying_enabled else "Halted.")

    @staticmethod
    def _did(why: str | None, done: str) -> dict[str, Any]:
        if why is not None:
            return _no(why)
        return _ok(f"{done}; copies follow on the next tick.")

    # --- the terminals page -----------------------------------------------------------------

    def _persist(self) -> str | None:
        """Save the config and wake the engine, exactly as the TUI's _persist_and_sync does.
        Returns why the save failed, or None; the engine syncs either way, so what the person
        was told happened is at least true for this run."""
        why: str | None = None
        try:
            config_mod.save(self._cfg)
        except OSError as exc:
            log.exception("config save failed")
            why = f"could not save config: {exc}"
        self._engine.sync()
        return why

    def _guard_info(self, terminal_id: str) -> dict[str, Any]:
        """The card's guard corner: the TUI's guard_badge wording, plus how many rules are on."""
        report = self._engine.guard_report(terminal_id)
        live = [r for r in report.rules if r.level is not Level.OFF]
        text, tone = "", ""
        if report.holding_back:
            text, tone = "GUARD: NO NEW TRADES", "red"
        else:
            worst = report.worst
            if worst is not None and worst.level is not Level.OK:
                if worst.level is Level.BREACHED:
                    text, tone = "GUARD BREACHED", "red"
                else:
                    said = f" {worst.fraction:.0%}" if worst.fraction is not None else ""
                    text, tone = f"GUARD{said}", "yellow"
        return {"rules": len(live), "text": text, "tone": tone}

    def _card(self, view: Any, holds: dict[str, str]) -> dict[str, Any]:
        cfg = self._cfg
        tcfg = view.cfg
        tid = tcfg.terminal_id
        info = row_info(
            view,
            timeout_s=cfg.heartbeat_timeout_s,
            hold_reason=holds.get(tid),
            display_name=cfg.display_name(tid),
        )
        is_slave = tcfg.role is Role.SLAVE
        badge_text, badge_tier = slave_badge(info, cfg.dry_run) if is_slave else ("", "")
        snap = view.snapshot
        margin_used: float | None = None
        margin_tier: str | None = None
        if snap is not None:
            gauge = margin_gauge(snap)
            margin_used = gauge.used_fraction
            margin_tier = gauge.level_tier
        risk: str | None = None
        if is_slave:
            # The TUI card's wording (cards.risk_text): $ only where it reads naturally.
            if tcfg.sizing_mode is SizingMode.FIXED_CASH_RISK:
                mark = (
                    "$" if (info.currency or "").upper() in ("USD", "AUD", "CAD", "NZD", "") else ""
                )
                risk = f"risk {mark}{tcfg.risk_cash:,g}" + ("" if mark else f" {info.currency}")
            else:
                risk = f"risk {tcfg.risk_percent:g}%"
        key = account_key(tcfg.last_login, tcfg.last_server)
        # Two depths of "not ours": assignedBy means another profile's assignment holds
        # the install itself -- nothing can be done with it here, switching included --
        # while ownedBy alone means only the account is foreign, and logging into a
        # different account remains the documented way out.
        assigned_by = ownership.assigned_elsewhere(tcfg)
        owned_by = assigned_by or ownership.owned_elsewhere_for(tcfg)
        # Whether the owning profile's window is open decides what the card may offer:
        # open means the change is made there, closed means Take ownership is the door.
        owner_open = owned_by is not None and profiles_mod.is_running(owned_by)
        idle_days, idle_tier, idle_fill = self._idle_of(key, time.time())
        return {
            "tid": tid,
            "name": info.label,
            "accountName": cfg.account_names.get(key) if key is not None else None,
            "role": str(tcfg.role),
            "statusText": info.status_text,
            # The full sentence rides separately: the card's state word stays short and the
            # info line carries the story ("the terminal is in use by profile 'x'").
            "claimRefused": view.claim_refused,
            "ownedBy": owned_by,
            "assignedBy": assigned_by,
            "ownerOpen": owner_open,
            "tier": info.tier,
            "login": info.login,
            "server": info.server,
            "balance": info.balance,
            "equity": info.equity,
            "floatingPl": info.floating_pl,
            "currency": info.currency,
            "openTrades": info.open_trades,
            "paused": info.paused,
            "holdReason": info.hold_reason,
            "demoBlocked": info.demo_guard_blocked,
            "badge": badge_text,
            "badgeTier": badge_tier,
            "isCtrader": tcfg.is_ctrader,
            "hasExe": tcfg.exe_path is not None,
            "running": (
                tcfg.role is Role.UNASSIGNED
                and not tcfg.is_ctrader
                and tcfg.exe_path is not None
                and self._terminal_running(tcfg)
            ),
            "loggingIn": tid in self._logging_in,
            "canSwitch": assigned_by is None and self._can_switch_account(tcfg),
            "usable": tcfg.usable,
            "enabled": tcfg.enabled,
            "allowLive": tcfg.allow_live_trading,
            "orphans": tid in holds and bool(self._engine.orphans(tid)),
            "guard": self._guard_info(tid) if is_slave else None,
            "risk": risk,
            "marginUsed": margin_used,
            "marginTier": margin_tier,
            "idleDays": idle_days,
            "idleTier": idle_tier,
            "idleFill": idle_fill,
            "resting": self._bin_store.current().resting(key),
        }

    def _receiving_count(self) -> tuple[int, int]:
        """How many assigned slaves would take a new trade right now, and how many
        exist. The honest number behind "feeds N slaves" and the status bar: a slave
        counts only when its worker is up and nothing slave-side stands in the way --
        a resting bin, a pause, a hold, the demo guard. Mirrors the card state word's
        'copying' arm, so every count agrees with the cards beside it."""
        cfg = self._cfg
        holds = self._engine.holds()
        bins_doc = self._bin_store.current()
        total = receiving = 0
        for view in self._engine.views():
            tcfg = view.cfg
            if tcfg.role is not Role.SLAVE or tcfg.hidden:
                continue
            total += 1
            tid = tcfg.terminal_id
            info = row_info(
                view,
                timeout_s=cfg.heartbeat_timeout_s,
                hold_reason=holds.get(tid),
                display_name=cfg.display_name(tid),
            )
            down = info.tier in ("serious", "critical", "muted") or (
                info.tier == "warning" and not info.hold_reason
            )
            key = account_key(tcfg.last_login, tcfg.last_server)
            if not (
                down
                or view.claim_refused
                or tid in self._logging_in
                or info.demo_guard_blocked
                or info.hold_reason
                or info.paused
                or bins_doc.resting(key)
            ):
                receiving += 1
        return receiving, total

    def terminals_state(self) -> dict[str, Any]:
        """Everything the Terminals page redraws from, in one call per poll."""
        self._refresh_shared()
        engine = self._engine
        cfg = self._cfg
        holds = engine.holds()
        master: dict[str, Any] | None = None
        slaves: list[dict[str, Any]] = []
        detected: list[dict[str, Any]] = []
        parked: list[dict[str, Any]] = []
        for view in engine.views():
            if view.cfg.hidden:
                # No card: a hidden terminal is not spawned, so there is nothing live to
                # draw. The Hidden flyout in the DETECTED zone's header lists it to unhide.
                key = account_key(view.cfg.last_login, view.cfg.last_server)
                parked.append(
                    {
                        "tid": view.cfg.terminal_id,
                        "name": cfg.display_name(view.cfg.terminal_id),
                        "role": str(view.cfg.role),
                        "account": key,
                    }
                )
                continue
            card = self._card(view, holds)
            if view.cfg.role is Role.MASTER:
                master = card
            elif view.cfg.role is Role.SLAVE:
                slaves.append(card)
            else:
                detected.append(card)
        virtual: dict[str, Any] | None = None
        if cfg.mode is AppMode.TRADING:
            feed_tid = engine.direct_feed()
            virtual = {
                "feed": cfg.display_name(feed_tid) if feed_tid is not None else None,
                "positions": len(engine.direct_positions()),
                "orders": len(engine.direct_orders()),
            }
        # The rotation's headline, for the glance panel under the master zone: which
        # bin is live, how many terminals it holds and how long it has, so the page
        # explains its own RESTING pills. The bins are the machine's, not the mode's,
        # so a terminal-master profile gets the same story.
        doc = self._bin_store.current()
        rot = doc.rotation
        glance: dict[str, Any] | None = None
        if rot.active is not None and rot.active in doc.bins:
            now = time.time()
            days_left: int | None = None
            due = False
            if rot.activated_at is not None:
                # The period ticks by local calendar day, like the firms' inactivity
                # clocks: day 1 is the activation day, and "due" begins at midnight
                # after the period's last day, whatever hour the click was.
                day_now = bins_mod.period_day(rot.activated_at, now)
                days_left = max(0, doc.period_days - day_now + 1)
                due = bins_mod.period_up(rot.activated_at, doc.period_days, now)
            # When the period is up, the panel also says what to do about it: the
            # next bin by the banner's own ordering, so the advice here and the
            # Rotation page never disagree. Computed only while due -- the facts
            # walk the stores and the fleet is small, but the poll is 1 s.
            next_name: str | None = None
            if due and not rot.retired and rot.waking is None:
                order = binner.ordering(doc.bins, self._bin_facts(doc, now), rot.active)
                if order and order[0] in doc.bins:
                    next_name = doc.bins[order[0]].name
            glance = {
                "bin": doc.bins[rot.active].name,
                "terminals": len(doc.bins[rot.active].members),
                "retired": rot.retired,
                "daysLeft": days_left,
                "due": due,
                "auto": doc.auto_handover,
                "waking": rot.waking is not None,
                "next": next_name,
            }
        return {
            "master": master,
            "virtual": virtual,
            "slaves": slaves,
            "receiving": self._receiving_count()[0],
            "rotation": glance,
            "detected": detected,
            "parked": parked,
            "dryRun": cfg.dry_run,
            "copying": cfg.copying_enabled,
            "hasMaster": virtual is not None or master is not None,
        }

    def assign_master(self, tid: str) -> dict[str, Any]:
        tid = str(tid)
        if tid not in self._cfg.terminals:
            return _no("that terminal is gone; rescan")
        refusal = role_actions.set_master(self._cfg, tid)
        if refusal is not None:
            return _no(refusal)
        why = self._persist()
        if why is not None:
            return _no(why)
        return _ok(f"master: {self._cfg.display_name(tid)}")

    def assign_slave(self, tid: str) -> dict[str, Any]:
        tid = str(tid)
        if tid not in self._cfg.terminals:
            return _no("that terminal is gone; rescan")
        refusal = role_actions.set_slave(self._cfg, tid)
        if refusal is not None:
            return _no(refusal)
        why = self._persist()
        if why is not None:
            return _no(why)
        name = self._cfg.display_name(tid)
        return _ok(f"{name} is now a slave; it connects on the next tick.")

    def unassign_stake(self, tid: str) -> dict[str, Any]:
        """What unassigning would give up, for the page to show before anything happens.
        The engine checks again at the moment of commitment; this is only the asking."""
        tid = str(tid)
        if tid not in self._cfg.terminals:
            return _no("that terminal is gone; rescan")
        stake = self._engine.copies_at_stake(tid)
        if stake is None:
            return _no("its open copies could not be read, so they cannot be given up safely")
        out = [
            {
                "tid": slave_tid,
                "name": self._cfg.display_name(slave_tid),
                "copies": [
                    {
                        "masterTicket": c.master_ticket,
                        "slaveTicket": c.slave_ticket,
                        "symbol": c.symbol,
                        "volume": c.volume,
                        "resting": c.resting,
                    }
                    for c in held
                ],
            }
            for slave_tid, held in stake.items()
        ]
        return {"ok": True, "stake": out}

    def unassign(self, tid: str, agreed: dict[str, list[int]] | None = None) -> dict[str, Any]:
        """Commit the unassign. ``agreed`` is what the person was shown and said yes to,
        per slave the master tickets, exactly as the engine re-checks it."""
        tid = str(tid)
        if tid not in self._cfg.terminals:
            return _no("that terminal is gone; rescan")
        name = self._cfg.display_name(tid)
        was_master = self._cfg.terminals[tid].role is Role.MASTER
        swept = [t.terminal_id for t in self._cfg.slaves] if was_master else []
        orphan = (
            {str(t): [int(n) for n in tickets] for t, tickets in agreed.items()} if agreed else None
        )
        refusal = self._engine.unassign(tid, orphan=orphan)
        if refusal is not None:
            return _no(f"{name} was not unassigned: {refusal}")
        why = self._persist()
        if why is not None:
            return _no(why)
        message = f"{name} unassigned."
        if swept:
            names = ", ".join(self._cfg.display_name(t) for t in swept)
            message = f"Master unassigned; also unassigned slave(s) left with no master: {names}"
        if orphan:
            total = sum(len(t) for t in orphan.values())
            message += f" {total} cop{'y' if total == 1 else 'ies'} orphaned: they stay open and are no longer managed."
        return _ok(message)

    def hide_terminal(self, tid: str, agreed: dict[str, list[int]] | None = None) -> dict[str, Any]:
        """Park this terminal: no connection, no copies, never the feed, no card -- its role
        and settings kept for unhiding. The ask about stranded copies is the unassign's
        (the page reuses :meth:`unassign_stake` for it), re-checked by the engine here."""
        tid = str(tid)
        if tid not in self._cfg.terminals:
            return _no("that terminal is gone; rescan")
        name = self._cfg.display_name(tid)
        orphan = (
            {str(t): [int(n) for n in tickets] for t, tickets in agreed.items()} if agreed else None
        )
        refusal = self._engine.hide_terminal(tid, orphan=orphan)
        if refusal is not None:
            return _no(f"{name} was not hidden: {refusal}")
        why = self._persist()
        if why is not None:
            return _no(why)
        message = (
            f"{name} hidden: disconnected, settings kept. Find it under Hidden, next to Rescan."
        )
        if orphan:
            total = sum(len(t) for t in orphan.values())
            message += (
                f" {total} cop{'y' if total == 1 else 'ies'} orphaned: they stay open and "
                "are no longer managed."
            )
        return _ok(message)

    def unhide_terminal(self, tid: str) -> dict[str, Any]:
        tid = str(tid)
        if tid not in self._cfg.terminals:
            return _no("that terminal is gone; rescan")
        refusal = self._engine.unhide_terminal(tid)
        if refusal is not None:
            return _no(refusal)
        why = self._persist()
        if why is not None:
            return _no(why)
        name = self._cfg.display_name(tid)
        return _ok(f"{name} is back; it connects on the next tick if it has a role.")

    def take_ownership(self, tid: str) -> dict[str, Any]:
        """The deliberate takeover: this profile becomes the owner of the terminal and
        the account it holds. The page asks first, in exactly these words -- the profile
        that had them loses them, and any copies it held stay open, unmanaged.

        Only a *closed* profile can be taken from: while the owner's window is open, the
        change belongs in that window -- unassign or hide it there -- never yanked from
        this one. The owner check is live (an OS lock that dies with its process), so a
        crashed window never blocks a takeover.
        """
        tid = str(tid)
        tcfg = self._cfg.terminals.get(tid)
        if tcfg is None:
            return _no("that terminal is gone; rescan")
        if not ownership.keys_of(tcfg):
            return _no("this terminal has nothing to take; log it in first")
        who = ownership.owned_elsewhere_for(tcfg)
        if who is not None and profiles_mod.is_running(who):
            return _no(
                f"profile {who!r} is open right now; unassign or hide the terminal in "
                "that window, or close it and take ownership then"
            )
        name = self._cfg.display_name(tid)
        lost = ownership.force_take_for(tcfg)
        self._engine.sync()
        if lost is None:
            return _ok(f"{name} is this profile's now.")
        return _ok(
            f"{name} is this profile's now. Profile {lost!r} lost it; "
            "any copies it held stay open there, unmanaged."
        )

    def rename_account(self, tid: str, name: str) -> dict[str, Any]:
        """Name (or, given blank, unname) the account this terminal is last known to be logged
        into. Cosmetic and immediate -- no copies are at stake, as
        :func:`mt5copier.settings_edit.rename` itself explains -- and kept by account, not
        terminal, so the name follows a login to another terminal."""
        tid = str(tid)
        if tid not in self._cfg.terminals:
            return _no("that terminal is gone; rescan")
        tcfg = self._cfg.terminals[tid]
        key = account_key(tcfg.last_login, tcfg.last_server)
        who = ownership.owned_elsewhere(key)
        if who is not None:
            return _no(f"read-only: {key} is owned by profile {who!r}")
        refusal = rename(self._cfg, tid, str(name or ""))
        if refusal is not None:
            return _no(refusal)
        why = self._persist()
        if why is not None:
            return _no(why)
        stripped = str(name or "").strip()
        if stripped:
            return _ok(f"{key} is now called {stripped}.")
        return _ok(f"The name for {key} is cleared; it shows as its login again.")

    def set_pause(self, tid: str, paused: bool) -> dict[str, Any]:
        tid = str(tid)
        if tid not in self._cfg.terminals:
            return _no("that terminal is gone; rescan")
        name = self._cfg.display_name(tid)
        try:
            self._engine.set_paused(tid, bool(paused))
        except ValueError as exc:
            return _no(str(exc))
        why = self._persist()
        if why is not None:
            return _no(why)
        if paused:
            log.warning("%s paused: no new trades will be copied to it", name)
            return _ok(
                f"{name} paused: no new trades are copied to it. "
                "Copies it already holds are still closed, reduced and kept in sync."
            )
        log.warning("%s resumed", name)
        return _ok(
            f"{name} resumed: trades opened from now on are copied. "
            "Any opened while paused are not."
        )

    def reconnect(self, tid: str) -> dict[str, Any]:
        self._engine.reconnect(str(tid))
        return _ok("Reconnect requested.")

    def restart_worker(self, tid: str) -> dict[str, Any]:
        self._engine.restart(str(tid))
        return _ok("Worker restarted.")

    def acknowledge_orphans(self, tid: str) -> dict[str, Any]:
        tid = str(tid)
        if tid not in self._cfg.terminals:
            return _no("that terminal is gone; rescan")
        name = self._cfg.display_name(tid)
        count = self._engine.acknowledge_orphans(tid)
        if count == 0:
            return _ok(f"{name} has no unacknowledged orphans.")
        return _ok(
            f"Acknowledged {count} orphan(s) on {name}. They stay open and "
            "untracked; anything the master opened while it was held is not copied to it."
        )

    def live_override(self, tid: str, allow: bool) -> dict[str, Any]:
        """The demo-only guard's override: deliberate, logged as a warning, like the TUI's
        LiveDialog. The page asks before calling this; the engine applies it atomically."""
        tid = str(tid)
        if tid not in self._cfg.terminals:
            return _no("that terminal is gone; rescan")
        old = self._cfg.terminals[tid]
        who = ownership.owned_elsewhere_for(old)
        if who is not None:
            return _no(f"read-only: it is owned by profile {who!r}")
        allow = bool(allow)
        name = self._cfg.display_name(tid)
        if old.allow_live_trading == allow:
            return _ok(f"{name}: already so.")
        new: TerminalConfig = old.model_copy(update={"allow_live_trading": allow})
        refusal = self._engine.apply_settings(new)
        if refusal is not None:
            return _no(refusal)
        log.warning(
            "settings changed for %s (%s): %s",
            name,
            tid[:8],
            "live trading allowed (demo-only guard off)"
            if allow
            else "live trading disallowed (demo-only guard back on)",
        )
        why = self._persist()
        if why is not None:
            return _no(why)
        # The typed consent belongs to the account, like its saved password: banked, the
        # rotation's own account switch may restore it; deliberately withdrawn, it stops
        # being restored anywhere (user decision 2026-12-20). Every other switch still
        # drops allow_live_trading itself, exactly as before.
        consent_key = account_key(new.last_login, new.last_server)
        if allow:
            config_mod.bank_live_consent(consent_key)
        else:
            config_mod.drop_live_consent(consent_key)
        if allow:
            return _ok(
                f"{name}: live trading allowed. Real orders will be sent to this "
                "account whenever copying is live."
            )
        message = f"{name}: demo-only guard back on."
        held = 0 if self._cfg.dry_run else self._engine.copies_on_real_account(tid)
        if held:
            # The warning the old settings advisories carried: those copies stay open with
            # every close and stop move now refused by the guard.
            message += (
                f" It holds {held} open cop{'y' if held == 1 else 'ies'} on a real account, "
                "and the copier will now refuse to close or move them. Close them by hand, "
                "or turn the override back on."
            )
        return _ok(message)

    def rescan(self) -> dict[str, Any]:
        """Passive discovery, on the bridge's own worker thread -- the page awaits the
        promise. Launches no terminals and opens no connections."""
        try:
            found = discover_terminals()
        except Exception as exc:
            log.exception("discovery failed")
            return _no(f"discovery failed: {exc}")
        before = set(self._cfg.terminals)
        config_mod.merge_discovery(self._cfg, found)
        config_mod.fold_ctrader_accounts(self._cfg)
        after = set(self._cfg.terminals)
        new = after - before
        gone = before - after
        why = self._persist()
        if why is not None:
            return _no(why)
        message = f"{len(found)} terminals found"
        if new:
            message += f", {len(new)} new"
        if gone:
            message += f", {len(gone)} removed from this machine"
        return _ok(message + ".")

    # --- opening a terminal by hand -------------------------------------------------------------
    # A detected terminal can be opened without giving it a role: the process is launched
    # and forgotten, exactly as a double-click outside the app would -- no worker, no
    # monitoring, no claim, and no record of the pid, so it outlives this window and no
    # close path ever touches it. Assigning it later attaches to the running instance.

    def _terminal_running(self, tcfg: TerminalConfig) -> bool:
        """Whether a terminal from this exe runs right now, paced like _can_switch_account:
        the answer costs a psutil sweep and the cards poll every second."""
        if tcfg.exe_path is None:
            return False
        tid = tcfg.terminal_id
        now = time.time()
        hit = self._running.get(tid)
        if hit is not None and now - hit[0] < 15.0:
            return hit[1]
        running = find_terminal_pid(tcfg.exe_path) is not None
        self._running[tid] = (now, running)
        return running

    def open_terminal(self, tid: str) -> dict[str, Any]:
        """Open an unassigned MT5 terminal standalone. Already open, it is brought to the
        front instead -- the honest answer to a second click is the running window."""
        tid = str(tid)
        tcfg = self._cfg.terminals.get(tid)
        if tcfg is None:
            return _no("that terminal is gone; rescan")
        name = self._cfg.display_name(tid)
        if tcfg.role is not Role.UNASSIGNED:
            return _no(f"{name} is assigned: its worker opens and closes it")
        # Assigned in another profile: the install is in use there, so nothing here may
        # touch it -- the same line _account_login_refused draws.
        who = ownership.assigned_elsewhere(tcfg)
        if who is not None:
            return _no(f"{name} is assigned by profile {who!r}; it is theirs to open")
        if tcfg.is_ctrader:
            return _no(f"{name} is a cTrader account: there is no terminal to open")
        if tcfg.exe_path is None:
            return _no(f"{name} has no terminal executable")
        exe = tcfg.exe_path
        pid = find_terminal_pid(exe)
        if pid is not None:
            self._running[tid] = (time.time(), True)
            if winfocus.focus_window_of_pid(pid):
                return _ok(f"{name} is already open — brought to the front")
            return _ok(f"{name} is already open")
        try:
            subprocess.Popen(  # noqa: S603 -- the discovered terminal's own executable
                [str(exe)],
                cwd=str(exe.parent),
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
                close_fds=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            return _no(f"could not open {name}: {exc}")
        self._running[tid] = (time.time(), True)
        log.info("terminal %s opened by hand, unassigned", tid)
        return _ok(f"{name} is opening — it stays unassigned")

    # --- account login ------------------------------------------------------------------------
    # The TUI's i flow: an unassigned MT5 terminal is logged into one of the accounts that
    # have connected in it, with the password the terminal itself saved. Only unassigned --
    # a terminal with a role holds copies made on the account it is on, and unassigning
    # first is what asks about those (see mt5copier.account_switch).

    def _can_switch_account(self, tcfg: TerminalConfig) -> bool:
        """Whether the card offers a login at all: only an unassigned MT5 terminal, and
        only when a saved account other than the one it is on exists -- with a single
        account there is nothing to pick, so the option would only puzzle."""
        if tcfg.role is not Role.UNASSIGNED or tcfg.is_ctrader or tcfg.exe_path is None:
            return False
        tid = tcfg.terminal_id
        now = time.time()
        hit = self._switchable.get(tid)
        if hit is not None and now - hit[0] < 15.0:
            return hit[1]
        on = account_key(tcfg.last_login, tcfg.last_server)
        can = any(account_key(a.login, a.server) != on for a in account_switch.known_accounts(tid))
        self._switchable[tid] = (now, can)
        return can

    def _account_login_refused(self, tid: str) -> str | None:
        """Why this terminal cannot be logged into another account right now, or None."""
        tcfg = self._cfg.terminals.get(tid)
        if tcfg is None:
            return "that terminal is gone; rescan"
        name = self._cfg.display_name(tid)
        if tcfg.role is not Role.UNASSIGNED:
            return (
                f"unassign {name} first, then change the account: its settings and copies "
                "belong to the account it is logged into, and unassigning asks about them"
            )
        # Assigned in another profile: switching accounts would yank the terminal out
        # from under the profile running it, so nothing here may touch it at all.
        who = ownership.assigned_elsewhere(tcfg)
        if who is not None:
            return (
                f"{name} is assigned by profile {who!r}; unassign or hide it there, "
                "or take ownership from its ··· menu"
            )
        if tcfg.is_ctrader:
            return f"{name} is a cTrader account: its login is the cTrader login on Terminals"
        if tcfg.exe_path is None:
            return f"{name} has no terminal executable"
        with self._busy_lock:
            if tid in self._logging_in:
                return f"{name} is already logging in"
        return None

    def _account_used_by(self, tid: str, key: str) -> str | None:
        """The name of another terminal now on this account, or None. One account is used
        on one terminal at a time: logged into two, each terminal's worker would see the
        same positions and the copier would act on them twice."""
        for other_tid, other in self._cfg.terminals.items():
            if other_tid != tid and account_key(other.last_login, other.last_server) == key:
                return self._cfg.display_name(other_tid)
        return None

    def account_login_ask(self, tid: str) -> dict[str, Any]:
        """The accounts this terminal can be logged into: every one that has ever connected
        in it, read from its own data folder without connecting."""
        tid = str(tid)
        why = self._account_login_refused(tid)
        if why is not None:
            return {"ok": False, "why": why}
        cfg = self._cfg
        name = cfg.display_name(tid)
        accounts = account_switch.known_accounts(tid)
        if not accounts:
            return {
                "ok": False,
                "why": f"no accounts found for {name}: log in to one from MT5 first",
            }
        tcfg = cfg.terminals[tid]
        now = account_key(tcfg.last_login, tcfg.last_server)
        rows: list[dict[str, Any]] = []
        for acct in accounts:
            key = account_key(acct.login, acct.server) or ""
            called = cfg.account_names.get(key)
            owned = ownership.owned_elsewhere(key)
            rows.append(
                {
                    "key": key,
                    "words": f"{called} · {key}" if called else key,
                    "now": key == now,
                    "usedBy": self._account_used_by(tid, key),
                    # Another profile's account is still pickable while that profile is
                    # closed: the pick asks to take it over (account_login's take). With
                    # the owner's window open it is simply held -- the change is theirs.
                    "ownedBy": owned,
                    "ownerOpen": owned is not None and profiles_mod.is_running(owned),
                }
            )
        return {"ok": True, "name": name, "accounts": rows}

    def account_login(self, tid: str, key: str, take: bool = False) -> dict[str, Any]:
        """Log the terminal into the picked account, blocking this bridge thread -- the
        page's promise narrates while the other polls keep arriving. MT5 uses the password
        saved in the terminal; none is handled here.

        ``take`` is the deliberate takeover of an account another profile owns, sent only
        after the page's confirmation: the account is force-taken first, so the switch
        that follows is into something that is now this profile's -- the other profile's
        worker on it, if any, stops when it notices, and its copies stay open, unmanaged.
        """
        tid, key, take = str(tid), str(key), bool(take)
        cfg = self._cfg
        why = self._account_login_refused(tid)
        if why is not None:
            return _no(why)
        name = cfg.display_name(tid)
        acct = next(
            (
                a
                for a in account_switch.known_accounts(tid)
                if account_key(a.login, a.server) == key
            ),
            None,
        )
        if acct is None:
            return _no(f"{name} has no saved account {key}; rescan")
        tcfg = cfg.terminals[tid]
        if account_key(tcfg.last_login, tcfg.last_server) == key:
            return _no(f"{name} is already logged in to {self._account_called(key)}")
        used_by = self._account_used_by(tid, key)
        if used_by is not None:
            return _no(
                f"{self._account_called(key)} is in use by {used_by}: an account "
                "is used on one terminal at a time"
            )
        who = ownership.owned_elsewhere(key)
        if who is not None and profiles_mod.is_running(who):
            # Checked whether or not take was sent: the owner may have opened between
            # the page's confirmation and this call, and an open profile is never taken
            # from -- the change belongs in its window.
            return _no(
                f"{self._account_called(key)} is owned by profile {who!r}, whose window "
                "is open right now; switch it there, or close that window and take it "
                "over here"
            )
        if who is not None and not take:
            return _no(
                f"{self._account_called(key)} is owned by profile {who!r} and read-only "
                "here; its owner can unassign or hide it, or you can take ownership"
            )
        if who is not None:
            ownership.force_take(key)  # confirmed on the page; force_take logs the loser
        with self._busy_lock:
            if tid in self._logging_in:
                return _no(f"{name} is already logging in")
            self._logging_in.add(tid)
        try:
            result = self._log_in(tid, acct)
        finally:
            with self._busy_lock:
                self._logging_in.discard(tid)
        called = self._account_called(key)
        if not result.ok:
            return _no(f"{name} was not logged in to {called}: {result.said}")
        # Keep the account the login left the terminal on, as the one it was last on --
        # record_login also withdraws the live override when a known account was left.
        # Around it, the policy settings swap with the account: the old account banks the
        # settings tuned on it, and the new one gets back whatever was banked for it.
        tcfg = cfg.terminals[tid]
        had_account = account_key(tcfg.last_login, tcfg.last_server) is not None
        config_mod.remember_policy(tcfg)
        # Ownership swaps with the account too: the one it leaves is let go, the one it
        # lands on is taken when the terminal has a role that will use it.
        old_key = ownership.key_of(tcfg)
        tcfg = record_login(tcfg, result.login, result.server or acct.server)
        tcfg, restored = config_mod.restore_policy(tcfg)
        cfg.replace_terminal(tcfg)
        ownership.release(old_key)
        if tcfg.role is not Role.UNASSIGNED:
            ownership.take_for(tcfg)  # checked above; a lost race surfaces on the card
        self._switchable.pop(tid, None)  # the account it is on changed; re-answer fresh
        why = self._persist()
        message = f"{name} is logged in to {called}"
        if restored:
            message += "; the settings last used on this account are back"
        elif had_account:
            message += "; its settings came along from the last account — worth a look"
        if why is not None:
            message += f" — {why}"
        return _ok(message)

    # --- the cTrader login --------------------------------------------------------------------

    def ctrader_login_state(self) -> dict[str, Any]:
        """What the login dialog fills from. The saved secret never reaches the page:
        ``hasSecret`` says one exists, and a blank secret on login keeps using it."""
        creds = ctrader_auth.load()
        return {
            "clientId": creds.client_id,
            "redirectUri": creds.redirect_uri,
            "hasSecret": bool(creds.client_secret),
            "loggedIn": creds.logged_in,
            "accounts": len(creds.accounts),
            "waiting": self._ctrader_cancel is not None,
        }

    def ctrader_login(self, client_id: str, secret: str, redirect: str) -> dict[str, Any]:
        """The TUI t flow, whole, on this bridge thread: save the app's details, open the
        browser on cTrader's login, wait for the redirect, exchange the code, list the
        allowed accounts and fold them into the terminals. Blocks for as long as the person
        takes in the browser; asked again meanwhile, the waiting login is given up first."""
        client_id = str(client_id).strip()
        secret = str(secret).strip()
        redirect = str(redirect).strip()
        creds = ctrader_auth.load()
        if not secret:
            secret = creds.client_secret
        if not client_id or not secret:
            return _no("The client id and the secret are both needed.")
        if not redirect.startswith(("http://127.0.0.1:", "http://localhost:")):
            return _no("The redirect URI must be http://127.0.0.1:<port>/... or localhost.")
        creds = creds.model_copy(
            update={"client_id": client_id, "client_secret": secret, "redirect_uri": redirect}
        )
        ctrader_auth.save(creds)
        with self._busy_lock:
            waiting = self._ctrader_cancel
            if waiting is not None:
                waiting.set()
            cancel = threading.Event()
            self._ctrader_cancel = cancel
        try:
            accounts = ctrader_auth.log_in(creds, cancel=cancel)
        except ctrader_auth.LoginCancelled:
            return _no("the waiting cTrader login was given up")
        except ctrader_auth.LoginError as exc:
            return _no(str(exc))
        except Exception as exc:
            log.exception("cTrader login failed")
            return _no(f"the login failed: {exc!r}")
        finally:
            with self._busy_lock:
                if self._ctrader_cancel is cancel:
                    self._ctrader_cancel = None
        added = config_mod.merge_ctrader_accounts(
            self._cfg, [(a.account_id, a.is_live, a.login, a.broker) for a in accounts]
        )
        why = self._persist()
        # A worker reads the token when it connects; one already running has the old one.
        for tcfg in self._cfg.assigned():
            if tcfg.is_ctrader:
                self._engine.reconnect(tcfg.terminal_id)
        if not accounts:
            return _no("cTrader login done, but no account was ticked")
        msg = f"cTrader: {len(accounts)} account{'s' if len(accounts) != 1 else ''} allowed"
        if added:
            msg += f", {len(added)} new under DETECTED: drag one into SLAVES"
        if why is not None:
            msg += f" — {why}"
        return _ok(msg)

    # --- profiles -----------------------------------------------------------------------------

    def version_state(self) -> dict[str, Any]:
        """The running build and its changelog, read once at start: the build cannot change
        under a running window. ``unseen`` is true exactly when this launch is the first of
        a new version -- the window opens What's new once, and the dismissal comes back
        through :meth:`notes_seen`. ``dev`` flags a source run, which works against the dev
        data root, not the installed app's."""
        return {
            "version": __version__,
            "dev": not is_frozen(),
            "unseen": release_notes.unseen(),
            "notes": [
                {"version": v, "date": d, "lines": list(lines)}
                for v, d, lines in release_notes.NOTES
            ],
        }

    def notes_seen(self) -> dict[str, Any]:
        """What's new was dismissed: nothing shows by itself until the next update."""
        release_notes.mark_seen()
        return {"ok": True}

    def profiles_state(self) -> dict[str, Any]:
        """The TUI picker's rows. profiles.list_profiles never reads a config through the
        app's own validation, so a profile this build would refuse still shows."""
        me = active_profile()
        return {
            "current": me,
            "profiles": [
                {
                    "name": p.name,
                    "isDefault": p.is_default,
                    "current": p.name == me,
                    "running": p.running,
                    "pid": p.pid,
                    "master": p.master,
                    "trading": p.trading,
                    "slaves": p.slaves,
                    "lastOpened": _profile_age(p.last_opened),
                }
                for p in profiles_mod.list_profiles()
            ],
        }

    def profile_open(self, name: str) -> dict[str, Any]:
        """Open a profile in its own window: a new copier process, detached so it outlives
        this one. The single-instance lock in that process still has the last word."""
        name = str(name).strip()
        info = next((p for p in profiles_mod.list_profiles() if p.name == name), None)
        if info is None:
            return _no(f"no profile called {name!r}")
        if name == active_profile():
            return _no(f"{name!r} is this window")
        if info.running:
            return _no(f"{name!r} is already running (pid {info.pid})")
        if is_frozen():
            cmd = [sys.executable, "--desktop", "--profile", name]
        else:
            cmd = [sys.executable, "-m", "mt5copier", "--desktop", "--profile", name]
        # CREATE_NO_WINDOW, not DETACHED_PROCESS: detached means *no console at all*, and
        # then every console-subsystem child the new copier spawns (each engine worker is
        # python.exe in a dev run) gets a fresh VISIBLE console from Windows. No-window
        # gives the child a real but invisible console its workers inherit. Outliving this
        # process needs no flag either way.
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        try:
            subprocess.Popen(  # noqa: S603 -- our own executable, a vetted profile name
                cmd,
                creationflags=flags,
                close_fds=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            return _no(f"could not open {name!r}: {exc}")
        log.info("profile %r opened in its own window", name)
        return _ok(f"{name!r} is opening in its own window…")

    def profile_create(self, name: str) -> dict[str, Any]:
        name = str(name).strip()
        try:
            profiles_mod.create(name)
        except profiles_mod.ProfileError as exc:
            return _no(str(exc))
        log.info("profile %r created", name)
        return _ok(f"{name!r} made — open it to set it up")

    def profile_rename(self, old: str, new: str) -> dict[str, Any]:
        old, new = str(old).strip(), str(new).strip()
        try:
            profiles_mod.rename(old, new)
        except profiles_mod.ProfileError as exc:
            return _no(str(exc))
        log.info("profile %r renamed to %r", old, new)
        return _ok(f"{old!r} is now {new!r}")

    def profile_delete(self, name: str) -> dict[str, Any]:
        """Delete a profile and every record it keeps. The page confirms first; the model
        refuses the default and anything running, this window included."""
        name = str(name).strip()
        try:
            profiles_mod.delete(name)
        except profiles_mod.ProfileError as exc:
            return _no(str(exc))
        log.info("profile %r deleted", name)
        return _ok(f"deleted {name!r} and every record it kept")

    # --- the guards page --------------------------------------------------------------------

    @staticmethod
    def _account_of_view(view: TerminalView) -> str | None:
        """The account logged into this terminal, as the engine resolves it: the latest
        snapshot's, else the one it was last known to be logged into."""
        snap = view.snapshot
        if snap is not None and snap.login is not None:
            return account_key(snap.login, snap.server)
        return account_key(view.cfg.last_login, view.cfg.last_server)

    def _guarded_view(self, tid: str) -> TerminalView | None:
        for view in self._engine.views():
            if view.cfg.terminal_id == tid:
                return view
        return None

    def _save_guards(self, key: str, guards: Any) -> str | None:
        """One assignment into the shared doc, then the store; the engine reads the doc live.
        Returns why the write failed, or None -- the change then holds until the app closes,
        which is said, exactly as the TUI says it."""
        who = ownership.owned_elsewhere(key)
        if who is not None:
            return f"read-only: {key} is owned by profile {who!r}"
        self._guards_doc.set_account(key, guards)
        try:
            guards_model.save(self._guards_doc)
        except (OSError, sqlite3.Error) as exc:
            log.exception("guards save failed")
            return f"could not save the guards: {exc}; the change holds until the copier closes"
        return None

    @staticmethod
    def _when_text(ts: float, now: float) -> str:
        """``13:35`` today, ``Oct 10 13:35`` before -- the TUI guards page's wording."""
        here, today = time.localtime(ts), time.localtime(now)
        if here[:3] == today[:3]:
            return time.strftime("%H:%M", here)
        return time.strftime("%b %d %H:%M", here)

    @staticmethod
    def _count_words(rule_type: str) -> str | None:
        """The unit words for a rule that counts trades rather than measures money, from its
        limit parameter's own ``after`` words: ``trades a day``. None for a money rule."""
        kind = REGISTRY.get(rule_type)
        if kind is None or not kind.counts:
            return None
        return next((p.after for p in kind.params if p.name == "limit"), "")

    @staticmethod
    def _lots_rule(rule_type: str) -> bool:
        """Whether the rule's used and limit are lots, never money: the asset-class ceiling."""
        kind = REGISTRY.get(rule_type)
        return kind is not None and kind.lots_cap

    @staticmethod
    def _limit_text(s: RuleStatus, currency: str) -> str:
        if DesktopApi._lots_rule(s.type):
            # Its amounts are lots. Measured against the account (the "total" scope), the
            # tightest class's ceiling is the limit; per trade, the table itself is shown.
            if s.limit is not None:
                return f"{s.limit:g} lots"
            if s.level is Level.OK and s.enabled:
                return s.detail or "not known yet"
            return "not known yet" if s.enabled else ""
        if s.limit is not None:
            words = DesktopApi._count_words(s.type)
            if words is not None:
                return f"{s.limit:g} {words}".rstrip()
            out = money(s.limit, currency)
            if s.type == "total_margin":
                out += " in all"
            elif s.per_trade:
                out += " a trade"
            return out
        if s.type == "stop_required":
            return "a stop on every trade"
        if s.level is Level.UNKNOWN and s.enabled and not s.basis:
            return s.detail or "unknown"
        return "not known yet" if s.basis and s.enabled else ""

    @staticmethod
    def _used_cell(s: RuleStatus) -> dict[str, Any]:
        """The USED column, pre-decided: the page only draws what this says."""
        if s.latched is not None and s.enabled:
            return {
                "kind": "latched",
                "note": "held until the reset" if s.latched == "reset" else "held until cleared",
            }
        if not s.enabled or s.level is Level.OFF:
            return {"kind": "off"}
        if s.fraction is not None and s.used is not None:
            word = "in use" if s.type == "total_margin" else "used"
            if DesktopApi._count_words(s.type) is not None:
                amount = f"{s.used:g}"
            elif DesktopApi._lots_rule(s.type):
                amount = f"{s.used:g} lots"
            else:
                amount = money(s.used)
            return {
                "kind": "bar",
                "fraction": s.fraction,
                "holdsBack": s.holds_back,
                "moneyLine": f"{amount} {word}",
            }
        if s.type == "margin_per_trade" or (DesktopApi._lots_rule(s.type) and s.level is Level.OK):
            # The lots rule's table already heads the LIMIT column; its check happens at
            # dispatch, so the USED column says so rather than repeat the table.
            return {"kind": "text", "text": "checked as each trade is sent", "tone": "muted"}
        if s.level is Level.UNKNOWN:
            return {"kind": "text", "text": s.detail or "unknown", "tone": "yellow"}
        tone = {Level.OK: "blue", Level.NEAR: "yellow", Level.BREACHED: "red"}.get(s.level, "muted")
        return {"kind": "text", "text": s.detail, "tone": tone}

    def _rule_row(
        self, s: RuleStatus, currency: str, last: GuardAction | None, now: float
    ) -> dict[str, Any]:
        level_tone = {
            Level.OFF: "muted",
            Level.UNKNOWN: "muted",
            Level.OK: "blue",
            Level.NEAR: "yellow",
            Level.BREACHED: "red",
        }[s.level]
        last_out = None
        if last is not None:
            detail = last.detail.split(": ")[0]
            if len(detail) > 40:
                detail = last.detail[:39] + "…"
            last_out = {
                "when": self._when_text(last.ts, now),
                "action": last.action,
                "ticket": f"#{last.master_ticket}" if last.master_ticket is not None else "",
                "detail": detail,
            }
        return {
            "id": s.rule_id,
            "type": s.type,
            "title": s.title,
            "enabled": s.enabled,
            "tone": level_tone,
            "latched": s.latched,
            "limitText": self._limit_text(s, currency),
            "basis": s.basis,
            "used": self._used_cell(s),
            "onBreach": s.on_breach,
            "actAt": s.act_at,
            "last": last_out,
        }

    def guards_state(self, tid: str) -> dict[str, Any]:
        """Everything the Guards page redraws from: the account chips, the chosen account's
        report row by row (the TUI guards table's own cell logic), and the recent actions."""
        self._refresh_shared()
        engine = self._engine
        cfg = self._cfg
        now = time.time()
        tid = str(tid or "")
        chips: list[dict[str, Any]] = []
        chosen: TerminalView | None = None
        # Any account the copier knows can be guarded, not only a slave's: rules belong to
        # the account, and setting them before the terminal is assigned protects it from its
        # first copied trade. Slaves first -- they are the enforced ones -- and one chip per
        # account, under the slave's name where an account is open in two terminals.
        views = engine.views()
        seen_keys: set[str] = set()
        for want_slave in (True, False):
            for view in views:
                if (view.cfg.role is Role.SLAVE) is not want_slave:
                    continue
                key = self._account_of_view(view)
                if key is None:
                    # A slave with no known account still gets its chip, so the page can say
                    # "connect it once"; an unknown non-slave has nothing to key rules to.
                    if not want_slave:
                        continue
                elif key in seen_keys:
                    continue
                else:
                    seen_keys.add(key)
                report = engine.guard_report(view.cfg.terminal_id)
                worst = report.worst
                snap = view.snapshot
                server = snap.server if snap is not None and snap.server else view.cfg.last_server
                chips.append(
                    {
                        "tid": view.cfg.terminal_id,
                        "name": cfg.display_name(view.cfg.terminal_id),
                        "login": view.cfg.last_login,
                        "server": server,
                        "slave": want_slave,
                        "rules": len(report.rules),
                        "holding": bool(report.holding_back),
                        "worst": str(worst.level) if worst is not None else "",
                    }
                )
                if view.cfg.terminal_id == tid:
                    chosen = view
        if chosen is None and chips:
            tid = chips[0]["tid"]
            chosen = self._guarded_view(tid)
        if chosen is None:
            return {"accounts": [], "selected": None}

        report = engine.guard_report(tid)
        key = self._account_of_view(chosen)
        guards = self._guards_doc.for_account(key)
        actions = engine.guard_actions(tid)
        last_by_rule: dict[str, GuardAction] = {}
        for a in actions:
            if a.rule_id not in last_by_rule:
                last_by_rule[a.rule_id] = a
        rows = [
            self._rule_row(s, report.currency, last_by_rule.get(s.rule_id), now)
            for s in report.rules
        ]
        acted = [
            {
                "when": self._when_text(a.ts, now),
                "rule": a.rule,
                "action": a.action,
                "trade": f"#{a.master_ticket} {a.symbol} {a.label}".strip()
                if a.master_ticket is not None
                else "",
                "detail": a.detail,
            }
            for a in actions[:30]
        ]
        others = []
        offered: set[str] = set()
        for view in engine.views():
            vkey = account_key(view.cfg.last_login, view.cfg.last_server)
            if view.cfg.terminal_id == tid or vkey is None or vkey == key or vkey in offered:
                continue
            held = self._guards_doc.for_account(vkey).rules
            if held:
                offered.add(vkey)
                others.append(
                    {
                        "key": vkey,
                        "name": cfg.display_name(view.cfg.terminal_id),
                        "rules": len(held),
                    }
                )
        return {
            "accounts": chips,
            "selected": tid,
            "hasAccount": key is not None,
            "ownedBy": ownership.owned_elsewhere(key),
            "isSlave": chosen.cfg.role is Role.SLAVE,
            "currency": report.currency,
            "enabled": report.enabled,
            "initialBalance": guards.initial_balance,
            "rules": rows,
            "actions": acted,
            "ruleTypes": [
                {"type": t, "title": r.title, "blurb": r.blurb, "perTrade": r.per_trade()}
                for t, r in REGISTRY.items()
            ],
            "templates": [
                {"name": name, "rules": len(rules)}
                for name, rules in sorted(self._guards_doc.templates.items())
            ],
            "copyFrom": others,
        }

    def _account_and_guards(self, tid: str) -> tuple[str, Any] | str:
        """The selected terminal's account key and its guards, or why not."""
        view = self._guarded_view(str(tid))
        if view is None:
            return "that terminal is gone"
        key = self._account_of_view(view)
        if key is None:
            return "this terminal's account is not known yet: connect it once"
        return key, self._guards_doc.for_account(key)

    def guard_form(self, tid: str, rule_type: str, rule_id: str | None) -> dict[str, Any]:
        """The form for one rule, built from the parameters the rule declares -- the same
        declaration the TUI's RuleForm builds from, so a new rule needs nothing here."""
        rule_type = str(rule_type)
        kind = REGISTRY.get(rule_type)
        if kind is None:
            return _no(f"{rule_type!r} is not a rule this version knows")
        picked = self._account_and_guards(str(tid))
        if isinstance(picked, str):
            return _no(picked)
        _, guards = picked
        rule = next((r for r in guards.rules if r.id == rule_id), None)
        if rule is None:
            rule = GuardRule(type=rule_type)
        values, _problems = rule.resolved()
        fields = []
        for p in kind.params:
            value = values.get(p.name, p.default)
            fields.append(
                {
                    "name": p.name,
                    "label": p.label,
                    "kind": str(p.kind),
                    "value": f"{value:g}" if isinstance(value, float) else str(value),
                    "choices": [[v, w] for v, w in p.choices],
                    "after": p.after,
                    "hint": ZONE_HINT if p.kind is ParamKind.ZONE else "",
                    "onlyIf": list(p.only_if) if p.only_if is not None else None,
                }
            )
        return {
            "ok": True,
            "title": kind.title,
            "blurb": kind.blurb,
            "enabled": rule.enabled,
            "fields": fields,
            "catalog": kind.lots_cap,
        }

    def _checked_params(
        self, rule_type: str, given: dict[str, Any]
    ) -> tuple[dict[str, ParamValue], dict[str, str]]:
        kind = REGISTRY[rule_type]
        values: dict[str, ParamValue] = {}
        errors: dict[str, str] = {}
        for p in kind.params:
            raw = str(given.get(p.name, "")).replace(",", "").strip()
            value, problem = p.check(raw)
            if problem is not None or value is None:
                errors[p.name] = problem or f"{p.label} is missing"
            else:
                values[p.name] = value
        return values, errors

    def guard_check(self, tid: str, rule_type: str, params: dict[str, Any]) -> dict[str, Any]:
        """Live validation for the form: the problems per field, and the sentence the rule
        reads as once every value checks."""
        rule_type = str(rule_type)
        if rule_type not in REGISTRY:
            return {"errors": {}, "sentence": ""}
        values, errors = self._checked_params(rule_type, params or {})
        sentence = ""
        if not errors:
            currency = self._engine.guard_report(str(tid)).currency
            sentence = REGISTRY[rule_type].sentence(values, currency)
        return {"errors": errors, "sentence": sentence}

    def guard_save_rule(
        self,
        tid: str,
        rule_type: str,
        rule_id: str | None,
        params: dict[str, Any],
        enabled: bool,
    ) -> dict[str, Any]:
        rule_type = str(rule_type)
        if rule_type not in REGISTRY:
            return _no(f"{rule_type!r} is not a rule this version knows")
        picked = self._account_and_guards(str(tid))
        if isinstance(picked, str):
            return _no(picked)
        key, guards = picked
        values, errors = self._checked_params(rule_type, params or {})
        if errors:
            return {"ok": False, "errors": errors, "message": "correct the marked values"}
        title = REGISTRY[rule_type].title
        old = next((r for r in guards.rules if r.id == rule_id), None)
        if old is None:
            rules = (*guards.rules, GuardRule(type=rule_type, params=values, enabled=bool(enabled)))
        else:
            new = old.model_copy(update={"params": values, "enabled": bool(enabled)})
            rules = tuple(new if r.id == old.id else r for r in guards.rules)
        why = self._save_guards(key, guards.model_copy(update={"rules": rules}))
        if why is not None:
            return _no(why)
        return _ok(f"{title}: saved")

    def guard_remove_rule(self, tid: str, rule_id: str) -> dict[str, Any]:
        picked = self._account_and_guards(str(tid))
        if isinstance(picked, str):
            return _no(picked)
        key, guards = picked
        rule = next((r for r in guards.rules if r.id == rule_id), None)
        if rule is None:
            return _no("that rule is already gone")
        title = REGISTRY[rule.type].title if rule.type in REGISTRY else rule.type
        rules = tuple(r for r in guards.rules if r.id != rule.id)
        why = self._save_guards(key, guards.model_copy(update={"rules": rules}))
        if why is not None:
            return _no(why)
        return _ok(f"{title}: removed")

    def guard_toggle_rule(self, tid: str, rule_id: str) -> dict[str, Any]:
        picked = self._account_and_guards(str(tid))
        if isinstance(picked, str):
            return _no(picked)
        key, guards = picked
        rule = next((r for r in guards.rules if r.id == rule_id), None)
        if rule is None:
            return _no("that rule is already gone")
        flipped = rule.model_copy(update={"enabled": not rule.enabled})
        rules = tuple(flipped if r.id == rule.id else r for r in guards.rules)
        title = REGISTRY[rule.type].title if rule.type in REGISTRY else rule.type
        why = self._save_guards(key, guards.model_copy(update={"rules": rules}))
        if why is not None:
            return _no(why)
        if flipped.enabled:
            return _ok(f"{title} is back on; it is enforced again")
        return _ok(f"{title} is off; it will not check or act until switched back on")

    def guard_toggle_all(self, tid: str) -> dict[str, Any]:
        picked = self._account_and_guards(str(tid))
        if isinstance(picked, str):
            return _no(picked)
        key, guards = picked
        if not guards.rules:
            return _no("no rules to switch")
        on_now = not guards.enabled
        why = self._save_guards(key, guards.model_copy(update={"enabled": on_now}))
        if why is not None:
            return _no(why)
        if on_now:
            return _ok("all guards on: every rule is enforced again")
        return _ok("all guards off: nothing is checked on this account until switched back on")

    def guard_set_initial(self, tid: str, text: str) -> dict[str, Any]:
        picked = self._account_and_guards(str(tid))
        if isinstance(picked, str):
            return _no(picked)
        key, guards = picked
        text = str(text or "").replace(",", "").replace(" ", "").strip()
        if not text:
            why = self._save_guards(key, guards.model_copy(update={"initial_balance": None}))
            return _no(why) if why else _ok("initial balance cleared")
        try:
            value = float(text)
        except ValueError:
            return _no("the initial balance did not read as an amount")
        if value <= 0:
            return _no("the initial balance must be more than 0")
        why = self._save_guards(key, guards.model_copy(update={"initial_balance": value}))
        if why is not None:
            return _no(why)
        return _ok(f"initial balance {money(value)}")

    def guard_clear_latch(self, tid: str, rule_id: str) -> dict[str, Any]:
        picked = self._account_and_guards(str(tid))
        if not isinstance(picked, str):
            who = ownership.owned_elsewhere(picked[0])
            if who is not None:
                return _no(f"read-only: the account is owned by profile {who!r}")
        if self._engine.clear_guard_latch(str(tid), str(rule_id)):
            return _ok(
                "Breach cleared; new trades go through again once the rule is back under the point it acts at."
            )
        return _no("that rule is not holding a breach")

    def guard_save_template(self, tid: str, name: str) -> dict[str, Any]:
        picked = self._account_and_guards(str(tid))
        if isinstance(picked, str):
            return _no(picked)
        _, guards = picked
        name = str(name or "").strip()
        if not name:
            return _no("give the template a name")
        if not guards.rules:
            return _no("no rules to save")
        replaced = name in self._guards_doc.templates
        self._guards_doc.templates[name] = guards.rules
        try:
            guards_model.save(self._guards_doc)
        except (OSError, sqlite3.Error) as exc:
            log.exception("guards save failed")
            return _no(f"could not save the guards: {exc}")
        return _ok(f"template {name!r} " + ("replaced" if replaced else "saved"))

    def guard_delete_template(self, name: str) -> dict[str, Any]:
        """Remove a saved template. Templates live in the shared guards file, so the name
        goes for every account and profile; rules an account took from it stay its own."""
        name = str(name or "")
        if name not in self._guards_doc.templates:
            return _no("that template is already gone")
        try:
            guards_model.delete_template(self._guards_doc, name)
        except (OSError, sqlite3.Error) as exc:
            log.exception("guards save failed")
            return _no(f"could not save the guards: {exc}")
        return _ok(f"template {name!r} deleted")

    def guard_apply_rules(self, tid: str, source: dict[str, str]) -> dict[str, Any]:
        """Replace this account's rules with a template's or another account's -- each under
        a new id, so nothing one account recorded is mistaken for the other's. The page asks
        before calling this when rules would be replaced."""
        picked = self._account_and_guards(str(tid))
        if isinstance(picked, str):
            return _no(picked)
        key, guards = picked
        source = source or {}
        if "template" in source:
            held = self._guards_doc.templates.get(str(source["template"]))
            said = f"template {source['template']}"
        else:
            held = self._guards_doc.for_account(str(source.get("account", ""))).rules
            said = str(source.get("name") or "the other account")
        if not held:
            return _no("nothing to apply from there")
        fresh = tuple(
            GuardRule(type=r.type, enabled=r.enabled, params=dict(r.params)) for r in held
        )
        why = self._save_guards(key, guards.model_copy(update={"rules": fresh}))
        if why is not None:
            return _no(why)
        return _ok(f"rules from {said}")

    # --- the prop accounts page ---------------------------------------------------------------
    # Per-account prop facts behind the Account tab's one card; the page itself is a
    # read-only roll-up by company. Every profile and instance shows the same facts:
    # they live in shared.db beside the guards, keyed by raw account key.

    def _view_of_account(self, key: str) -> TerminalView | None:
        """The connected terminal this account is logged into right now, if any."""
        for view in self._engine.views():
            if self._account_of_view(view) == key:
                return view
        return None

    def _terminal_of_account(self, key: str) -> TerminalConfig | None:
        """The terminal that last held this account, connected or not -- where its settings
        live. The live view first; else the remembered login."""
        view = self._view_of_account(key)
        if view is not None:
            return view.cfg
        for tcfg in self._cfg.terminals.values():
            if account_key(tcfg.last_login, tcfg.last_server) == key:
                return tcfg
        return None

    def _account_name(self, key: str) -> str:
        """The friendly name when one is kept, else the key itself (``login@server``)."""
        return self._cfg.account_names.get(key) or key

    def account_hub_state(self, tid: str) -> dict[str, Any]:
        """Everything the terminal detail page's Account tab redraws from: the account's
        identity and friendly name, its prop designation, its guard rules (the Guards
        page's own reading, embedded whole) and its place in the rotation -- one call per
        poll, so everything the account itself carries is set from the one page. The
        Guards, Prop and Rotation pages stay the fleet-wide ledgers of the same facts."""
        self._refresh_shared()
        tcfg = self._cfg.terminals.get(str(tid))
        if tcfg is None:
            return _no("that terminal is gone; rescan")
        tid = tcfg.terminal_id
        name = self._cfg.display_name(tid)
        key = account_key(tcfg.last_login, tcfg.last_server)
        if key is None:
            return {"ok": True, "name": name, "key": None}
        guards: dict[str, Any] | None = self.guards_state(tid)
        if guards is not None and guards.get("selected") != tid:
            # The guards reading could not key rules to this terminal and fell back to
            # another chip: better no editor here than someone else's rules.
            guards = None
        prop_doc = self._prop_store.current()
        facts = prop_doc.of(key)
        cont = None
        if facts.continues:
            past = prop_doc.of(facts.continues)
            cont = {
                "key": facts.continues,
                "name": self._account_name(facts.continues),
                "phase": past.phase,
            }
        # Any other account the copier knows can be the one this carries on from; its
        # phase rides along so picking a predecessor can preset this one's.
        choices = [
            {
                "key": akey,
                "name": self._account_name(akey),
                "phase": prop_doc.of(akey).phase if prop_doc.of(akey).is_prop else None,
            }
            for akey in self._known_accounts()
            if akey != key
        ]
        choices.sort(key=lambda a: str(a["name"]).casefold())
        bins_doc = self._bin_store.current()
        held = bins_doc.bin_of(key)
        bin_row = None
        if held is not None:
            bid, b = held
            bin_row = {
                "name": b.name,
                "live": bins_doc.rotation.active == bid and not bins_doc.rotation.retired,
                "resting": bins_doc.resting(key),
            }
        joining = None
        if bin_row is None and key in bins_doc.pool and bins_doc.bins:
            joining = self._pool_join_state(key, bins_doc, time.time())
        return {
            "ok": True,
            "name": name,
            "key": key,
            "accountName": self._cfg.account_names.get(key),
            "ownedBy": ownership.owned_elsewhere(key),
            "prop": {
                "isProp": facts.is_prop,
                "company": facts.company,
                "phase": facts.phase,
                "feePaid": facts.fee_paid,
                "continues": cont,
                "kept": not facts.is_prop and facts.worth_keeping(),
                "choices": choices,
                "companies": prop_doc.companies(),
            },
            "rotation": {
                "bin": bin_row,
                "pool": key in bins_doc.pool,
                "rotationOn": bins_doc.rotation.active is not None,
                "joining": joining,
            },
            "guards": guards,
        }

    def _known_accounts(self) -> list[str]:
        """Every account the copier knows: the terminals' current and remembered logins,
        and every account ever given a friendly name."""
        known: dict[str, None] = {}
        for view in self._engine.views():
            akey = self._account_of_view(view)
            if akey is not None:
                known.setdefault(akey, None)
        for tcfg in self._cfg.terminals.values():
            akey = account_key(tcfg.last_login, tcfg.last_server)
            if akey is not None:
                known.setdefault(akey, None)
        for akey in self._cfg.account_names:
            known.setdefault(akey, None)
        return list(known)

    def prop_state(self) -> dict[str, Any]:
        """Everything the Prop accounts page redraws from: a read-only roll-up of the
        declared prop accounts, grouped by company. Designation and details live on each
        account's own Account tab -- every row links there -- and a closed login some
        account carries on from never gets a row of its own: it trails its successor."""
        self._refresh_shared()
        doc = self._prop_store.current()
        bins_doc = self._bin_store.current()
        continued = doc.continued()
        now = time.time()
        groups: dict[str, dict[str, Any]] = {}
        count = 0
        for key, f in doc.facts.items():
            if not f.is_prop or key in continued:
                continue
            count += 1
            label = f.company
            g = groups.setdefault(
                label.casefold(),
                {"company": label, "atRisk": 0.0, "fees": 0, "phases": {}, "rows": []},
            )
            phase = f.effective_phase
            g["phases"][str(phase)] = g["phases"].get(str(phase), 0) + 1
            if f.fee_paid:
                g["atRisk"] += f.fee_paid * binner.stage_mult(phase)
                g["fees"] += 1
            view = self._view_of_account(key)
            idle_days, idle_tier, idle_fill = self._idle_of(key, now)
            held = bins_doc.bin_of(key)
            lineage = [
                {"login": past.split("@", 1)[0], "phase": doc.of(past).phase}
                for past in doc.lineage(key)
            ]
            g["rows"].append(
                {
                    "key": key,
                    "name": self._account_name(key),
                    "phase": phase,
                    "feePaid": f.fee_paid,
                    "idleDays": idle_days,
                    "idleTier": idle_tier,
                    "idleFill": idle_fill,
                    "bin": held[1].name if held is not None else None,
                    "binLive": held is not None
                    and bins_doc.rotation.active == held[0]
                    and not bins_doc.rotation.retired,
                    "pool": held is None and key in bins_doc.pool,
                    "tid": view.cfg.terminal_id if view is not None else None,
                    "lineage": lineage,
                }
            )
        companies = sorted(
            groups.values(), key=lambda g: (not g["company"], str(g["company"]).casefold())
        )
        for g in companies:
            rows: list[dict[str, Any]] = g["rows"]
            rows.sort(key=lambda r: (-int(r["phase"]), str(r["name"]).casefold()))
            if not g.pop("fees"):
                g["atRisk"] = None
        return {"companies": companies, "count": count}

    def prop_facts_save(
        self,
        key: str,
        is_prop: bool,
        company: str,
        fee_text: str,
        phase_text: str,
        continues_key: str | None,
        copy_rules: bool,
        copy_settings: bool,
    ) -> dict[str, Any]:
        """The merged card's one save: the four facts land together, like the name -- no
        modal. ``copy_rules`` is the copy-once moment, sent exactly when the person
        picked the predecessor in this sitting: its guard rules and initial balance are
        copied onto this account's own key (and, if asked, its slave settings), then
        diverge freely -- the Copy from flow's semantics, run at designation. A save
        that merely carries a standing ``continues`` forward never re-copies. Toggling
        the designation off keeps the stored facts; only Forget clears them."""
        key = str(key or "").strip()
        who = ownership.owned_elsewhere(key)
        if who is not None:
            return _no(f"read-only: {key} is owned by profile {who!r}")
        fee_said = str(fee_text or "").replace(",", "").replace(" ", "").strip()
        fee: float | None = None
        if fee_said:
            try:
                fee = float(fee_said)
            except ValueError:
                return _no(f"{fee_said!r} is not a number")
            if fee < 0:
                return _no("the fee cannot be negative")
        phase_said = str(phase_text or "").strip()
        phase: int | None = None
        if phase_said:
            if not phase_said.isdigit() or not (1 <= int(phase_said) <= PHASE_FUNDED):
                return _no("the phase is 1 to 3, or funded")
            phase = int(phase_said)
        before = self._prop_store.current().of(key)
        facts = Facts(
            is_prop=bool(is_prop),
            company=str(company or "").strip(),
            phase=phase,
            fee_paid=fee,
            continues=str(continues_key or "").strip() or None,
        )
        why = self._prop_store.save(key, facts)
        if why is not None:
            return _no(why)
        marked = facts.is_prop and not before.is_prop
        if marked:
            said = f"{self._account_name(key)} is a prop account now."
        elif before.is_prop and not facts.is_prop:
            said = "Not a prop account any more; the details are kept."
        else:
            said = "Details saved."
        messages: list[dict[str, Any]] = [{"text": said, "tone": "ok"}]
        if facts.continues and copy_rules:
            messages.extend(self._copy_once(facts.continues, key))
            if copy_settings:
                messages.append(self._copy_stage_settings(facts.continues, key))
        return {"ok": True, "messages": messages}

    def _copy_once(self, src: str, dst: str) -> list[dict[str, Any]]:
        """The mark-time inheritance: the predecessor's guard rules and initial balance
        copied onto the new login's own key, once; edits after diverge freely. The rules
        become the account's own -- there is no shared identity to read through."""
        held = self._guards_doc.for_account(src)
        if not held.rules and held.initial_balance is None:
            return [
                {
                    "text": f"{self._account_name(src)} had no rules or balance to copy.",
                    "tone": "warn",
                }
            ]
        own = self._guards_doc.for_account(dst)
        out: list[dict[str, Any]] = []
        if own.rules:
            out.append(
                {
                    "text": f"Its own {len(own.rules)} rule(s) were replaced by the copy.",
                    "tone": "warn",
                }
            )
        why = self._save_guards(dst, held.model_copy(deep=True))
        if why is not None:
            return [{"text": why, "tone": "bad"}]
        bits = []
        if held.rules:
            bits.append(f"{len(held.rules)} rule(s)")
        if held.initial_balance is not None:
            bits.append(f"initial balance {money(held.initial_balance)}")
        out.insert(
            0,
            {
                "text": f"Copied {' and '.join(bits)} from {self._account_name(src)}"
                " — this account's own from here on.",
                "tone": "",
            },
        )
        return out

    def prop_forget(self, key: str) -> dict[str, Any]:
        """The explicit Forget these details: clears the stored facts whole. The page
        asks first; guard rules are untouched -- they are the account's own."""
        key = str(key or "").strip()
        who = ownership.owned_elsewhere(key)
        if who is not None:
            return _no(f"read-only: {key} is owned by profile {who!r}")
        why = self._prop_store.forget(key)
        return _no(why) if why else _ok("the prop details are forgotten")

    def _settings_offer(self, prev_key: str | None, new_key: str) -> dict[str, Any] | None:
        """Whether linking can copy the previous stage's terminal settings: only when the
        new stage sits on a *different* terminal (the same terminal keeps them anyway),
        both are slaves, and both terminals are still known."""
        if prev_key is None:
            return None
        src = self._terminal_of_account(prev_key)
        dst = self._terminal_of_account(new_key)
        if src is None or dst is None or src.terminal_id == dst.terminal_id:
            return None
        if src.role is not Role.SLAVE or dst.role is not Role.SLAVE:
            return None
        return {
            "from": self._cfg.display_name(src.terminal_id),
            "to": self._cfg.display_name(dst.terminal_id),
        }

    def _copy_stage_settings(self, prev_key: str | None, new_key: str) -> dict[str, Any]:
        """Copy the previous stage's terminal settings onto the new stage's terminal --
        the settings form's own path (apply_edits, the engine swapping it in), minus the
        broker's-own fields, so prefix, suffix and renames stay the target's."""
        offer = self._settings_offer(prev_key, new_key)
        if offer is None:
            return {
                "text": "Settings were not copied: the terminals did not line up.",
                "tone": "warn",
            }
        src = self._terminal_of_account(prev_key or "")
        dst = self._terminal_of_account(new_key)
        assert src is not None and dst is not None
        values = initial_values(src)
        values["symbol_map"] = ", ".join(f"{k}={t}" for k, t in sorted(dst.symbol_map.items()))
        for name in self._BROKERS_OWN:
            values.pop(name, None)
        outcome = apply_edits(dst, values)
        if not outcome.ok:
            return {
                "text": f"Settings were not copied: {'; '.join(outcome.errors.values())}",
                "tone": "bad",
            }
        new = outcome.config
        assert new is not None
        if outcome.changes:
            refusal = self._engine.apply_settings(new)
            if refusal is not None:
                return {"text": f"Settings were not copied: {refusal}", "tone": "bad"}
            config_mod.remember_policy(new)
            self._persist()
        return {"text": f"Settings copied from {offer['from']} to {offer['to']}.", "tone": "ok"}

    # --- the rotation page ------------------------------------------------------------------

    def _bin_open_count(self, b: bins_mod.Bin, dormant: set[str]) -> tuple[int, list[str]]:
        """What the flat check can see on a bin's members: open positions plus resting
        orders across every member with a readable book, and the members whose book is
        not readable right now (no connected terminal, or a failed read). A dormant
        member answers from the record instead: its terminal is closed *because* it
        was seen flat, and resting keeps flatness monotonic."""
        total = 0
        unknown: list[str] = []
        for key in b.members:
            if key in dormant:
                continue
            view = self._view_of_account(key)
            snap = view.snapshot if view is not None else None
            if snap is None:
                unknown.append(self._account_name(key))
                continue
            if snap.open_positions is not None:
                total += len(snap.open_positions)
            elif snap.positions is not None:
                total += snap.positions
            else:
                unknown.append(self._account_name(key))
                continue
            total += len(snap.pending_orders or ())
        return total, unknown

    def _bin_facts(self, doc: bins_mod.BinsDoc, now: float) -> dict[str, binner.AccountFacts]:
        """Everything the rebinner may know about each binned account, assembled from
        the stores. Unknown stays unknown -- the binner prices absence, never crashes
        on it -- and a missing fee weighs in at a flat baseline so value balancing
        still means something before every fee is entered."""
        prop = self._prop_store.current()
        installs = self._engine.install_map([k for b in doc.bins.values() for k in b.members])
        facts: dict[str, binner.AccountFacts] = {}
        for b in doc.bins.values():
            for key in b.members:
                facts[key] = self._account_facts(key, prop, now, installs.get(key))
        return facts

    def _account_facts(
        self, key: str, prop: Any, now: float, install: str | None = None
    ) -> binner.AccountFacts:
        """One account's :class:`~mt5copier.binner.AccountFacts`, assembled from the
        stores -- the rebinner's and the setup flow's shared reading."""
        facts = prop.of(key)
        stage = facts.effective_phase if facts.is_prop else 1
        fee: float | None = facts.fee_paid if facts.is_prop else None
        guards = self._guards_doc.for_account(key)
        initial = guards.initial_balance
        risk_limit: float | None = None
        for rule in guards.rules:
            if rule.type != "daily_loss" or not rule.enabled:
                continue
            params, problems = rule.resolved()
            limit = params.get("limit")
            if problems or not isinstance(limit, int | float):
                continue
            pct: float | None = None
            if params.get("unit") == "percent":
                pct = float(limit)
            elif initial:
                pct = float(limit) / initial * 100.0
            if pct is not None and (risk_limit is None or pct < risk_limit):
                risk_limit = pct
        view = self._view_of_account(key)
        snap = view.snapshot if view is not None else None
        equity = snap.equity if snap is not None else None
        fragility = 0.0
        if equity is not None and initial:
            fragility = min(1.0, max(0.0, (initial - equity) / initial))
        pinned = False
        if snap is not None:
            if snap.open_positions is not None:
                pinned = bool(snap.open_positions)
            elif snap.positions is not None:
                pinned = snap.positions > 0
        # The firm the anti-affinity separates by: the entered company first -- entered
        # beats guessed, the phase's own philosophy -- falling back to parsing the
        # server name only when nothing was entered.
        if facts.is_prop and facts.company:
            firm = facts.company.casefold()
        else:
            server = key.split("@", 1)[1] if "@" in key else ""
            firm = server.split("-")[0].split(".")[0].casefold()
        return binner.AccountFacts(
            key=key,
            firm=firm,
            stage=stage,
            value=(fee if fee else 100.0) * binner.stage_mult(stage) * binner.alloc_mult(initial),
            risk_limit=risk_limit,
            fragility=fragility,
            days_idle=self._idle_of(key, now)[0],
            pinned=pinned,
            install=install,
        )

    def bins_state(self) -> dict[str, Any]:
        """Everything the Rotation page redraws from, in one call per poll."""
        self._refresh_shared()
        doc = self._bin_store.current()
        now = time.time()
        rot = doc.rotation
        anchors = dict(rot.start_equity)
        dormant = self._engine.dormant_accounts()
        binned = {k for b in doc.bins.values() for k in b.members}
        rows = []
        for bid, b in sorted(doc.bins.items(), key=lambda kv: kv[1].name.casefold()):
            is_active = rot.active == bid
            members = []
            max_idle: int | None = None
            start_sum = 0.0
            now_sum = 0.0
            for key in b.members:
                view = self._view_of_account(key)
                snap = view.snapshot if view is not None else None
                equity = snap.equity if snap is not None else None
                open_n: int | None = None
                if snap is not None:
                    if snap.open_positions is not None:
                        open_n = len(snap.open_positions) + len(snap.pending_orders or ())
                    elif snap.positions is not None:
                        open_n = snap.positions
                idle_days, idle_tier, idle_fill = self._idle_of(key, now)
                if idle_days is not None:
                    max_idle = idle_days if max_idle is None else max(max_idle, idle_days)
                if is_active and key in anchors and equity is not None and anchors[key] > 0:
                    start_sum += anchors[key]
                    now_sum += equity
                asleep = key in dormant
                last = self._engine.last_equity(key) if asleep else None
                members.append(
                    {
                        "key": key,
                        "name": self._account_name(key),
                        "connected": self._cfg.display_name(view.cfg.terminal_id)
                        if view is not None
                        else None,
                        "equity": equity,
                        "open": open_n,
                        "idleDays": idle_days,
                        "idleTier": idle_tier,
                        "idleFill": idle_fill,
                        "dormant": asleep,
                        "lastEquity": last[0] if last is not None else None,
                        "lastSeen": last[1] if last is not None else None,
                    }
                )
            rows.append(
                {
                    "id": bid,
                    "name": b.name,
                    "posture": b.posture,
                    "active": is_active,
                    "held": bid in rot.holds,
                    "maxIdle": max_idle,
                    "periodPl": (now_sum - start_sum) / start_sum if start_sum > 0 else None,
                    "members": members,
                }
            )
        # Any account the copier knows, the master's and the binned aside, can join a
        # bin -- the prop page's "linkable" reading, for the same reason: bins are
        # machine-wide, terminals are not.
        master_key = None
        if self._cfg.master is not None:
            mcfg = self._cfg.master
            master_key = account_key(mcfg.last_login, mcfg.last_server)
        prop_doc = self._prop_store.current()
        binnable = []
        for akey in self._known_accounts():
            if akey in binned or akey == master_key:
                continue
            pf = prop_doc.of(akey)
            if pf.is_prop and pf.company:
                firm = pf.company.casefold()
            else:
                server = akey.split("@", 1)[1] if "@" in akey else ""
                firm = server.split("-")[0].split(".")[0].casefold()
            binnable.append(
                {
                    "key": akey,
                    "name": self._account_name(akey),
                    "firm": firm,
                    "stage": pf.effective_phase if pf.is_prop else None,
                    "fee": pf.fee_paid if pf.is_prop else None,
                    "pool": akey in doc.pool,
                }
            )
        binnable.sort(key=lambda a: str(a["name"]).casefold())
        # The pending joins: flagged accounts the binner has placed, landing at their
        # flat moments once the veto window passes. Every flagged, unbinned account
        # gets its reading here -- one that cannot be placed is said in words.
        joins: list[dict[str, Any]] = []
        if doc.bins:
            for a in binnable:
                if not a["pool"]:
                    continue
                state = self._pool_join_state(str(a["key"]), doc, now)
                if state is not None:
                    joins.append({"key": a["key"], "name": a["name"], **state})
        due = (
            rot.active is not None
            and rot.activated_at is not None
            and bins_mod.period_up(rot.activated_at, doc.period_days, now)
        )
        day = None
        if rot.active is not None and rot.activated_at is not None:
            day = bins_mod.period_day(rot.activated_at, now)
        # The rebinner's advisory half, recomputed per poll (the fleet is small): who
        # trades next, and the day-25 assertion said per account.
        facts = self._bin_facts(doc, now)
        order = binner.ordering(doc.bins, facts, rot.active)
        by_id = {r["id"]: r for r in rows}
        order_out = [
            {"id": bid, "name": by_id[bid]["name"], "idle": by_id[bid]["maxIdle"]}
            for bid in order
            if bid in by_id
        ]
        warnings = binner.idle_warnings(order, doc.bins, facts, doc.period_days)
        # The handover's activate-and-flag advisories (spec §13): a member the wake
        # could not log a terminal into is said here, loudest first, until it connects
        # or the user fixes the login (Wake the bin, then log in from the card).
        switching, switch_notes = self._engine.switch_state()
        for key in sorted(switch_notes, reverse=True):
            warnings.insert(0, f"{self._account_called(key)} needs a login: {switch_notes[key]}")
        if doc.bins and doc.dormancy and self._cfg.close_terminals is TerminalClosing.NEVER:
            warnings.append(
                "dormancy is on but the app's close-terminals setting says never close: "
                "a resting bin stops its workers, the terminal windows stay open"
            )
        n_binned = sum(len(b.members) for b in doc.bins.values())
        if n_binned:
            k_rec = min(4, max(1, -(-n_binned // 4)))
            if len(doc.bins) != k_rec:
                warnings.append(
                    f"with {n_binned} binned account{'' if n_binned == 1 else 's'}, "
                    f"{k_rec} bin{'' if k_rec == 1 else 's'} of ~4 is the shape "
                    f"(weekly period keeps every idle gap under ~21 days)"
                )
        proposal: dict[str, Any] | None = None
        held = doc.proposal
        if held is not None:
            moves_raw = held.get("moves")
            moves_out: list[dict[str, Any]] = []
            touches_live = False
            if isinstance(moves_raw, list):
                for m in moves_raw:
                    if not isinstance(m, dict):
                        continue
                    mk, frm, to = m.get("key"), m.get("from"), m.get("to")
                    if not (isinstance(mk, str) and isinstance(frm, str) and isinstance(to, str)):
                        continue
                    if rot.active is not None and rot.active in (frm, to):
                        touches_live = True
                    why = m.get("why")
                    moves_out.append(
                        {
                            "key": mk,
                            "name": self._account_name(mk),
                            "from": doc.bins[frm].name if frm in doc.bins else frm,
                            "to": doc.bins[to].name if to in doc.bins else to,
                            "why": why if isinstance(why, str) else "",
                        }
                    )
            notes_raw = held.get("notes")
            at = held.get("computed_at")
            proposal = {
                "moves": moves_out,
                "notes": [x for x in notes_raw if isinstance(x, str)]
                if isinstance(notes_raw, list)
                else [],
                "computedAt": float(at) if isinstance(at, int | float) else None,
                "touchesLive": touches_live,
            }
        return {
            "bins": rows,
            "binnable": binnable,
            "joins": joins,
            "order": order_out,
            "warnings": warnings,
            "proposal": proposal,
            "rotation": {
                "active": rot.active,
                "activeName": doc.bins[rot.active].name if rot.active in doc.bins else None,
                "day": day,
                "periodDays": doc.period_days,
                "due": due,
                "retired": rot.retired,
                "retiredPl": rot.retired_pl,
                "eligibleInH": max(0.0, (rot.eligible_at - now) / 3600.0)
                if rot.retired and rot.eligible_at is not None
                else 0.0,
                "stopPct": doc.stop_pct,
                "cooldownDays": doc.cooldown_days,
                "waking": rot.waking,
                "wakingName": doc.bins[rot.waking].name if rot.waking in doc.bins else None,
                "switching": [
                    {"name": self._account_called(k), "to": tname} for k, tname in switching
                ],
                "dormancy": doc.dormancy,
                "auto": doc.auto_handover,
            },
        }

    def bins_create(self, name: str) -> dict[str, Any]:
        bid, why = self._bin_store.create(str(name or ""))
        if why is not None:
            return _no(why)
        return {"ok": True, "id": bid, "message": f"bin {str(name).strip()!r} created"}

    def bins_rename(self, bid: str, name: str) -> dict[str, Any]:
        why = self._bin_store.rename(str(bid), str(name or ""))
        return _no(why) if why else _ok("renamed")

    def bins_delete(self, bid: str) -> dict[str, Any]:
        why = self._bin_store.delete(str(bid))
        return _no(why) if why else _ok("bin deleted; its accounts are unbinned")

    def bins_posture(self, bid: str, posture: str) -> dict[str, Any]:
        why = self._bin_store.set_posture(str(bid), str(posture))
        return _no(why) if why else _ok(f"posture set to {posture}")

    def bins_assign(self, key: str, bid: str | None) -> dict[str, Any]:
        why = self._bin_store.assign(str(key), str(bid) if bid else None)
        if why is not None:
            return _no(why)
        return _ok("moved" if bid else "unbinned; it trades by its own settings")

    def bins_assign_many(self, keys: list[str], bid: str) -> dict[str, Any]:
        """Several accounts into one bin in a single gesture. Each lands on its own --
        one refusal (say, a stale row already binned from another window) never holds
        the rest back; whatever was refused is said by name."""
        took = 0
        refused: list[str] = []
        for key in keys:
            why = self._bin_store.assign(str(key), str(bid))
            if why is None:
                took += 1
            else:
                refused.append(f"{key}: {why}")
        if not took:
            return _no("; ".join(refused) or "nothing to add")
        said = "1 account added" if took == 1 else f"{took} accounts added"
        if refused:
            said += "; not " + "; ".join(refused)
        return _ok(said)

    def _place_pool(
        self, key: str, doc: bins_mod.BinsDoc, now: float
    ) -> tuple[str | None, str | None]:
        """Where a flagged account would land in the standing bins: ``binner.place``
        over the binned accounts' facts plus the newcomer's. Returns (bin id, note)."""
        facts = self._bin_facts(doc, now)
        prop = self._prop_store.current()
        facts[key] = self._account_facts(key, prop, now, self._engine.install_map([key]).get(key))
        return binner.place(doc.bins, facts, key)

    def _pool_join_state(
        self, key: str, doc: bins_mod.BinsDoc, now: float
    ) -> dict[str, Any] | None:
        """The pending-join reading for one flagged, unbinned account, proposing the
        join if none is recorded yet -- the flag may predate the bins, or a join's bin
        may have vanished -- so the engine can land it whichever page is open. A
        placement with no feasible home comes back as a note in words, not a join."""
        join = next((j for j in doc.joins if j[0] == key), None)
        if join is None:
            bid, note = self._place_pool(key, doc, now)
            if bid is None:
                return {"bin": None, "since": None, "note": note}
            if self._bin_store.propose_join(key, bid, now) is not None:
                return None
            join = (key, bid, now)
        b = doc.bins.get(join[1])
        return {"bin": b.name if b else None, "since": join[2], "note": None}

    def bins_pool(self, key: str, on: bool) -> dict[str, Any]:
        """The "joins the rotation" flag, flipped from the account's own page. Ticking
        it with bins standing places the account at once and records the pending join
        the engine lands at the account's next flat moment -- that wait is the veto
        window. Unticking is the veto itself and takes any pending join with it."""
        key = str(key)
        why = self._bin_store.set_pool(key, bool(on))
        if why is not None:
            return _no(why)
        if not on:
            return _ok("flag withdrawn — it stays out of the rotation")
        doc = self._bin_store.current()
        if not doc.bins:
            return _ok("in the rotation pool — Set up bins… on the Rotation page pre-picks it")
        if doc.bin_of(key) is not None:
            return _ok("already in a bin — it is in the rotation by that fact")
        state = self._pool_join_state(key, doc, time.time())
        if state is None:
            return _ok("flagged — the Rotation page says where it lands")
        if state["bin"] is None:
            return _ok(f"flagged — waiting: {state['note']}")
        return _ok(
            f"joins ‘{state['bin']}’ at its next flat moment — "
            "Dismiss (here or on the Rotation page) keeps it out"
        )

    def bins_dismiss_join(self, key: str) -> dict[str, Any]:
        """The veto: the pending join goes and the flag with it, so consent stays the
        one source of truth and nothing re-proposes until the flag is ticked again."""
        key = str(key)
        self._bin_store.drop_join(key)
        self._bin_store.set_pool(key, False)
        return _ok("dismissed — its rotation flag is off again")

    def bins_setup(self, keys: list[str]) -> dict[str, Any]:
        """Bins from nothing: the chosen accounts are laid out by the binner's own
        math (K derived from the count, a conservative bin for phase-2/funded, firm
        anti-affinity, values balanced) and the bins are created and filled in one
        gesture. Only from a clean slate -- with bins standing, Recompute is the
        arranger -- and inert until a bin is activated, so there is nothing to undo
        that a Delete or Unbin cannot."""
        self._refresh_shared()
        doc = self._bin_store.current()
        if doc.bins:
            return _no("bins already exist — Recompute rearranges them; this starts from none")
        chosen = list(dict.fromkeys(str(k).strip() for k in keys if str(k).strip()))
        if not chosen:
            return _no("pick at least one account")
        prop = self._prop_store.current()
        now = time.time()
        installs = self._engine.install_map(chosen)
        facts = {k: self._account_facts(k, prop, now, installs.get(k)) for k in chosen}
        layout = binner.bootstrap(facts)
        letters = "ABCDEFGH"
        n_cons = sum(1 for posture, _ in layout.groups if posture == "conservative")
        normal_i = cons_i = created = placed = 0
        for posture, members in layout.groups:
            if posture == "conservative":
                name = "Conservative" if n_cons == 1 else f"Conservative {letters[cons_i]}"
                cons_i += 1
            else:
                name = f"Bin {letters[normal_i]}"
                normal_i += 1
            bid, why = self._bin_store.create(name)
            if why is not None or bid is None:
                return _no(why or "could not create a bin")
            created += 1
            if posture == "conservative":
                self._bin_store.set_posture(bid, "conservative")
            for key in members:
                if self._bin_store.assign(key, bid) is None:
                    placed += 1
        said = (
            f"{created} bin{'' if created == 1 else 's'} created, "
            f"{placed} account{'' if placed == 1 else 's'} placed — "
            "review, adjust, then activate the first bin"
        )
        if layout.notes:
            said += ". " + "; ".join(layout.notes)
        return _ok(said)

    def bins_period(self, days_text: str, auto: bool | None = None) -> dict[str, Any]:
        said = str(days_text or "").strip()
        if not said.isdigit():
            return _no(f"{said!r} is not a whole number of days")
        why = self._bin_store.set_period(int(said))
        if why is not None:
            return _no(why)
        # The handover mode rides the period modal: one Save, both knobs. None (an
        # older caller) leaves the mode alone.
        if auto is not None:
            why = self._bin_store.set_auto_handover(bool(auto))
            if why is not None:
                return _no(why)
            if auto:
                return _ok(
                    f"period set to {said} days — the engine hands over by itself when "
                    "it is up, at a flat moment"
                )
        return _ok(f"period set to {said} days")

    def bins_stop(self) -> dict[str, Any]:
        why = self._bin_store.deactivate()
        if why is not None:
            return _no(why)
        return _ok("rotation stopped — every slave trades by its own settings")

    def bins_activate(self, bid: str, anyway: bool = False) -> dict[str, Any]:
        """The handover: strict no-overlap. The outgoing bin's visible book must be flat
        -- its copies were winding down under the resting gate -- and any member whose
        book cannot be read right now is said out loud rather than assumed flat. After a
        stop, the cooldown gates it further: going early returns ``confirm`` for the
        page's explicit are-you-sure, and only ``anyway`` passes the gate."""
        doc = self._bin_store.current()
        b = doc.bins.get(str(bid))
        if b is None:
            return _no("that bin is gone")
        rot = doc.rotation
        if rot.active == str(bid) and not rot.retired:
            return _no(f"{b.name} is already live")
        if rot.retired and rot.eligible_at is not None and not anyway:
            left = rot.eligible_at - time.time()
            if left > 0:
                out_name = doc.bins[rot.active].name if rot.active in doc.bins else "the bin"
                fell = f" at {rot.retired_pl:+.1%}" if rot.retired_pl is not None else ""
                hours = f"{left / 3600.0:.0f} h" if left >= 3600 else f"{left / 60.0:.0f} min"
                n = len(b.members)
                return {
                    "ok": False,
                    "confirm": (
                        f"{out_name} stopped{fell}. {b.name} becomes eligible in {hours}. "
                        f"Trading it now exposes {n} fresh account{'' if n == 1 else 's'} "
                        f"to the same week. Activate anyway?"
                    ),
                }
        dormant = self._engine.dormant_accounts()
        if rot.active is not None and rot.active in doc.bins:
            out = doc.bins[rot.active]
            held, unknown = self._bin_open_count(out, dormant)
            if held:
                return _no(
                    f"{out.name} still holds {held} open trade(s) or order(s); "
                    "the wheel waits for a flat book"
                )
            if unknown:
                return _no(
                    f"cannot read the book of {', '.join(unknown)} in {out.name}; "
                    "connect it (or unbin it) before handing over"
                )
        asleep = [k for k in b.members if k in dormant]
        switches = self._engine.switches_pending(b.members, str(bid))
        if asleep or switches:
            # Phase 5's two-phase handover: the bin's terminals are closed, so they
            # are started first -- the wheel rests meanwhile -- and the engine flips
            # the bin live with fresh anchors when they connect (or at the deadline,
            # with whoever did; the rest are named and anchored on first sight).
            # A member with no terminal of its own goes the same way: the wake window
            # is when the install that knows it is logged into it (spec §13).
            why = self._bin_store.begin_wake(str(bid), time.time() + _WAKE_GRACE_S)
            if why is not None:
                return _no(why)
            said = []
            if asleep:
                n = len(asleep)
                said.append(f"{n} terminal{'' if n == 1 else 's'} starting")
            if switches:
                n = len(switches)
                said.append(f"{n} logging into the bin's account{'' if n == 1 else 's'}")
            return _ok(
                f"{b.name} is waking: {' and '.join(said)}. "
                f"It goes live when they connect (up to ~{int(_WAKE_GRACE_S // 60)} min); "
                "the wheel rests meanwhile"
            )
        equity: dict[str, float] = {}
        for key in b.members:
            view = self._view_of_account(key)
            if view is not None and view.snapshot is not None and view.snapshot.equity is not None:
                equity[key] = view.snapshot.equity
        why = self._bin_store.activate(str(bid), equity, time.time())
        if why is not None:
            return _no(why)
        n = len(b.members)
        return _ok(
            f"bin {b.name} is live: {n} account{'' if n == 1 else 's'} trading, the rest resting"
        )

    def bins_wake(self, bid: str) -> dict[str, Any]:
        """Hold one resting bin awake by hand: its terminals start now -- for checking
        logins or eyeballing an account mid-rest -- and stay up until the next
        handover, when every hold clears and the bin goes back to sleep."""
        doc = self._bin_store.current()
        b = doc.bins.get(str(bid))
        if b is None:
            return _no("that bin is gone")
        if doc.rotation.active == str(bid) and not doc.rotation.retired:
            return _no(f"{b.name} is live; its terminals already run")
        why = self._bin_store.hold(str(bid))
        if why is not None:
            return _no(why)
        return _ok(
            f"{b.name} is waking: its terminals start now and stay up until the next handover"
        )

    def bins_dismiss(self) -> dict[str, Any]:
        self._bin_store.drop_proposal()
        return _ok("proposal dismissed")

    def bins_set_breakers(
        self, stop_text: str, cooldown_text: str, dormancy: bool = True
    ) -> dict[str, Any]:
        """The breaker dialog's save: the period stop percent (0 switches it off),
        the cooldown days the next activation stays gated after a stop, and whether a
        resting bin's terminals are closed (dormancy)."""
        stop_said = str(stop_text or "").replace("%", "").replace(",", ".").strip()
        try:
            stop = float(stop_said) if stop_said else 0.0
        except ValueError:
            return _no(f"{stop_said!r} is not a number")
        rest_said = str(cooldown_text or "").strip()
        if not rest_said.isdigit():
            return _no(f"{rest_said!r} is not a whole number of days")
        why = self._bin_store.set_breakers(stop, int(rest_said), bool(dormancy))
        if why is not None:
            return _no(why)
        bits = []
        bits.append(
            f"period stop at −{stop:g}%, cooldown {rest_said} day(s)"
            if stop > 0
            else "period stop off — bins retire only by your hand"
        )
        bits.append("resting bins close their terminals" if dormancy else "terminals stay running")
        return _ok("; ".join(bits))

    def bins_recompute(self) -> dict[str, Any]:
        """Run the rebinner and park its diff where every window sees it. Nothing moves
        here: the proposal is applied only by the person's click, at a flat moment."""
        self._refresh_shared()
        doc = self._bin_store.current()
        if not doc.bins:
            return _no("make bins first — the rebinner arranges, it does not invent bins")
        facts = self._bin_facts(doc, time.time())
        if not facts:
            return _no("no account is binned yet; add accounts to the bins first")
        got = binner.propose(doc.bins, facts)
        if not got.moves and not got.notes:
            self._bin_store.drop_proposal()
            return _ok("the bins already satisfy every rule; nothing to move")
        self._bin_store.save_proposal(
            {
                "computed_at": time.time(),
                "moves": [
                    {"key": m.key, "from": m.from_bin, "to": m.to_bin, "why": m.why}
                    for m in got.moves
                ],
                "notes": list(got.notes),
                "before": got.score_before,
                "after": got.score_after,
            }
        )
        if got.moves:
            n = len(got.moves)
            return _ok(
                f"{n} move{'' if n == 1 else 's'} proposed — review below, apply at a flat moment"
            )
        return _ok("nothing to move, but note: " + "; ".join(got.notes))

    def bins_apply(self) -> dict[str, Any]:
        """Apply the pending proposal. The standing rule -- computed any time, applied
        only at a flat boundary -- is enforced exactly where it matters: a proposal
        touching the live bin waits for that bin's visible book to be flat."""
        doc = self._bin_store.current()
        held = doc.proposal
        if held is None:
            return _no("no proposal is pending; recompute first")
        moves_raw = held.get("moves")
        moves: list[tuple[str, str, str]] = []
        touches_live = False
        if isinstance(moves_raw, list):
            for m in moves_raw:
                if not isinstance(m, dict):
                    continue
                mk, frm, to = m.get("key"), m.get("from"), m.get("to")
                if isinstance(mk, str) and isinstance(frm, str) and isinstance(to, str):
                    moves.append((mk, frm, to))
                    if doc.rotation.active is not None and doc.rotation.active in (frm, to):
                        touches_live = True
        if not moves:
            self._bin_store.drop_proposal()
            return _ok("the proposal held no moves; cleared")
        active = doc.rotation.active
        if touches_live and active is not None and active in doc.bins:
            live = doc.bins[active]
            held_n, unknown = self._bin_open_count(live, self._engine.dormant_accounts())
            if held_n:
                return _no(
                    f"the proposal touches the live bin and {live.name} still holds "
                    f"{held_n} open trade(s) or order(s); apply at a flat moment"
                )
            if unknown:
                return _no(
                    f"the proposal touches the live bin and the book of "
                    f"{', '.join(unknown)} cannot be read; connect it first"
                )
        applied, stale = self._bin_store.apply_moves(moves)
        said = f"{applied} move{'' if applied == 1 else 's'} applied"
        if stale:
            said += f"; {stale} skipped as stale (the fleet moved since) — recompute to re-check"
        return _ok(said)

    # --- the news page ----------------------------------------------------------------------
    # The calendar as the feed says it, and against each release what the news rules will
    # do -- computed from the same parameters the guard acts with, so the page never
    # promises anything the engine would not keep.

    def news_state(self) -> dict[str, Any]:
        """Everything the News page redraws from: the week's releases from today onward,
        each with the guard's answer to it, the filter fixings, and the next guarded one."""
        calendar = self._engine.news_calendar()
        now = time.time()
        cal = calendar.current()
        fetched = calendar.fetched_at()
        rules = self._news_rules()
        today = time.localtime(now)
        day_start = time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 0, 0, 0, 0, 0, -1))

        events: list[dict[str, Any]] = []
        currencies: set[str] = set()
        nxt: dict[str, Any] | None = None
        for e in cal.events or ():
            if e.when < day_start:
                continue
            counting = [r for r in rules if _news_counts(r["params"], e)]
            currencies.add(e.currency)
            events.append(
                {
                    "ts": e.when,
                    "day": self._news_day(e.when, now),
                    "time": "all day" if e.impact == "Holiday" else self._clock(e.when),
                    "ccy": e.currency,
                    "impact": e.impact,
                    "title": e.title,
                    "forecast": e.forecast,
                    "previous": e.previous,
                    "past": e.when < now,
                    "guarded": bool(counting),
                    "guard": self._news_cell(e, counting, rules),
                }
            )
            if nxt is None and e.when > now and counting:
                nxt = {
                    "ccy": e.currency,
                    "title": e.title,
                    "impact": e.impact,
                    "clock": self._clock(e.when),
                    "inWords": self._in_words(e.when - now),
                    "guard": self._news_banner(e, counting),
                }
        return {
            "known": cal.events is not None,
            "said": cal.said,
            "scanned": self._clock(fetched) if fetched else "",
            "ruled": bool(rules),
            "events": events,
            "currencies": sorted(currencies),
            "myCurrencies": self._my_currencies(),
            "next": nxt,
        }

    def news_rescan(self) -> dict[str, Any]:
        """Fetch the feed now, instead of on the hour. Synchronous: the page's button says
        it is scanning while this call runs on its own bridge thread."""
        calendar = self._engine.news_calendar()
        if calendar.refresh():
            cal = calendar.current()
            return _ok(f"calendar scanned: {len(cal.events or ())} releases this week")
        cal = calendar.current()
        why = cal.said or "the feed could not be read"
        return _no(f"{why}; the last copy stands")

    def _news_rules(self) -> list[dict[str, Any]]:
        """Each enforced news rule: the account's display name and its resolved parameters.
        Enforced means what the guard book means -- a slave's account, the set switched on,
        the rule switched on; one entry per account."""
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        for view in self._engine.views():
            if view.cfg.role is not Role.SLAVE:
                continue
            key = self._account_of_view(view)
            if key is None or key in seen:
                continue
            seen.add(key)
            guards = self._guards_doc.for_account(key)
            if not guards.enabled:
                continue
            for r in guards.rules:
                if r.type != "news" or not r.enabled:
                    continue
                params, _problems = r.resolved()
                out.append({"name": self._cfg.display_name(view.cfg.terminal_id), "params": params})
        return out

    def _news_cell(
        self, e: NewsEvent, counting: list[dict[str, Any]], rules: list[dict[str, Any]]
    ) -> str:
        """The GUARD column: what will be done about this release, or why nothing will.
        Identical rules on several accounts read as one line; differing ones are named."""
        if not counting:
            if rules and e.impact == MEDIUM and all(r["params"]["impact"] == "high" for r in rules):
                return "rule counts high impact only"
            return ""
        texts: dict[str, list[str]] = {}
        for r in counting:
            texts.setdefault(_news_said(r["params"], e), []).append(r["name"])
        if len(texts) == 1:
            return next(iter(texts))
        return " · ".join(f"{said} on {', '.join(names)}" for said, names in texts.items())

    def _news_banner(self, e: NewsEvent, counting: list[dict[str, Any]]) -> str:
        """The banner's sentence: the cell's answer plus who it protects."""
        names = sorted({r["name"] for r in counting})
        return f"{self._news_cell(e, counting, counting)} · guards {', '.join(names)}"

    def _my_currencies(self) -> list[str] | None:
        """The currencies the open book touches, for the page's narrowing filter. None when
        a symbol's name cannot be read -- any news moves it, so the filter cannot narrow."""
        engine = self._engine
        symbols = {p.symbol for p in engine.direct_positions()}
        symbols |= {o.symbol for o in engine.direct_orders()}
        for view in engine.views():
            snap = view.snapshot
            if snap is not None and snap.open_positions:
                symbols |= {p.symbol for p in snap.open_positions}
        out: set[str] = set()
        for s in symbols:
            ccys = symbol_currencies(s)
            if ccys is None:
                return None
            out |= ccys
        return sorted(out)

    @staticmethod
    def _clock(ts: float) -> str:
        return time.strftime("%H:%M", time.localtime(ts))

    @staticmethod
    def _news_day(ts: float, now: float) -> str:
        """The section a release files under: TODAY, TOMORROW, else the weekday."""
        here = time.localtime(ts)
        today = time.localtime(now)
        tomorrow = time.localtime(now + 86400)
        if here[:3] == today[:3]:
            return "TODAY"
        if here[:3] == tomorrow[:3]:
            return "TOMORROW"
        return time.strftime("%A", here).upper()

    @staticmethod
    def _in_words(seconds: float) -> str:
        s = max(0, int(seconds))
        if s < 60:
            return "now"
        if s < 3600:
            return f"in {s // 60} min"
        if s < 86400:
            return f"in {s // 3600} h {(s % 3600) // 60} min"
        return f"in {s // 86400} d {(s % 86400) // 3600} h"

    # --- the history page ------------------------------------------------------------------
    # What became of each copied trade on each slave, read back from the on-disk history.
    # The store keeps the facts and the retired TUI history page set the wording; the bridge only narrows
    # to what the filter asks and hands the page ready-worded rows.

    def history_state(self, tid: str, symbol: str, failed: bool, query: str) -> dict[str, Any]:
        """Everything the History page redraws from: the copied trades that pass the
        filter, the most recently copied first, each with every step taken with it --
        and the filter's own choices (the slaves, the symbols seen), read from everything
        kept so narrowing never hides where a choice would lead."""
        cfg = self._cfg
        now = time.time()
        slaves = [
            {"tid": t.terminal_id, "name": cfg.display_name(t.terminal_id)} for t in cfg.slaves
        ]
        tid = str(tid)
        wanted = [str(s["tid"]) for s in slaves] if tid in ("", "all") else [tid]
        kept: list[tuple[Trade, str]] = []
        for one in wanted:
            name = cfg.display_name(one)
            kept.extend((trade, name) for trade in self._engine.trade_history(one))
        kept.sort(key=lambda it: it[0].first, reverse=True)
        symbols = sorted({t.symbol for t, _ in kept})
        q = str(query).strip().lower()
        matched = [
            (t, name)
            for t, name in kept
            if (symbol in ("", "all") or t.symbol == symbol)
            and (not failed or t.problems)
            and (
                not q
                or q
                in f"#{t.master_ticket} {t.symbol} {t.label} {name} "
                f"{self._account_called(t.account) if t.account else ''}".lower()
            )
        ]
        return {
            "days": cfg.history_days,
            "slaves": slaves,
            "symbols": symbols,
            "total": len(kept),
            "matched": len(matched),
            "trades": [self._trade_card(t, name, now) for t, name in matched[:_HISTORY_SHOWN]],
        }

    def _trade_card(self, trade: Trade, slave: str, now: float) -> dict[str, Any]:
        entry = trade.entry
        return {
            "key": f"{trade.terminal_id}|{trade.master_ticket}",
            "slave": slave,
            # The account the trade ran on -- a terminal install the rotation switches
            # files several accounts' trades under one slave name, and this tells them
            # apart. Empty for steps written before the stamp existed.
            "account": self._account_called(trade.account) if trade.account else "",
            "ticket": trade.master_ticket,
            "symbol": trade.symbol,
            "label": trade.label,
            # Rounded to shed float noise the broker's fill arithmetic leaves in the store
            # (5.9399999999999995 for 5.94): the card prints this value verbatim.
            "lots": round(entry.lots, 8) if entry is not None and entry.lots is not None else None,
            "status": trade.status,
            "problems": trade.problems,
            "steps": [self._step_row(s, now) for s in trade.steps],
        }

    def _step_row(self, step: Step, now: float) -> dict[str, Any]:
        return {
            "when": self._step_when(step.ts, now),
            "action": step.action,
            "detail": step.slave,
            "master": step.master,
            "guard": step.guard,
            "tone": _step_tone(step),
        }

    @staticmethod
    def _step_when(ts: float, now: float) -> str:
        """``23:08:15`` today, ``04 Oct 23:08`` before it -- the TUI history page's clock."""
        here, today = time.localtime(ts), time.localtime(now)
        if here[:3] == today[:3]:
            return time.strftime("%H:%M:%S", here)
        return time.strftime("%d %b %H:%M", here)

    # --- the log dock --------------------------------------------------------------------------
    # The TUI log page's read, served to a dock that sits under every page: copier.log and
    # the day book merged (mt5copier/log_entries.py owns the parsing, the attribution and
    # the merge), narrowed in the bridge the way the history page narrows.

    def _log_entries(self) -> list[LogEntry]:
        """``copier.log`` and the day book, merged. The file is parsed again only when it
        has changed; the day book is cheap to read every time."""
        cfg = self._cfg
        path = log_dir() / "copier.log"
        try:
            stat = path.stat()
            seen: object = (stat.st_size, stat.st_mtime)
        except OSError:
            seen = None
        since = self._engine.day_book_since
        stamp = (seen, since, tuple((tid, t.label) for tid, t in cfg.terminals.items()))
        if stamp != self._log_cache[0]:
            names = terminal_names(
                {tid: (t.label, cfg.display_name(tid)) for tid, t in cfg.terminals.items()}
            )
            text = read_log_tail(path, max_lines=_LOG_LINES)
            self._log_cache = (stamp, file_entries(text, names, covered_from=since))
        master = cfg.master
        events = event_entries(self._engine.day_book(), master.terminal_id if master else None)
        return merge(self._log_cache[1], events)

    def _log_who(self, entry: LogEntry, numbers: dict[str, str]) -> str:
        """The Who column, as the day book names them: "Master (name)", "Slave 2 (name)"."""
        if entry.terminal_id is None:
            return "copier"
        number = numbers.get(entry.terminal_id)
        if number == "A":
            role = "Master"
        elif number:
            role = f"Slave {number}"
        else:
            role = "Terminal"
        return f"{role} ({self._cfg.display_name(entry.terminal_id)[:24]})"

    def log_state(self, tid: str, problems: bool, query: str) -> dict[str, Any]:
        """Everything the log dock redraws from. Narrowing is in the bridge, as the history
        page's is: the search reaches what a line shows -- its level and terminal as well as
        its text -- and the problems count stays honest under the problems-only tick."""
        cfg = self._cfg
        tid, query = str(tid), str(query)
        numbers = {t.terminal_id: str(n) for n, t in enumerate(cfg.slaves, start=1)}
        master = cfg.master
        if master is not None:
            numbers[master.terminal_id] = "A"

        def who(entry: LogEntry) -> str:
            return self._log_who(entry, numbers)

        scoped = select(self._log_entries(), problems_only=False, terminal_id=tid or None)
        scoped = search(scoped, search_words(query), who)
        shown = select(scoped, problems_only=bool(problems), terminal_id=None)
        now = time.time()
        return {
            "rows": [
                {
                    "when": self._step_when(e.ts, now),
                    "who": who(e),
                    "tid": e.terminal_id,
                    "text": e.text,
                    "tone": e.tone.value,
                }
                for e in shown[-_LOG_SHOWN:]
            ],
            "problems": sum(1 for e in scoped if e.level.problem),
            "matched": len(shown),
            "terminals": [{"tid": t, "name": cfg.display_name(t)} for t in cfg.terminals],
        }

    # --- account login helpers ----------------------------------------------------------------

    def _account_called(self, key: str) -> str:
        called = self._cfg.account_names.get(key)
        return f"{called} ({key})" if called else key

    def _log_in(self, tid: str, acct: account_switch.Account) -> account_switch.LoginResult:
        """Log one terminal in, blocking this bridge thread: each login starts its
        terminal, and one at a time they need not compete."""
        exe = self._cfg.terminals[tid].exe_path
        if exe is None:  # problems() has checked usable; a race reads as a failed login
            return account_switch.LoginResult(False, "it has no terminal executable")
        try:
            return account_switch.log_in(exe, acct, log_dir() / f"login-{tid[:8]}.log")
        except Exception as exc:
            log.exception("logging %s in to %s@%s failed", tid[:8], acct.login, acct.server)
            return account_switch.LoginResult(False, f"the login process failed: {exc!r}")

    # --- the settings page --------------------------------------------------------------------
    # The copier's own settings, the TUI g form: what a value means, its bounds, and the two
    # gates on the mode (copying stopped, LIVE typed) are all general_edit's. This translates.

    def _slave_names(self) -> list[str]:
        return [self._cfg.display_name(t.terminal_id) for t in self._cfg.slaves]

    def settings_state(self) -> dict[str, Any]:
        """What the form fills from, and the facts the notes above it word."""
        cfg = self._cfg
        return {
            "profile": active_profile(),
            "values": initial_general(cfg),
            "profileMode": cfg.mode.value,
            "copying": cfg.copying_enabled,
            "dryRun": cfg.dry_run,
        }

    @staticmethod
    def _general_raw(raw: dict[str, Any]) -> dict[str, str | bool]:
        """The page's fields as apply_general reads them: the mode a bool, the rest text.
        Only known names pass -- an extra key is a page bug, not a reason to refuse a save."""
        out: dict[str, str | bool] = {}
        for name in GENERAL:
            if name not in raw:
                continue
            value = raw[name]
            out[name] = value if isinstance(value, bool) else str(value)
        return out

    @staticmethod
    def _desk_errors(errors: dict[str, str]) -> dict[str, str]:
        """The model's messages with the TUI's keys reworded for this window: the mode gate
        names d, which here is the title bar's halt button."""
        say = {
            "copying is running: stop it with d first, then change the mode": (
                "copying is running: halt it (the title bar button) first, then change the mode"
            ),
        }
        return {name: say.get(text, text) for name, text in errors.items()}

    def settings_check(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Per-field errors and what a save would change, as the person types. Nothing is
        saved; the sentence keeps the Save button honest the way the guards form's READS-AS
        does."""
        outcome = apply_general(self._cfg, self._general_raw(raw))
        return {
            "errors": self._desk_errors(outcome.errors),
            "changes": describe_changes(outcome.changes, limit=160) if outcome.changes else "",
            "goesLive": outcome.confirm_live,
        }

    def settings_save(
        self, raw: dict[str, Any], profile_mode: str, typed: str | None = None
    ) -> dict[str, Any]:
        """Save the form, the TUI GeneralForm's own order: everything is checked first, the
        mode switch is ruled on by the engine, and only then is anything written -- a form
        half-applied is worse than one refused whole. ``typed`` is the LIVE confirmation;
        None when not asked yet, and an edit that goes live without it answers ``needLive``
        so the page can ask and send again."""
        cfg = self._cfg
        outcome = apply_general(cfg, self._general_raw(raw), typed=typed)
        if outcome.confirm_live and typed is None:
            return {"ok": False, "needLive": True, "slaves": self._slave_names()}
        if not outcome.ok:
            return {
                "ok": False,
                "errors": self._desk_errors(outcome.errors),
                "message": "Correct the marked values; nothing was changed.",
            }

        try:
            wanted = AppMode(profile_mode)
        except ValueError:
            return _no(f"unknown profile mode {profile_mode!r}")
        switched = False
        if wanted is not cfg.mode:
            refusal = self._engine.set_mode(wanted)
            if refusal is not None:
                return {"ok": False, "errors": {"profile_mode": refusal}, "message": refusal}
            switched = True

        if not outcome.changes and not switched:
            return {
                "ok": True,
                "messages": [{"text": "The copier's settings: no changes.", "tone": ""}],
            }

        messages: list[dict[str, str]] = []
        if outcome.changes:
            commit_general(cfg, outcome)
            log.warning("copier settings changed: %s", describe_changes(outcome.changes))
            messages.append(
                {"text": f"Saved: {describe_changes(outcome.changes, limit=160)}.", "tone": "ok"}
            )
        if switched:
            messages.append(
                {
                    "text": "This profile now trades directly: the Trading page places orders, "
                    "and every enabled slave copies them."
                    if wanted is AppMode.TRADING
                    else "This profile now copies a master terminal: drag one into the MASTER "
                    "zone on Terminals.",
                    "tone": "warn",
                }
            )
        changed = {c.name for c in outcome.changes}
        if DRY_RUN in changed and not cfg.dry_run:
            messages.append(
                {
                    "text": "LIVE: real orders are sent once copying resumes — the title "
                    "bar button.",
                    "tone": "warn",
                }
            )
        if changed & set(APPLIES_ON_CONNECT):
            messages.append(
                {
                    "text": "The check interval and retry schedule reach each terminal the "
                    "next time its connection starts.",
                    "tone": "",
                }
            )
        why = self._persist()
        if why is not None:
            messages.append({"text": why, "tone": "bad"})
        return {"ok": True, "messages": messages}

    # --- the symbol catalog card --------------------------------------------------------------

    def catalog_state(self) -> dict[str, Any]:
        """The shared symbol catalog as the settings card edits it: one line of currencies and
        one list per class, as saved -- or the seeds, before any save has been made."""
        cat = self._catalog_store.current()
        return {
            "currencies": " ".join(sorted(cat.currencies)),
            "classes": {clas: ", ".join(cat.lists.get(clas, ())) for clas in LISTED},
        }

    def catalog_save(self, currencies: str, classes: dict[str, Any]) -> dict[str, Any]:
        """Save the catalog whole, as the card holds it -- the saved file is the complete
        truth, which is what lets a removed seed stay removed. Refused whole on any problem,
        with the problems per field."""

        def tokens(text: str) -> list[str]:
            return [t for t in re.split(r"[\s,;]+", text) if t]

        errors: dict[str, str] = {}
        codes = tokens(str(currencies))
        bad = [t for t in codes if not re.fullmatch(r"[A-Za-z]{3}", t)]
        if bad:
            errors["currencies"] = "a currency is three letters: " + ", ".join(bad[:5])
        lists: dict[str, list[str]] = {}
        for clas in LISTED:
            names = tokens(str((classes or {}).get(clas, "")))
            # A base name: letters and digits, with the punctuation broker names carry.
            odd = [t for t in names if not re.fullmatch(r"[A-Za-z0-9._#&-]{1,32}", t)]
            if odd:
                errors[clas] = "not a symbol name: " + ", ".join(t[:16] for t in odd[:3])
            lists[clas] = names
        if errors:
            return {"ok": False, "errors": errors, "message": "Correct the marked lists."}
        cat = self._catalog_store.save(codes, lists)
        listed = sum(len(v) for v in cat.lists.values())
        log.warning(
            "symbol catalog saved: %d currencies, %d listed symbols", len(cat.currencies), listed
        )
        return _ok(
            f"Symbol catalog saved: {len(cat.currencies)} currencies, "
            f"{listed} listed symbols. It applies to every profile at once."
        )

    # --- the terminal detail page -------------------------------------------------------------
    # One terminal's own page: its header facts and its settings form, the TUI s form for a
    # slave and the m form for the master. What a value means, its bounds, and that an edit
    # keeps open copies are settings_edit's and the engine's; this translates, and works the
    # example with the same gather the TUI form does.

    _MASTER_FIELDS = (
        "management",
        "breakeven_mode",
        "breakeven_trigger_r",
        "breakeven_book_percent",
        "symbol_prefix",
        "symbol_suffix",
    )
    _BROKERS_OWN = ("symbol_prefix", "symbol_suffix", "symbol_map")
    """Names that fit one broker's symbols, so copying another slave's settings leaves them."""

    def _view_of(self, tid: str) -> TerminalView | None:
        return next((v for v in self._engine.views() if v.cfg.terminal_id == tid), None)

    def _slave_gather(
        self, tid: str
    ) -> tuple[float | None, list[MasterTrade], dict[int, PriceValue], dict[int, str]]:
        """The slave's balance, the master's trades and this slave's price values -- the TUI
        form's _gather, read fresh on each check: the example is about the settings, worked
        on whatever is true now."""
        engine = self._engine
        cfg = self._cfg
        views = {v.cfg.terminal_id: v for v in engine.views()}
        view = views.get(tid)
        balance = view.snapshot.balance if view is not None and view.snapshot else None

        held: list[MasterTrade] = []
        master = cfg.master
        mview = views.get(master.terminal_id) if master is not None else None
        if master and mview and mview.snapshot and mview.snapshot.open_positions:
            for p in sorted(mview.snapshot.open_positions, key=lambda p: p.time, reverse=True):
                name = undecorate(p.symbol, master.symbol_prefix, master.symbol_suffix)
                held.append(
                    MasterTrade(
                        p.ticket, name, p.type is PositionType.BUY, p.price_open, p.sl, p.tp
                    )
                )
        events_ = engine.day_book()
        trades = _detail_trades(held, events_)
        symbols = {t.ticket: t.symbol for t in trades}
        for e in events_:
            symbols.setdefault(e.master_ticket, e.symbol)
        fills: dict[int, PriceValue] = {}
        for c in engine.open_copies(tid) or ():
            if c.price_value > 0:
                fills[c.master_ticket] = PriceValue(c.price_value, c.point)
        for r in reversed(engine.recent_results()):
            res = r.result
            if res.terminal_id == tid and res.ok and res.price_value:
                fills.setdefault(res.master_ticket, PriceValue(res.price_value, res.point or 0.0))
        return balance, trades, fills, symbols

    def _example_dict(self, tid: str, checked: TerminalConfig | None) -> dict[str, str]:
        if checked is None:
            return {
                "lead": "Correct the settings above to see what this slave would open.",
                "working": "",
                "result": "",
                "note": "",
            }
        balance, trades, fills, symbols = self._slave_gather(tid)
        trade, price = pick(trades, fills, symbols, checked.invert)
        ex = work(checked, balance, trade, price)
        return {"lead": ex.lead, "working": ex.working, "result": ex.result, "note": ex.note}

    def _master_symbols(self, tid: str) -> list[str]:
        """The master's held symbol names, for the decoration example."""
        view = self._view_of(tid)
        held = (view.snapshot.open_positions if view is not None and view.snapshot else None) or ()
        return list(dict.fromkeys(p.symbol for p in held))

    @staticmethod
    def _symbol_example(symbols: list[str], prefix: str, suffix: str) -> list[dict[str, str]]:
        """What the slaves will be given for a few of the master's names -- the retired TUI master form's
        example, as rows the page draws."""
        prefix, suffix = prefix.strip(), suffix.strip()
        if not symbols:
            symbols = [f"{prefix}EURUSD{suffix}"] if prefix or suffix else ["EURUSD"]
        return [{"symbol": s, "plain": undecorate(s, prefix, suffix)} for s in symbols[:4]]

    def _stake_line(self, tid: str) -> dict[str, str]:
        """The TUI form's footing: what a change does to the copies this slave holds."""
        held = self._engine.open_copies(tid)
        if held is None:
            return {
                "text": "Could not read what is open on this slave: you are asked before a "
                "change gives anything up.",
                "tone": "red",
            }
        if not held:
            return {
                "text": "Nothing is open on this slave, so a change gives nothing up.",
                "tone": "",
            }
        return {
            "text": f"{copies_word(len(held))} on this slave "
            f"{'stays' if len(held) == 1 else 'stay'} managed through a change, each as it "
            "was opened.",
            "tone": "",
        }

    def _account_kind(self, tcfg: TerminalConfig) -> str:
        """The header's account fact, the TUI form's own four states."""
        view = self._view_of(tcfg.terminal_id)
        snap = view.snapshot if view is not None else None
        if snap is None or snap.trade_mode is None:
            return "unread"
        if snap.trade_mode == ACCOUNT_TRADE_MODE_DEMO:
            return "demo"
        return "live-allowed" if tcfg.allow_live_trading else "live-held"

    def terminal_detail_state(self, tid: str) -> dict[str, Any]:
        """Everything the detail page redraws from, in one call per poll."""
        tid = str(tid)
        cfg = self._cfg
        tcfg = cfg.terminals.get(tid)
        if tcfg is None:
            return _no("that terminal is gone; rescan")
        view = self._view_of(tid)
        card = self._card(view, self._engine.holds()) if view is not None else None
        out: dict[str, Any] = {
            "ok": True,
            "tid": tid,
            "name": cfg.display_name(tid),
            "role": str(tcfg.role),
            "card": card,
            "dryRun": cfg.dry_run,
            "accountKind": self._account_kind(tcfg),
            "lockedBy": ownership.owned_elsewhere_for(tcfg),
        }
        if tcfg.role is Role.SLAVE:
            values = initial_values(tcfg)
            # The one-line input's spelling; apply_edits parses commas and newlines alike.
            values["symbol_map"] = ", ".join(f"{k}={t}" for k, t in sorted(tcfg.symbol_map.items()))
            master = cfg.master
            out["values"] = values
            out["masterSays"] = master is not None and master.management is Management.MASTER
            out["stake"] = self._stake_line(tid)
            out["example"] = self._example_dict(tid, tcfg)
            out["copyFrom"] = [
                {"tid": c.terminal_id, "name": cfg.display_name(c.terminal_id)}
                for c in cfg.slaves
                if c.terminal_id != tid
            ]
        elif tcfg.role is Role.MASTER:
            out["values"] = {
                name: initial_text(tcfg, BY_NAME[name]) for name in self._MASTER_FIELDS
            }
            out["symbolExample"] = self._symbol_example(
                self._master_symbols(tid), tcfg.symbol_prefix, tcfg.symbol_suffix
            )
        return out

    def terminal_overview_state(self, tid: str) -> dict[str, Any]:
        """Everything the detail page's Overview tab redraws from, in one call per poll:
        the TUI enter page's three ruled columns, then the positions and orders tables.
        Display only, end to end -- nothing here feeds back into what is copied."""
        tid = str(tid)
        cfg = self._cfg
        tcfg = cfg.terminals.get(tid)
        if tcfg is None:
            return _no("that terminal is gone; rescan")
        engine = self._engine
        holds = engine.holds()
        views = engine.views()
        view = next((v for v in views if v.cfg.terminal_id == tid), None)
        snap = view.snapshot if view is not None else None
        stats = engine.terminal_stats(tid)
        ping = format_ping(snap.ping_last_us if snap is not None else None)
        out: dict[str, Any] = {
            "ok": True,
            "tid": tid,
            "name": cfg.display_name(tid),
            "role": str(tcfg.role),
            "card": self._card(view, holds) if view is not None else None,
            "dryRun": cfg.dry_run,
            "accountKind": self._account_kind(tcfg),
            "connected": format_duration(stats.connected_for_s)
            if stats.connected_for_s is not None
            else None,
            "ping": None if ping == "—" else ping,
            "leverage": snap.leverage if snap is not None else None,
            "account": _ov_account(snap),
        }

        slaves = [v for v in views if v.cfg.role is Role.SLAVE]
        if tcfg.role is Role.MASTER:
            out["copiedTo"] = {
                "who": "master manages"
                if tcfg.management is Management.MASTER
                else "slaves manage",
                "slaves": [
                    {
                        "name": cfg.display_name(v.cfg.terminal_id),
                        "card": self._card(v, holds),
                    }
                    for v in slaves
                ],
            }
        else:
            out["rule"] = _ov_rule_rows(
                tcfg,
                snap.currency if snap is not None else None,
                _ov_example_symbol(views),
                managed=cfg.manages(tcfg),
            )

        if tcfg.role is Role.SLAVE:
            out["copying"] = {
                "rows": _ov_copying_rows(stats),
                "latencies": [round(v, 1) for v in stats.latencies_ms],
            }
        else:
            out["connection"] = {
                "rows": _ov_connection_rows(stats, snap),
                "note": "The master is only read from, so there is no copying to time here."
                if tcfg.role is Role.MASTER
                else "Copying is measured on slaves only.",
            }

        out["positions"] = None
        out["orders"] = None
        if snap is not None:
            is_slave = tcfg.role is Role.SLAVE
            copies = engine.open_copies(tid) if is_slave else None
            if tcfg.role is Role.MASTER:
                rows = position_rows(
                    snap,
                    is_master=True,
                    held_by=held_by_counts(engine.open_copies(v.cfg.terminal_id) for v in slaves),
                    slave_count=len(slaves),
                )
            else:
                mview = next((v for v in views if v.cfg.role is Role.MASTER), None)
                if engine.direct_mode():
                    # Direct trading has no master terminal: the virtual book is the
                    # master side, or every healthy copy would read "closed on master".
                    master_positions: tuple[Position, ...] | None = engine.direct_positions()
                else:
                    master_positions = (
                        mview.snapshot.open_positions
                        if mview is not None and mview.snapshot is not None
                        else None
                    )
                rows = position_rows(
                    snap,
                    is_master=False,
                    copies=copies,
                    master_positions=master_positions,
                    orphan_tickets=(o.slave_ticket for o in engine.orphans(tid)),
                )
            by_ticket = {
                c.slave_ticket: c
                for c in copies or ()
                if c.slave_ticket is not None and not c.resting
            }
            prows = None
            total = None
            if rows is not None:
                prows = [
                    _ov_position_row(r, by_ticket.get(r.ticket), tcfg, is_slave=is_slave)
                    for r in rows
                ]
                total = sum(r.profit for r in rows if r.profit is not None)
            out["positions"] = {
                "unreadable": rows is None,
                "rows": prows or [],
                "total": total,
                "exposure": _ov_exposure(snap.open_positions),
            }
            orders = snap.pending_orders
            if orders is None:
                if snap.is_live:
                    out["orders"] = {"unreadable": True, "rows": [], "anyStopLimit": False}
            else:
                resting = {
                    c.slave_ticket: c
                    for c in copies or ()
                    if c.resting and c.slave_ticket is not None
                }
                ordered = sorted(orders, key=lambda o: (o.symbol, o.ticket))
                now = time.time()
                out["orders"] = {
                    "unreadable": False,
                    "rows": [
                        _ov_order_row(o, resting.get(o.ticket), is_slave=is_slave, now=now)
                        for o in ordered
                    ],
                    "anyStopLimit": any(o.type.is_stop_limit for o in ordered),
                }
        return out

    @staticmethod
    def _terminal_raw(raw: dict[str, Any]) -> dict[str, str | bool]:
        """The page's fields as apply_edits reads them. Only known names pass -- an extra key
        is a page bug, not a reason to refuse a save."""
        out: dict[str, str | bool] = {}
        for name, value in raw.items():
            if name in BY_NAME:
                out[name] = value if isinstance(value, bool) else str(value)
        return out

    def terminal_settings_check(self, tid: str, raw: dict[str, Any]) -> dict[str, Any]:
        """Per-field errors, what a save would change, and the worked example, as the person
        types. Nothing is saved."""
        tid = str(tid)
        tcfg = self._cfg.terminals.get(tid)
        if tcfg is None:
            return {"errors": {"": "that terminal is gone; rescan"}, "changes": ""}
        outcome = apply_edits(tcfg, self._terminal_raw(raw))
        out: dict[str, Any] = {
            "errors": outcome.errors,
            "changes": describe_changes(outcome.changes, limit=160) if outcome.changes else "",
        }
        if tcfg.role is Role.SLAVE:
            out["example"] = self._example_dict(tid, outcome.config)
        elif tcfg.role is Role.MASTER:
            out["symbolExample"] = self._symbol_example(
                self._master_symbols(tid),
                str(raw.get("symbol_prefix", "")),
                str(raw.get("symbol_suffix", "")),
            )
        return out

    def terminal_settings_save(self, tid: str, raw: dict[str, Any]) -> dict[str, Any]:
        """Save the form, the TUI's own path: apply_edits rules on it, the engine swaps it in
        atomically, and open copies stay managed -- only unassigning or disabling orphans."""
        tid = str(tid)
        cfg = self._cfg
        tcfg = cfg.terminals.get(tid)
        if tcfg is None:
            return _no("that terminal is gone; rescan")
        who = ownership.owned_elsewhere_for(tcfg)
        if who is not None:
            return {
                "ok": False,
                "errors": {},
                "message": f"read-only: it is owned by profile {who!r}",
            }
        outcome = apply_edits(tcfg, self._terminal_raw(raw))
        if not outcome.ok:
            return {
                "ok": False,
                "errors": outcome.errors,
                "message": "Correct the marked values; nothing was changed.",
            }
        new = outcome.config
        assert new is not None
        if not outcome.changes:
            return {
                "ok": True,
                "messages": [{"text": f"{cfg.display_name(tid)}: no changes.", "tone": ""}],
            }
        refusal = self._engine.apply_settings(new)
        if refusal is not None:
            return {"ok": False, "errors": {}, "message": refusal}
        # The save is the account's newest settings: banked at once, so every other
        # profile holding this account adopts it on its next poll.
        config_mod.remember_policy(new)
        log.info(
            "settings changed for %s (%s): %s",
            new.label,
            tid[:8],
            describe_changes(outcome.changes),
        )
        messages = [
            {
                "text": f"{cfg.display_name(tid)}: {describe_changes(outcome.changes, limit=160)}.",
                "tone": "ok",
            }
        ]
        for warning in advisories(outcome):
            messages.append({"text": warning, "tone": "warn"})
        why = self._persist()
        if why is not None:
            messages.append({"text": why, "tone": "bad"})
        return {"ok": True, "messages": messages}

    def terminal_settings_from(self, source_tid: str) -> dict[str, Any]:
        """Another slave's settings to fill the form from, for review: its symbol prefix,
        suffix and renames are its broker's, so they stay out. Nothing is saved here."""
        src = self._cfg.terminals.get(str(source_tid))
        if src is None or src.role is not Role.SLAVE:
            return _no("that slave is gone; pick another")
        values = initial_values(src)
        for name in self._BROKERS_OWN:
            values.pop(name, None)
        return {
            "ok": True,
            "values": values,
            "name": self._cfg.display_name(src.terminal_id),
        }


_HISTORY_SHOWN = 100
"""Cards sent to the page at most per answer; the counts say what the filter left out."""


def _detail_trades(
    master_positions: list[MasterTrade], events_: list[MasterEvent]
) -> list[MasterTrade]:
    """The master's trades for the worked example, newest first, each once: what it holds,
    then what the day book saw -- the retired TUI settings form's _trades."""
    seen: set[int] = set()
    out: list[MasterTrade] = []
    for t in master_positions:
        if t.ticket not in seen:
            seen.add(t.ticket)
            out.append(t)
    for e in reversed(events_):
        if e.kind not in (ActionKind.OPEN, ActionKind.PLACE) or e.master_ticket in seen:
            continue
        if e.entry <= 0:
            continue
        seen.add(e.master_ticket)
        out.append(
            MasterTrade(e.master_ticket, e.symbol, e.label.startswith("buy"), e.entry, e.sl, e.tp)
        )
    return out


def _step_tone(step: Step) -> str:
    """The colour the retired TUI history page's step_color gave the step, named for the page to style
    by: a note blue, a problem red, a skip yellow, a dry run or a followed fill dim."""
    if step.kind == NOTE:
        return "note"
    if step.problem:
        return "bad"
    if step.outcome in (Outcome.SKIPPED.value, Outcome.NOT_COPIED.value):
        return "warn"
    if step.outcome in (Outcome.DRY_RUN.value, Outcome.FOLLOWS.value):
        return "dim"
    return ""


def _news_counts(p: dict[str, ParamValue], e: NewsEvent) -> bool:
    """Whether this rule counts this release -- the rule's own impact arithmetic."""
    impacts = {HIGH} if p["impact"] == "high" else {HIGH, MEDIUM}
    return e.impact in impacts


def _news_said(p: dict[str, ParamValue], e: NewsEvent) -> str:
    """One rule's answer to one release, worded like the design: the action and when, or
    the no-new-trades window when the rule only declines."""

    def clock(ts: float) -> str:
        return time.strftime("%H:%M", time.localtime(ts))

    scoped = p["affects"] == "currency" and e.currency != "ALL"
    if p["before_news"] != "nothing":
        acts = clock(e.when - float(p["act_before"]) * 60)
        what = (
            "breakeven open copies, close losers"
            if p["before_news"] == "breakeven"
            else "close open copies"
        )
        resting = f"cancel resting {e.currency}" if scoped else "cancel all resting"
        return f"acts {acts} · {what}, {resting}"
    start = clock(e.when - float(p["before"]) * 60)
    end = clock(e.when + float(p["after"]) * 60)
    which = f"{e.currency} " if scoped else ""
    return f"no new {which}trades {start}–{end}"


def _profile_age(ts: float | None) -> str:
    """When a profile last ran, the TUI picker's own words."""
    if ts is None:
        return "never opened"
    days = max(0, int((time.time() - ts) // 86400))
    if days == 0:
        return time.strftime("today %H:%M", time.localtime(ts))
    if days == 1:
        return "yesterday"
    return time.strftime("%Y-%m-%d", time.localtime(ts))


# --- the detail page's Overview tab -----------------------------------------------------------
# The TUI enter page's three ruled columns and its tables, as JSON. The wording was ported
# from the TUI's detail screen (now retired); every number comes from mt5copier/terminal_detail.py
# and copy_stats.py, the same UI-free helpers the TUI read. Tones are the app's palette words.

_TIER_TONE = {
    "good": "",
    "warning": "yellow",
    "serious": "red",
    "critical": "red",
    "muted": "muted",
}


def _ov_row(label: str, text: str, tone: str = "") -> dict[str, str]:
    return {"label": label, "text": text, "tone": tone}


def _ov_account(snap: Snapshot | None) -> dict[str, Any] | None:
    """The ACCOUNT column's numbers; the page formats and draws the gauge."""
    if snap is None:
        return None
    gauge = margin_gauge(snap)
    pl = (
        snap.equity - snap.balance if snap.equity is not None and snap.balance is not None else None
    )
    return {
        "balance": snap.balance,
        "floating": pl,
        "equity": snap.equity,
        "margin": snap.margin,
        "marginFree": gauge.free,
        "usedFraction": gauge.used_fraction,
        "levelPct": gauge.level_pct,
        "levelTier": gauge.level_tier,
        "noMargin": snap.margin == 0,
    }


def _ov_example_symbol(views: list[TerminalView]) -> str:
    """A symbol the master holds, to show how its name changes here; EURUSD if none."""
    master = next((v for v in views if v.cfg.role is Role.MASTER), None)
    held = master.snapshot.open_positions if master is not None and master.snapshot else None
    return held[0].symbol if held else "EURUSD"


def _ov_risk_text(tcfg: TerminalConfig, currency: str | None) -> str:
    if tcfg.sizing_mode is SizingMode.FIXED_CASH_RISK:
        return f"{tcfg.risk_cash:,g} {currency or ''}".rstrip() + " a trade"
    return f"{tcfg.risk_percent:g}% of balance"


def _ov_few(names: Sequence[str]) -> str:
    shown = ", ".join(names[:3])
    return shown + (f" +{len(names) - 3}" if len(names) > 3 else "")


def _ov_symbol_rows(tcfg: TerminalConfig, example: str) -> list[dict[str, str]]:
    """Which of the master's symbols it takes, and the name each is traded under here."""
    if tcfg.symbol_whitelist:
        which = f"only {_ov_few(tcfg.symbol_whitelist)}"
    elif tcfg.symbol_blacklist:
        which = f"all except {_ov_few(tcfg.symbol_blacklist)}"
    else:
        which = "all"
    rows = [_ov_row("Symbols copied", which)]
    if tcfg.symbol_whitelist and tcfg.symbol_blacklist:
        rows.append(_ov_row("  never", _ov_few(tcfg.symbol_blacklist)))
    # A renamed symbol keeps its own name, so the example is one the decoration applies to.
    example = example.upper()
    if example in tcfg.symbol_map:
        example = next((s for s in ("EURUSD", "XAUUSD") if s not in tcfg.symbol_map), example)
    if tcfg.symbol_prefix or tcfg.symbol_suffix:
        here = f"{tcfg.symbol_prefix}{example}{tcfg.symbol_suffix}"
        rows.append(_ov_row("Name on this broker", f"{example} is traded as {here}"))
    else:
        rows.append(_ov_row("Name on this broker", "the same as the master's"))
    renamed = sorted(tcfg.symbol_map.items())
    for n, (master, here) in enumerate(renamed[:3]):
        rows.append(_ov_row("Renamed" if n == 0 else "", f"{master} is traded as {here}"))
    if len(renamed) > 3:
        rows.append(_ov_row("", f"+{len(renamed) - 3} more (Settings tab)", "muted"))
    return rows


def _ov_rule_rows(
    tcfg: TerminalConfig, currency: str | None, example: str, *, managed: bool
) -> list[dict[str, str]]:
    """How trades are copied to it, in the words of its settings form."""
    if tcfg.no_stop_policy is NoStopPolicy.SKIP:
        no_stop = "skip the trade"
    else:
        no_stop = f"copy {tcfg.no_stop_lot_multiple:g}x its lots"
    rule = breakeven_rule(tcfg)
    if managed:
        be = "the master's stop moves"
    else:
        be = "off" if rule == "off" else f"at {rule}"
    rows = [_ov_row("Risk per trade", _ov_risk_text(tcfg, currency))]
    if tcfg.max_lot is not None:
        rows.append(_ov_row("Largest lot", f"{tcfg.max_lot:g}"))
    rows += [
        _ov_row("Master has no stop", no_stop),
        _ov_row(
            "Direction",
            "reversed" if tcfg.invert else "same as master",
            "yellow" if tcfg.invert else "",
        ),
        _ov_row(
            "Once open",
            "the master manages it: stop and target moves, partial closes"
            if managed
            else "this slave manages it",
        ),
        _ov_row("Pending orders", "copied" if tcfg.copy_pending else "not copied"),
        _ov_row(
            "Refused pending price",
            "retried as the other type, then at market" if tcfg.pending_fallback else "not copied",
        ),
        _ov_row("Breakeven", be),
    ]
    rows += _ov_symbol_rows(tcfg, example)
    if tcfg.allow_live_trading:
        rows.append(_ov_row("Live trading", "allowed", "red"))
    return rows


def _ov_ms(value: float | None) -> str:
    return "—" if value is None else f"{value:,.0f}"


def _ov_slippage(value: float | None, *, colour: bool = True) -> tuple[str, str]:
    """Points from the master's price: ``1,175 pts worse`` in red, or better in blue."""
    if value is None:
        return "—", "muted"
    if round(value) == 0:
        return "none", ""
    if value > 0:
        return f"{value:,.0f} pts worse", "red" if colour else ""
    return f"{-value:,.0f} pts better", "blue" if colour else ""


def _ov_disconnects(stats: TerminalStats) -> tuple[str, str]:
    n = stats.disconnects
    return ("none", "muted") if n == 0 else (f"{n:,}", "yellow")


def _ov_copying_rows(stats: TerminalStats) -> list[dict[str, str]]:
    """How copying to a slave has gone since the copier started."""
    ok = stats.succeeded
    rows = [_ov_row("Orders copied", f"{ok:,}" if ok else "none", "blue" if ok else "muted")]
    if stats.skipped_total:
        rows.append(_ov_row("Skipped", f"{stats.skipped_total:,}"))
        reason, n = stats.skipped[0]
        rows.append(_ov_row("  most often", f"{reason} x{n}", "muted"))
    else:
        rows.append(_ov_row("Skipped", "none", "muted"))
    trouble = (stats.refused, stats.retried, stats.dropped_late)
    if any(trouble):
        rows.append(
            _ov_row(
                "Refused, retried, late",
                " / ".join(f"{n:,}" for n in trouble),
                "red" if stats.refused else "",
            )
        )
    else:
        rows.append(_ov_row("Refused, retried, late", "none", "muted"))
    lost = (stats.failed_transient, stats.expired)
    rows.append(
        _ov_row("Failed, unanswered", " / ".join(f"{n:,}" for n in lost), "yellow")
        if any(lost)
        else _ov_row("Failed, unanswered", "none", "muted")
    )
    delays = (stats.latency_last, stats.latency_median, stats.latency_max)
    rows.append(
        _ov_row("Delay, last / median / max", " / ".join(_ov_ms(d) for d in delays) + " ms")
        if delays[0] is not None
        else _ov_row("Delay, last / median / max", "—", "muted")
    )
    for label, value, colour in (
        ("Slippage, last", stats.slippage_last, True),
        ("Slippage, average", stats.slippage_mean, False),
        ("Slippage, worst", stats.slippage_worst, True),
    ):
        text, tone = _ov_slippage(value, colour=colour)
        rows.append(_ov_row(label, text, tone))
    text, tone = _ov_disconnects(stats)
    rows.append(_ov_row("Disconnects", text, tone))
    return rows


def _ov_connection_rows(stats: TerminalStats, snap: Snapshot | None) -> list[dict[str, str]]:
    """The master and terminals with no role send nothing, so there is no copying to report:
    only how their link is holding."""
    text, tone = _ov_disconnects(stats)
    ping = format_ping(snap.ping_last_us if snap is not None else None)
    return [
        _ov_row("Connected for", format_duration(stats.connected_for_s)),
        _ov_row("Disconnects", text, tone),
        _ov_row("Ping", ping, "muted" if ping == "—" else ""),
    ]


def _ov_exposure(positions: tuple[Position, ...] | None) -> str | None:
    """``BTCUSD long 3.11 lots (gross 4.11), +2 more`` for the positions heading; ``flat``
    when nothing is open, None when the positions could not be read."""
    if positions is None:
        return None
    exp = exposure(positions)
    if not exp:
        return "flat"
    bits = []
    for e in exp[:3]:
        side = "long" if e.net_lots > 0 else ("short" if e.net_lots < 0 else "flat")
        bit = f"{e.symbol} {side} {abs(e.net_lots):g} lots"
        if e.gross_lots != abs(e.net_lots):
            bit += f" (gross {e.gross_lots:g})"
        bits.append(bit)
    if len(exp) > 3:
        bits.append(f"+{len(exp) - 3} more")
    return ", ".join(bits)


def _ov_price(value: float, digits: int) -> str:
    return f"{value:.{digits}f}" if value else "—"


def _ov_r(r: PositionRow, copy: OpenCopy | None) -> tuple[float | None, float | None]:
    """How far the price is from entry now and where the target is, both in R: a copy's
    opening stop distance when it is known, else the stop as it stands."""
    sign = 1.0 if r.side == "BUY" else -1.0
    if copy is not None and copy.risk_distance > 0:
        risk = copy.risk_distance
    elif r.sl:
        risk = max((r.price_open - r.sl) * sign, 0.0)
    else:
        risk = 0.0
    if risk <= 0 or r.price_current is None:
        return None, None
    now = (r.price_current - r.price_open) * sign / risk
    target = (r.tp - r.price_open) * sign / risk if r.tp else None
    return round(now, 2), round(target, 2) if target is not None else None


def _ov_breakeven(
    r: PositionRow, copy: OpenCopy | None, tcfg: TerminalConfig
) -> dict[str, str] | None:
    """What will move this copy's stop to breakeven, and where; None for a row that is not
    one of this slave's copies, whose cell stays blank."""
    if copy is None:
        return None
    if copy.breakeven_exempt:
        return {"text": "exempt", "tone": "muted"}
    if copy.breakeven_sl:
        return {"text": f"✓ stop at {_ov_price(copy.breakeven_sl, r.digits)}", "tone": "green"}
    if copy.breakeven_at:
        return {"text": f"at {_ov_price(copy.breakeven_at, r.digits)}", "tone": ""}
    if tcfg.breakeven_mode is BreakevenMode.R:
        times = f"{tcfg.breakeven_trigger_r:g}R"
        if copy.risk_distance <= 0:
            return {"text": f"{times} · opened with no stop", "tone": "muted"}
        sign = 1.0 if r.side == "BUY" else -1.0
        at = r.price_open + sign * tcfg.breakeven_trigger_r * copy.risk_distance
        return {"text": f"{times} at {_ov_price(at, r.digits)}", "tone": ""}
    return {"text": "off", "tone": "muted"}


def _ov_position_row(
    r: PositionRow, copy: OpenCopy | None, tcfg: TerminalConfig, *, is_slave: bool
) -> dict[str, Any]:
    r_now, r_target = _ov_r(r, copy)
    return {
        "ticket": r.ticket,
        "symbol": r.symbol,
        "side": "buy" if r.side == "BUY" else "sell",
        "lots": r.volume,
        "digits": r.digits,
        "open": r.price_open,
        "now": r.price_current,
        "sl": r.sl,
        "tp": r.tp,
        "slHit": r.sl_room is not None and r.sl_room <= 0,
        "tpHit": r.tp_room is not None and r.tp_room <= 0,
        "rNow": r_now,
        "rTarget": r_target,
        "swap": r.swap,
        "profit": r.profit,
        # The column is headed "Copy of", so the cell need not say it again.
        "link": {
            "text": r.link.removeprefix("copy of "),
            "tone": _TIER_TONE.get(r.link_tier, ""),
        },
        # The master ticket behind a copy, so a direct profile's page can link back to the
        # Trading page's book row; None for anything that is not a tracked copy.
        "copyOf": copy.master_ticket if copy is not None else None,
        "breakeven": _ov_breakeven(r, copy, tcfg) if is_slave else None,
    }


def _ov_order_row(
    o: PendingOrder, copy: OpenCopy | None, *, is_slave: bool, now: float
) -> dict[str, Any]:
    """One resting order. Its age rather than its time: the broker's clock offset cancels
    out of a difference, near enough for minutes."""
    digits = price_digits(o.price_open, o.sl, o.tp, o.price_stoplimit)
    link = None
    if is_slave:
        if copy is not None:
            link = {"text": f"#{copy.master_ticket}", "tone": ""}
        elif o.magic == COPIER_MAGIC:
            link = {"text": "ours, untracked", "tone": "yellow"}
        else:
            link = {"text": "not the copier's", "tone": "muted"}
    placed = None
    if o.time_setup:
        placed = format_duration(max(now - o.time_setup, 0.0)) + " ago"
    return {
        "ticket": o.ticket,
        "symbol": o.symbol,
        "kind": o.type.name.lower().replace("_", " "),
        "side": "buy" if o.type.direction is PositionType.BUY else "sell",
        "lots": o.volume,
        "digits": digits,
        "price": o.price_open,
        "stopLimit": o.price_stoplimit,
        "sl": o.sl,
        "tp": o.tp,
        "placed": placed,
        "link": link,
        "copyOf": copy.master_ticket if copy is not None else None,
    }
