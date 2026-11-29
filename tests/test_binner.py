"""The greedy rebinner: seeded, sticky, and constraint-honest.

Pure function in, proposal out. What these tests pin down is the character the spec
demands: a settled fleet produces no moves (stability is a feature), hard constraints
are repaired with the quietest sufficient move, the one spelled relaxation (a firm
outgrowing the bins) is allowed and said out loud, and pinned accounts never move
whatever they violate.
"""

from __future__ import annotations

from mt5copier.binner import AccountFacts, idle_warnings, ordering, propose
from mt5copier.bins import Bin


def facts(key: str, **kw: object) -> AccountFacts:
    base: dict[str, object] = {
        "key": key,
        "firm": key.split("@", 1)[1].split("-")[0].casefold() if "@" in key else "",
        "stage": 1,
        "value": 100.0,
    }
    base.update(kw)
    return AccountFacts(**base)  # type: ignore[arg-type]


def by_key(given: list[AccountFacts]) -> dict[str, AccountFacts]:
    return {f.key: f for f in given}


def bins_of(**given: Bin) -> dict[str, Bin]:
    return dict(given)


# --- stability -----------------------------------------------------------------------------


def test_a_settled_fleet_moves_nothing() -> None:
    bins = bins_of(
        a=Bin(name="A", members=("1@ftmo-x", "2@maven-x")),
        b=Bin(name="B", members=("3@e8-x", "4@alpha-x")),
    )
    all_facts = by_key([facts("1@ftmo-x"), facts("2@maven-x"), facts("3@e8-x"), facts("4@alpha-x")])
    got = propose(bins, all_facts)
    assert got.moves == ()
    assert got.notes == ()
    assert got.score_after <= got.score_before


def test_marginal_gains_do_not_earn_a_move() -> None:
    # Slightly uneven value, nothing else wrong: churn and the threshold hold it still.
    bins = bins_of(
        a=Bin(name="A", members=("1@ftmo-x", "2@maven-x")),
        b=Bin(name="B", members=("3@e8-x", "4@alpha-x")),
    )
    all_facts = by_key(
        [
            facts("1@ftmo-x", value=110.0),
            facts("2@maven-x", value=100.0),
            facts("3@e8-x", value=100.0),
            facts("4@alpha-x", value=95.0),
        ]
    )
    assert propose(bins, all_facts).moves == ()


# --- hard constraints ----------------------------------------------------------------------


def test_a_phase2_account_moves_to_the_conservative_bin() -> None:
    bins = bins_of(
        a=Bin(name="A", members=("1@ftmo-x", "2@maven-x")),
        c=Bin(name="C", members=("3@e8-x",), posture="conservative"),
    )
    all_facts = by_key([facts("1@ftmo-x"), facts("2@maven-x", stage=2), facts("3@e8-x", stage=3)])
    got = propose(bins, all_facts)
    assert [(m.key, m.to_bin) for m in got.moves] == [("2@maven-x", "c")]
    assert "conservative" in got.moves[0].why


def test_no_conservative_bin_is_said_not_forced() -> None:
    bins = bins_of(a=Bin(name="A", members=("1@ftmo-x", "2@maven-x")))
    all_facts = by_key([facts("1@ftmo-x"), facts("2@maven-x", stage=2)])
    got = propose(bins, all_facts)
    assert got.moves == ()
    assert any("conservative bin and none exists" in n for n in got.notes)


def test_a_firm_collision_moves_the_lower_value_account() -> None:
    bins = bins_of(
        a=Bin(name="A", members=("1@ftmo-x", "2@ftmo-y")),
        b=Bin(name="B", members=("3@e8-x",)),
    )
    all_facts = by_key(
        [facts("1@ftmo-x", value=500.0), facts("2@ftmo-y", value=200.0), facts("3@e8-x")]
    )
    got = propose(bins, all_facts)
    assert [(m.key, m.to_bin) for m in got.moves] == [("2@ftmo-y", "b")]
    assert "ftmo" in got.moves[0].why


def test_a_firm_outgrowing_the_bins_is_allowed_and_said() -> None:
    bins = bins_of(
        a=Bin(name="A", members=("1@ftmo-x", "2@ftmo-y")),
        b=Bin(name="B", members=("3@ftmo-z",)),
    )
    all_facts = by_key([facts("1@ftmo-x"), facts("2@ftmo-y"), facts("3@ftmo-z")])
    got = propose(bins, all_facts)
    assert got.moves == (), "three ftmo accounts cannot be separated into two bins"
    assert any("more accounts than bins" in n for n in got.notes)


def test_a_pinned_account_never_moves() -> None:
    bins = bins_of(
        a=Bin(name="A", members=("1@ftmo-x", "2@maven-x")),
        c=Bin(name="C", members=(), posture="conservative"),
    )
    all_facts = by_key([facts("1@ftmo-x"), facts("2@maven-x", stage=2, pinned=True)])
    got = propose(bins, all_facts)
    assert got.moves == ()
    assert any("open trades" in n for n in got.notes)


# --- balancing earns real moves --------------------------------------------------------------


def test_gross_value_imbalance_earns_a_move() -> None:
    bins = bins_of(
        a=Bin(name="A", members=("1@ftmo-x", "2@maven-x", "3@e8-x")),
        b=Bin(name="B", members=("4@alpha-x",)),
    )
    all_facts = by_key(
        [
            facts("1@ftmo-x", value=600.0),
            facts("2@maven-x", value=600.0),
            facts("3@e8-x", value=600.0),
            facts("4@alpha-x", value=100.0),
        ]
    )
    got = propose(bins, all_facts)
    assert len(got.moves) >= 1
    assert all(m.from_bin == "a" and m.to_bin == "b" for m in got.moves)
    assert got.score_after < got.score_before


# --- ordering and the day-25 assertion -------------------------------------------------------


def test_most_idle_bin_trades_next_and_the_live_bin_sits_out() -> None:
    bins = bins_of(
        a=Bin(name="A", members=("1@ftmo-x",)),
        b=Bin(name="B", members=("2@maven-x",)),
        c=Bin(name="C", members=("3@e8-x",)),
        d=Bin(name="D", members=()),
    )
    all_facts = by_key(
        [
            facts("1@ftmo-x", days_idle=2),
            facts("2@maven-x", days_idle=14),
            facts("3@e8-x", days_idle=7),
        ]
    )
    assert ordering(bins, all_facts, active="a") == ["b", "c"]


def test_the_day25_assertion_flags_the_account_by_name() -> None:
    bins = bins_of(
        b=Bin(name="B", members=("2@maven-x",)),
        c=Bin(name="C", members=("3@e8-x",)),
    )
    all_facts = by_key([facts("2@maven-x", days_idle=18), facts("3@e8-x", days_idle=9)])
    order = ordering(bins, all_facts, active=None)
    assert order == ["b", "c"], "most idle first is itself the mitigation"
    got = idle_warnings(order, bins, all_facts, period_days=7)
    # Even trading next, b's account reaches 18 + 7 = 25; c reaches 9 + 14 = 23, fine.
    assert len(got) == 1
    assert "2@maven-x" in got[0] and "25d" in got[0]
