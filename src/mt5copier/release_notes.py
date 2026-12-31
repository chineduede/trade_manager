"""The app's own changelog: what each release changed, in the user's words.

The one source the What's new modal reads, compiled into the exe with everything else.
``release.ps1`` refuses to cut a version whose notes are not the top entry here, so the words
are written while the work is fresh, never reconstructed at the next release.

The seen-state lives install-wide, not per profile: "has this person read what changed" is a
fact about the installation, and telling them once is enough however many profiles run.
"""

from __future__ import annotations

import json

from . import __version__
from .json_store import write_json
from .paths import version_seen_path

NOTES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "0.2.13",
        "2026-12-31",
        (
            "A pending order whose price a slave's broker refuses is no longer"
            " rescued unless you ask for it: the retry as the other resting"
            " type, then at market, is now off — for new terminals and, once,"
            " for every terminal and account you already have. Tick it on a"
            " terminal's page under Following to opt back in; it stays on.",
        ),
    ),
    (
        "0.2.12",
        "2026-12-29",
        (
            "Direct trading has a risk scale on the ticket: Risk × each slave's"
            " own. 0.5 sizes every connected slave at half its normal risk —"
            " an account set to $500 a trade risks $250, one set to 1% risks"
            " 0.5% — whichever way each one is set. The sizing lines show the"
            " scaled lots, the trade carries a “risk ×0.5” chip in the book, and"
            " the box goes back to normal risk after every trade. A guard's risk"
            " cap set to decline judges each trade at its scaled risk: a slave"
            " whose full risk is over the cap still takes a ticket scaled down"
            " to fit it.",
            "Each terminal can now set its own magic number (MT5) and order"
            " comment, on its page under Orders. The comment can carry {ticket}"
            " for the master's ticket; blank keeps the copier's own. Changing"
            " the magic never strands open copies: the old one is still"
            " recognised as the copier's.",
        ),
    ),
    (
        "0.2.11",
        "2026-12-20",
        (
            "The rotation now handles terminals that hold several saved accounts."
            " A prop firm's accounts often share one terminal install, and the"
            " binner deliberately spreads them across different bins — so at"
            " handover, the engine logs the install into whichever of its saved"
            " accounts the incoming bin needs, at the flat moment, with the"
            " password the terminal itself saved (never handled by the app), and"
            " verifies the terminal really reports that account before counting"
            " it live. Terminals with one account never switch and behave exactly"
            " as before.",
            "A login that fails or misses the wake deadline never holds the"
            " wheel: the bin goes live without that account and the Rotation page"
            " flags it in plain words (usually “save the password in MT5 once”)."
            " Wake the bin and log in from the card to rescue it mid-period — it"
            " joins the trading and the breaker's numbers the moment it connects.",
            "Typing LIVE for an account is now remembered for that account, like"
            " its saved password. Any account switch still turns live trading off"
            " on the terminal, but the rotation's own switch turns it back on for"
            " an account you already confirmed once; turning live trading off"
            " yourself withdraws the memory too, so a deliberate no stays no.",
            "Bins now refuse to seat two accounts of the same terminal install"
            " together — one install trades one account at a time, so Recompute,"
            " Set up bins and the joining flag all keep them apart, and say so"
            " when they cannot.",
            "Trade history steps now record which account the trade ran on, and"
            " the History page shows it on each card — a switched install's"
            " timeline stays honest about whose trade each was.",
        ),
    ),
    (
        "0.2.10",
        "2026-12-15",
        (
            "The rotation period now counts calendar days, not 24-hour blocks."
            " Day 1 is the activation day itself, each next day begins at local"
            " midnight, and a 7-day bin activated Tuesday morning is due from"
            " the first moment of the next Tuesday — open the app at 4 a.m. and"
            " the handover is already advised (or, with auto handover on, already"
            " under way at the next flat moment), never waiting for the minute"
            " of last week's click. The Rotation period dialog was also rebuilt:"
            " the length reads as the sentence it is, and the handover is a"
            " proper two-way choice — you click, or it hands over by itself.",
            "An account that has never taken a trade now has an idle clock. The"
            " firm's inactivity timer starts when the account is bought, so the"
            " copier counts from when it first saw the account instead of showing"
            " nothing and ranking it least idle: badges and the Rotation page say"
            " “no fill yet” with the day count, the who-trades-next ordering"
            " weighs it, and the startup inactivity warning includes it. This"
            " also fixes accounts whose last trade is older than the terminal's"
            " ~30-day history — they read “no fill yet” rather than blank.",
            "The Settings page uses its room: the symbol catalog spreads its"
            " class lists across the full width instead of one narrow column,"
            " and the page has one Save — it saves the copier settings and, when"
            " you edited it, the shared symbol catalog together, instead of two"
            " stacked Revert/Save rows asking which is which.",
            "The sidebar can be folded to an icon rail with the chevron at its"
            " foot — the icons keep their names as tooltips — and the choice is"
            " remembered.",
        ),
    ),
    (
        "0.2.9",
        "2026-12-14",
        (
            "A detected terminal can now be opened without giving it a role. The"
            " new open icon on an unassigned card (also under ···) launches the"
            " terminal exactly as a double-click outside the app would — no"
            " worker, no monitoring, no claim — and the card notes “open” while"
            " it runs. Clicking again brings the running window to the front."
            " The terminal stays unassigned and outlives the app; assigning it"
            " later attaches to the running instance as always.",
            "A new guard for firms that forbid holding trades overnight or over"
            " the weekend: Flat by the close. Pick the end of each day or the end"
            " of the week, name the deadline in the broker's own server time —"
            " read off its live ticks, never guessed — and some minutes before"
            " it, every copy is closed and resting copies cancelled (or left, if"
            " you say so), with no new trades taken while the window is open."
            " Like the news guard it touches copies only, and the copier must be"
            " running at the deadline to act.",
            "A slave can now override the master's risk:reward. Set R:R override"
            " to 1 in its Following settings and a 1:2 trade from the master"
            " lands as 1:1 — the copy's target is re-set at that ratio from its"
            " own entry and stop, worked out once at the open. From there the"
            " copy's target is its own: stop moves keep it, the master moving"
            " its target leaves it alone (clearing it still clears the copy's),"
            " and the net-of-costs pad, where it is on, applies on top, so the"
            " realized ratio is the override after commission. Trades without"
            " both a stop and a target copy as they stand, and a blank follows"
            " the master as always. MT5 and cTrader slaves alike.",
        ),
    ),
    (
        "0.2.8",
        "2026-12-11",
        (
            "The chart panel grew a watch strip. Star the ticket's symbol and it"
            " stays as a chip with a live price — the feed quotes every starred"
            " symbol and every slave keeps them selected the whole time, so when"
            " your trigger comes on the other symbol you were stalking, one click"
            " on its chip puts it on the ticket with its quote already flowing."
            " Up to eight symbols; × on a chip (or unstarring) lets one go;"
            " Alt+1…8 jumps by position.",
            "The ticket now remembers your levels per symbol. Switching symbols"
            " used to clear the form — right when you needed it fastest. Now the"
            " plan you typed follows its symbol: switch away and back and the"
            " stop, entry, target, ratio and order type return, with a note"
            " saying when they were left. Placing the trade uses the plan up,"
            " Reset forgets it, and levels older than a day are dropped —"
            " yesterday's prices are not a plan. Switching back to a symbol also"
            " redraws its last-seen bars immediately while fresh ones load.",
        ),
    ),
    (
        "0.2.7",
        "2026-12-10",
        (
            "Breakeven now really is breakeven on every copy. The dialog's"
            " “breakeven now” used to move the stop to the entry as if you had"
            " dragged it there by hand, so every copy mirrored the book's bare"
            " entry — on a copy that filled a little worse, a stop that still"
            " lost its slippage and its commission. It now does what the armed"
            " breakeven always did: the book's stop goes to its entry, and each"
            " copy's moves to its own fill plus its own costs, never looser."
            " While the price hasn't yet cleared some copy's costs, the button"
            " says so and does nothing, naming the copy — the same refusal an"
            " armed trigger gives. For a trade already hit by the old"
            " behaviour, pressing “breakeven now” again repairs it: the copies"
            " pick up their own cost-covered levels.",
            "The Account tab's phase picker now shows its choice. Clicking Phase 1-3"
            " or Funded always registered — Save details saved the pick — but the"
            " pressed button had no highlight, so the row looked dead. The chosen"
            " phase now stands out the way every other picker's choice does.",
        ),
    ),
    (
        "0.2.6",
        "2026-12-09",
        (
            "Breakeven can now be armed at a profit of xR, per trade. A trade's R"
            " is its entry-to-stop distance at the open — fixed there, surviving"
            " restarts, never redefined by later stop moves — and the multiple"
            " resolves to a price the dialog shows before you arm it. From there"
            " it is exactly a price-armed breakeven: the same per-account cost"
            " checks up front, the same firing on the feed, every copy moving to"
            " its own fill plus its own costs. A trade from before this release"
            " whose stop already crossed its entry has no honest R left to read;"
            " the card says so and offers a price instead.",
            "Partials can be armed too. Take partials now asks when: now, as"
            " before — or at a price, or at a profit of xR. An armed partial"
            " waits on the trade as a tag (“50% @ level”), fires once when the"
            " feed touches its trigger — the slice leaves first, then any"
            " breakeven on the same tick — and every copy mirrors the same"
            " fraction, as always. One armed partial per trade: arming again"
            " replaces it, disarm clears it, and a slice the position has grown"
            " too small for by firing time says so and stands down instead of"
            " closing dust.",
            "The two stand alone and work together. Breakeven alone, a partial"
            " alone, or both armed on one trade, each with its own trigger —"
            " “at 1R, take half off and go to breakeven” is one Do it, from"
            " either door of the Modify flow.",
            "Trade history cards print lot sizes as the broker filled them —"
            " 5.94, never 5.9399999999999995.",
        ),
    ),
    (
        "0.2.5",
        "2026-12-08",
        (
            "Breakeven now lands on each account's own fill. Accounts fill a few"
            " points apart, and a breakeven measured on anyone else's fill books a"
            " small loss plus the full commission on the account that filled worse."
            " When a direct ticket's armed breakeven fires — and when the master's"
            " own breakeven moves its stop — every copy now works out its own level:"
            " its own fill, plus its own commission and slippage buffer, and the"
            " mirrored stop is only ever tightened to it. Dragging a stop or target"
            " by hand still mirrors your exact price everywhere.",
            "“Exit at entry” prices every account too. The resting exit each copy"
            " waits at is now its own fill plus its own costs, and the ticket's"
            " target sits at the farthest of those levels, so the book's own exit"
            " can never cut a dearer copy short. Moving the target by hand afterwards"
            " sends your price, as written, to every copy.",
            "A breakeven price can be armed on any copy — the master-managed"
            " included — and arming one on a direct ticket is refused up front if"
            " some copy's costs could never survive it, naming that account.",
            "The book's row actions are two buttons, always the same two: Close and"
            " Modify. The ⋯ menu is gone — Modify opens a small flow that starts"
            " from intent: Breakeven, Take partials, or Modify SL / TP. Breakeven"
            " offers now, at a price, or TP breakeven, and then a partial as its"
            " next step; a partial offers banking the rest to breakeven right"
            " after. Either way one Do it fires the lot — the slice leaves first,"
            " at the market, then the stop or the target moves — and each step"
            " answers with its own toast. Modify SL / TP closes the dialog and"
            " hands the trade to the chart panel, draggable lines and all, as"
            " before.",
            "An armed breakeven now reads as a tag, not as button text. The new"
            " Tags column carries “BE @ level” beside the trade, so the buttons"
            " never change size or words — and later states have a column to land"
            " in.",
            "TP breakeven is now best effort, all the way down. The card greys"
            " out on a trade in profit — the price is already past the entry, so"
            " a target there could never rest; the stop movers protect it"
            " instead. And because every copy quotes its own broker, each one"
            " gets the exit however its feed allows: a copy whose price is still"
            " short of the level has its target parked there; one whose price has"
            " already passed it is closed at market — the exit the target was"
            " for, taken directly; and a broker refusing the target as too close"
            " to the market is asked again until the price moves away or across."
            " The same rule holds at the top: asked for TP breakeven on a feed"
            " already past the level, the app closes the trade at breakeven or"
            " better instead of refusing.",
            "The Tags column now tells a trade's story: partial for a slice"
            " closed early, BE once the stop sits at or past the entry, TP @ BE"
            " while the target waits at the entry, and SL moved / TP moved for"
            " levels moved by hand. Tags survive a restart and die with the"
            " trade.",
            "The Copies column is gone. The ticket itself is the fold now: click"
            " it and the copies unfold right under the row with their own live"
            " numbers — side, lots, open, now, stop, target, R, swap, P/L and"
            " breakeven, the same figures the terminal detail page shows — each"
            " live copy's terminal a link to its page. The old summary"
            " (“2 live · 1 closed”) lives in the ticket's tip.",
        ),
    ),
    (
        "0.2.4",
        "2026-12-08",
        (
            "A broker's inflated precision no longer leaks into the ticket. Some"
            " catalogs stamp 5 digits on a JPY pair whose every price lands on 0.001"
            " — the chart axis read 174.37200 and a 22.5-pip stop read “2250 pips”."
            " The chart's own bars now cap the claimed precision, so the axis, the"
            " bid/ask line and the pip arithmetic all speak the pair's real grid.",
            "Point-counted settings mean real points again on those brokers. On an"
            " inflated catalog, a slippage buffer of “3 points” was worth 3"
            " hundred-thousandths of a yen — no reserve in sizing, no allowance in a"
            " breakeven stop — and the allowed deviation on a market order was"
            " ~nothing. Each symbol's own recent bars now tell the terminal's worker"
            " the grid the symbol actually trades on; buffers, breakeven and"
            " deviation are counted on it, and an honest broker is left exactly"
            " as before.",
        ),
    ),
    (
        "0.2.3",
        "2026-12-08",
        (
            "The rotation can now turn the wheel itself. A tick in the Period dialog"
            " (off by default) hands over when the period is up — to the most idle"
            " bin, at the outgoing bin's next flat moment, waking closed terminals"
            " first — through exactly the gates your click runs. A stopped wheel is"
            " never resumed by itself: the breaker's cooldown and are-you-sure stay"
            " yours.",
            "The empty column under the MASTER zone now earns its keep: a FLEET panel"
            " carries the fleet's one readout — which bin is live and when the wheel"
            " turns, who rests, who is receiving, and the connected slaves' combined"
            " equity, floating and worst margin. And it says when the wheel waits on"
            " you: the moment the period is up, a rotate line appears — “period is up"
            " — activate Bin A on the Rotation page”, the sentence itself the link"
            " there; with auto handover on it reassures instead, naming who is next"
            " and that the engine moves at the flat moment.",
            "Prices read like prices again. A computed level — a padded target, a"
            " breakeven trigger — could print its floating-point noise in the book"
            " (1.5483500000000001); every price the Trading page shows or prefills"
            " is now trimmed to the number itself.",
        ),
    ),
    (
        "0.2.2",
        "2026-12-01",
        (
            "The slave counts stopped flattering. “Feeds 10 slaves” and the status"
            " bar's “Copying to 10 slaves” counted every assigned slave, resting or"
            " down; they now say who would actually take a trade — “feeds 4 of 10"
            " slaves” — counting only slaves that are connected and in no resting"
            " bin, not paused, not held.",
            "The Direct trading card earns its space. It now carries the fleet's one"
            " readout — combined equity and floating across the connected slaves, and"
            " the worst margin in use — plus the rotation's headline: which bin is"
            " live, how many accounts rest, and when the wheel turns. And the card no"
            " longer stretches to match the slave grid beside it: it sizes to what it"
            " says.",
            "The ticket's Slave sizing panel sizes only the slaves that would take the"
            " order. A slave whose bin is resting gets no lot estimate — one quiet"
            " line counts who sits this one out — and when every slave rests, the"
            " panel says so instead of listing lots nobody will trade.",
            "A resting slave sitting out a trade no longer raises the alarm. Its"
            " terminal is closed on purpose while its bin waits, but placing a trade"
            " reported it as “Not copied: it was not connected” — a failure"
            " toast for a slave doing exactly as told. It now reads as the deliberate"
            " skip it is (“its bin is resting”), quiet in the log and the"
            " history, no toast.",
        ),
    ),
    (
        "0.2.1",
        "2026-11-30",
        (
            "Recompute bins now weighs an account's allocation too. An account's worth"
            " to the balancer was its challenge fee scaled by phase; the entered initial"
            " balance now tilts it as well — gently, so a $200k account counts twice a"
            " $50k one, not four times — and big accounts spread across bins instead of"
            " piling into one. An account with no initial balance entered weighs as"
            " before.",
        ),
    ),
    (
        "0.2.0",
        "2026-11-30",
        (
            "The copier now remembers when a trade last filled on each account, and says"
            " so where it matters for a prop firm's 30-day inactivity rule. A card whose"
            " account has gone three weeks without a fill wears an amber IDLE pill (red"
            " near the deadline), the Prop accounts page shows each account's"
            " clock, and at startup a toast names any account idle 24 days or more. Only a"
            " real fill resets the clock — a pending order that merely rests does not —"
            " so the count is never friendlier than the firm's.",
            "The inactivity clock now reads the terminal's own trade history, once a"
            " day: a trade placed by hand resets the firm's clock, so it resets this"
            " one too. Each connected terminal checks its last 30 days of fills on"
            " login and daily after; a terminal the rotation keeps closed is quietly"
            " started once a day, read, and put back down. History only ever makes the"
            " clock fresher, never idler — a failed read changes nothing.",
            "A prop account is a declaration on the account itself, not a thing to"
            " manage. On a terminal's Account tab, slide “Prop account” on and the"
            " details open right there: the company (the rotation keeps same-firm"
            " accounts apart by your word first, parsing the server name only when it"
            " is blank), the phase — 1 to 3, or funded, always your word, never guessed"
            " — the challenge fee, and, when the firm closed an old login and issued"
            " this one, the login it carries on from. Saving with a predecessor picked"
            " copies its guard rules and initial balance onto the new login once — the"
            " rules are the account's own from then on, no chain to read through — and"
            " can bring the old terminal's settings along too. The Prop accounts page"
            " is a read-only roll-up by company: each account's phase, fee, idle clock"
            " and bin, closed logins trailing their successor after an arrow.",
            "Bin rotation, the manual half. The new Rotation page groups slave accounts"
            " into bins and makes one bin live at a time: a resting bin's accounts take no"
            " new trades — copies they hold stay managed to their natural close, so a"
            " handover can never orphan anything — and the wheel turning is what keeps"
            " every inactivity clock reset, with no heartbeat trades. Activating is always"
            " your click: the handover waits for the outgoing bin's book to be flat and"
            " says so when it is not. Accounts in no bin, and everything while no bin is"
            " live, trade exactly as before. Bins reach every profile, like guards.",
            "The rotation also advises. Recompute bins weighs each account — what the"
            " challenge cost, its phase, its firm, its daily-loss limit, how deep in"
            " drawdown it sits — and proposes the quietest set of moves that keeps"
            " phase-2 and funded accounts in the conservative bin, same-firm accounts"
            " apart (a firm outgrowing the bins is allowed and said out loud), and the"
            " bins' values even. A settled fleet proposes nothing: every move has to earn"
            " its place, and accounts with open trades never move. The proposal is a diff"
            " you apply or dismiss — applying waits for the live bin's book to be flat —"
            " and the page says which bin trades next (most idle first) and flags any"
            " account that would cross ~25 idle days before its turn.",
            "The rotation wears a circuit breaker. When the live bin's combined equity"
            " falls a set percent (default 3) below where it started the period, the bin"
            " stops by itself: its copies are closed, the whole wheel rests, and the"
            " Rotation page says so in red. Activating the next bin then waits out a"
            " cooldown (default a day) — the loss happened to the trader, not the bin, so"
            " handing a fresh set of accounts to the same week takes an explicit"
            " are-you-sure. Both knobs live behind the Stop button on the Rotation page;"
            " 0 switches the stop off, and activation itself stays your click, always.",
            "A resting bin keeps no terminals running. Once a resting account's book is"
            " flat there is nothing to manage, so its terminal is closed — fifteen"
            " accounts no longer means fifteen MT5 windows eating memory for one bin's"
            " trading — and the app starts faster too, spawning only the live bin and"
            " unbinned accounts. Role, settings and ownership all stay. Activating a"
            " sleeping bin starts its terminals first and goes live when they connect"
            " (a minute or two, with fresh equity anchors; a terminal that will not"
            " connect is named and joins when it does), and a Wake button starts a"
            " resting bin's terminals any time — to check a login mid-rest — until the"
            " next handover. The checkbox lives in the circuit-breaker dialog; off"
            " keeps every terminal always-on, exactly as before.",
            "The rotation sets itself up from nothing. With no bins yet, Set up bins…"
            " lists every account the copier knows, all ticked — untick any that should"
            " keep trading on every signal — and lays the rest out by the binner's own"
            " math: the bin count derived from the fleet, phase-2 and funded accounts"
            " in a conservative bin of their own, same-firm accounts kept apart, values"
            " balanced. Phase and challenge cost are read from each account's own prop"
            " details, so filling those in first makes the grouping accurate, and the result is"
            " ordinary bins: rename, rearrange or delete anything, and nothing trades"
            " until you activate one.",
            "A terminal's page grew an Account tab: everything the account itself"
            " carries, set in one place. Rename the account, slide the prop switch on"
            " and fill in the company, phase, fee and the login it carries on from —"
            " the details save together, no modal — edit its guard rules in the"
            " same table the Guards page shows, and flag it as joining the rotation, all"
            " without leaving the page. The initial balance sits once on"
            " the page: one value the guard rules measure from. The designation is"
            " yours, never guessed: live"
            " and demo say nothing about prop-ness, because demo evaluations are props"
            " too — and switching it off keeps the details, ignored, until an explicit"
            " Forget. The Guards, Prop accounts and Rotation pages stay as the across-"
            "accounts views of the same facts, and the rotation flag is what Set up"
            " bins… pre-picks.",
            "With bins standing, the rotation flag now does the binning itself. Ticking"
            " “joins the rotation” on an account's page places it — the lightest fitting"
            " bin of its posture, same-firm accounts kept apart — and the join lands by"
            " itself at the account's next flat moment, after a one-minute window to"
            " change your mind. The Rotation page's new Joining card (and the account's"
            " own page) shows every pending join; Dismiss is the veto and unticks the"
            " flag, so nothing nags. A phase-2 account with no conservative bin to go to"
            " waits and says why instead of being forced, and joins by itself the moment"
            " a fitting bin exists. Moves between standing bins stay a proposal you"
            " apply, and activating a bin stays your click, always.",
            "A terminal deleted from the machine no longer haunts DETECTED. When a sweep"
            " finds its data folder gone from the MetaQuotes root — not merely its exe,"
            " which is the look of a mid-upgrade and still keeps the entry — an unassigned"
            " card for it is dropped, at startup, on Rescan and on the periodic sweep,"
            " and the Rescan toast counts it among the removed. Its account's settings"
            " stay in the machine-wide memory, so a reinstall comes back tuned. A terminal"
            " with a role is never swept away: its card keeps reporting the problem until"
            " you unassign it.",
            "The Hidden list keeps its shape however long an entry's name runs. A folded"
            " cTrader account's name carries broker, kind and login, and used to push the"
            " row's account and its Unhide link out past the list's edge; a long name now"
            " trims with an ellipsis instead — the account column gives way first, since it"
            " repeats the login — and hovering a trimmed name or account shows it in full.",
        ),
    ),
    (
        "0.1.11",
        "2026-11-28",
        (
            "A cTrader login now reaches every profile, not just the one that ran it. The"
            " accounts the login allows appear under DETECTED at startup and on every"
            " rescan, in any profile — and a brand-new profile sees each one arrive with"
            " the settings last used on that account, exactly as MT5 terminals already"
            " did. Logging in again from a new profile is no longer needed.",
            "Two quiet hardenings of the window's local file server and the test tooling:"
            " the server now refuses requests that do not come addressed to the machine"
            " itself (closing the DNS-rebinding read), and a window started with a"
            " remote-debugging port open says so in its title bar — that flag is for test"
            " sessions, and such a window should never be trading.",
        ),
    ),
    (
        "0.1.10",
        "2026-11-26",
        (
            "A symbol prefix or suffix typed into the wrong field no longer breaks direct"
            " trading. The value is checked against the broker's own symbol list and honored"
            " on the side its names actually carry it — “.fx” entered as a prefix still"
            " strips GBPCAD.FX down to GBPCAD and still finds the broker's .FX name when"
            " placing there. A value no name carries at all is set aside (the log says so),"
            " and the automatic catalog reading takes over.",
            "Terminals can be hidden. The eye icon on a card disconnects the terminal"
            " entirely — no copies, never the direct-trading price feed, and the terminal"
            " and its account are freed for other profiles — while its role and every"
            " setting are kept. A"
            " hidden terminal leaves the dashboard completely: its one home is the Hidden"
            " button in the DETECTED zone's header, which carries the count, lists each"
            " one with an Unhide, and only shows while something is hidden. Hiding a"
            " slave that holds open copies asks first, exactly as unassigning does,"
            " because those copies stop being managed. The master cannot be hidden —"
            " unassign it instead.",
            "A card's everyday actions are icons now, not a right-click menu. Hover a"
            " card (or tab to it) and the corner's state word gives way to pause, hide"
            " and unassign — on a detected terminal, log in and hide. The rare actions"
            " (rename the account, reconnect, restart the worker, allow live trading,"
            " acknowledge orphans) sit under the ··· icon, and right-click still opens"
            " that same menu.",
            "The Max open trades guard can now look past risk-free trades. A new option,"
            " off by default, stops counting a trade once its stop loss sits at or past"
            " its entry — the cap is there to limit risk, and a trade that can no longer"
            " lose has none left to limit — so moving a stop to breakeven frees that"
            " place for another trade. A trade with no stop is always counted, and the"
            " rule's readout says how many risk-free trades it is looking past.",
            "The Max trades a day guard now counts a pending order's fill. A resting order"
            " set to not count at placement moves into the day's count the moment it fills"
            " — on the day it fills — so a trade entered through a limit order no longer"
            " slips past the daily cap. A rule set to count pendings at placement is"
            " unchanged: the fill moves the count, it never adds a second one.",
            "The Setups page is gone. Profiles already keep an arrangement — every"
            " terminal's role, account and settings — so saved setups were a second copy"
            " of the same thing. A setups.json left on disk is no longer read; make a"
            " profile per arrangement instead.",
            "Risk settings now follow the account, not the terminal — in every profile."
            " Switching a terminal to another saved account banks the settings tuned on"
            " the account it leaves — sizing, breakeven, no-stop policy, filters and the"
            " rest of the trading policy — and switching back restores them, so nothing"
            " has to be remembered by hand. The memory is shared by all profiles, live:"
            " saving a terminal's settings banks them for its account on the spot, any"
            " other open window holding that account folds the change in within a moment,"
            " and a brand new profile finds every known account already tuned. The same"
            " account is never tuned two ways in two windows. The toast says which"
            " happened; a first login to an account the copier has no memory of keeps the"
            " current settings and says they came along.",
            "The memory also banks when a switch made in MT5 itself is noticed, so what"
            " an account ran with is never lost. The broker's symbol decoration stays the"
            " terminal's own, and allowing live trading still has to be re-confirmed"
            " after every switch — that consent is never brought back by machinery.",
            "The data every window shares — account names, guard rules and templates, the"
            " guards' memory, the prop account chains, and now each account's remembered"
            " settings — lives in one small database file (shared\\shared.db) instead of"
            " four JSON files. Two windows saving in the same instant can no longer catch"
            " each other mid-write, and a change that touches two of these stores lands"
            " whole or not at all.",
            "The move is automatic and one-time: the first start gathers what the JSON"
            " files hold, and the files stay on disk untouched as a fallback copy.",
            "One rule now governs accounts and terminals across profiles: the profile"
            " using them owns them, and owns them even while its window is closed."
            " Assigning a terminal takes the terminal itself and the account it holds;"
            " unassigning or hiding it releases both. Everywhere else the account is"
            " read-only — its settings, guard rules, name and prop link can be seen but"
            " not changed, and no terminal there can be assigned to it or logged into it"
            " — and the assigned terminal is out of reach entirely: another profile"
            " cannot assign it, nor even switch it to a different account, because that"
            " would pull the terminal out from under the profile running it. Its card"
            " says so at a glance — dimmed and dashed, with an ASSIGNED pill naming the"
            " profile — and a drag that could only be refused says so the moment it"
            " starts instead of at the drop.",
            "An account owned by a profile whose terminal is not assigned right now"
            " still shows an OWNED pill instead: that terminal may be logged into a"
            " different account and used here freely — only the account is theirs.",
            "If a closed profile sits on a terminal or account you need, its card's ···"
            " menu offers Take ownership, behind a confirmation that says exactly what"
            " it costs: nothing is interrupted now, but when that profile next opens it"
            " will not reconnect, and any copies it left stay open there, unmanaged."
            " The account picker offers the same way through: an account a closed"
            " profile owns is listed and says so, and picking it asks to take it over"
            " before logging in, instead of a flat refusal. While the owning profile's"
            " window is open, nothing is ever taken from it — the card and the picker"
            " both say so and point at that window, where the unassign, hide or switch"
            " belongs.",
            "Ownership also tidies itself now. Every few seconds each open profile"
            " re-checks that what it owns is what it actually uses, so an account row"
            " left behind — say the terminal was switched to another account in MT5"
            " itself and then unassigned — frees itself within a minute instead of"
            " locking other profiles out until someone notices.",
        ),
    ),
    (
        "0.1.9",
        "2026-11-24",
        (
            "A feed broker that decorates its symbol names — EURUSDp, EURUSD.r, mEURUSD —"
            " no longer needs its prefix or suffix typed into its settings for direct"
            " trading. The app reads the decoration off the broker's own symbol list, the"
            " ticket's search and anything typed into it land on the plain name, and every"
            " slave is sent EURUSD instead of erroring on a name its broker does not list."
            " A configured prefix or suffix still outranks the automatic reading, and a"
            " broker listing both spellings of a name is left alone rather than guessed at.",
            "The same reading covers a copied master: a master whose broker decorates its"
            " names now has them stripped for the slaves even when its prefix/suffix"
            " settings were never filled in.",
        ),
    ),
    (
        "0.1.8",
        "2026-11-24",
        (
            "A direct ticket's target stays commission-padded for the whole trade. The pad"
            " is worked out once, when the trade is first written, and every later stop"
            " move re-sends that exact target — moving the stop to breakeven used to"
            " re-send the ticket's raw target and quietly rub the pad back off, so a 1:2"
            " that ran to its target paid out short of 2R. And a target you move yourself"
            " is yours: it goes out exactly as written, never padded again.",
            "The pad is now also a per-terminal choice: “Keep direct targets' R:R net of"
            " costs” in a slave's settings, on by default. Off, the ticket's target goes"
            " out exactly as written and commission comes out of the win.",
            "A margin rule no longer refuses a trade because its symbol's very first quote"
            " was a beat late. The guard waits the quote out the same way the open itself"
            " already did, instead of declining what it could not yet measure.",
            "Choosing a symbol on the direct ticket now selects it on every connected MT5"
            " slave straight away, so by the time the trade is placed the symbol is already"
            " in Market Watch and ticking.",
        ),
    ),
    (
        "0.1.7",
        "2026-11-23",
        (
            "Prop accounts: a named chain for each challenge. When the firm closes a stage"
            " and hands you a new login, link it on the new Prop accounts page and it"
            " inherits the chain's guard rules and initial balance on the spot — the same"
            " rules, not a copy, so editing them once covers every stage. Breaches, day"
            " anchors and trade counts stay each login's own, and old stages are kept in"
            " the chain for the record.",
            "Linking can also carry the previous stage's terminal settings onto the new"
            " stage's terminal, when they sit on different ones.",
            "The counting rules say their limits as counts — “5 trades a day”, “3 open at"
            " once” — no longer dressed up as money.",
            "Templates can be replaced and deleted: saving under a name already taken asks,"
            " then overwrites, and the Templates window gained a Delete under its Apply list."
            " A deleted template goes for every account and profile; rules an account took"
            " from it stay.",
        ),
    ),
    (
        "0.1.6",
        "2026-11-22",
        (
            "Two guard rules against overtrading: Max trades a day caps what the copier"
            " places between one midnight and the next on your computer's clock, and Max"
            " open trades caps how many are open at once. Each says whether pending orders"
            " count, and each can block new trades or only warn.",
            "Adding a guard rule got a search box: type a word from a rule's name or what"
            " it does, and Enter takes the first match.",
        ),
    ),
    (
        "0.1.5",
        "2026-11-19",
        (
            "A trade's row keeps two buttons however many actions exist: Close, and a ⋯ menu"
            " holding the rest — BE, TP BE, Partial, Modify — each with a line saying what"
            " it does. An armed breakeven keeps its blue BE on the ⋯ button.",
            "Close and Cancel ask first, like every other action already did — a misclick"
            " on the red button can no longer take a trade and its copies out.",
            "Hover hints wear the app's own skin everywhere, instead of the system's plain"
            " yellow box.",
        ),
    ),
    (
        "0.1.4",
        "2026-11-19",
        (
            "Breakeven can wait for a price: the BE button takes one, wears it while armed,"
            " and moves the stop to the entry only when the market touches that price —"
            " every copy follows on the next tick.",
            "The Copies cell opens a menu: each copy named with its state, the live ones"
            " linking to the ticket they hold on their terminal's page — and a copy's"
            " “Copy of #…” there leads back to its row on the Trading page.",
            "The installed app's window can no longer go blank mid-run, and a development"
            " run can no longer sit on the installed app's port.",
            "A TP BE button beside BE, for a trade that has lost its reason: the target"
            " moves to the entry plus the copies' costs, so a price that comes back to"
            " your entry takes the trade out at nothing lost.",
        ),
    ),
    (
        "0.1.3",
        "2026-11-17",
        (
            "The app says what changed: this window, behind the version label at the bottom"
            " right and on Help — opened once by itself after an update, with a dot on the"
            " label until it has been read.",
            "Setups work in direct-trading profiles too: the slaves, their accounts and"
            " settings save under a name, with the order ticket as the master. A setup loads"
            " into a profile of the mode it was saved in.",
        ),
    ),
    (
        "0.1.2",
        "2026-11-17",
        (
            "Lot caps learn asset classes: a symbol catalog on Settings says what each symbol"
            " is — forex, an index, a metal, crypto — and a new guard rule caps lots per class.",
            "Direct trading enters symbols clean of the feed broker's decoration, so the"
            " catalog, the guards and the slaves all see the plain name.",
            "The guard rule form points the way to the catalog when a symbol is not yet"
            " classed, and the detour remembers the way back.",
        ),
    ),
    (
        "0.1.1",
        "2026-11-16",
        (
            "The installer brings WebView2 along where Windows is missing it, so the app"
            " opens on a machine that never had it.",
            "The app got its icon: the master candle and its green copy.",
            "Help says which build is running.",
            "Development and the installed app now keep separate data — nothing a source run"
            " does can touch the data of the app you actually use.",
        ),
    ),
    (
        "0.1.0",
        "2026-11-16",
        (
            "The first installed release. The desktop window is the whole app — the old"
            " terminal UI is gone.",
            "Everything the copier does, in pages: Terminals, Trading, Guards, News, History,"
            " Setups, Settings — with profiles, the log dock and the status bar always at hand.",
        ),
    ),
)
"""Newest first: (version, date, what changed). The modal shows these words verbatim."""


def unseen() -> bool:
    """Whether this build's notes still wait to be read.

    A fresh install has nothing to announce — the file is primed to the running version, so
    only a later *update* raises the modal. Any other mismatch, a downgrade included, counts
    as unseen: the person has not read what this build says about itself.
    """
    try:
        last = json.loads(version_seen_path().read_text(encoding="utf-8")).get("last")
    except (OSError, ValueError):
        last = None
    if last is None:
        mark_seen()
        return False
    return bool(last != __version__)


def mark_seen() -> None:
    """Record that the running version's notes were shown and dismissed. Atomically, like
    every other JSON file: a half-written file reads as a fresh install, which would mark
    this build's notes read without them ever being shown."""
    write_json(version_seen_path(), {"last": __version__})
