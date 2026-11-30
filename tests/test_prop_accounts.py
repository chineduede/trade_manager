"""Per-account prop facts: the store, and the one-time fold of the retired containers.

What the feature promises: the designation and its details (company, phase, fee, the
login carried on from) are plain facts on the account itself -- nothing resolves, guard
rules are keyed by the raw account always, and inheritance is the api's copy-once at
mark-time, not this store's business. The fold carries old container chains over once:
every stage becomes a prop account chained by ``continues``, and the rules a chain kept
under ``prop:<id>`` land on the current stage's own key.
"""

from __future__ import annotations

from mt5copier import shared_db
from mt5copier.prop_accounts import (
    PROP_PREFIX,
    Facts,
    FactsStore,
    check,
    fold_containers,
)

STAGE1 = "1001@Prop-Demo"
STAGE2 = "2002@Prop-Live"
LOOSE = "3003@Elsewhere"


def store() -> FactsStore:
    return FactsStore()  # the suite isolates APPDATA, so the default database is a tmp one


# --- the store ---------------------------------------------------------------------------------


def test_save_and_read_back() -> None:
    s = store()
    f = Facts(is_prop=True, company="FTMO", phase=2, fee_paid=155.0, continues=STAGE1)
    assert s.save(STAGE2, f) is None
    got = s.current().of(STAGE2)
    assert got == f
    assert s.current().of(LOOSE) == Facts()  # unknown reads as the empty facts
    assert s.current().of(None) == Facts()


def test_validation_is_the_one_rulebook() -> None:
    s = store()
    assert s.save("", Facts()) == "that is not an account"
    assert s.save(STAGE1, Facts(phase=7)) == "the phase is 1 to 3, or 4 for funded"
    assert s.save(STAGE1, Facts(fee_paid=-1.0)) == "the fee cannot be negative"
    assert s.save(STAGE1, Facts(company="x" * 33)) is not None
    assert s.save(STAGE1, Facts(continues=STAGE1)) == "an account cannot continue itself"
    assert check(STAGE1, Facts(company="x" * 32)) is None


def test_toggle_off_keeps_the_details() -> None:
    """Flipping the switch must not destroy data: off keeps everything entered, and
    only the explicit forget clears it."""
    s = store()
    s.save(STAGE1, Facts(is_prop=True, company="Maven", phase=3, fee_paid=240.0))
    kept = Facts(is_prop=False, company="Maven", phase=3, fee_paid=240.0)
    assert s.save(STAGE1, kept) is None
    got = s.current().of(STAGE1)
    assert not got.is_prop
    assert got.worth_keeping()
    assert (got.company, got.phase, got.fee_paid) == ("Maven", 3, 240.0)
    assert s.forget(STAGE1) is None
    assert not s.current().of(STAGE1).worth_keeping()


def test_two_windows_fold_into_each_other() -> None:
    a, b = store(), store()
    a.save(STAGE1, Facts(is_prop=True, company="Shared"))
    assert b.current().of(STAGE1).company == "Shared"  # b re-reads on the store's stamp
    b.save(STAGE1, Facts(is_prop=True, company="Shared", phase=2))
    assert a.current().of(STAGE1).phase == 2


def test_bad_rows_read_forgivingly() -> None:
    db = shared_db.get()
    with db.change(shared_db.PROP_FACTS):
        db.put("prop_facts", STAGE1, {"is_prop": True, "fee_paid": "lots", "phase": True})
        db.put("prop_facts", STAGE2, "not a dict")
    doc = store().current()
    got = doc.of(STAGE1)
    assert got.is_prop, "the row is kept"
    assert (got.fee_paid, got.phase) == (None, None), "the junk details drop alone"
    assert STAGE2 not in doc.facts


def test_companies_one_spelling_each() -> None:
    """The Company field's dropdown: every company entered anywhere, first spelling
    per casefold, kept details included -- a toggled-off account still remembers."""
    s = store()
    s.save(STAGE1, Facts(is_prop=True, company="FTMO"))
    s.save(STAGE2, Facts(is_prop=False, company="Maven"))  # kept details count
    s.save(LOOSE, Facts(is_prop=True, company="ftmo"))  # the first spelling wins
    assert s.current().companies() == ["FTMO", "Maven"]


def test_effective_phase_defaults_to_one() -> None:
    assert Facts(is_prop=True).effective_phase == 1
    assert Facts(is_prop=True, phase=4).effective_phase == 4


def test_lineage_walks_continues_and_survives_cycles() -> None:
    s = store()
    s.save("c@x", Facts(is_prop=True, continues="b@x"))
    s.save("b@x", Facts(is_prop=True, continues="a@x"))
    doc = s.current()
    assert doc.lineage("c@x") == ["b@x", "a@x"]
    assert doc.continued() == {"b@x", "a@x"}
    # A cycle written by hand (or a broken version) never hangs the walk.
    s.save("d@x", Facts(is_prop=True, continues="e@x"))
    s.save("e@x", Facts(is_prop=True, continues="d@x"))
    doc = s.current()
    assert doc.lineage("d@x") == ["e@x"]


# --- the one-time container fold ----------------------------------------------------------------


def seeded_db() -> shared_db.SharedDb:
    """A database still holding a two-stage container and the rules its chain kept."""
    db = shared_db.get()
    with db.change(shared_db.PROPS, shared_db.GUARDS):
        db.put(
            "prop_containers",
            "cafe0001",
            {"name": "FTMO 100k", "stages": [STAGE1, STAGE2], "fee_paid": 540.0, "phase": 3},
        )
        db.put(
            "guard_accounts",
            PROP_PREFIX + "cafe0001",
            {"initial_balance": 100000.0, "rules": [{"type": "daily_trades"}]},
        )
        db.put("guard_accounts", STAGE2, {"initial_balance": 1.0, "rules": []})
    return db


def test_fold_carries_the_chain_over() -> None:
    db = seeded_db()
    fold_containers(db)
    doc = store().current()
    old = doc.of(STAGE1)
    assert old.is_prop and old.company == "FTMO 100k"
    assert old.phase == 1, "an earlier stage keeps its chain position"
    assert old.fee_paid is None, "the fee belongs to the current stage"
    assert old.continues is None
    cur = doc.of(STAGE2)
    assert cur.is_prop and cur.company == "FTMO 100k"
    assert (cur.phase, cur.fee_paid) == (3, 540.0), "the entered details ride the current stage"
    assert cur.continues == STAGE1, "the chain becomes the lineage"
    # The chain's rules land on the current stage's own key, replacing its dormant entry.
    rules = db.load("guard_accounts")
    assert rules[STAGE2] == rules[PROP_PREFIX + "cafe0001"]
    # The container row stays for older app versions.
    assert "cafe0001" in db.load("prop_containers")


def test_fold_runs_once() -> None:
    db = seeded_db()
    fold_containers(db)
    with db.change(shared_db.PROP_FACTS):
        db.drop("prop_facts", STAGE1)
    fold_containers(db)  # the marker holds: nothing is re-written
    assert STAGE1 not in store().current().facts


def test_fold_of_nothing_is_quiet() -> None:
    db = shared_db.get()
    fold_containers(db)
    assert store().current().facts == {}
    assert db.load("guard_accounts") == {}
