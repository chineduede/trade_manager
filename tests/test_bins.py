"""Slave bins: the store, and who rests when.

The engine's side (a resting slave declines new trades pause-style) is exercised in
test_reconcile beside the paused tests; here is the shared store itself -- membership,
activation, the rotation reading as off whenever its live bin is gone, and the forgiving
parse every shared store promises.
"""

from __future__ import annotations

from datetime import datetime

from mt5copier import shared_db
from mt5copier.bins import BinStore, period_day, period_up

A1, A2, A3 = "1001@Firm-A", "2002@Firm-B", "3003@Firm-C"


def test_the_period_counts_local_days_not_hours() -> None:
    """Day 1 is the activation day itself whatever the hour, each next day begins at
    local midnight, and a 7-day period begun Tuesday morning is up from the first
    moment of the next Tuesday -- 4 a.m. included, never 'at 09:25 sharp'."""
    started = datetime(2026, 12, 8, 9, 25).timestamp()  # a Tuesday
    assert period_day(started, datetime(2026, 12, 8, 23, 59).timestamp()) == 1
    assert period_day(started, datetime(2026, 12, 9, 0, 0).timestamp()) == 2
    assert period_day(started, datetime(2026, 12, 14, 23, 59).timestamp()) == 7
    assert not period_up(started, 7, datetime(2026, 12, 14, 23, 59).timestamp())
    early = datetime(2026, 12, 15, 4, 0).timestamp()
    assert period_day(started, early) == 8
    assert period_up(started, 7, early)


def test_the_period_never_reads_backwards() -> None:
    started = datetime(2026, 12, 8, 9, 0).timestamp()
    assert period_day(started, started - 3600.0) == 1, "a skewed clock still shows day 1"
    assert not period_up(started, 3, started - 86400.0)


def store() -> BinStore:
    return BinStore()  # the suite isolates APPDATA, so the default database is a tmp one


def test_create_assign_and_move() -> None:
    s = store()
    a, why = s.create("Bin A")
    assert why is None and a is not None
    b, _ = s.create("Bin B")
    assert b is not None
    assert s.assign(A1, a) is None
    assert s.assign(A1, a) == "already in Bin A"
    assert s.assign(A1, b) is None, "a move, never a second home"
    doc = s.current()
    assert doc.bins[a].members == ()
    assert doc.bins[b].members == (A1,)
    assert s.assign(A1, None) is None
    assert s.current().bin_of(A1) is None
    assert s.assign("", a) is not None
    assert s.assign(A1, "gone") == "that bin is gone"


def test_nobody_rests_until_a_bin_is_live() -> None:
    s = store()
    a, _ = s.create("A")
    b, _ = s.create("B")
    assert a is not None and b is not None
    s.assign(A1, a)
    s.assign(A2, b)
    doc = s.current()
    assert not doc.resting(A1) and not doc.resting(A2)
    assert s.activate(a, {A1: 10_000.0}, now=1000.0) is None
    doc = s.current()
    assert not doc.resting(A1), "the live bin trades"
    assert doc.resting(A2), "every other binned account rests"
    assert not doc.resting(A3), "an unbinned account never rests"
    assert not doc.resting(None)


def test_activation_anchors_and_handover() -> None:
    s = store()
    a, _ = s.create("A")
    b, _ = s.create("B")
    assert a is not None and b is not None
    s.assign(A1, a)
    s.assign(A2, b)
    assert s.activate(a, {A1: 10_000.0}, now=1000.0) is None
    assert s.activate(a, {}, now=1000.0) == "A is already live"
    rot = s.current().rotation
    assert rot.active == a and rot.activated_at == 1000.0
    assert rot.start_equity == ((A1, 10_000.0),)
    assert s.activate(b, {A2: 5_000.0}, now=2000.0) is None
    doc = s.current()
    assert doc.resting(A1) and not doc.resting(A2)
    assert doc.rotation.start_equity == ((A2, 5_000.0),)


def test_the_live_bin_cannot_be_deleted() -> None:
    s = store()
    a, _ = s.create("Alpha")
    assert a is not None
    assert s.activate(a, {}, now=1.0) is None
    why = s.delete(a)
    assert why is not None and "live" in why
    assert s.deactivate() is None
    assert s.current().rotation.active is None
    assert s.delete(a) is None


def test_a_vanished_live_bin_reads_as_rotation_off() -> None:
    # Another version of the app may drop the row anyway. ``active`` pointing at nothing
    # must read as "off", never as every binned account resting forever.
    s = store()
    a, _ = s.create("Alpha")
    b, _ = s.create("Beta")
    assert a is not None and b is not None
    s.assign(A1, b)
    assert s.activate(a, {}, now=1.0) is None
    db = shared_db.get()
    with db.change(shared_db.BINS):
        db.drop("bins", a)
    assert s.current().rotation.active is None
    assert not s.current().resting(A1)


def test_period_and_posture_bounds() -> None:
    s = store()
    assert s.set_period(2) is not None
    assert s.set_period(31) is not None
    assert s.set_period(10) is None
    assert s.current().period_days == 10
    a, _ = s.create("A")
    assert a is not None
    assert s.set_posture(a, "conservative") is None
    assert s.current().bins[a].posture == "conservative"
    assert s.set_posture(a, "wild") is not None


def test_names_are_bounded_and_unique() -> None:
    s = store()
    _, why = s.create(" ")
    assert why == "the name is empty"
    _, why = s.create("x" * 33)
    assert why is not None and "32" in why
    bid, _ = s.create("Week A")
    assert bid is not None
    _, why = s.create("week a")
    assert why is not None and "already exists" in why
    assert s.rename(bid, "Week B") is None
    assert s.current().bins[bid].name == "Week B"


def test_junk_rows_read_as_empty() -> None:
    db = shared_db.get()
    with db.change(shared_db.BINS):
        db.put("bins", "bad00001", {"name": "", "members": []})
        db.put("bins", "good0001", {"name": "Kept", "members": [A1, "", 7, A1], "posture": "wild"})
        db.put("bins", "config", {"period_days": "soon"})
    doc = store().current()
    assert list(doc.bins) == ["good0001"]
    assert doc.bins["good0001"].members == (A1,), "blanks and repeats dropped"
    assert doc.bins["good0001"].posture == "normal", "an unknown posture reads as normal"
    assert doc.period_days == 7, "a junk period reads as the default"


def test_a_proposal_is_kept_applied_and_stale_moves_skipped() -> None:
    s = store()
    a, _ = s.create("A")
    b, _ = s.create("B")
    assert a is not None and b is not None
    s.assign(A1, a)
    s.assign(A2, a)
    s.save_proposal({"computed_at": 1.0, "moves": [{"key": A1, "from": a, "to": b}]})
    held = s.current().proposal
    assert held is not None and isinstance(held.get("moves"), list)
    # The fleet moves on under the proposal: A2's move goes stale, A1's still lands.
    applied, stale = s.apply_moves([(A1, a, b), (A2, b, a)])
    assert (applied, stale) == (1, 1)
    doc = s.current()
    assert doc.bins[b].members == (A1,)
    assert doc.bins[a].members == (A2,)
    assert doc.proposal is None, "applying clears the proposal"
    s.save_proposal({"computed_at": 2.0, "moves": []})
    s.drop_proposal()
    assert s.current().proposal is None


def test_the_stop_retires_once_and_activation_clears_it() -> None:
    s = store()
    a, _ = s.create("A")
    b, _ = s.create("B")
    assert a is not None and b is not None
    s.assign(A1, a)
    s.assign(A2, b)
    assert s.activate(a, {A1: 10_000.0}, now=1_000.0) is None
    assert s.retire(-0.031, now=2_000.0, cooldown_s=86_400.0) is None
    doc = s.current()
    rot = doc.rotation
    assert rot.retired and rot.retired_pl == -0.031 and rot.eligible_at == 88_400.0
    assert doc.resting(A1) and doc.resting(A2), "a stop rests the whole wheel"
    assert s.retire(-0.05, now=2_001.0, cooldown_s=86_400.0) == "already retired"
    # Activation -- always the person's click -- is what clears a stop; the same bin
    # re-activating is a deliberate resume, with fresh anchors.
    assert s.activate(a, {A1: 9_600.0}, now=3_000.0) is None
    doc = s.current()
    assert not doc.rotation.retired and doc.rotation.eligible_at is None
    assert doc.rotation.start_equity == ((A1, 9_600.0),)
    assert not doc.resting(A1) and doc.resting(A2)


def test_nothing_live_means_nothing_to_retire() -> None:
    assert store().retire(-0.5, now=1.0, cooldown_s=0.0) == "no bin is live"


def test_breaker_knobs_hold_their_bounds_and_survive_the_period_knob() -> None:
    s = store()
    assert s.set_breakers(60.0, 1, True) is not None
    assert s.set_breakers(3.0, 99, True) is not None
    assert s.set_breakers(5.0, 2, True) is None
    assert s.set_period(10) is None, "the knobs share a row; one save must not wipe the other"
    doc = s.current()
    assert (doc.stop_pct, doc.cooldown_days, doc.period_days) == (5.0, 2, 10)
    assert s.set_breakers(0.0, 0, True) is None  # off is a setting, not an error
    assert s.current().stop_pct == 0.0


def test_dormancy_is_on_by_default_and_the_knob_sticks() -> None:
    s = store()
    assert s.current().dormancy, "a bare store reads as dormancy on -- the point of phase 5"
    assert s.set_breakers(3.0, 1, False) is None
    assert not s.current().dormancy
    assert s.set_period(10) is None, "the knobs share a row; one save must not wipe the other"
    assert not s.current().dormancy
    assert s.set_breakers(3.0, 1, True) is None
    assert s.current().dormancy


def test_auto_handover_is_off_by_default_and_the_knob_sticks() -> None:
    s = store()
    assert not s.current().auto_handover, "the handover starts as a person's click"
    assert s.set_auto_handover(True) is None
    assert s.current().auto_handover
    assert s.set_period(10) is None, "the knobs share a row; one save must not wipe the other"
    assert s.current().auto_handover
    assert s.set_breakers(3.0, 1, True) is None
    assert s.current().auto_handover
    assert s.set_auto_handover(False) is None
    assert not s.current().auto_handover


def test_a_wake_in_flight_rests_the_whole_wheel() -> None:
    s = store()
    a, _ = s.create("A")
    b, _ = s.create("B")
    assert a is not None and b is not None
    s.assign(A1, a)
    s.assign(A2, b)
    assert s.activate(a, {A1: 10_000.0}, now=1_000.0) is None
    assert not s.current().resting(A1), "the live bin trades before the wake"
    assert s.begin_wake(b, deadline=1_120.0) is None
    doc = s.current()
    assert doc.rotation.waking == b and doc.rotation.wake_deadline == 1_120.0
    assert doc.resting(A1), "the outgoing bin rests the moment the handover is in flight"
    assert doc.resting(A2), "the waking bin rests too until the flip takes its anchors"
    assert not doc.resting(A3), "an unbinned account never rests"
    assert s.activate(b, {A2: 5_000.0}, now=1_050.0) is None
    rot = s.current().rotation
    assert rot.waking is None and rot.wake_deadline is None, "the flip completes the wake"
    assert rot.active == b


def test_begin_wake_refuses_what_activate_would() -> None:
    s = store()
    a, _ = s.create("A")
    assert a is not None
    assert s.begin_wake("gone", deadline=1.0) == "that bin is gone"
    assert s.activate(a, {}, now=1.0) is None
    assert s.begin_wake(a, deadline=2.0) == "A is already live"
    assert s.retire(-0.05, now=3.0, cooldown_s=10.0) is None
    assert s.begin_wake(a, deadline=4.0) is None, "resuming a stopped bin wakes it first"


def test_holds_survive_a_retire_and_clear_on_activation() -> None:
    s = store()
    a, _ = s.create("A")
    b, _ = s.create("B")
    assert a is not None and b is not None
    assert s.hold("gone") == "that bin is gone"
    assert s.hold(b) is None
    assert s.hold(b) is None, "holding a held bin is a no-op, not an error"
    assert s.current().rotation.holds == (b,)
    assert s.activate(a, {}, now=1.0) is None
    assert s.current().rotation.holds == (), "the handover is when a held bin goes back to sleep"
    assert s.hold(b) is None
    assert s.retire(-0.05, now=2.0, cooldown_s=10.0) is None
    assert s.current().rotation.holds == (b,), "the breaker must not swallow a hold"


def test_late_anchor_joins_the_live_bin_once() -> None:
    s = store()
    a, _ = s.create("A")
    assert a is not None
    s.assign(A1, a)
    s.assign(A2, a)
    assert s.activate(a, {A1: 10_000.0}, now=1.0) is None
    assert s.add_anchor(A3, 7_000.0) == "not a member of the live bin"
    assert s.add_anchor(A1, 9_999.0) == "already anchored"
    assert s.add_anchor(A2, 5_000.0) is None
    assert s.current().rotation.start_equity == ((A1, 10_000.0), (A2, 5_000.0))
    assert s.add_anchor(A2, 5_001.0) == "already anchored"


def test_a_vanished_waking_bin_reads_as_no_wake() -> None:
    s = store()
    a, _ = s.create("A")
    b, _ = s.create("B")
    assert a is not None and b is not None
    s.assign(A1, a)
    assert s.activate(a, {}, now=1.0) is None
    assert s.begin_wake(b, deadline=2.0) is None
    assert s.delete(b) is None, "only the live bin refuses deletion"
    doc = s.current()
    assert doc.rotation.waking is None, "a wake whose bin vanished must not rest the wheel forever"
    assert not doc.resting(A1)


def test_two_windows_fold_into_each_other() -> None:
    a, b = store(), store()
    bid, _ = a.create("Shared")
    assert bid is not None
    assert bid in b.current().bins  # b re-reads on the store's stamp
    assert b.assign(A1, bid) is None
    assert a.current().bins[bid].members == (A1,)


def test_the_pool_flag_is_idempotent_and_shared() -> None:
    s = store()
    assert s.current().pool == frozenset()
    assert s.set_pool(A1, True) is None
    assert s.set_pool(A1, True) is None, "already in: nothing to write"
    assert s.set_pool(A2, True) is None
    assert s.current().pool == {A1, A2}
    assert s.set_pool(A1, False) is None
    assert s.set_pool(A1, False) is None
    assert s.current().pool == {A2}
    assert s.set_pool("  ", True) is not None
    other = BinStore()  # a second window reads the same flag
    assert other.current().pool == {A2}


def test_the_pool_survives_unrelated_writes() -> None:
    s = store()
    assert s.set_pool(A1, True) is None
    assert s.set_period(5) is None
    assert s.set_breakers(2.0, 1, True) is None
    a, _ = s.create("Bin A")
    assert a is not None
    doc = s.current()
    assert doc.pool == {A1}, "the flag rides its own row; nothing else touches it"
    # Binning the flagged account does not clear the flag: it matters again the
    # moment the account is unbinned.
    assert s.assign(A1, a) is None
    assert s.current().pool == {A1}


def test_a_pending_join_lands_once_and_validates() -> None:
    s = store()
    a, _ = s.create("Bin A")
    assert a is not None
    assert s.propose_join(A1, a, 100.0) == "not flagged for the rotation"
    assert s.set_pool(A1, True) is None
    assert s.propose_join(A1, "gone", 100.0) == "that bin is gone"
    assert s.propose_join(A1, a, 100.0) is None
    assert s.propose_join(A1, a, 999.0) is None, "same target: the grace clock stands"
    assert s.current().joins == ((A1, a, 100.0),)
    assert s.complete_join(A1) is None
    doc = s.current()
    assert doc.bins[a].members == (A1,)
    assert doc.joins == ()
    assert doc.pool == {A1}, "the flag survives the landing; it matters again if unbinned"
    assert s.complete_join(A1) == "no pending join"
    assert s.propose_join(A1, a, 5.0) == "already in a bin"


def test_a_new_target_rearms_the_join() -> None:
    s = store()
    a, _ = s.create("Bin A")
    b, _ = s.create("Bin B")
    assert a is not None and b is not None
    assert s.set_pool(A1, True) is None
    assert s.propose_join(A1, a, 100.0) is None
    assert s.propose_join(A1, b, 200.0) is None
    assert s.current().joins == ((A1, b, 200.0),)


def test_the_veto_is_the_flag_withdrawal() -> None:
    s = store()
    a, _ = s.create("Bin A")
    assert a is not None
    assert s.set_pool(A1, True) is None
    assert s.propose_join(A1, a, 100.0) is None
    assert s.drop_join(A1) is None
    assert s.current().joins == ()
    assert s.current().pool == {A1}, "drop alone keeps the flag; the api unticks it too"
    assert s.propose_join(A1, a, 100.0) is None
    assert s.set_pool(A1, False) is None
    doc = s.current()
    assert doc.joins == ()
    assert doc.pool == frozenset()


def test_a_join_outrun_by_the_world_reads_as_gone() -> None:
    s = store()
    a, _ = s.create("Bin A")
    b, _ = s.create("Bin B")
    assert a is not None and b is not None
    assert s.set_pool(A1, True) is None
    assert s.set_pool(A2, True) is None
    assert s.propose_join(A1, a, 100.0) is None
    assert s.propose_join(A2, b, 100.0) is None
    # A1 got binned by hand meanwhile: its join reads as gone, never a double add.
    assert s.assign(A1, b) is None
    assert [j[0] for j in s.current().joins] == [A2]
    assert s.complete_join(A1) == "no pending join"
    # Unbinning A1 later resurrects nothing: hand-binning killed its old join for good.
    assert s.assign(A1, None) is None
    assert [j[0] for j in s.current().joins] == [A2]
    # The bin vanishing takes A2's join with it.
    assert s.delete(b) is None
    assert s.current().joins == ()
