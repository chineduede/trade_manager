# Watchlist + per-symbol ticket memory — direct trading

*Drafted 2026-12-11 from a live miss. Status: SPEC, not built; decisions marked **open**
need the user's word before the build starts.*

## The problem, as it happened

Watching USDJPY and EURJPY in direct mode, charts and ticket on USDJPY, waiting for a
trigger. The trigger came on EURJPY instead. Switching the ticket meant: type the symbol,
wait for the feed's first quote (EURJPY wasn't being watched at all), wait for the slaves
to warm it, wait for bars, and re-type the stop and target from scratch. By then the price
had left the intended entry.

The cost is structural, not incidental: the engine watches exactly **one** symbol beyond
what the book holds (`Engine._watch_extra`, a single `str`), the minichart has one cache
slot, and `symbolChanged()` in `app.js` deliberately clears every typed level because the
old symbol's prices mean nothing on the new one. All correct for one symbol; all wrong for
stalking two.

## What ships

Two features, one goal — **switching the ticket to a stalked symbol costs nothing**:

1. **Watchlist** — a small set of symbols the feed quotes and the slaves keep warm the
   whole time, shown as live-priced chips; clicking one switches the ticket instantly.
2. **Per-symbol ticket memory** — the levels you typed for a symbol come back when you
   switch back to it, instead of a blank form.

Everything downstream is untouched: the book, reconcile, sizing, guards, workers. The
worker protocol already takes multi-symbol `WatchCommand`/`WarmCommand` tuples; this is
plumbing the plural through the engine, one API call, and the page.

## Part 1 — the watchlist

### UI

- A chip strip in the **chart panel**, directly under its head (`#watch-row`): one chip
  per watched symbol — the clean name plus its live bid in mono, a dash while the feed
  has no quote yet. The ticket's current symbol renders as the active chip.
  **Open:** placement — chart strip (recommended: it reads as "what I'm stalking" next to
  the chart that shows it) vs. a row under the ticket's Symbol field.
- A **star toggle** beside the symbol field (`#f-symbol`) adds/removes the ticket's
  current symbol. Chips grow an `×` on hover to remove. No separate add-dialog: to watch
  a symbol, put it on the ticket (the search dropdown already exists) and star it.
- **Click a chip** → exactly what typing that symbol would do (same `input` pipeline:
  watch, poll, rates, title), except the fields restore from memory (part 2) instead of
  clearing. No new code path for the switch itself.
- **Cap: 8 symbols.** Each watched symbol rides on every feed snapshot (~20/s) and is
  warmed into every slave's Market Watch; 8 is generous for a human and trivially cheap.
  The 9th add is refused with a field-note. **Open:** is 8 right?
- In **modify mode** the chart belongs to the trade being modified: chips render but a
  click only toasts "finish or cancel the modify first".
- Persisted in `localStorage` as `dt-watch` (comma-joined), same lifetime and profile
  behaviour as `dt-symbol` today. The watchlist is a UI preview concern — the book's own
  symbols are always watched regardless — so client-side persistence is the right weight;
  the engine learns the list on every poll.
- Optional polish (cheap, include unless vetoed): `Alt+1…Alt+8` jumps to chip N.

### Engine

- `watch_direct(symbol)` → `watch_direct(symbols: Sequence[str] | None)`: the whole
  preview set — ticket symbol plus watchlist — cleaned per `_feed_clean`, kept as a
  sorted tuple in `_watch_extra`.
- `_sync_watch`: `needed = book.symbols() | set(self._watch_extra)` — one changed line.
  Latest-wins `WatchCommand` semantics already make re-sends safe, and feed failover
  already re-sends on handover.
- `_warm_slaves(symbols)`: warms the full set in one `WarmCommand` per slave;
  `_warm_sent[tid]` stores the tuple last sent, so an unchanged set costs no queue
  traffic and a new slave (or a grown set) gets the whole set. Worker-side selection is
  idempotent; no worker change.
- Outside direct mode nothing changes: the existing `self._virtual is None` guard keeps
  both no-ops.
- A watch symbol the feed's broker doesn't carry resolves to nothing and simply never
  quotes — the chip stays dashed. Unknown is not flat, same doctrine as the book.

### API (`desktop/api.py`)

- `state(symbol, tf)` → `state(symbol, tf, watch)`: `watch` a comma-joined string of
  clean names (the JS bridge stays on scalars). `state()` passes
  `{ticket symbol} ∪ watchlist` to `engine.watch_direct(...)`.
- The answer gains `"watch": [{"symbol": "EURJPY", "bid": …, "ask": …} …]` in list
  order, `null` prices while unknown. The existing single `quote` field stays the
  ticket's own.

## Part 2 — per-symbol ticket memory

### Behaviour

- A memo per symbol: `{stop, entry, tp, rr, type, expiry, lastTouched, savedAt}`, held
  in `S.memo` and persisted as `dt-memo` (one JSON map in localStorage).
- **Saved** whenever a level/type/expiry input changes for the current symbol, and once
  more for the outgoing symbol at switch time. Blank fields save as blank; an all-blank
  memo is deleted, not kept.
- **Restored** on switch-in: fields, order type and `lastTouched` come back, so the
  rr↔target sync resumes mid-thought. A quiet notice says so, with the time:
  *"your EURJPY levels are back (14:32) — Reset clears them"*. No memo → today's
  behaviour exactly (clear everything, rr falls back to the global `dt-rr` default).
- **Consumed by placing**: a successful place/pending clears that symbol's memo — the
  plan was executed. The global rr default still updates as today. **Open:** or should a
  placed symbol keep its memo for re-entry? (Recommend: clear; a stale plan reappearing
  after the trade is a trap.)
- **Reset** clears the fields *and* the symbol's memo.
- **Expiry: 24 h.** Memos older than that are dropped at page load — levels planned on
  yesterday's prices are exactly the "old stop thousands away" hazard `symbolChanged()`
  exists to prevent. The restore notice keeps even fresh restores honest. **Open:** is
  24 h right?
- Modify mode is untouched — it edits a live trade, not a plan.

### Optional polish — instant chart on switch-back

An in-memory (not persisted) candle cache keyed `symbol|tf`: switching back to a watched
symbol redraws the last-seen bars immediately while the fresh `RatesRequest` round-trips.
`direct_rates` already fires the request on key change, so this is page-only. The last
bar then snaps to live on the next quote (`nudgeLastBar` already does this). Include
unless vetoed; it is the difference between "instant" and "blank for a second or two".

## What this deliberately is not

- Not alerts, not auto-entry: the person still pulls the trigger. (The in-app price-alert
  → pre-filled ticket idea stays on the shelf as its own feature.)
- Not a second chart. One chart, zero-cost switching.
- Not an engine-side watchlist store: the page owns the list and restates it per poll,
  exactly as the ticket symbol works today. Engine state stays derivable from the last
  poll.

## Touchpoints

| where | change |
|---|---|
| `engine.py` | `_watch_extra` str → tuple; `watch_direct`, `_warm_slaves`, `_sync_watch` go plural; `_warm_sent` values become tuples |
| `desktop/api.py` | `state()` gains `watch` param, passes the union to `watch_direct`, answers `watch` quote rows |
| `web/index.html` | `#watch-row` strip in the chart panel; star button in the symbol field |
| `web/app.js` | chip render/click/remove; `dt-watch` + `dt-memo` persistence; `symbolChanged()` splits into save-outgoing / restore-or-clear-incoming; place-success memo clear; optional candle cache + Alt+N |
| `web/app.css` | chips + star styling, app design language |
| `release_notes.py` | user-facing lines, per the release-notes rule |

No protocol, worker, book, reconcile, store or cTrader changes.

## Tests

- Engine: the `WatchCommand` carries book ∪ watch, sorted; warm sends once per set per
  worker and re-sends on set growth and on a new worker; empty watch + empty ticket
  clears to book-only; non-direct profile no-ops.
- API: `state` round-trips the watch list and answers per-symbol quotes in order,
  `null` while the feed is silent.
- UI: CDP smoke grows checks — chips render with prices, chip click switches ticket and
  restores typed levels, star adds/removes, memo survives a reload, placing clears it.

## Build plan

Branch `watchlist` off master (PR-only master; the user merges). Order: engine plural
watch (+tests) → API (+tests) → page chips → memo → polish → CDP smoke → release notes.
Hands-on: two symbols stalked, trigger on the unwatched-chart one, entry taken in
seconds — the live scenario that motivated this.

## Open decisions (answer before build)

1. Chip placement: chart-panel strip (recommended) or under the ticket's symbol field?
2. Watchlist cap: 8?
3. Memo cleared by a successful place (recommended) or kept?
4. Memo expiry: 24 h?
5. Include Alt+1…Alt+8 chip hotkeys and the in-memory candle cache (both recommended)?
