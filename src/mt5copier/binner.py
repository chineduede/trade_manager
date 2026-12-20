"""The greedy rebinner: proposes bin assignments, never applies them.

Seeded with the current assignment and sticky by design -- a from-scratch optimum every
boundary would reshuffle the fleet for marginal gains, and stability is a feature, so the
algorithm has to earn each move: hard constraints are repaired first, then single moves
are taken only while they improve the score past a threshold, and churn itself is part of
the score. The output is a diff (:class:`Proposal`), shown on the Rotation page and
applied only by the person's click, at a flat moment.

Pure: everything it knows arrives as :class:`AccountFacts`, assembled by the desktop API
from the stores (prop containers, guards, last fills, live snapshots). Nothing here reads
a database or takes a lock.

**Hard constraints** (repaired, never traded away -- except the one spelled relaxation):

- Posture separation: a phase-2 or funded account belongs in a conservative bin, a
  phase-1 account in a normal one. No feasible home -> it stays, said out loud.
- Firm anti-affinity: two accounts at the same firm never share a bin -- unless the firm
  outgrows the bins, when the collision is allowed, scored heavily and said out loud
  (the approved relaxation).
- Shared-terminal anti-affinity: two accounts that would trade on the same terminal
  install never share a bin, with no relaxation -- one install trades one account at a
  time, so a shared bin is not a worse arrangement, it is an impossible one.
- Size bounds: no bin grows past ceil(n/K)+1 of its posture group.
- An account with open positions is pinned: it is never moved, whatever it violates.

**Soft score** (lower is better): value imbalance across bins, risk-limit spread within
bins, fragility clustering, and churn against the seed.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import ceil, sqrt
from statistics import pstdev

from .bins import Bin

W_VALUE, W_RISK, W_FRAGILITY, W_CHURN = 1.0, 0.5, 0.75, 0.6
W_FIRM_CLASH = 2.0
"""What an allowed same-firm pair costs: heavy enough that the improvement pass undoes
it the moment a clean seat opens up."""

THRESHOLD = 0.02
"""How much a single move must improve the score to be proposed at all."""

IDLE_BUDGET = 25
"""Days of idleness an account may reach before its bin's turn, with margin under the
firms' ~30-day rule; past it the ordering flags the account loudly."""

STAGE_MULT = {1: 1.0, 2: 2.5, 3: 4.0}
STAGE_MULT_FUNDED = 6.0
"""How much more a later phase is worth than the fee that bought it: each passed
evaluation compounds what failing the account would burn, and a funded account (4+)
embodies the whole run."""


def stage_mult(stage: int) -> float:
    return STAGE_MULT.get(stage, STAGE_MULT_FUNDED)


ALLOC_REFERENCE = 50_000.0
"""The allocation a multiplier of 1 means: an account's entered initial balance is
measured against this, square-rooted so size tilts the value without drowning the fee
-- a $200k account counts twice a $50k one, not four times."""


def alloc_mult(initial_balance: float | None) -> float:
    """Unknown or senseless allocation is neutral, never a crash."""
    if not initial_balance or initial_balance <= 0:
        return 1.0
    return sqrt(initial_balance / ALLOC_REFERENCE)


@dataclass(frozen=True, slots=True)
class AccountFacts:
    """Everything the binner may know about one account. Unknown is a value here, never
    a crash: a fresh fleet with no fees, guards or fills entered still bins sensibly."""

    key: str
    firm: str
    """The anti-affinity identity -- derived from the broker server's name upstream."""
    stage: int
    """The entered phase: 1-3 are evaluation phases, 4+ is funded. Phase 2 and up want
    the conservative bin."""
    value: float
    """fee_paid x stage multiplier x allocation multiplier: what failing this account
    would burn, tilted by its size."""
    risk_limit: float | None = None
    """Its daily-loss cap as a percent of initial balance, when a rule says one."""
    fragility: float = 0.0
    """0..1: how deep in drawdown it sits -- piling fragile accounts into one bin is
    scored against."""
    days_idle: int | None = None
    pinned: bool = False
    """Open positions: it stays where it is, whatever it violates."""
    install: str | None = None
    """The terminal install that would trade it (the one it is logged into, else the one
    whose saved accounts list it). One install trades one account at a time, so two
    accounts sharing an install never share a bin -- a hard constraint with no
    relaxation: a clash is not scored against, it is physically impossible."""

    @property
    def conservative(self) -> bool:
        return self.stage >= 2


@dataclass(frozen=True, slots=True)
class Move:
    key: str
    from_bin: str
    to_bin: str
    why: str


@dataclass(frozen=True, slots=True)
class Proposal:
    moves: tuple[Move, ...]
    score_before: float
    score_after: float
    notes: tuple[str, ...]
    """What could not be fixed or was allowed by relaxation, in words."""


def _postured(b: Bin) -> bool:
    return b.posture == "conservative"


def _score(
    bins: dict[str, Bin],
    assignment: dict[str, str],
    facts: dict[str, AccountFacts],
    seed: dict[str, str],
) -> float:
    members: dict[str, list[AccountFacts]] = {bid: [] for bid in bins}
    for key, bid in assignment.items():
        members[bid].append(facts[key])

    def imbalance(of: list[float]) -> float:
        if len(of) < 2:
            return 0.0
        mean = sum(of) / len(of)
        return pstdev(of) / mean if mean > 0 else 0.0

    # Value and fragility imbalance, each posture group against its own kind only: the
    # conservative bin is *supposed* to look nothing like the phase-1 bins.
    value_cv = 0.0
    frag_cv = 0.0
    for conservative in (False, True):
        group = [bid for bid, b in bins.items() if _postured(b) is conservative]
        value_cv += imbalance([sum(f.value for f in members[bid]) for bid in group])
        frag_cv += imbalance([sum(f.fragility for f in members[bid]) for bid in group])

    spread = 0.0
    clashes = 0
    for bid in bins:
        known = [f.risk_limit for f in members[bid] if f.risk_limit is not None]
        if len(known) >= 2:
            spread += (max(known) - min(known)) / 100.0
        firms = [f.firm for f in members[bid] if f.firm]
        clashes += len(firms) - len(set(firms))

    churn = sum(1 for key, bid in assignment.items() if seed.get(key) != bid)
    n = max(1, len(assignment))
    return (
        W_VALUE * value_cv
        + W_RISK * spread
        + W_FRAGILITY * frag_cv
        + W_CHURN * churn / n
        + W_FIRM_CLASH * clashes
    )


def _fits(
    key: str,
    bid: str,
    bins: dict[str, Bin],
    assignment: dict[str, str],
    facts: dict[str, AccountFacts],
    cap: dict[str, int],
    allow_clash: bool = False,
) -> bool:
    f = facts[key]
    b = bins[bid]
    if _postured(b) is not f.conservative:
        return False
    load = sum(1 for k, a in assignment.items() if a == bid and k != key)
    if load + 1 > cap[bid]:
        return False
    if f.install:
        # Never relaxed: allow_clash loosens the firm rule only. Two accounts on one
        # install in one bin cannot both trade, whatever the score says.
        for k, a in assignment.items():
            if a == bid and k != key and facts[k].install == f.install:
                return False
    if not allow_clash and f.firm:
        for k, a in assignment.items():
            if a == bid and k != key and facts[k].firm == f.firm:
                return False
    return True


def _no_install_clash(
    bid: str, f: AccountFacts, assignment: dict[str, str], facts: dict[str, AccountFacts]
) -> bool:
    """Whether this bin seats the account without putting two accounts of one terminal
    install together -- the check the belt-and-braces fallbacks run, since they bypass
    :func:`_fits` on purpose."""
    if not f.install:
        return True
    return not any(
        a == bid and k != f.key and facts[k].install == f.install for k, a in assignment.items()
    )


def _lightest(
    key: str,
    bins: dict[str, Bin],
    assignment: dict[str, str],
    facts: dict[str, AccountFacts],
    cap: dict[str, int],
    allow_clash: bool = False,
) -> str | None:
    """The feasible bin with the lowest running value total (LPT placement)."""
    best: tuple[float, str] | None = None
    for bid in bins:
        if bid == assignment.get(key):
            continue
        if not _fits(key, bid, bins, assignment, facts, cap, allow_clash):
            continue
        load = sum(facts[k].value for k, a in assignment.items() if a == bid and k != key)
        if best is None or load < best[0]:
            best = (load, bid)
    return best[1] if best else None


def propose(
    bins: dict[str, Bin],
    facts: dict[str, AccountFacts],
    threshold: float = THRESHOLD,
) -> Proposal:
    """The whole procedure: seed, repair the hard constraints, then earn improvements."""
    seed: dict[str, str] = {}
    for bid, b in bins.items():
        for key in b.members:
            if key in facts:
                seed[key] = bid
    assignment = dict(seed)
    notes: list[str] = []
    why: dict[str, str] = {}

    # Caps per posture group: ceil(n/K)+1, computed against the accounts that *should*
    # live in that group, so a promotion wave cannot be refused by yesterday's shape.
    cap: dict[str, int] = {}
    for conservative in (False, True):
        group = [bid for bid, b in bins.items() if _postured(b) is conservative]
        want = sum(1 for f in facts.values() if f.key in seed and f.conservative is conservative)
        bound = ceil(want / len(group)) + 1 if group and want else 1
        for bid in group:
            cap[bid] = bound

    # --- repair: posture first, the clearest promise ------------------------------------
    for key in sorted(assignment):
        f = facts[key]
        b = bins[assignment[key]]
        if _postured(b) is f.conservative:
            continue
        kind = "conservative" if f.conservative else "normal"
        if f.pinned:
            notes.append(f"{key} belongs in a {kind} bin but has open trades; move it when flat")
            continue
        found = _lightest(key, bins, assignment, facts, cap) or _lightest(
            key, bins, assignment, facts, cap, allow_clash=True
        )
        if found is None:
            notes.append(f"{key} belongs in a {kind} bin and none exists; make one")
            continue
        assignment[key] = found
        why[key] = f"a {kind} account belongs in a {kind} bin"

    # --- repair: shared-terminal collisions, lowest value moves -------------------------
    # Before the firm pass: an install clash is the harder fact (nothing relaxes it), so
    # its moves land first and the firm pass sees the board as it will stand.
    for bid in sorted(bins):
        shared: dict[str, list[str]] = {}
        for key, a in assignment.items():
            inst = facts[key].install
            if a == bid and inst:
                shared.setdefault(inst, []).append(key)
        for _inst, keys in sorted(shared.items()):
            while len(keys) > 1:
                keys.sort(key=lambda k: (facts[k].pinned, facts[k].value))
                mover = keys[0]
                if facts[mover].pinned:
                    notes.append(
                        "two accounts on one terminal install share a bin and are "
                        "pinned by open trades"
                    )
                    break
                found = _lightest(mover, bins, assignment, facts, cap) or _lightest(
                    mover, bins, assignment, facts, cap, allow_clash=True
                )
                if found is None:
                    notes.append(
                        f"{mover} shares a terminal install with another member of its "
                        f"bin and no other bin can seat it; one of the two will miss "
                        f"the period -- log it into an install of its own"
                    )
                    break
                assignment[mover] = found
                why[mover] = "two accounts share one terminal install"
                keys.remove(mover)

    # --- repair: firm collisions, lowest value moves ------------------------------------
    for bid in sorted(bins):
        held: dict[str, list[str]] = {}
        for key, a in assignment.items():
            if a == bid and facts[key].firm:
                held.setdefault(facts[key].firm, []).append(key)
        for firm, keys in sorted(held.items()):
            while len(keys) > 1:
                keys.sort(key=lambda k: (facts[k].pinned, facts[k].value))
                mover = keys[0]
                if facts[mover].pinned:
                    # Every colliding account pinned: nothing to do but say so.
                    notes.append(f"two {firm} accounts share a bin and are pinned by open trades")
                    break
                found = _lightest(mover, bins, assignment, facts, cap)
                if found is None:
                    notes.append(
                        f"{firm} has more accounts than bins can separate; "
                        f"a shared bin is allowed and scored against"
                    )
                    break
                assignment[mover] = found
                why[mover] = f"two {firm} accounts shared a bin"
                keys.remove(mover)

    # --- earn improvements: one best move at a time, past the threshold -----------------
    for _ in range(2 * max(1, len(assignment))):
        current = _score(bins, assignment, facts, seed)
        best: tuple[float, str, str] | None = None
        for key in sorted(assignment):
            if facts[key].pinned or key in why:
                # A repair move is already the move this round; re-deciding it here
                # would hide the constraint that forced it.
                continue
            for bid in sorted(bins):
                if bid == assignment[key]:
                    continue
                if not _fits(key, bid, bins, assignment, facts, cap):
                    continue
                trial = dict(assignment)
                trial[key] = bid
                gain = current - _score(bins, trial, facts, seed)
                if gain > threshold and (best is None or gain > best[0]):
                    best = (gain, key, bid)
        if best is None:
            break
        _, key, bid = best
        assignment[key] = bid
        why[key] = "evens the bins out"

    moves = tuple(
        Move(key=key, from_bin=seed[key], to_bin=assignment[key], why=why.get(key, ""))
        for key in sorted(assignment)
        if assignment[key] != seed[key]
    )
    return Proposal(
        moves=moves,
        score_before=round(_score(bins, seed, facts, seed), 4),
        score_after=round(_score(bins, assignment, facts, seed), 4),
        notes=tuple(dict.fromkeys(notes)),
    )


@dataclass(frozen=True, slots=True)
class Layout:
    """A from-nothing arrangement for the setup flow: one (posture, member keys) pair
    per bin to create. Advice like everything here -- the caller creates real bins
    from it, and nothing trades until a bin is activated."""

    groups: tuple[tuple[str, tuple[str, ...]], ...]
    notes: tuple[str, ...]


def derive_k(n: int) -> int:
    """K = min(4, ceil(n/4)): a weekly period keeps every idle gap under ~21 days at
    K <= 4, and growth adds members, not bins."""
    return min(4, max(1, ceil(n / 4)))


def bootstrap(facts: dict[str, AccountFacts]) -> Layout:
    """Bins from nothing: derive K from the fleet, give phase-2/funded accounts a
    conservative bin of their own, and place everyone LPT-style (value descending into
    the lightest feasible bin) under the same hard constraints the rebinner honors --
    posture separation always, firm anti-affinity unless a firm outgrows the bins,
    which is allowed and said out loud."""
    notes: list[str] = []
    cons = sorted((f for f in facts.values() if f.conservative), key=lambda f: -f.value)
    norm = sorted((f for f in facts.values() if not f.conservative), key=lambda f: -f.value)
    k = derive_k(len(facts))
    if cons and norm and k < 2:
        k = 2
        notes.append(
            "phase-2/funded accounts take a conservative bin of their own, "
            "so two bins despite the small fleet"
        )
    # One conservative bin by doctrine (funded accounts ride together) -- unless the
    # whole fleet is conservative, when every bin is.
    if not cons:
        shapes = [("normal", k)]
    elif not norm:
        shapes = [("conservative", k)]
    else:
        shapes = [("normal", k - 1), ("conservative", 1)]
    bins: dict[str, Bin] = {}
    for posture, count in shapes:
        for i in range(count):
            bid = f"{posture[0]}{i}"
            bins[bid] = Bin(name=bid, members=(), posture=posture)
    cap: dict[str, int] = {}
    for conservative, group in ((False, norm), (True, cons)):
        ids = [bid for bid, b in bins.items() if _postured(b) is conservative]
        bound = ceil(len(group) / len(ids)) + 1 if ids and group else 1
        for bid in ids:
            cap[bid] = bound
    assignment: dict[str, str] = {}
    for f in [*cons, *norm]:
        found = _lightest(f.key, bins, assignment, facts, cap)
        if found is None:
            found = _lightest(f.key, bins, assignment, facts, cap, allow_clash=True)
            if found is not None and f.firm:
                notes.append(
                    f"{f.firm} has more accounts than bins can separate; "
                    f"a shared bin is allowed and scored against"
                )
        if found is None:
            # The caps leave room for everyone, so this is belt and braces: the
            # least-loaded bin of its posture rather than a lost account -- but never
            # one seating another account of the same terminal install, unless every
            # bin does, which is then said out loud.
            ids = [bid for bid, b in bins.items() if _postured(b) is f.conservative]
            clean = [bid for bid in ids if _no_install_clash(bid, f, assignment, facts)]
            if not clean:
                notes.append(
                    f"{f.key} shares a terminal install with a member of every fitting "
                    f"bin; one of the two will miss the period"
                )
            found = min(
                clean or ids, key=lambda bid: sum(1 for a in assignment.values() if a == bid)
            )
        assignment[f.key] = found
    groups = tuple(
        (b.posture, tuple(sorted(key for key, a in assignment.items() if a == bid)))
        for bid, b in bins.items()
    )
    return Layout(groups=groups, notes=tuple(dict.fromkeys(notes)))


def place(
    bins: dict[str, Bin],
    facts: dict[str, AccountFacts],
    key: str,
) -> tuple[str | None, str | None]:
    """One flagged account into the standing bins: the lightest feasible bin of its
    posture, firm anti-affinity honored with the one spelled relaxation. ``facts``
    carries the binned accounts and the newcomer; the bins as they stand are the seed.
    No bin of its posture at all is a refusal said in words -- the join waits until
    one exists rather than putting a phase-2 account among phase-1 risk."""
    f = facts[key]
    assignment: dict[str, str] = {}
    for bid, b in bins.items():
        for k in b.members:
            if k in facts:
                assignment[k] = bid
    group = [bid for bid, b in bins.items() if _postured(b) is f.conservative]
    kind = "conservative" if f.conservative else "normal"
    if not group:
        return None, f"it belongs in a {kind} bin and none exists; make one"
    want = 1 + sum(1 for k in assignment if facts[k].conservative is f.conservative)
    cap = {bid: ceil(want / len(group)) + 1 for bid in group}
    found = _lightest(key, bins, assignment, facts, cap)
    note = None
    if found is None:
        found = _lightest(key, bins, assignment, facts, cap, allow_clash=True)
        if found is not None and f.firm:
            note = (
                f"{f.firm} has more accounts than bins can separate; "
                f"a shared bin is allowed and scored against"
            )
    if found is None:
        # The caps count the newcomer, so this is belt and braces, bootstrap's way:
        # the least-loaded bin of its posture rather than a dangling flag -- preferring
        # a bin without another account of the same terminal install, and saying so
        # when there is none.
        clean = [bid for bid in group if _no_install_clash(bid, f, assignment, facts)]
        if not clean:
            note = (
                f"{key} shares a terminal install with a member of every fitting bin; "
                f"one of the two will miss the period"
            )
        found = min(clean or group, key=lambda bid: sum(1 for a in assignment.values() if a == bid))
    return found, note


def ordering(bins: dict[str, Bin], facts: dict[str, AccountFacts], active: str | None) -> list[str]:
    """Who trades next: the most idle bin first. A hot inactivity clock is fixed by
    reordering the rotation, never by rebinning. The live bin and empty bins sit out."""

    def most_idle(bid: str) -> int:
        best = -1
        for k in bins[bid].members:
            f = facts.get(k)
            if f is not None and f.days_idle is not None and f.days_idle > best:
                best = f.days_idle
        return best

    queue = [bid for bid, b in bins.items() if bid != active and b.members]
    queue.sort(key=lambda bid: (-most_idle(bid), bins[bid].name.casefold()))
    return queue


def idle_warnings(
    order: list[str],
    bins: dict[str, Bin],
    facts: dict[str, AccountFacts],
    period_days: int,
) -> list[str]:
    """The day-25 assertion: for every account, idle days at its bin's projected turn
    must stay under the budget, else it is flagged loudly -- the fix is reordering (or
    trading it sooner), and the page says which account and by when."""
    out: list[str] = []
    for q, bid in enumerate(order):
        wait = (q + 1) * period_days
        for key in bins[bid].members:
            f = facts.get(key)
            if f is None or f.days_idle is None:
                continue
            projected = f.days_idle + wait
            if projected >= IDLE_BUDGET:
                out.append(
                    f"{key} reaches ~{projected}d idle before {bins[bid].name}'s turn; "
                    f"activate that bin sooner or trade the account by hand"
                )
    return out
