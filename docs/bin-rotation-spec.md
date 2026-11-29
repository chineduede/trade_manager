# Bin rotation — spec

Status: **designed, not built** (conversation 2026-11-29). Read top to bottom; §9 is the build order.

## 1. Problem

The user runs ~10 prop-firm challenge accounts (2-phase evals), fleet may grow considerably.
Two pressures:

- **30-day inactivity rule** per account (a trade resets the clock; exact definition varies by firm).
- **Blast radius**: trading all accounts simultaneously via the copier means one bad week fails the whole fleet at once.

Solution: split slave accounts into **bins** (cohorts) and rotate which bin is enabled.
A short enough rotation cycle keeps every inactivity clock reset naturally — **no heartbeat
trades needed while the wheel turns**. All firms involved allow copy trading between your
own accounts (user confirmed).

## 2. Core model

- **One profile, all slaves assigned, one master.** Rotation = enable this bin's slaves,
  disable the rest. Explicitly **not** profile-per-bin: the master/feed terminal install is
  owned by one profile (ownership model), so cohort-profiles would need duplicate master
  installs or weekly Take-ownership rituals.
- A **bin** is a set of slave accounts traded as one unit with one risk posture.
- A **period** is one bin's active stretch (default: 1 week; 10 days also fine).
- Handover happens at a **flat boundary**: first moment after day N when the active bin has
  no open copies. Disabling a slave orphans its open copies (standing orphaning rule), so
  never rotate over an open book.

### The sizing constraint

```
idle_gap = (K − 1) × period  ≤ ~21 days     (safety margin under the 30-day rule)
weekly period  → K ≤ 4 bins
10-day period  → K ≤ 3 bins
```

**Growth adds members, not bins.** K = min(4, ceil(n / target_bin_size)); bin size is
derived, never configured directly. 30 accounts = 4 bins of 7–8, not 8 bins.
(Back pocket for 25+ accounts: an overflow "cold storage" bin outside the rotation that
lives on heartbeat trades.)

## 3. Per-account data the binner needs

| Field | Use | Source |
|---|---|---|
| Stage (phase1/phase2/funded) | posture separation | prop-account chain store |
| Firm | anti-affinity | prop container |
| Initial balance / size | value proxy | prop chain |
| **Fee paid** | true sunk value | **NEW field** on prop container |
| Progress to target (equity vs target) | value | equity readout + rules |
| Distance to breach (daily/max DD headroom, trailing vs static) | fragility, bin posture | guards store + equity |
| **Days idle** (last fill timestamp) | rotation ordering + countdown backstop | **NEW: persist last-fill per account** (shared.db) |
| Min trading days remaining / deadline | cycle scheduling checks | per-firm, manual field |
| Open positions? | pins account to current bin | live copier state |

Derived:

```
value(a)   = fee_paid × stage_mult × (1 + progress)
             stage_mult: phase1 = 1, phase2 = 2.5, funded = 6
urgency(a) = days_idle(a)   — used ONLY for rotation ordering, never for bin assignment
```

## 4. Binning algorithm — greedy, seeded, sticky

Chosen over brute force because the fleet can grow (user decision 2026-11-29).

**Hard constraints** (never violated):
- Bin sizes within ceil(n/K) ± 1.
- Posture separation: phase-2/funded accounts all in the designated conservative bin;
  no bin mixes postures.
- Firm anti-affinity: two accounts at the same firm never share a bin.
- An account with open positions stays in its current bin.

**Soft objectives** (weighted, lower = better):

```
score = w1·value_imbalance       (stdev of bin value totals across phase-1 bins)
      + w2·risk_spread           (within-bin spread of daily-DD limits — a bin shares a posture)
      + w3·fragility_clustering  (penalty when low-headroom accounts pile into one bin)
      + w4·churn                 (accounts moved vs current assignment — STICKINESS)
```

**Greedy procedure, seeded with the current assignment:**
1. Keep every account in its current bin unless a hard constraint is violated
   (firm collision, posture change, size bound) or a move improves the score past a threshold.
2. Unplaced/new accounts: sort by value descending, place each into the feasible bin with
   the lowest running value total (LPT multiway partitioning), tie-break toward the bin whose
   risk profile is closest.
3. Output is a **proposal shown as a diff** ("Maven-1 → bin B; promoted: FTMO-2 → bin C"),
   never auto-applied.

A from-scratch greedy every boundary would reshuffle the fleet for marginal gains; stability
is a feature — the algorithm must earn each move.

## 5. Rotation ordering — separate second step

```
sort bins by max(days_idle of members), descending   → most-idle bin trades next
assert for every account: days_idle + (queue_wait × period) < 25, else flag loudly
```

A hot inactivity clock is fixed by **reordering the rotation**, never by rebinning.

## 6. Rebinning triggers

Rule: **computed any time, applied only at a flat boundary.** Events queue a proposal.

| Trigger | Action |
|---|---|
| Rotation boundary | always re-run greedy (promotions, removals, rebalancing land here) |
| Account passes a phase | queue promotion to conservative bin; meanwhile it finishes the period in its current bin (flag it so the user can stop it early by hand) |
| Account breached/failed | drops out immediately (nothing to trade); membership cleanup at next boundary |
| New account purchased | queue greedy insertion (single placement, no reshuffle) |
| Fleet crosses a bin-size threshold | full greedy re-run, applied at boundary |
| **Bin empties mid-period** | the ONE immediate structural change: collapse it out of the rotation order so idle gaps shrink (no dead week in the cycle) |

## 7. Circuit breakers (the −3% scenario)

Two separate decisions, treated differently:

**1. Retire the active bin early — automatic recommendation.**
Per-bin period stop (default −3% aggregate, configurable; also consider per-account
headroom thresholds). Trips → flatten, disable, bin is done for the cycle. Early retirement
is free: idle clocks start earlier and most-idle-first ordering absorbs it.

**2. Activate the next bin — gated, never automatic.**
The loss happened to the *trader*, not the bin; instant switching hands the same losing
streak a fresh set of accounts.

```
on bin_stop_triggered(A):
    retire A (flatten, disable)                       ← automatic
    next_bin_eligible_at = now + cooldown             ← default 1 trading day, configurable
    activating earlier → explicit confirm:
        "Bin A stopped at −3.1% today. Trading bin B now exposes
         3 fresh accounts to the same week. Continue?"
```

Also: after a losing period at a normal boundary, same principle — pause the wheel rather
than auto-rolling; every account has ~2 weeks of slack. The loss feeds the fragility inputs:
next time that bin is up, it trades at reduced posture, and a near-breach account either
gets extra care or is consciously written off as a lottery ticket.

## 8. Inactivity backstop (independent of rotation)

Rotation keeps clocks reset only while it turns. The moment it pauses (holiday, bad regime,
circuit-breaker stop), the countdown is the safety net:

- Persist last-fill timestamp per account (same NEW field as §3).
- "Days idle" badge on account cards / Prop accounts page: amber at ~21 (configurable),
  red near 30.
- Startup toast: "2 accounts idle 24+ days: …".
- **No auto-placed heartbeat trades, ever.** Optional later: one-click heartbeat that opens
  the direct-trading ticket pre-filled at minimum size on that account.

Per-firm verification the user should do once (not app logic): what counts as activity
(opened vs closed trade; unfilled pendings often do NOT count), and whether the rule applies
in challenge phase at all.

## 9. Build order

1. **Data + backstop**: fee_paid field on prop containers; last-fill timestamp per account
   in shared.db; days-idle badge + startup toast. Small, independently shippable.
2. **Bins + manual rotation**: bin assignment store (shared.db, machine-wide like guards);
   bin grouping in UI; one-click "Activate bin" = enable members / disable rest, with
   flat-book check and orphan warning.
3. **Greedy rebinner**: §4 scoring + seeded greedy; proposal-diff UI at boundaries;
   rotation ordering + the day-25 assertion (§5); trigger wiring (§6).
4. **Circuit breakers**: per-bin period stop, retire flow, cooldown gate + confirm (§7).

Each phase on its own branch off master, release notes line before merge, PR-only master,
ask before merging (standing rules).

## 10. Open questions for the user

- Default period: 1 week or 10 days?
- Default per-bin stop: −3%? Aggregate of what — sum of account P/L %, or master-side?
- target_bin_size for deriving K (suggest 3–4).
- Do funded accounts join the rotation or live outside it entirely?
- Where is fee_paid entered — prop container form?
- Track min-trading-days per firm in-app, or leave manual?
