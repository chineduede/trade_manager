"""Per-account prop facts: the designation and the details the binner reads.

A prop account is **declared, never inferred** -- live/demo says nothing, because demo
evaluations are props too. The declaration and everything hanging off it are plain facts
on the account itself, keyed by raw ``login@server`` in shared.db, machine-wide like the
account names beside them:

- ``is_prop`` -- the designation, a switch;
- ``company`` -- the firm, free text; entered beats guessed, so the binner's firm
  anti-affinity reads this and only falls back to parsing the server name when blank;
- ``phase`` -- 1-3, or 4 = funded; entered, never guessed from live/demo or history;
- ``fee_paid`` -- what the challenge cost, the sunk value the binner weighs;
- ``continues`` -- optionally, the raw key of the login this one carries on from. Pure
  lineage: the Prop page shows the trail, and marking an account with a predecessor is
  when its guard rules and initial balance are **copied once** (the api's business, not
  this store's), then diverge freely.

This replaced the container chains (an aliasing layer where linked stages read rules
under one ``prop:<id>`` identity). Guard rules now live under the raw account key,
always -- inheritance happens by copying at mark-time, exactly like the guards page's
own Copy from, so there is no second identity to understand and nothing resolves.
:func:`fold_containers` carries old chains over once; the container rows stay in place
for older app versions and are never written again.

Switching the designation off **keeps the stored facts** -- flipping a switch must not
destroy data; the binner simply ignores them -- and only the explicit
:meth:`FactsStore.forget` clears them.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from . import shared_db
from .logging_setup import get_logger
from .shared_db import SharedDb

log = get_logger(__name__)

PROP_PREFIX = "prop:"
"""How a retired container's identity read as a guards key -- only the one-time fold
still knows it, to find the rules a chain kept."""

COMPANY_MAX = 32
"""As long as the company may be: it shows in the same narrow places account names do."""

PHASE_FUNDED = 4
"""The phase value that means funded: the enum runs phase 1, 2, 3, then funded."""

_FOLDED = "prop_facts_folded"
"""The ``meta`` marker whose presence says the one-time container fold has run."""


@dataclass(frozen=True, slots=True)
class Facts:
    """One account's prop facts, exactly as entered."""

    is_prop: bool = False
    company: str = ""
    phase: int | None = None
    fee_paid: float | None = None
    continues: str | None = None
    """The raw key of the login this one carries on from, or None."""

    @property
    def effective_phase(self) -> int:
        """What binning and display read: the entered phase, else phase 1."""
        return self.phase if self.phase is not None else 1

    def worth_keeping(self) -> bool:
        """Whether anything beyond the switch itself is stored: what "Forget these
        details" would actually lose, and what toggling off silently keeps."""
        return bool(
            self.is_prop
            or self.company
            or self.phase is not None
            or self.fee_paid is not None
            or self.continues
        )


@dataclass(frozen=True, slots=True)
class FactsDoc:
    """One reading of every account's facts, immutable, safe to hand across threads."""

    facts: dict[str, Facts]

    def of(self, key: str | None) -> Facts:
        if key is None:
            return Facts()
        return self.facts.get(key, Facts())

    def lineage(self, key: str) -> list[str]:
        """The predecessors behind ``key``, nearest first, cycle-safe: what the Prop
        page's arrow trail shows."""
        out: list[str] = []
        seen = {key}
        at = self.facts.get(key)
        while at is not None and at.continues and at.continues not in seen:
            out.append(at.continues)
            seen.add(at.continues)
            at = self.facts.get(at.continues)
        return out

    def continued(self) -> set[str]:
        """Every key some prop account carries on from: the closed stages, which the
        roll-up folds into their successor's trail instead of giving rows."""
        return {f.continues for f in self.facts.values() if f.is_prop and f.continues}

    def companies(self) -> list[str]:
        """Every company entered anywhere, one spelling each (the first seen wins per
        casefold), sorted -- what the Company field offers to pick from, so the same
        firm is never two spellings apart. Kept details count: a toggled-off account
        still remembers where it was."""
        seen: dict[str, str] = {}
        for f in self.facts.values():
            if f.company:
                seen.setdefault(f.company.casefold(), f.company)
        return sorted(seen.values(), key=str.casefold)


EMPTY = FactsDoc(facts={})


def _parse_one(entry: object) -> Facts | None:
    """One row read forgivingly: a malformed detail is dropped alone, never the row --
    another version of the app may have written it."""
    if not isinstance(entry, dict):
        return None
    company = entry.get("company")
    phase = entry.get("phase")
    fee = entry.get("fee_paid")
    cont = entry.get("continues")
    return Facts(
        is_prop=bool(entry.get("is_prop")),
        company=company.strip()[:COMPANY_MAX] if isinstance(company, str) else "",
        phase=phase
        if isinstance(phase, int) and not isinstance(phase, bool) and 1 <= phase <= PHASE_FUNDED
        else None,
        fee_paid=float(fee)
        if isinstance(fee, int | float) and not isinstance(fee, bool) and fee >= 0
        else None,
        continues=cont.strip() if isinstance(cont, str) and cont.strip() else None,
    )


def _parse(rows: dict[str, object]) -> FactsDoc:
    facts: dict[str, Facts] = {}
    for key, entry in rows.items():
        if not isinstance(key, str) or not key.strip():
            continue
        got = _parse_one(entry)
        if got is not None:
            facts[key.strip()] = got
    return FactsDoc(facts=facts)


def _row(f: Facts) -> dict[str, object]:
    row: dict[str, object] = {"is_prop": f.is_prop}
    if f.company:
        row["company"] = f.company
    if f.phase is not None:
        row["phase"] = f.phase
    if f.fee_paid is not None:
        row["fee_paid"] = f.fee_paid
    if f.continues:
        row["continues"] = f.continues
    return row


def check(key: str, f: Facts) -> str | None:
    """Why these facts cannot be saved, or None."""
    if not key.strip():
        return "that is not an account"
    if len(f.company) > COMPANY_MAX:
        return f"keep the company to {COMPANY_MAX} characters"
    if f.phase is not None and not (1 <= f.phase <= PHASE_FUNDED):
        return "the phase is 1 to 3, or 4 for funded"
    if f.fee_paid is not None and f.fee_paid < 0:
        return "the fee cannot be negative"
    if f.continues == key:
        return "an account cannot continue itself"
    return None


class FactsStore:
    """The database-backed facts, re-read when another window saves them (told by the
    store's stamp, the way the shared account names poll). Construction runs the
    one-time container fold, so the first window of this version carries old chains
    over before anything reads."""

    def __init__(self, db: SharedDb | None = None) -> None:
        self._db = db if db is not None else shared_db.get()
        self._stamp: int | None = None
        self._cached: FactsDoc = EMPTY
        try:
            fold_containers(self._db)
        except sqlite3.Error:
            log.exception("could not fold the prop containers into per-account facts")

    def current(self) -> FactsDoc:
        try:
            stamp = self._db.stamp(shared_db.PROP_FACTS)
            if stamp == self._stamp:
                return self._cached
            doc = _parse(self._db.load("prop_facts"))
        except sqlite3.Error:
            log.exception("could not read the prop facts; keeping what is held")
            return self._cached
        self._stamp = stamp
        self._cached = doc
        return doc

    def save(self, key: str, f: Facts) -> str | None:
        """Set one account's facts whole. Returns why the save was refused, or None."""
        key = key.strip()
        why = check(key, f)
        if why is not None:
            return why
        with self._db.change(shared_db.PROP_FACTS):
            self._db.put("prop_facts", key, _row(f))
        self._stamp = None
        return None

    def forget(self, key: str) -> str | None:
        """Clear one account's stored facts entirely -- the explicit gesture; toggling
        the designation off never does this."""
        with self._db.change(shared_db.PROP_FACTS):
            self._db.drop("prop_facts", key.strip())
        self._stamp = None
        return None


def fold_containers(db: SharedDb) -> None:
    """Carry the retired container chains into per-account facts, once per database.

    Each stage becomes a prop account: the company is the container's name, ``continues``
    chains the stages exactly as they were linked, the current stage carries the entered
    phase and fee, and an earlier stage keeps its chain position as its phase. The rules
    a chain kept under ``prop:<id>`` are copied to the current stage's own key -- raw
    rows, no models, the forgiving way every shared import reads -- replacing the stage's
    dormant own entry, because the chain's rules are what governed it yesterday. The
    container rows stay in place for older app versions; nothing current reads them.
    """
    if db.stamp(_FOLDED):
        return
    containers = db.load("prop_containers")
    rules = db.load("guard_accounts") if containers else {}
    facts_writes: dict[str, dict[str, object]] = {}
    rules_writes: dict[str, object] = {}
    for cid, entry in containers.items():
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        stages_raw = entry.get("stages")
        if not isinstance(name, str) or not isinstance(stages_raw, list):
            continue
        stages = list(
            dict.fromkeys(s.strip() for s in stages_raw if isinstance(s, str) and s.strip())
        )
        if not stages:
            continue
        fee = entry.get("fee_paid")
        phase = entry.get("phase")
        for i, key in enumerate(stages):
            current = i == len(stages) - 1
            f = Facts(
                is_prop=True,
                company=name.strip()[:COMPANY_MAX],
                phase=(
                    phase
                    if current
                    and isinstance(phase, int)
                    and not isinstance(phase, bool)
                    and 1 <= phase <= PHASE_FUNDED
                    else min(PHASE_FUNDED, i + 1)
                ),
                fee_paid=float(fee)
                if current
                and isinstance(fee, int | float)
                and not isinstance(fee, bool)
                and fee >= 0
                else None,
                continues=stages[i - 1] if i else None,
            )
            facts_writes[key] = _row(f)
        held = rules.get(PROP_PREFIX + cid)
        if held is not None:
            rules_writes[stages[-1]] = held
    stores = [_FOLDED]
    if facts_writes:
        stores.append(shared_db.PROP_FACTS)
    if rules_writes:
        stores.append(shared_db.GUARDS)
    with db.change(*stores):
        for key, row in facts_writes.items():
            db.put("prop_facts", key, row)
        for key, value in rules_writes.items():
            db.put("guard_accounts", key, value)
    if facts_writes:
        log.info(
            "prop containers folded into per-account facts: %d account(s), %d rules copy(ies)",
            len(facts_writes),
            len(rules_writes),
        )
