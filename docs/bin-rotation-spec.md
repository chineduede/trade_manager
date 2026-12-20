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
- A **period** is one bin's active stretch (default: 1 week; 10 days also fine). It is
  counted in **local calendar days**, not 24-hour blocks: day 1 is the activation day
  itself, each next day begins at local midnight, so a 7-day bin activated Tuesday
  morning is due from the first moment of the next Tuesday — never "at the minute of
  last week's click" (decided 2026-12-15).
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
| Initial balance / size | value tilt (alloc_mult), risk %, fragility | guards store |
| **Fee paid** | true sunk value | **NEW field** on prop container |
| Progress to target (equity vs target) | value | equity readout + rules |
| Distance to breach (daily/max DD headroom, trailing vs static) | fragility, bin posture | guards store + equity |
| **Days idle** (last fill timestamp) | rotation ordering + countdown backstop | **NEW: persist last-fill per account** (shared.db) |
| **Phase** (1–3, funded) | value multiplier + conservative posture | **entered at designation / Details…** — never inferred from chain length or live/demo (min-days/deadline fields were dropped: nothing consumed them) |
| Open positions? | pins account to current bin | live copier state |

Derived:

```
value(a)   = fee_paid × stage_mult × alloc_mult
             stage_mult: phase1 = 1, phase2 = 2.5, phase3 = 4, funded = 6
             alloc_mult: sqrt(initial_balance / 50k) — size tilts value without
                         drowning the fee; 1 when no initial balance is entered
urgency(a) = days_idle(a)   — used ONLY for rotation ordering, never for bin assignment
```

(The `(1 + progress)` term of the original design was dropped in the build — nothing fed
it reliably; the allocation multiplier replaced it 2026-11-30 so a $200k account counts
twice a $50k one, not the same.)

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

`days_idle` counts from the last recorded fill — or, for an account that has **never
filled**, from when the copier first watched it (`first` in the guard state's
`last_fill` row, stamped once at the first history fold). The firm's inactivity timer
starts at purchase, so a just-bought account is idle from arrival, not unknowable:
badges say "no fill yet · Nd", the ordering weighs it, and the startup warning includes
it (decided 2026-12-15).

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
5. **Dormancy**: a resting bin's terminals are not running (§11). Stacked on phase 4.
6. **Setup from nothing**: `binner.bootstrap()` + the Rotation page's Set up bins… —
   bins laid out from a clean slate, inert until activation.
7. **Self-maintaining membership**: the "joins the rotation" flag + pending joins with
   a veto window (§12). Stacked on phase 6 and the Account tab.
8. **Shared terminals**: rotation-driven account switch at the flat boundary (§13).
   Stacked on phase 5's two-phase wake.

Each phase on its own branch off master, release notes line before merge, PR-only master,
ask before merging (standing rules).

## 10. Open questions for the user

- Default period: 1 week or 10 days?
- Default per-bin stop: −3%? Aggregate of what — sum of account P/L %, or master-side?
- target_bin_size for deriving K (suggest 3–4).
- Do funded accounts join the rotation or live outside it entirely?
- Where is fee_paid entered — prop container form?
- Track min-trading-days per firm in-app, or leave manual?

## 11. Dormancy — a resting bin's terminals are not running (phase 5)

### Problem

Rotation gates copies, never the terminal lifecycle: every assigned slave stays spawned
and connected. With 15 accounts in 4 bins, ~11 MT5 terminals sit open holding a session
each — a few hundred MB and nonzero CPU apiece — purely to manage books that are, by the
rotation's own construction, flat. The information needed to close them already exists:
the engine knows who is off shift (`resting()`) and whether their book is flat.

### The rule

An account is **dormant** when all of these hold:

- its slave is resting (`BinsDoc.resting()` true: binned, a bin is live, and the live bin
  is not its own — or the wheel is retired), and
- the engine believes it flat: no believed copies or copy orders in the ledger, and its
  last snapshot (when there is one) showed no open positions and no pending orders, and
- no **awake hold** is set on its bin (see Waking below).

A dormant account's worker is not wanted: `Engine.sync()` — already the single
reconciler of which workers exist — stops it with `close_terminal=True` and does not
respawn it. Terminal closing honors the existing `close_terminals` setting (never /
only-ours / all), the same words a stop has always used. Note the interplay: with
`close_terminals = NEVER`, dormancy frees only the worker process; the terminal itself —
the expensive part — stays open. The Rotation page says so when the toggle is on while
closing is off.

Scope: slaves only, never the master or the feed. cTrader workers follow the same rule
for symmetry (one rule, not two), though they cost little. Unbinned slaves are untouched,
as everywhere in the rotation.

What a dormant terminal keeps: role, assignment, settings, enabled, and its **ownership
claims** — like a disabled terminal, it is still this profile's setup, and
`_reconcile_ownership` already keeps claims for every role-holding, unhidden terminal
whether or not a worker runs. This is the line between dormancy and hiding: hiding is the
user's gesture and frees the claim; dormancy is the engine's housekeeping and frees only
the process.

Why flatness is safe to trust: resting is exactly the state in which no new copies
arrive, so a resting account that has gone flat stays flat — flatness is monotonic over
the rest. The one exception is a trade placed by hand in the terminal itself, which is
the same residual a hidden terminal has today: the user's own, and waking re-reads the
truth before anything relies on it.

Across an app restart: a resting member with an empty believed book starts dormant (no
snapshot exists yet to consult; the ledger plus monotonicity carry the answer). Startup
therefore spawns only the active bin and the unbinned slaves — the startup win comes
free.

### Waking

**Activation wakes.** `bins_activate` on a bin with dormant members becomes two-phase:

1. the rotation row marks the bin **waking**; `sync()` wants its workers again and spawns
   them;
2. as members connect, fresh snapshots arrive; when every member is connected — or a
   per-member timeout (~90 s) has passed — equity anchors are taken from the fresh reads
   and the bin flips active.

A member that fails to connect or log in is named out loud and the activation completes
without it after the timeout; the spawn keeps retrying on the refused-claims cadence, and
a member that connects late is **anchored on first sight** (one store write), so the
breaker's aggregate stays honest instead of silently excluding it. Resuming a retired bin
is the same flow — its members went dormant after the flatten.

The flat check at handover reads the *outgoing* bin, which is awake by definition —
unchanged.

**Manual wake.** A Wake link on a resting bin's card spawns its workers without
activating anything — for checking logins mid-rest, or eyeballing an account — and sets
an **awake hold** on the bin: it stays up until the next handover completes (any
activation clears every hold), then dorms again. Same hold for any explicit user action
that needs the worker of a dormant terminal (app login flow, restart/reconnect): the
action spawns on demand and holds, so the engine never closes a terminal out from under
a person using it. The hold also answers the lockout risk — a login gone bad is
discoverable any day of the rest, not only at shift start. Automatic pre-wake (spawn the
next-up bin N hours before the period is due) is deliberately left out of phase 5: the
manual Wake plus the weekly activation click covers it; revisit if it nags.

### What it touches, and what it cannot

- **Breaker**: unaffected — the live bin is always awake; a retired wheel's members dorm
  only after their copies are flattened and the books read flat.
- **Idle clocks / day-25**: unaffected — last-fill is persisted in shared.db and does not
  care whether a terminal runs.
- **Guards / news guard**: a dormant account holds no copies, so there is nothing to act
  on; guard state persists in the shared store as it already does.
- **Recompute / facts**: a dormant member's equity reads as its last-seen value, labeled
  "as of its last connection" on the page; the binner already prices absence (unknown
  equity → fragility 0), so proposals stay sound.
- **Flat checks on dormant members** answer from the record (dormant *implies* seen
  flat), never by waking a fleet to re-ask.
- **Profiles / multi-window**: the bins doc is shared; each profile's engine dorms only
  its own terminals, all from the same shared answer — convergent, like every shared
  store.

### The knob

One toggle in the shared bins config row, beside period and the breaker knobs: **"a
resting bin's terminals are closed"**, default ON — it is the point of the feature, and
the feature is unreleased so there is no behavior to preserve. OFF restores always-on
terminals exactly as built in phases 2–4.

### Build sketch

- `bins.py`: `waking` + `awake_hold` on the rotation row; activate's two-phase writes;
  the dormancy toggle in the config row; `resting()` untouched.
- `engine.py`: the dormancy predicate joins `sync()`'s wanted-set (reads bins doc +
  ledger + last snapshot); anchor-on-first-sight in the snapshot path; wake-then-anchor
  in the activation seam.
- `desktop/api.py` + pages: `bins_wake(bid)`; DORMANT pill (distinct from RESTING:
  resting = connected but gated, dormant = not running); last-seen readouts; the toggle.
- Tests: the predicate's truth table, two-phase activation incl. a member that never
  connects, late anchoring, hold set/cleared, restart-starts-dormant.

## 12. Self-maintaining membership — the flag, the join, the veto (phase B)

The 2026-11-29 decision said "rebin output is a proposal diff, never auto-applied."
The user superseded it for **membership** on 2026-11-30: an account *designated* as
joining the rotation (the Account tab's flag) should land in a bin by itself, with a
possibility of veto. Moves between bins stay proposal-only; what automates is joining.

### The model

- **The flag is the consent.** "Joins the rotation" lives in the shared bins store
  (`pool` row). Ticking it with bins standing computes a placement at once
  (`binner.place`: lightest feasible bin of the account's posture, firm anti-affinity
  with the one spelled relaxation) and records a **pending join** (`joins` row:
  key → bin, since).
- **The engine lands it** in its 2-second housekeeping tick, when (a) the veto window
  has passed (60 s grace) and (b) the account's book reads flat — the handover's own
  reading, ignorance is not flatness. A join with open copies waits for its flat
  moment. Joining the live bin is safe by the late-anchor seam (anchored on first
  sight); joining a resting bin simply rests it, and dormancy may then close the
  terminal — the existing housekeeping diff handles both.
- **The veto is withdrawal of the flag.** Dismiss (Account tab or the Rotation page's
  Joining card) drops the pending join *and unticks the flag* — one source of truth,
  nothing nags, re-ticking is fresh consent. No separate veto memory.
- **No feasible home is said, not forced**: a phase-2 account with no conservative bin
  waits with its reason in words, and joins by itself the moment a fitting bin exists
  (the pages re-propose for any flagged, unbinned account each poll).
- **Validity is structural**: the store's parse only surfaces joins whose bin stands,
  whose key is unbinned and whose flag is up — a join overtaken by the world reads as
  gone, and `complete_join` re-validates inside the write, multi-window safe.
- **Activation stays a person's click by default.** Membership automates; trading
  automates only by explicit opt-in: the Period dialog's *auto handover* tick (off by
  default, 2026-12-08) lets the engine make exactly the move the page advises when the
  period is up — activate the most idle resting bin, at the outgoing bin's next flat
  moment, waking closed terminals first, through the click's own gates. A *stopped*
  wheel is never resumed by itself either way: the breaker's cooldown-and-confirm
  remains a person's deliberate act, because the loss happened to the trader, not the
  bin.

### What it deliberately does not do

- No auto-removal: unflagging a binned account is not a thing the UI offers — leaving
  a bin is the Rotation page's explicit Unbin, under the orphaning rule as ever.
- No auto-rebalancing: drift between bins remains Recompute's proposal diff.
- No time-based application: "next flat moment" is the only trigger; nothing closes a
  position to make a join land.

## 13. Shared terminals — rotation-driven account switch (designed 2026-12-20, not built)

### Problem

A prop firm hands out several accounts that all log into the **same terminal install**
(3–4 saved accounts, one install per firm). Firm anti-affinity (§4) puts those accounts
in *different* bins — which is exactly backwards for the rotation as built: membership is
resolved through the account a terminal is **currently logged into** (`_account_of`:
latest snapshot, else last-known login). The install trades whichever account happened to
be logged in when its bin was last live; every other member of an incoming bin that lives
on that install has no terminal of its own, so activation completes without it ("live
without X — not connected by the wake deadline") and the account silently misses its
period. Today the only fix is a manual account switch at every handover — which auto
handover does not wait for.

### The rule

At handover, before anchors are taken, every terminal that **can reach** a member of the
incoming bin but **holds a different account** is logged into that member — the
`account_switch.log_in` flow: no password ever handled (MT5 uses the one saved in the
terminal), result verified against what the terminal reports afterwards. The bin counts
an account as live only when that verification passed.

"Can reach" is resolved account → terminal, in order:

1. the terminal currently (or last-known) logged into it — today's resolution, unchanged;
   if that terminal exists, **no switch happens**, so single-account installs behave
   exactly as before;
2. else a slave terminal whose on-disk account list (`known_accounts`:
   `bases/<server>/trades/<login>`) names it, preferring the one that held it most
   recently. Portable installs (no MetaQuotes data folder) resolve only by rule 1.

New hard constraint in the binner, same shape as firm anti-affinity: **two accounts that
resolve to the same terminal never share a bin** — one install trades one account at a
time. Mostly implied by firm anti-affinity already; enforced in its own right so a
same-firm-two-installs or cross-firm-one-install setup cannot produce an unsatisfiable
bin. The proposal diff names the conflict when it binds.

### Why switching under a role is safe *here* (and only here)

`account_switch.py`'s standing rule — "only an unassigned terminal is switched" — exists
because copies are filed by terminal, and switching under live copies would leave records
of tickets that are not on the new account. The rotation path is the one place the hazard
is structurally absent:

- the switch happens only at the **flat boundary**: the outgoing bin's books are flat and
  closed copies are already deleted from the `copies` table, so no live row can
  mis-attribute;
- resting accounts decline new trades, so nothing new lands between the flat check and
  the switch (the same monotonicity dormancy trusts, §11).

What does persist across a switch is display-only: `history.steps` is keyed by
`terminal_id`, so one install's timeline would interleave two accounts' trades. Fix in
the same change: stamp each step with the account key (`login@server`) at write time,
and let the History page filter by it. Losing nothing: the file is display-only by
charter.

### Mechanics — a third step in the two-phase wake

Activation (§11 Waking) grows a switch step between spawn and anchor. For each incoming
member whose resolved terminal holds a different account:

1. `sync()` stops that terminal's worker if one runs (it may be awake as the *outgoing*
   bin's member — same install, different account);
2. the login process runs (`log_in`: starts the terminal if needed, saved-password login,
   read-back verification); on success `last_login`/`last_server` update, so
   `_account_of` and dormancy immediately see the terminal as the new member's;
3. `sync()` wants the worker again; the fresh snapshot confirms the account and the
   member is **anchored on first sight** — the late-anchor seam already built.

Manual activation and auto handover share the path (the click's own gates, as ever).
The wake grace (`WAKE_GRACE_S`) covers spawn + login + reconnect per member.

### Failure: activate and flag (user decision 2026-12-20)

A login that fails or misses the grace deadline does **not** hold the wheel: the bin
flips live without that account — exactly today's "not connected by the wake deadline"
degradation — and the Rotation page flags it loudly with the login flow's own words
(usually "is its password saved in the terminal? Log in once from MT5 with 'Save
password' ticked"). The retry is a person's: fix the password / reachability, then Wake
→ login (the §11 awake-hold flow); the late-anchor seam picks the account up the moment
it connects, so a mid-period rescue still joins the breaker's aggregate honestly.
Holding the whole rotation was considered and rejected: it protects one account's
inactivity clock by stalling every other member's.

### What it touches, and what it cannot

- **Dormancy**: unchanged in principle — a terminal is dormant by the account it holds.
  After the switch it holds the live member, so it is awake; the resting accounts it
  also hosts have no process *by construction* (one install, one account at a time).
- **Idle-history peeks** (§ idle clocks): a peek reads the account currently logged in.
  The other accounts saved on the install cannot be peeked without switching — out of
  scope; their last-fill stamps persist from their own live periods, which the rotation
  itself keeps fresh while it turns. The §8 backstop covers a stopped wheel as ever.
- **Guards / prop facts / anchors / bins**: all keyed by account key already — they
  follow the account through the switch with no change.
- **Ownership**: the install is owned by the profile (ownership model, 2026-11-26);
  switching between accounts saved on it changes no claim. The one-account-one-terminal
  rule is preserved: rule 1 wins resolution, so an account with a live terminal
  elsewhere is never pulled onto a second install.
- **cTrader**: out of scope — cTrader slaves authenticate per account token, not per
  terminal install; nothing to switch.
- **No knob**: switching happens only when an incoming member resolves to a terminal
  holding a different account. Installs with one account each never hit the path.

### Build sketch

- `account_switch.py`: carve the "unassigned only" guard so the engine's rotation path
  may switch an assigned slave at its flat moment (API-level rule stays for the UI).
- `engine.py`: account→terminal resolution (`known_accounts` fallback); the switch step
  in `_finish_wake` / `_auto_handover` between spawn and anchor; flag plumbing for the
  failed-login advisory.
- `binner.py`: shared-terminal anti-affinity as a hard constraint + proposal-diff wording.
- `history.py`: account column on `steps`, stamped at write; History page filter.
- `bins.py` / `desktop/api.py` / Rotation page: per-member switch state while waking
  ("logging into 52981…"), the activate-and-flag advisory card.
- Tests: resolution order incl. portable installs and conflicts, switch-at-wake happy
  path, login failure → live-without + flag, history stamping, dormancy after switch.
