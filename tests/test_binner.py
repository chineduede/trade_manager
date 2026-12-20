"""The greedy rebinner: seeded, sticky, and constraint-honest.

Pure function in, proposal out. What these tests pin down is the character the spec
demands: a settled fleet produces no moves (stability is a feature), hard constraints
are repaired with the quietest sufficient move, the one spelled relaxation (a firm
outgrowing the bins) is allowed and said out loud, and pinned accounts never move
whatever they violate.
"""

from __future__ import annotations

from mt5copier.binner import (
    AccountFacts,
    alloc_mult,
    bootstrap,
    derive_k,
    idle_warnings,
    ordering,
    place,
    propose,
)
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


# --- bootstrap: bins from nothing ------------------------------------------------------------


def test_k_is_derived_never_configured() -> None:
    assert derive_k(1) == 1
    assert derive_k(4) == 1
    assert derive_k(5) == 2
    assert derive_k(15) == 4
    assert derive_k(40) == 4, "growth adds members, not bins"


def test_bootstrap_places_everyone_and_keeps_firms_apart() -> None:
    all_facts = by_key(
        [
            facts("1@ftmo-x"),
            facts("2@ftmo-y"),
            facts("3@e8-x"),
            facts("4@maven-x"),
            facts("5@alpha-x"),
            facts("6@fn-x"),
        ]
    )
    got = bootstrap(all_facts)
    assert len(got.groups) == 2
    assert all(posture == "normal" for posture, _ in got.groups)
    placed = [k for _, members in got.groups for k in members]
    assert sorted(placed) == sorted(all_facts), "every chosen account lands somewhere"
    for _, members in got.groups:
        firms = [all_facts[k].firm for k in members]
        assert len(firms) == len(set(firms)), "same-firm accounts never share a bin"
    assert got.notes == ()


def test_bootstrap_gives_phase2_a_conservative_bin_even_in_a_tiny_fleet() -> None:
    all_facts = by_key(
        [facts("1@ftmo-x"), facts("2@e8-x"), facts("3@maven-x", stage=2, value=500.0)]
    )
    got = bootstrap(all_facts)
    assert len(got.groups) == 2, "three accounts alone would be one bin; the posture forces two"
    cons = [members for posture, members in got.groups if posture == "conservative"]
    assert cons == [("3@maven-x",)]
    assert any("conservative bin of their own" in n for n in got.notes)


def test_bootstrap_of_an_all_funded_fleet_makes_every_bin_conservative() -> None:
    all_facts = by_key([facts(f"{i}@firm{i}-x", stage=4, value=600.0) for i in range(1, 6)])
    got = bootstrap(all_facts)
    assert len(got.groups) == 2
    assert all(posture == "conservative" for posture, _ in got.groups)


def test_bootstrap_says_so_when_a_firm_outgrows_the_bins() -> None:
    all_facts = by_key([facts("1@ftmo-x"), facts("2@ftmo-y"), facts("3@ftmo-z")])
    got = bootstrap(all_facts)
    assert len(got.groups) == 1
    assert got.groups[0][1] == ("1@ftmo-x", "2@ftmo-y", "3@ftmo-z")
    assert any("ftmo has more accounts than bins can separate" in n for n in got.notes)


# --- place: one flagged account into standing bins -------------------------------------------


def test_place_picks_the_lightest_bin_of_the_right_posture() -> None:
    bins = bins_of(
        a=Bin(name="A", members=("1@ftmo-x",)),
        b=Bin(name="B", members=("2@maven-x",)),
        c=Bin(name="C", members=("5@e8-x",), posture="conservative"),
    )
    all_facts = by_key(
        [
            facts("1@ftmo-x", value=600.0),
            facts("2@maven-x", value=100.0),
            facts("5@e8-x", stage=3),
            facts("3@alpha-x"),
        ]
    )
    bid, note = place(bins, all_facts, "3@alpha-x")
    assert bid == "b", "the lighter normal bin"
    assert note is None


def test_place_routes_phase2_to_the_conservative_bin_or_says_why_not() -> None:
    bins = bins_of(
        a=Bin(name="A", members=("1@ftmo-x",)),
        c=Bin(name="C", members=(), posture="conservative"),
    )
    all_facts = by_key([facts("1@ftmo-x"), facts("2@maven-x", stage=2)])
    bid, note = place(bins, all_facts, "2@maven-x")
    assert bid == "c"
    assert note is None
    only_normal = bins_of(a=Bin(name="A", members=("1@ftmo-x",)))
    bid, note = place(only_normal, all_facts, "2@maven-x")
    assert bid is None, "said, not forced: it waits for a conservative bin"
    assert "conservative bin and none exists" in (note or "")


def test_place_keeps_firms_apart_until_they_outgrow_the_bins() -> None:
    bins = bins_of(
        a=Bin(name="A", members=("1@ftmo-x",)),
        b=Bin(name="B", members=("2@e8-x",)),
    )
    all_facts = by_key([facts("1@ftmo-x"), facts("2@e8-x"), facts("3@ftmo-y", value=50.0)])
    bid, note = place(bins, all_facts, "3@ftmo-y")
    assert bid == "b", "away from its own firm, even into the heavier bin"
    assert note is None
    one = bins_of(a=Bin(name="A", members=("1@ftmo-x",)))
    all2 = by_key([facts("1@ftmo-x"), facts("2@ftmo-y")])
    bid, note = place(one, all2, "2@ftmo-y")
    assert bid == "a", "the firm outgrew the bins: allowed"
    assert "more accounts than bins can separate" in (note or "")


# --- allocation multiplier -----------------------------------------------------------------


def test_alloc_mult_tilts_by_size_without_drowning_the_fee() -> None:
    assert alloc_mult(50_000.0) == 1.0
    assert alloc_mult(200_000.0) == 2.0, "4x the allocation counts twice, not four times"
    assert alloc_mult(12_500.0) == 0.5
    assert alloc_mult(None) == 1.0, "no entered initial balance stays neutral"
    assert alloc_mult(0.0) == 1.0
    assert alloc_mult(-5.0) == 1.0


# --- shared-terminal anti-affinity -----------------------------------------------------------


def test_two_accounts_of_one_install_are_separated() -> None:
    bins = bins_of(
        a=Bin(name="A", members=("1@ftmo-x", "2@maven-x")),
        b=Bin(name="B", members=("3@e8-x",)),
    )
    all_facts = by_key(
        [
            facts("1@ftmo-x", value=200.0, install="t1"),
            facts("2@maven-x", install="t1"),
            facts("3@e8-x"),
        ]
    )
    got = propose(bins, all_facts)
    assert [(m.key, m.to_bin) for m in got.moves] == [("2@maven-x", "b")], (
        "the lighter of the install pair moves out"
    )
    assert "install" in got.moves[0].why


def test_an_inseparable_install_pair_is_said_not_forced() -> None:
    bins = bins_of(a=Bin(name="A", members=("1@ftmo-x", "2@maven-x")))
    all_facts = by_key([facts("1@ftmo-x", install="t1"), facts("2@maven-x", install="t1")])
    got = propose(bins, all_facts)
    assert got.moves == ()
    assert any("install" in n for n in got.notes)


def test_place_respects_the_install_apartness() -> None:
    # Bin A is far lighter but holds the newcomer's install-mate: B takes it.
    bins = bins_of(
        a=Bin(name="A", members=("1@ftmo-x",)),
        b=Bin(name="B", members=("2@maven-x",)),
    )
    all_facts = by_key(
        [
            facts("1@ftmo-x", value=10.0, install="t1"),
            facts("2@maven-x", value=500.0),
            facts("3@e8-x", install="t1"),
        ]
    )
    found, note = place(bins, all_facts, "3@e8-x")
    assert found == "b"
    assert note is None


def test_bootstrap_keeps_one_installs_accounts_apart() -> None:
    all_facts = by_key(
        [
            facts("1@ftmo-x", install="t1"),
            facts("2@maven-x", install="t1"),
            facts("3@e8-x"),
            facts("4@alpha-x"),
            facts("5@fund-x"),
            facts("6@city-x"),
            facts("7@topt-x"),
            facts("8@blue-x"),
        ]
    )
    layout = bootstrap(all_facts)
    homes: dict[str, int] = {}
    for i, (_posture, members) in enumerate(layout.groups):
        for m in members:
            homes[m] = i
    assert homes["1@ftmo-x"] != homes["2@maven-x"]
