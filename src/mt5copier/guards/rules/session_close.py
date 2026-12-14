"""Flat by the close: no copies held past the day's end, or over the weekend.

Some firms forbid holding positions overnight, others only over the weekend, and they state
the deadline in their broker's server time -- so the rule reads the broker's own clock, which
the worker derives from live ticks (``Snapshot.server_offset_s``). Until a tick has been seen
the rule says it cannot be measured and does nothing: closing trades on a guessed clock would
be worse than a late close.

Inside its window -- from ``act_before`` minutes before the deadline until the deadline -- the
rule acts like any close rule: every copy is closed, resting copies are cancelled unless set
to stay, and the slave takes no new trades the whole while. Copies only, as the news guard
acts: the master's own trades, and anything hand-opened on the slave, are not the copier's to
close. The copier must be running at the deadline to act, exactly like the news guard.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ..account import AccountView
from ..base import Level, Measure, Memory, Rule, register
from ..params import Param, ParamKind, ParamValue, on_breach

_FRIDAY = 4
_SATURDAY = 5


@register
class SessionClose(Rule):
    type = "session_close"
    title = "Flat by the close"
    blurb = "closes copies before the day or the week ends"
    params = (
        Param(
            "scope",
            "Hold nothing past",
            ParamKind.CHOICE,
            "day",
            choices=(("day", "the end of each day"), ("week", "the end of the week")),
        ),
        Param("deadline", "Flat by", ParamKind.TIME, "00:00", after="server time"),
        Param(
            "act_before",
            "Close copies",
            ParamKind.NUMBER,
            5.0,
            at_least=1,
            maximum=720,
            after="min before it",
        ),
        Param(
            "pendings",
            "Resting copies",
            ParamKind.CHOICE,
            "cancel",
            choices=(("cancel", "are cancelled too"), ("keep", "are left to rest")),
        ),
        on_breach("flatten", "warn", "flatten"),
    )

    def sentence(self, p: dict[str, ParamValue], currency: str) -> str:
        when = "midnight" if p["deadline"] == "00:00" else str(p["deadline"])
        end = f"every day at {when}" if p["scope"] == "day" else f"the weekend, from Friday {when}"
        said = (
            f"Hold nothing past {end}, server time: {float(p['act_before']):g} min "
            "before it, every copy is closed"
        )
        if p["pendings"] == "cancel":
            said += " and resting copies cancelled"
        return said + "."

    def measure(
        self, view: AccountView, p: dict[str, ParamValue], rule_id: str, memory: Memory
    ) -> Measure:
        offset = view.server_offset_s
        if offset is None:
            return Measure(unknown="the broker's clock is not known yet: it is read off live ticks")
        deadline = next_deadline(view.now, offset, str(p["deadline"]), str(p["scope"]))
        lead = float(p["act_before"]) * 60
        if view.now >= deadline - lead:
            return Measure(
                level=Level.NEAR,
                detail=f"flat by {server_words(deadline, offset, view.now)} server time",
            )
        return Measure(
            level=Level.OK,
            detail=(
                f"closes copies at {server_words(deadline - lead, offset, view.now)} server time"
            ),
        )


def next_deadline(now: float, offset: float, at: str, scope: str) -> float:
    """The next moment the account must be flat, as UTC seconds.

    Worked on the broker's wall clock -- UTC plus the tick-derived offset, which already
    moves with the server's own daylight saving. For the ``week`` scope the deadline is
    Friday at ``at``; ``00:00`` means the midnight that *ends* Friday.
    """
    hours, minutes = (int(part) for part in at.split(":"))
    srv = datetime.fromtimestamp(now + offset, tz=UTC)
    target = srv.replace(hour=hours, minute=minutes, second=0, microsecond=0)
    if scope == "day":
        if target <= srv:
            target += timedelta(days=1)
    else:
        want = _SATURDAY if (hours, minutes) == (0, 0) else _FRIDAY
        while target.weekday() != want or target <= srv:
            target += timedelta(days=1)
    return now + (target - srv).total_seconds()


def server_words(ts: float, offset: float, now: float) -> str:
    """``23:55`` on the server's clock, with the weekday once it is not the server's today."""
    at = datetime.fromtimestamp(ts + offset, tz=UTC)
    today = datetime.fromtimestamp(now + offset, tz=UTC)
    return at.strftime("%H:%M" if at.date() == today.date() else "%a %H:%M")
