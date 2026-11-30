# Account facts redesign — props without containers

*Agreed 2026-11-30 from hands-on of the 0.2.0 Account tab. Status: BUILT on the
`account-facts` branch, 2026-11-30, after the UI-mockup artifact session; this document
stays as the design record. Hands-on pending.*

## The idea, in the user's words

Do away with prop containers completely. A simple structure: a way to show how accounts
are related. On the Account tab, instead of the Prop account card (and the Rotation card,
which is basically just filling space), one card with more editable info: a sliding
checkbox marks the account as a prop, and that reveals editable details — company name,
phase, challenge fee paid, and whatever else bins the accounts properly. The Prop
accounts page then changes into a read-only view — groupings by company or whatever
grouping makes sense — that links out to the appropriate pages.

## What replaces the container

**Per-account prop facts**, stored by raw account key (`login@server`) in shared.db,
machine-wide like every other shared store:

| field | type | who reads it |
|---|---|---|
| `is_prop` | bool (the sliding toggle) | everything below only means anything when on |
| `company` | free text, e.g. "FTMO", "Maven" | binner firm anti-affinity (replaces parsing the server name — entered beats guessed, same philosophy as the phase); the read-only page's grouping |
| `phase` | 1–3, 4 = funded (the flat 4-button seg from PR #16) | binner value multiplier + conservative posture |
| `fee_paid` | money | binner value |
| `continues` | optional account key: the login this one carries on from | the relatedness link: powers lineage display on the read-only page, presets phase (+1) and offers guard/settings copy at mark-time |

Prop designation stays **explicit, never inferred** — live/demo says nothing (demo
evaluations are props too). The toggle is the designation.

## Guard rules: inheritance becomes copy-once

The container's one real mechanical job was `rules_key`: stages shared one guard
identity (`prop:` + cid). That dies. **Every account owns its guard rules under its own
key, always.** Inheritance happens at mark-time: when an account is marked prop with a
`continues` predecessor (or via an explicit "copy from account…"), its guard rules,
initial balance and optionally slave settings are **copied once**, then diverge freely.

- This matches the existing Copy-from flow and the orphaning rule (copies of rules, like
  settings edits, never reach back).
- It removes the "reads the chain's rules" indirection users had to understand.
- Cost: editing a rule no longer updates a predecessor stage retroactively — but a
  predecessor stage is a dead login; nothing trades it. Acceptable by design.

## The Account tab: two cards, not three

- **Identity** card stays as 0.2.0 built it: key, name + Save, initial balance (one
  value, used everywhere).
- **Prop & rotation** card (merging today's Prop account + Rotation cards):
  - the sliding toggle *Prop account*;
  - when on, the editable facts inline — Company (text), Phase (flat seg), Fee paid,
    Continues (account picker, optional) — saved like the name field, no modal;
  - below, the rotation readout that lives in the Rotation card today: in-bin status,
    the *joins the rotation* flag, the joining/Dismiss state, link to the Rotation page.
  - Toggling prop **off keeps the stored facts** (greyed/hidden, binner ignores them);
    flipping a switch must not destroy data. An explicit "forget these details" can
    clear.

## The Prop accounts page: a read-only roll-up

No create/link/rename/details actions — a view, grouped by **company**:

- per company: its accounts with phase, fee, idle clock (the amber/red pills survive
  here), current bin, and lineage shown via `continues` (e.g. `928374 ← 51234, phase 1,
  closed`);
- maybe a company summary line: total value at risk (Σ fee × phase multiplier), count
  by phase;
- every row links to that account's page (terminal detail → Account tab). The page's
  startup idle toast and day-25 warnings stay.

## Binner input changes

Only one: `firm` = entered `company` (casefolded), falling back to the server-name
parse when blank. Phase/fee/initial-balance/daily-loss inputs are exactly PR #16's.

## What dies

- `prop_accounts.py` containers: create, link, unlink, rename, Details modal, chains.
- `rules_key` / `PROP_PREFIX` guard-identity seam (guards key by raw account key only).
- Account tab: "A prop account…", "Next stage of…", Details…/Unlink buttons.
- Prop page: all mutating flows.

## Migration (one-time fold, names-style)

For each existing container: its **current** stage becomes a prop account with
`company` = container name, `phase`/`fee_paid` carried over, `continues` = the previous
stage; earlier stages become prop accounts chained by `continues` with phase = their
chain position. Guard rules stored under `prop:cid` are copied to the current stage's
own key. Old rows left in place for older app versions, ignored thereafter (same
pattern as the account-policy fold).

## Open questions for the artifact session

1. Exact field layout of the merged card (the artifacts decide this).
2. Is `continues` in v1, or is company+phase enough to start? (Lean yes — it is one
   optional picker and it powers both lineage and inheritance.)
3. ~~Inside 0.2.0 or the next cycle?~~ **DECIDED 2026-11-30: it ends up as the 0.2.0
   release.** The redesign is built on the stack before 0.2.0 ships, so the container
   UI (the Prop account card's designate/Details/Unlink flows, the mutating Prop page)
   never reaches users; the release notes' prop/account-tab bullets get rewritten to
   describe the facts model. The entered-phase seg, binner multipliers and
   fee-at-designation from PR #16 carry over whole. The migration section still
   matters: containers shipped in 0.1.7, so existing chains in shared.db must fold.
4. What other facts earn a field later (profit target, max daily loss as entered facts
   vs. derived from guards)? Start with only what the binner reads.
