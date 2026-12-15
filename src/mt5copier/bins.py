"""Slave bins: cohorts of accounts that take turns trading, so one bad week cannot fail
the whole fleet and every prop firm's ~30-day inactivity clock is reset by the rotation
itself -- no heartbeat trades.

One bin is **live** at a time; every account in any *other* bin is **resting**: its slave
takes no new trades (the engine declines them the way a pause does), while closes,
modifies and partials keep flowing, so a handover never orphans a copy -- the outgoing
bin's book simply winds down. An account in *no* bin is untouched, and so is everything
while no bin is live at all: the rotation is strictly opt-in, per account, switched on by
the first activation.

Shared by every profile and instance, like the guards and the prop containers: a table of
:mod:`mt5copier.shared_db`, a row per bin plus two fixed rows (``config``, ``rotation``).
Writes re-read inside one ``change`` and apply one mutation; readers re-read on the
store's stamp. The engine asks :meth:`BinsDoc.resting` per tick through the same stamp
cache, so an activation in any window reaches every engine within a tick.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date

from . import shared_db
from .logging_setup import get_logger
from .shared_db import SharedDb

log = get_logger(__name__)

NAME_MAX = 32
"""Same bound as account and container names: bins show in the same narrow places."""

POSTURES = ("normal", "conservative")
"""A bin trades as one unit with one risk posture. ``conservative`` is the designated
home of phase-2 and funded accounts; the rebinner (phase 3) never mixes postures."""

PERIOD_MIN, PERIOD_MAX, PERIOD_DEFAULT = 3, 30, 7
"""Days one bin stays live. By default the boundary is advisory -- the page says "due"
and the person clicks; with auto handover on, the engine makes the same move itself."""

WAKE_GRACE_S = 120.0
"""How long a two-phase activation waits for a waking bin's terminals before going
live with whoever connected; a straggler is named and anchored on first sight. Shared
by the page's click and the engine's auto handover, so both wake the same way."""

STOP_MAX, STOP_DEFAULT = 50.0, 3.0
"""The per-bin period stop: the live bin retires when its aggregate equity falls this
far (percent) below its activation anchors. 0 switches the breaker off."""

COOLDOWN_MAX, COOLDOWN_DEFAULT = 7, 1
"""Days the next activation stays gated after a stop. The loss happened to the trader,
not the bin: switching instantly would hand the same losing week a fresh set of
accounts, so going early takes an explicit confirm."""


def period_day(activated_at: float, now: float) -> int:
    """Which day of the period this is, in local calendar days: day 1 is the activation
    day itself, day 2 begins at the next local midnight. The period ticks by date, like
    the firms' own inactivity clocks, so an activation made Tuesday morning and one made
    Tuesday night are both on day 2 come Wednesday."""
    gone = (date.fromtimestamp(now) - date.fromtimestamp(activated_at)).days
    return max(0, gone) + 1


def period_up(activated_at: float, period_days: int, now: float) -> bool:
    """Whether the live bin has had its full count of days: the handover is due from the
    first moment of the day *after* the period's last calendar day -- a 7-day period begun
    any hour of a Tuesday is up from midnight the following Tuesday, never at the minute
    of the click."""
    return period_day(activated_at, now) > period_days


_CONFIG = "config"
_ROTATION = "rotation"
_PROPOSAL = "proposal"
_POOL = "pool"
_JOINS = "joins"
"""The fixed rows beside the bins. Bin ids are 8 hex characters, so none of these words
can collide with one."""


@dataclass(frozen=True, slots=True)
class Bin:
    name: str
    members: tuple[str, ...]
    """Raw account keys (``login@server``), the identity everything shared is keyed by."""
    posture: str = "normal"


@dataclass(frozen=True, slots=True)
class Rotation:
    active: str | None = None
    """The live bin's id, or None: rotation off, every slave trades by its own settings."""
    activated_at: float | None = None
    start_equity: tuple[tuple[str, float], ...] = ()
    """Each member's equity as the bin went live (those readable at that moment): the
    period readout's anchor, and the per-bin stop's."""
    retired: bool = False
    """The circuit breaker fired: the live bin is done for the cycle -- flattened, and
    resting like everything else binned -- until the next activation."""
    retired_at: float | None = None
    retired_pl: float | None = None
    """The aggregate period P/L (as a fraction) the stop tripped at."""
    eligible_at: float | None = None
    """When the next activation stops being gated behind the cooldown; activating
    earlier takes the explicit confirm."""
    waking: str | None = None
    """A handover in flight: this bin's dormant terminals are starting, and the engine
    flips it live when they connect (or the deadline passes). The whole wheel rests
    meanwhile -- the outgoing bin included, so the flat book the click verified stays
    flat until the flip."""
    wake_deadline: float | None = None
    """When the flip stops waiting for stragglers: the bin goes live with whoever
    connected, the rest are named out loud and anchored on first sight."""
    holds: tuple[str, ...] = ()
    """Bins held awake by hand (the Wake link): their terminals run while resting --
    for checking logins mid-rest -- until the next activation clears every hold."""


@dataclass(frozen=True, slots=True)
class BinsDoc:
    """One reading of the store, immutable, safe to hand across threads."""

    bins: dict[str, Bin]
    rotation: Rotation = Rotation()
    period_days: int = PERIOD_DEFAULT
    stop_pct: float = STOP_DEFAULT
    cooldown_days: int = COOLDOWN_DEFAULT
    dormancy: bool = True
    """Phase 5: a resting account whose book is flat keeps no terminal running -- the
    engine stops its worker and spawns it again at wake or activation. Off restores
    always-on terminals."""
    auto_handover: bool = False
    """Opt-in: when the live bin's period is up, the engine hands over by itself -- to
    the most idle resting bin, at the outgoing bin's next flat moment, through the same
    gates the click runs. Off (the default) keeps the handover a person's click, the
    page advising. A stop is never resumed by itself either way: the breaker's
    cooldown-and-confirm stays a person's deliberate act."""
    pool: frozenset[str] = frozenset()
    """Accounts flagged "joins the rotation" from their own page before any bin holds
    them: the setup flow pre-picks these, and the self-maintaining binner (phase B)
    treats the flag as the membership consent. An account already in a bin is in the
    rotation by that fact; the flag matters before and between bins."""
    joins: tuple[tuple[str, str, float], ...] = ()
    """Pending joins -- ``(key, bin id, since)`` each: a flagged account the binner has
    placed, applying at the account's next flat moment after a short grace. The grace
    is the veto window: dismissing unticks the flag, so consent stays the one source
    of truth and nothing nags. Only valid entries survive a read -- the bin standing,
    the key flagged and still unbinned."""
    proposal: dict[str, object] | None = None
    """The rebinner's pending diff, as saved -- raw and display-validated, because it is
    advice for a person and never read back into the algorithm."""

    def bin_of(self, key: str) -> tuple[str, Bin] | None:
        for bid, b in self.bins.items():
            if key in b.members:
                return bid, b
        return None

    def resting(self, key: str | None) -> bool:
        """Whether this account's slave declines new trades right now: it is binned, a
        bin is live, and the live bin is not its own -- or the live bin stopped, when
        the whole wheel rests until the next activation. The one question the engine
        asks."""
        if key is None:
            return False
        active = self.rotation.active
        if active is None or active not in self.bins:
            return False
        found = self.bin_of(key)
        if found is None:
            return False
        if self.rotation.retired:
            return True
        if self.rotation.waking is not None:
            # A handover is in flight: everything binned rests, the outgoing bin and the
            # waking one included, so the flat book verified at the click stays flat
            # until the flip (resting keeps flatness monotonic).
            return True
        return found[0] != active


EMPTY = BinsDoc(bins={})


def check_name(name: str, doc: BinsDoc, but: str | None = None) -> str | None:
    name = name.strip()
    if not name:
        return "the name is empty"
    if len(name) > NAME_MAX:
        return f"keep the name to {NAME_MAX} characters"
    for bid, b in doc.bins.items():
        if bid != but and b.name.casefold() == name.casefold():
            return f"a bin called {b.name!r} already exists"
    return None


def _parse(rows: dict[str, object]) -> BinsDoc:
    """Forgiving, like every shared store: a malformed row is dropped, never fatal."""
    bins: dict[str, Bin] = {}
    period = PERIOD_DEFAULT
    stop_pct = STOP_DEFAULT
    cooldown = COOLDOWN_DEFAULT
    dormancy = True
    auto_handover = False
    rotation = Rotation()
    pool: frozenset[str] = frozenset()
    joins_raw: list[tuple[str, str, float]] = []
    proposal: dict[str, object] | None = None
    for key, row in rows.items():
        if not isinstance(key, str) or not isinstance(row, dict):
            continue
        if key == _PROPOSAL:
            if isinstance(row.get("moves"), list):
                proposal = row
            continue
        if key == _POOL:
            keys = row.get("keys")
            if isinstance(keys, list):
                pool = frozenset(k.strip() for k in keys if isinstance(k, str) and k.strip())
            continue
        if key == _JOINS:
            for k, entry in row.items():
                if not isinstance(k, str) or not k.strip() or not isinstance(entry, dict):
                    continue
                bid = entry.get("bid")
                since = entry.get("since")
                if isinstance(bid, str) and bid and isinstance(since, int | float):
                    joins_raw.append((k.strip(), bid, float(since)))
            continue
        if key == _CONFIG:
            days = row.get("period_days")
            if isinstance(days, int) and not isinstance(days, bool):
                period = min(PERIOD_MAX, max(PERIOD_MIN, days))
            stop = row.get("stop_pct")
            if isinstance(stop, int | float) and not isinstance(stop, bool):
                stop_pct = min(STOP_MAX, max(0.0, float(stop)))
            rest = row.get("cooldown_days")
            if isinstance(rest, int) and not isinstance(rest, bool):
                cooldown = min(COOLDOWN_MAX, max(0, rest))
            dormancy = row.get("dormancy") is not False
            auto_handover = row.get("auto_handover") is True
            continue
        if key == _ROTATION:
            active = row.get("active")
            at = row.get("activated_at")
            start = row.get("start_equity")
            anchors: list[tuple[str, float]] = []
            if isinstance(start, dict):
                for k, v in start.items():
                    if isinstance(k, str) and isinstance(v, int | float):
                        anchors.append((k, float(v)))
            r_at = row.get("retired_at")
            r_pl = row.get("retired_pl")
            elig = row.get("eligible_at")
            waking = row.get("waking")
            deadline = row.get("wake_deadline")
            holds_raw = row.get("holds")
            holds = (
                tuple(h for h in holds_raw if isinstance(h, str) and h)
                if isinstance(holds_raw, list)
                else ()
            )
            rotation = Rotation(
                active=active if isinstance(active, str) and active else None,
                activated_at=float(at) if isinstance(at, int | float) else None,
                start_equity=tuple(anchors),
                retired=row.get("retired") is True,
                retired_at=float(r_at) if isinstance(r_at, int | float) else None,
                retired_pl=float(r_pl) if isinstance(r_pl, int | float) else None,
                eligible_at=float(elig) if isinstance(elig, int | float) else None,
                waking=waking if isinstance(waking, str) and waking else None,
                wake_deadline=float(deadline) if isinstance(deadline, int | float) else None,
                holds=holds,
            )
            continue
        name = row.get("name")
        members = row.get("members")
        if not isinstance(name, str) or not name.strip() or not isinstance(members, list):
            continue
        kept = tuple(dict.fromkeys(m.strip() for m in members if isinstance(m, str) and m.strip()))
        posture = row.get("posture")
        bins[key] = Bin(
            name=name.strip(),
            members=kept,
            posture=posture if posture in POSTURES else "normal",
        )
    if rotation.active is not None and rotation.active not in bins:
        # The live bin was deleted or never arrived: rotation reads as off rather than
        # as every binned account resting forever.
        rotation = replace(rotation, active=None)
    if rotation.waking is not None and rotation.waking not in bins:
        # Same forgiveness: a wake whose bin vanished must not rest the wheel forever.
        rotation = replace(rotation, waking=None, wake_deadline=None)
    if any(h not in bins for h in rotation.holds):
        rotation = replace(rotation, holds=tuple(h for h in rotation.holds if h in bins))
    binned = {m for b in bins.values() for m in b.members}
    joins = tuple(
        (k, bid, since)
        for k, bid, since in sorted(joins_raw)
        # A join whose bin vanished, whose account got binned by hand, or whose flag
        # was withdrawn is over -- read as gone rather than applied against the world
        # that moved on.
        if bid in bins and k not in binned and k in pool
    )
    return BinsDoc(
        bins=bins,
        rotation=rotation,
        period_days=period,
        stop_pct=stop_pct,
        cooldown_days=cooldown,
        dormancy=dormancy,
        auto_handover=auto_handover,
        pool=pool,
        joins=joins,
        proposal=proposal,
    )


class BinStore:
    """The database-backed bins, re-read when another window saves them. Every write
    re-reads inside one ``change`` and applies one mutation, PropStore's way. Methods
    return why the change was refused, or None when it took."""

    def __init__(self, db: SharedDb | None = None) -> None:
        self._db = db if db is not None else shared_db.get()
        self._stamp: int | None = None
        self._cached: BinsDoc = EMPTY

    def _read(self) -> BinsDoc:
        return _parse(self._db.load("bins"))

    def current(self) -> BinsDoc:
        try:
            stamp = self._db.stamp(shared_db.BINS)
            if stamp == self._stamp:
                return self._cached
            doc = self._read()
        except sqlite3.Error:
            log.exception("could not read the bins; keeping what is held")
            return self._cached
        self._stamp = stamp
        self._cached = doc
        return doc

    @staticmethod
    def _row(b: Bin) -> dict[str, object]:
        return {"name": b.name, "members": list(b.members), "posture": b.posture}

    @staticmethod
    def _rotation_row(rot: Rotation) -> dict[str, object]:
        """Every field, every time: a mutation edits the dataclass and writes the whole
        row, so no write can silently drop a field another one added."""
        return {
            "active": rot.active,
            "activated_at": rot.activated_at,
            "start_equity": dict(rot.start_equity),
            "retired": rot.retired,
            "retired_at": rot.retired_at,
            "retired_pl": rot.retired_pl,
            "eligible_at": rot.eligible_at,
            "waking": rot.waking,
            "wake_deadline": rot.wake_deadline,
            "holds": list(rot.holds),
        }

    def create(self, name: str) -> tuple[str | None, str | None]:
        name = name.strip()
        with self._db.change(shared_db.BINS):
            doc = self._read()
            why = check_name(name, doc)
            if why is not None:
                return None, why
            bid = uuid.uuid4().hex[:8]
            self._db.put("bins", bid, self._row(Bin(name=name, members=())))
        self._stamp = None
        log.info("bin %r created (%s)", name, bid)
        return bid, None

    def rename(self, bid: str, name: str) -> str | None:
        name = name.strip()
        with self._db.change(shared_db.BINS):
            doc = self._read()
            b = doc.bins.get(bid)
            if b is None:
                return "that bin is gone"
            why = check_name(name, doc, but=bid)
            if why is not None:
                return why
            self._db.put("bins", bid, self._row(replace(b, name=name)))
        self._stamp = None
        return None

    def delete(self, bid: str) -> str | None:
        """Forget a bin; its members become unbinned (they trade by their own settings).
        The live bin is refused: retire it first, so "live" never dangles."""
        with self._db.change(shared_db.BINS):
            doc = self._read()
            b = doc.bins.get(bid)
            if b is None:
                return "that bin is gone"
            if doc.rotation.active == bid:
                return f"{b.name} is live; activate another bin or stop the rotation first"
            self._db.drop("bins", bid)
            if any(t[1] == bid for t in doc.joins):
                # A pending join aimed at the deleted bin dies with it; the pages
                # re-propose a fresh placement for the still-flagged account.
                self._db.put("bins", _JOINS, self._joins_row(t for t in doc.joins if t[1] != bid))
        self._stamp = None
        log.info("bin %r deleted; %d account(s) unbinned", b.name, len(b.members))
        return None

    def set_posture(self, bid: str, posture: str) -> str | None:
        if posture not in POSTURES:
            return "that is not a posture"
        with self._db.change(shared_db.BINS):
            doc = self._read()
            b = doc.bins.get(bid)
            if b is None:
                return "that bin is gone"
            self._db.put("bins", bid, self._row(replace(b, posture=posture)))
        self._stamp = None
        return None

    def assign(self, key: str, bid: str | None) -> str | None:
        """Put one account into a bin (out of whichever held it), or into none. The
        user's own hand: the rebinner proposes, this applies -- and moving an account
        out of the live bin rests it on the next tick, which is exactly what the move
        says."""
        key = key.strip()
        if not key:
            return "that is not an account"
        with self._db.change(shared_db.BINS):
            doc = self._read()
            target = None
            if bid is not None:
                target = doc.bins.get(bid)
                if target is None:
                    return "that bin is gone"
                if key in target.members:
                    return f"already in {target.name}"
            held = doc.bin_of(key)
            if held is not None:
                hid, hb = held
                self._db.put(
                    "bins",
                    hid,
                    self._row(replace(hb, members=tuple(m for m in hb.members if m != key))),
                )
            if bid is not None and target is not None:
                self._db.put(
                    "bins", bid, self._row(replace(target, members=(*target.members, key)))
                )
            if bid is not None and any(t[0] == key for t in doc.joins):
                # Binning by hand supersedes the automation's plan: the pending join
                # dies here rather than resurfacing with a stale target if the account
                # is ever unbinned again (a fresh placement is proposed then).
                self._db.put("bins", _JOINS, self._joins_row(t for t in doc.joins if t[0] != key))
        self._stamp = None
        return None

    def activate(self, bid: str, start_equity: dict[str, float], now: float) -> str | None:
        """Make this bin the live one. The flat check on the outgoing bin is the
        caller's (it takes live engine state); here is only what must hold by the store:
        the bin exists and is not already live."""
        with self._db.change(shared_db.BINS):
            doc = self._read()
            b = doc.bins.get(bid)
            if b is None:
                return "that bin is gone"
            if doc.rotation.active == bid and not doc.rotation.retired:
                return f"{b.name} is already live"
            # A fresh rotation row: anchors re-taken, any stop (its own included --
            # re-activating a stopped bin is a deliberate resume) cleared, any wake
            # completed, and every awake hold released -- the handover is the moment
            # a held bin goes back to sleep.
            self._db.put(
                "bins",
                _ROTATION,
                self._rotation_row(
                    Rotation(
                        active=bid,
                        activated_at=now,
                        start_equity=tuple(start_equity.items()),
                    )
                ),
            )
        self._stamp = None
        log.info("bin %r is live (%d member(s))", b.name, len(b.members))
        return None

    def begin_wake(self, bid: str, deadline: float) -> str | None:
        """Start a handover whose incoming bin has dormant terminals: the wheel rests
        (see :meth:`BinsDoc.resting`) while they spawn, and the engine flips the bin
        live when they connect, or at the deadline with whoever did. The caller has
        already run the handover's own gates (cooldown, the outgoing flat check)."""
        with self._db.change(shared_db.BINS):
            doc = self._read()
            b = doc.bins.get(bid)
            if b is None:
                return "that bin is gone"
            if doc.rotation.active == bid and not doc.rotation.retired:
                return f"{b.name} is already live"
            self._db.put(
                "bins",
                _ROTATION,
                self._rotation_row(replace(doc.rotation, waking=bid, wake_deadline=deadline)),
            )
        self._stamp = None
        log.info("bin %r is waking; the wheel rests until it goes live", b.name)
        return None

    def hold(self, bid: str) -> str | None:
        """Hold one bin awake by hand: its terminals run while it rests, until the next
        activation clears every hold."""
        with self._db.change(shared_db.BINS):
            doc = self._read()
            b = doc.bins.get(bid)
            if b is None:
                return "that bin is gone"
            if bid in doc.rotation.holds:
                return None
            self._db.put(
                "bins",
                _ROTATION,
                self._rotation_row(replace(doc.rotation, holds=(*doc.rotation.holds, bid))),
            )
        self._stamp = None
        log.info("bin %r held awake until the next handover", b.name)
        return None

    def add_anchor(self, key: str, equity: float) -> str | None:
        """Anchor one late member of the live bin on first sight: a terminal that
        connected after the flip joins the breaker's aggregate instead of being
        silently excluded from it."""
        with self._db.change(shared_db.BINS):
            doc = self._read()
            rot = doc.rotation
            if rot.active is None or rot.waking is not None:
                return "no settled live bin"
            b = doc.bins.get(rot.active)
            if b is None or key not in b.members:
                return "not a member of the live bin"
            if any(k == key for k, _ in rot.start_equity):
                return "already anchored"
            self._db.put(
                "bins",
                _ROTATION,
                self._rotation_row(
                    replace(rot, start_equity=(*rot.start_equity, (key, float(equity))))
                ),
            )
        self._stamp = None
        log.info("late anchor: %s at %.2f joins the live bin's aggregate", key, equity)
        return None

    def set_pool(self, key: str, on: bool) -> str | None:
        """Flag one account as joining the rotation (or withdraw it), from its own page.
        Idempotent. Withdrawing the flag takes any pending join with it: the flag is the
        consent, and the veto is exactly its withdrawal."""
        key = key.strip()
        if not key:
            return "that is not an account"
        with self._db.change(shared_db.BINS):
            doc = self._read()
            have = key in doc.pool
            if have == bool(on):
                return None
            keys = doc.pool | {key} if on else doc.pool - {key}
            self._db.put("bins", _POOL, {"keys": sorted(keys)})
            if not on and any(t[0] == key for t in doc.joins):
                self._db.put("bins", _JOINS, self._joins_row(t for t in doc.joins if t[0] != key))
        self._stamp = None
        return None

    @staticmethod
    def _joins_row(joins: Iterable[tuple[str, str, float]]) -> dict[str, object]:
        return {k: {"bid": bid, "since": since} for k, bid, since in joins}

    def propose_join(self, key: str, bid: str, now: float) -> str | None:
        """Record one flagged account's pending join: the engine applies it at the
        account's next flat moment after the grace. Idempotent for the same target --
        the grace clock never restarts by itself; a new target re-arms it."""
        key = key.strip()
        if not key:
            return "that is not an account"
        with self._db.change(shared_db.BINS):
            doc = self._read()
            if key not in doc.pool:
                return "not flagged for the rotation"
            if doc.bin_of(key) is not None:
                return "already in a bin"
            if bid not in doc.bins:
                return "that bin is gone"
            if any(k == key and b == bid for k, b, _ in doc.joins):
                return None
            kept = [t for t in doc.joins if t[0] != key]
            kept.append((key, bid, now))
            self._db.put("bins", _JOINS, self._joins_row(kept))
        self._stamp = None
        return None

    def complete_join(self, key: str) -> str | None:
        """The pending join's landing, at the account's flat moment: membership moves
        and the entry goes, in one change. Validity is re-read inside it (the parse
        only surfaces joins whose bin stands, key is unbinned and flag is up), so a
        join overtaken by another window is a quiet refusal, never a double write."""
        with self._db.change(shared_db.BINS):
            doc = self._read()
            found = [t for t in doc.joins if t[0] == key]
            if not found:
                return "no pending join"
            _, bid, _ = found[0]
            target = doc.bins[bid]
            self._db.put("bins", bid, self._row(replace(target, members=(*target.members, key))))
            self._db.put("bins", _JOINS, self._joins_row(t for t in doc.joins if t[0] != key))
        self._stamp = None
        log.info("account %s joined bin %r at its flat moment", key, target.name)
        return None

    def drop_join(self, key: str) -> str | None:
        with self._db.change(shared_db.BINS):
            doc = self._read()
            if not any(t[0] == key for t in doc.joins):
                return None
            self._db.put("bins", _JOINS, self._joins_row(t for t in doc.joins if t[0] != key))
        self._stamp = None
        return None

    def deactivate(self) -> str | None:
        """Stop the rotation: no bin is live, nothing rests, every slave trades by its
        own settings again."""
        with self._db.change(shared_db.BINS):
            self._db.put("bins", _ROTATION, self._rotation_row(Rotation()))
        self._stamp = None
        log.info("rotation stopped; no bin is live")
        return None

    def _config_row(self, doc: BinsDoc) -> dict[str, object]:
        return {
            "period_days": doc.period_days,
            "stop_pct": doc.stop_pct,
            "cooldown_days": doc.cooldown_days,
            "dormancy": doc.dormancy,
            "auto_handover": doc.auto_handover,
        }

    def set_period(self, days: int) -> str | None:
        if not (PERIOD_MIN <= days <= PERIOD_MAX):
            return f"the period is {PERIOD_MIN} to {PERIOD_MAX} days"
        with self._db.change(shared_db.BINS):
            row = self._config_row(self._read())
            row["period_days"] = days
            self._db.put("bins", _CONFIG, row)
        self._stamp = None
        return None

    def set_auto_handover(self, on: bool) -> str | None:
        with self._db.change(shared_db.BINS):
            row = self._config_row(self._read())
            row["auto_handover"] = bool(on)
            self._db.put("bins", _CONFIG, row)
        self._stamp = None
        return None

    def set_breakers(self, stop_pct: float, cooldown_days: int, dormancy: bool) -> str | None:
        """The breaker dialog's whole save: the per-bin period stop (0 switches it
        off), how long the next activation stays gated after it fires, and whether a
        resting bin's terminals are closed (phase 5's dormancy)."""
        if not (0.0 <= stop_pct <= STOP_MAX):
            return f"the stop is 0 (off) to {STOP_MAX:g} percent"
        if not (0 <= cooldown_days <= COOLDOWN_MAX):
            return f"the cooldown is 0 to {COOLDOWN_MAX} days"
        with self._db.change(shared_db.BINS):
            row = self._config_row(self._read())
            row["stop_pct"] = stop_pct
            row["cooldown_days"] = cooldown_days
            row["dormancy"] = bool(dormancy)
            self._db.put("bins", _CONFIG, row)
        self._stamp = None
        return None

    def retire(self, pl: float, now: float, cooldown_s: float) -> str | None:
        """The breaker's automatic half: the live bin is done for the cycle. Re-read
        inside the change, so of several windows seeing the same trip only the first
        writes it; the rest read "already". Flattening is the caller's (it takes the
        engine); what must hold by the store is written here, activation stays a
        person's click, and :meth:`activate` is what clears the stop."""
        with self._db.change(shared_db.BINS):
            doc = self._read()
            rot = doc.rotation
            if rot.active is None:
                return "no bin is live"
            if rot.retired:
                return "already retired"
            self._db.put(
                "bins",
                _ROTATION,
                self._rotation_row(
                    replace(
                        rot,
                        retired=True,
                        retired_at=now,
                        retired_pl=pl,
                        eligible_at=now + cooldown_s,
                    )
                ),
            )
        self._stamp = None
        log.warning(
            "bin %s retired at %+.2f%% for the cycle; next activation eligible in %.1f h",
            rot.active,
            pl * 100,
            cooldown_s / 3600,
        )
        return None

    def save_proposal(self, row: dict[str, object]) -> None:
        """Keep the rebinner's diff where every window sees it, replacing any older one:
        there is one pending proposal for the machine, like one live bin."""
        with self._db.change(shared_db.BINS):
            self._db.put("bins", _PROPOSAL, row)
        self._stamp = None

    def drop_proposal(self) -> None:
        with self._db.change(shared_db.BINS):
            self._db.drop("bins", _PROPOSAL)
        self._stamp = None

    def apply_moves(self, moves: list[tuple[str, str, str]]) -> tuple[int, int]:
        """Apply a proposal's moves -- ``(key, from_bin, to_bin)`` each -- and drop the
        proposal. A move whose account is no longer where the proposal thought, or whose
        target bin is gone, is stale and skipped: the world moved since it was computed,
        and silently forcing it would make the diff a lie. Returns (applied, stale)."""
        applied = 0
        stale = 0
        with self._db.change(shared_db.BINS):
            doc = self._read()
            bins = dict(doc.bins)
            for key, from_bin, to_bin in moves:
                src = bins.get(from_bin)
                dst = bins.get(to_bin)
                if src is None or dst is None or key not in src.members or key in dst.members:
                    stale += 1
                    continue
                src = replace(src, members=tuple(m for m in src.members if m != key))
                dst = replace(dst, members=(*dst.members, key))
                bins[from_bin] = src
                bins[to_bin] = dst
                self._db.put("bins", from_bin, self._row(src))
                self._db.put("bins", to_bin, self._row(dst))
                applied += 1
            self._db.drop("bins", _PROPOSAL)
        self._stamp = None
        log.info("proposal applied: %d move(s), %d stale", applied, stale)
        return applied, stale
