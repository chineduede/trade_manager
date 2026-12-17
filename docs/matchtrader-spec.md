# Match-Trader slave — a third follower platform

*Drafted 2026-12-17 from the Trader API documentation. Status: SPEC, not built; decisions
marked **open** need the user's word before that part starts. User decisions already taken:
slave-only (like cTrader), spec before code, hands-on waits for a Match-Trader demo account
the user will open (real demo only — never a prop-firm eval).*

## Why, and why now

Prop firms increasingly hand out Match-Trader accounts. The copier follows on MT5 and on
cTrader; a Match-Trader account today has to be traded by hand. Match-Trade shipped a
first-party **Trader API** (docs updated 2026-11-06) that is shaped almost exactly like what
our slave contract needs: token-scoped to one trading account, REST, opens with SL/TP
attached, partial close, PATCH for stops, LIMIT/STOP pendings, typed errors, idempotency
keys. The account holder generates the token themselves in the platform's **API Access**
view — no password ever touches us, which is better than the cTrader login we already ship.

**Slave-only, by the API's own shape:** there is no quote streaming and the read endpoints
are hard rate-limited, so a Match-Trader account can follow trades but can never lead or
feed prices — the same verdict the cTrader slave got, for stronger reasons.

## The API, as verified so far

Base `https://trader-api.match-trader.com/v1`, one host for every broker; the broker must
have Trader API **enabled** for the account. `Authorization: Bearer <JWT>`; the token is
shown once at creation, lives up to 1 year (fixed TTLs or custom), no refresh — a new one
is generated when it dies; 401 when revoked/expired, 403 when the token's per-resource
rights don't cover a call. The account itself carries an `accessRight` (FULL, CLOSE_ONLY,
TRADING_DISABLED, ACCESS_DISABLED) the worker must surface.

| Need | Endpoint | Notes |
|---|---|---|
| Account money | `GET /account-summary` (20/min) | balance, credit, equity, margin, freeFunds, marginLevel, profit |
| Book | `GET /positions` (20/min) | id, symbol, side, volume (lots), openPrice, **currentPrice**, slPrice/tpPrice (nullable), **commission**, swap, profit, netProfit, margin |
| Open at market | `POST /positions` (60/min) | symbol, side, volume in lots, **slPrice/tpPrice in the same request**; returns only positionId |
| Close / partial | `POST /positions/{id}/close` (60/min) | no body = full; `{"volume": lots}` = partial, remainder keeps its id |
| Move stops | `PATCH /positions/{id}` (60/min) | omitted field untouched, null removes — our zero-clears maps to null |
| Rest an order | `POST /pending-orders` (60/min) | LIMIT or STOP, activationPrice, volume, slPrice/tpPrice attach on activation; **no expiry field** |
| Edit / cancel order | `PATCH` / `DELETE /pending-orders/{id}` | bodies unverified (phase 0) |
| Symbol facts | `GET /symbols` (10/min) | pricePrecision, sizeOfOnePoint, contractSize, volumeMin/Max/Step, base/quoteCurrency, swaps, commissionMin, alias, sessionOpen |
| Quotes | `GET` quotes endpoint | REST only; path and rate limit **unverified** (phase 0) |

Errors are RFC 9457 problem+json with a stable `type` code to branch on
(`trading/not-enough-margin`, `trading/session-closed`, `position-not-found`, …).
`Idempotency-Key` (UUID) on the three sends replays the stored result for 5 minutes —
made for our retry path. Rate limits are two sliding 1-minute pools (global + per
endpoint) **shared across every token on the account**; 429 carries Retry-After.

Unverified, to be settled in phase 0 against a live demo token: the quotes endpoint and
its limit, pending edit/cancel bodies, whether `commission` on an open position is the
open leg or round-turn, ledgers' commission entries, and whether a logged-in web terminal
spends the same rate pools.

## Architecture: a sibling of `ctrader/`

```
src/mt5copier/matchtrader/
  client.py    -- requests + the rate budgeter: one class owns every call, counts the
                  sliding windows itself, honours Retry-After, never lets a read starve
                  a send (sends have their own pool anyway)
  convert.py   -- API payloads -> our shapes: SymbolFacts (point = sizeOfOnePoint,
                  digits = pricePrecision), Link, PendingOrder, Booked
  executor.py  -- OrderCommand -> REST calls; same op coverage as the cTrader executor
  worker.py    -- the worker-process loop: snapshot cache + command queue
```

Protocol untouched: the worker answers the same `Snapshot` and `OrderResult` the engine,
reconciler, guards and UI already speak. The engine learns one more terminal `kind`.

### The rate budget is the design center

The engine polls workers every 250 ms; Match-Trader allows a positions read every 3 s and
an account read every 3 s. So the worker answers every `poll()` **from cache** and
refreshes underneath on its own clock:

- positions + account-summary refreshed on an interleaved ~3.2 s cadence (buffer under
  the 20/min line, because the pools are shared with anything else the user runs);
- `refresh_soon()` (the nudge the cTrader worker already has) marks the cache dirty right
  after any send, so a fill/close shows at the next budgeted slot instead of a fixed wait;
- symbols fetched once per connection and on demand, cached hard (10/min is tiny);
- every answer carries the cache's age, and the UI card says "book as of Ns ago" past a
  threshold, so staleness is seen rather than suspected;
- 429 anywhere = back off by Retry-After, log once, never tight-loop.

Consequences stated plainly: a Match-Trader copy's book, equity and guard measurements are
up to ~3 s old. Money guards already act at buffers short of the limit, so the lag eats
buffer, not safety; the spec's demo checklist includes a daily-loss fire with that lag.

**Breakeven price checks need no quote stream:** `GET /positions` returns each position's
own `currentPrice`, which is exactly the copy's-own-broker price our BE machinery wants.
The separate quotes endpoint is only for symbol warm-up checks and the margin estimate.

### Sizing, costs, parity

All shared machinery, same as cTrader:

- `widen_for_slippage` + `lots_for_risk` with `commission_per_lot` reserved; value of a
  1.0 move per lot from contractSize, converted quote-currency -> account currency by a
  conversion chain built from `/symbols` + quotes (cTrader's `conversion()` pattern);
  refuse to size when the chain can't be priced — never guess.
- R:R override and the net-of-costs pad run in the executor exactly as cTrader's
  `_rr_override_target` / `_net_rr_target`, valued over the one-R move.
- Fill commission: the open answer carries only positionId, so the executor reads the
  position back (the next budgeted read, `refresh_soon`-nudged) and books its commission
  through the same `round_turn_per_lot` as both other platforms — the copy's own-fill
  breakeven then needs nothing new. Phase 0 settles whether that field needs doubling.
- Partials: REDUCE and BOOK through `{"volume": ...}` on close, with the shared
  quantize/min-volume/unsplittable logic.

### Pendings and expiry

No expiry field exists, so the copier owns the deadline itself: the engine already knows
the master's expiry in UTC and already sweeps; for a Match-Trader copy the sweep cancels
the resting order at the deadline (DELETE), logging it the way cTrader's "stays GTC" note
does today. Stop-limit masters don't copy (same as cTrader — we never place them).

### Token handling and UI

- The token is pasted once into a **Match-Trader login…** flow next to cTrader's in the
  DETECTED zone; stored DPAPI-encrypted like the cTrader credentials, in the shared store
  so every profile sees the account (ownership rules unchanged).
- The expiry date is asked for at paste time (the platform shows it when generating);
  the card warns ahead of it — a dead token otherwise looks like a broken connection.
  **Open:** warn how far ahead (recommend 7 days, and again at 1).
- The card reads like the cTrader one: account, balance/equity, access pill when the
  account is CLOSE_ONLY or worse, "book as of" staleness note.

### Reconcile and history

`GET /positions` + pending orders rebuild belief on reconnect, same contract as cTrader's
`_reconcile`. Closed-position history (each partial slice its own uid) and ledgers feed
trade history and the idle clock's 30-day read. Comment field on opens carries our copy
tag exactly as the other platforms do — **open:** verify the comment survives round-trip
(phase 0), else fall back to the mapping table alone, which reconcile already supports.

## Phases

0. **Probe** — a throwaway script against the user's demo token: verify the unverified
   list above, record real payloads into `docs/matchtrader-probe-notes.md`. No app code.
1. **Read-only slave** — client with the rate budgeter, worker with cached snapshot,
   login/token UI, card on the dashboard. Dry-run shows would-be copies. Gate + CDP smoke.
2. **Market orders** — OPEN with SL/TP, CLOSE, MODIFY_SLTP (null-clears mapping), fill
   commission read-back; demo-checked opens/closes/stop-moves.
3. **Pendings** — PLACE, MODIFY_ORDER, CANCEL, copier-side expiry sweep, pending fallback
   (flip limit<->stop then market) same as the standing setting.
4. **Partials + costs** — REDUCE/BOOK, breakeven with own fill + costs, TP pad, R:R
   override; the cTrader demo checklist re-run symbol for symbol.
5. **Fleet polish** — guards hands-on at 3 s lag, history/ledgers, idle clock, rotation
   membership, Help page line and release notes.

Each phase lands on this branch stack, gate-green, release notes written with the phase
that makes anything user-visible (phase 1 is the first).

## Out of scope

Master/feed role (no streaming), MT4-style EAs (none exist here anyway), the Broker API
and FIX (server-side products the account holder has no standing to use), and anything
that would trade an eval: hands-on is the user's demo account only.
