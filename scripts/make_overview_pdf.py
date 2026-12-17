"""Build docs/Copier-Functional-Overview.pdf — the external-facing explainer.

The one document shown to an outside (prop) firm: what the application does and does
not do. The words live here so a release can regenerate the PDF instead of someone
reconstructing it; the screenshots live in docs/overview-shots/ and are referenced by
name — a missing one becomes a labelled placeholder so a content refresh never blocks
on a screenshot session. Shots are taken on demo accounts only (the sanitized-sandbox
recipe: copy the dev data dir, keep only the demo accounts, launch with
MT5COPIER_DATA_DIR pointing at the copy).

Run:  uv run --with reportlab python scripts/make_overview_pdf.py
"""

from __future__ import annotations

import datetime as dt
import re
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    BaseDocTemplate,
    Frame,
    Image,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)

ROOT = Path(__file__).resolve().parent.parent
SHOTS = ROOT / "docs" / "overview-shots"
OUT = ROOT / "docs" / "Copier-Functional-Overview.pdf"

VERSION = re.search(
    r'__version__\s*=\s*"([^"]+)"',
    (ROOT / "src" / "mt5copier" / "__init__.py").read_text(encoding="utf-8"),
).group(1)  # type: ignore[union-attr]
TODAY = dt.date.today().strftime("%d %B %Y")

INK = colors.HexColor("#1a1d23")
MUTED = colors.HexColor("#5a6270")
RULE_BG = colors.HexColor("#f2f4f7")
LINE = colors.HexColor("#d7dbe2")

body = ParagraphStyle(
    "body",
    fontName="Helvetica",
    fontSize=9.5,
    leading=13.5,
    textColor=INK,
    spaceAfter=5,
)
bullet = ParagraphStyle(
    "bullet",
    parent=body,
    leftIndent=14,
    bulletIndent=4,
    spaceAfter=3.5,
)
h1 = ParagraphStyle(
    "h1",
    fontName="Helvetica-Bold",
    fontSize=13,
    leading=16,
    textColor=INK,
    spaceBefore=12,
    spaceAfter=5,
)
title = ParagraphStyle(
    "title",
    fontName="Helvetica-Bold",
    fontSize=22,
    leading=26,
    textColor=INK,
)
subtitle = ParagraphStyle(
    "subtitle",
    parent=body,
    fontSize=11,
    leading=15,
    textColor=MUTED,
    spaceAfter=2,
)
caption = ParagraphStyle(
    "caption",
    parent=body,
    fontSize=8,
    leading=11,
    textColor=MUTED,
    spaceBefore=3,
    spaceAfter=10,
)
cell = ParagraphStyle("cell", parent=body, fontSize=8.5, leading=11.5, spaceAfter=0)
cellb = ParagraphStyle("cellb", parent=cell, fontName="Helvetica-Bold")


def shot(name: str, width_mm: float = 170) -> list:
    """The screenshot as a flowable, or a labelled placeholder when absent."""
    p = SHOTS / name
    w = width_mm * mm
    if p.exists():
        img = Image(str(p))
        img.drawWidth = w
        img.drawHeight = w * (img.imageHeight / img.imageWidth)
        return [img]
    box = Table([[f"screenshot pending: {name}"]], colWidths=[w], rowHeights=[40 * mm])
    box.setStyle(
        TableStyle(
            [
                ("BOX", (0, 0), (-1, -1), 0.8, LINE),
                ("ALIGN", (0, 0), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TEXTCOLOR", (0, 0), (-1, -1), MUTED),
                ("FONT", (0, 0), (-1, -1), "Helvetica-Oblique", 9),
            ]
        )
    )
    return [box]


def rules_table() -> Table:
    rows = [
        (
            "Daily loss",
            "How far equity may fall below where the trading day started; the day's "
            "start basis (balance, equity or the higher), reset time and time zone are "
            "configurable.",
            "warn · take no new trades · close the worst copy · close every copy",
        ),
        (
            "Max drawdown",
            "How far equity may ever fall below the account's initial balance.",
            "warn · take no new trades · close the worst copy · close every copy",
        ),
        (
            "Floating loss",
            "How much the open trades may be down at once (net, or counting losers only).",
            "warn · take no new trades · close the worst copy · close every copy",
        ),
        (
            "Risk per trade",
            "What one new trade may risk to its stop loss, in money or percent.",
            "warn · decline the trade · shrink the trade to fit",
        ),
        (
            "Margin per trade",
            "The margin one new trade may use.",
            "warn · decline the trade · shrink the trade to fit",
        ),
        (
            "Total margin in use",
            "The margin of all open trades together, a new trade included.",
            "warn · decline the trade · shrink the trade to fit",
        ),
        (
            "Stop loss required",
            "Refuses any new trade that carries no stop loss.",
            "warn · decline the trade",
        ),
        (
            "High-impact news",
            "No new trades in a configurable window around high- (or medium-) impact "
            "releases; optionally protects open trades before the release (section 4).",
            "warn · decline the trade",
        ),
        (
            "Flat by the close",
            "Nothing held past a daily or weekly cutoff the trader names, in the "
            "broker's own server time (read off its live ticks, never guessed). Some "
            "minutes before it, open copies are closed and resting orders cancelled — "
            "or left, if configured so — and no new trades are taken while the window "
            "is open.",
            "close every copy · cancel resting orders · no new trades inside the window",
        ),
        (
            "Max lots by asset class",
            "A lot-size ceiling per asset class (forex, indices, metals, …), per trade "
            "or across all open lots of the class.",
            "warn · decline the trade · shrink the trade to fit",
        ),
        (
            "Max trades a day / Max open trades",
            "How many trades may be placed per day and how many may be open at once — "
            "overtrading discipline, counted exactly.",
            "warn · take no new trades",
        ),
    ]
    data = [
        [
            Paragraph("Rule", cellb),
            Paragraph("What it limits", cellb),
            Paragraph("When the limit is reached, it can", cellb),
        ]
    ]
    data += [[Paragraph(r[0], cellb), Paragraph(r[1], cell), Paragraph(r[2], cell)] for r in rows]
    t = Table(data, colWidths=[32 * mm, 85 * mm, 53 * mm], repeatRows=1)
    t.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), RULE_BG),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, RULE_BG]),
                ("LINEBELOW", (0, 0), (-1, 0), 0.8, LINE),
                ("LINEBELOW", (0, 1), (-1, -2), 0.3, LINE),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ]
        )
    )
    return t


def b(text: str) -> Paragraph:
    return Paragraph(text, bullet, bulletText="•")


story: list = [
    Paragraph("Copier", title),
    Paragraph("A trade-entry and risk-guard application for the trader's own accounts", subtitle),
    Paragraph(f"Functional overview · application version {VERSION} · {TODAY}", subtitle),
    Spacer(1, 8),
    Paragraph(
        "<b>What this document is.</b> This document explains, for outside review, "
        "what the Copier desktop application does and does not do: how trades come "
        "to exist, what the software automates, and the protective guard rules that "
        "constrain every trade. All screenshots were taken on demo accounts; "
        "balances and figures shown are demo figures.",
        body,
    ),
    Paragraph(
        "<b>The essential point.</b> Copier contains no trading strategy. It has no "
        "signal generator, no indicator logic, no schedule, and no code path that "
        "decides a market direction. Every position begins with a human decision: "
        "the trader either places a trade by hand in their own MetaTrader 5 "
        "terminal, or fills in and submits an order ticket inside the application. "
        "What the software adds is execution convenience — placing the same "
        "discretionary trade on the trader's other accounts with pre-set risk "
        "sizing — and a layer of protective limits that can refuse, shrink, hold "
        "back or close trades, but can never open one.",
        body,
    ),
    Paragraph("1 — What the application is", h1),
    Paragraph(
        "Copier is a Windows desktop application that connects to trading terminals "
        "installed on the trader's own computer — MetaTrader 5 terminals, and "
        "cTrader accounts via the broker's official API. One account acts as the "
        "source of trades and the others as copies: each copy account re-prices the "
        "same trade with its own risk setting (for example, 1% of balance to the "
        "stop loss), its own broker's symbol names, and its own commission model.",
        body,
    ),
    Paragraph("It operates in one of two modes, chosen per profile:", body),
    b(
        "<b>Copy mode</b> — the trader trades by hand in a master terminal exactly as "
        "they always would. The application watches that terminal and mirrors each "
        "manual action — open, stop move, partial close, close — onto the copy "
        "accounts. A safety property called the continuity rule applies: a position "
        "is only ever copied if the application watched it open; positions that "
        "already existed are left alone."
    ),
    b(
        "<b>Direct mode</b> — there is no master terminal. The trader fills in an "
        "order ticket inside the application (symbol, stop loss, order type, target) "
        "and presses the buy or sell button; the trade is then placed on every "
        "connected account at its own size. The ticket is shown in section 2."
    ),
    Spacer(1, 6),
    *shot("terminals.png"),
    Paragraph(
        "The Terminals page: a demo master account feeding one demo copy account. "
        "The copy account's own risk setting (1%) and its active guard rules are "
        "visible on its card. The red “Halt all” control in the title bar is always "
        "visible and stops all copying immediately.",
        caption,
    ),
    Paragraph("2 — Every trade is a human decision", h1),
    Paragraph(
        "The order ticket below is the whole of “placing a trade” in direct mode. "
        "The trader chooses the symbol, types the stop-loss price, picks "
        "market/limit/stop, and either types a target or picks a risk:reward ratio "
        "(the application then just does the arithmetic between the two). Nothing "
        "on this page acts until the trader presses the buy/sell button. There is "
        "no auto-trade toggle, no strategy picker, and no way to schedule entries.",
        body,
    ),
    *shot("ticket.png"),
    Paragraph(
        "The direct-trading ticket on a demo account. The trader has chosen "
        "EURUSD, typed a stop 30 pips below price and picked 1:2 risk:reward; the "
        "application computed the matching take-profit and the per-account lot "
        "estimate from that account's own risk-per-trade setting. The trade is "
        "only sent when the trader presses “Buy EURUSD”.",
        caption,
    ),
    Paragraph(
        "What the software automates is confined to executing and managing the "
        "trade the human already decided on:",
        body,
    ),
    b(
        "<b>Sizing</b> — lots are computed from the account's configured risk "
        "percentage and the trader's stop distance, with the broker's commission and "
        "a slippage buffer reserved."
    ),
    b(
        "<b>Mirroring</b> — in copy mode, the trader's own stop moves, partial closes "
        "and closes are repeated on the copy accounts."
    ),
    b(
        "<b>Per-account risk:reward</b> — a copy account may be configured to re-set "
        "its target at its own risk:reward ratio, or to land its target just past "
        "the asked price by that account's own costs so a win pays the chosen ratio "
        "after commission. Both are arithmetic on the trader's own stop and target, "
        "worked out once when the trade is placed."
    ),
    b(
        "<b>Optional breakeven</b> — if the trader switches it on, a stop can be "
        "moved to entry after the trade has travelled a chosen distance in profit; "
        "each copy's breakeven is computed from its own fill price and its own "
        "costs. This only tightens risk; it never adds exposure."
    ),
    b(
        "<b>Protective interventions</b> — the guard rules of section 3 may refuse, "
        "shrink, hold back or close trades. These are risk-reducing only."
    ),
    Paragraph(
        "The application can therefore be summarised as: <b>discretionary trading, "
        "with machine help on execution and machine discipline on risk.</b>",
        body,
    ),
    Paragraph("3 — The protective guard rules", h1),
    Paragraph(
        "Guards are the application's risk layer. Rules belong to the account, not "
        "to a terminal or session — once set, they apply to every trade that would "
        "reach that account, and they persist across restarts. The rule system is "
        "deliberately firm-neutral: no prop firm is named or presupposed anywhere; "
        "where firms differ (reset times, time zones, what counts as a day, which "
        "news matters), that difference is a parameter the trader sets to match "
        "their own obligations. Eleven rules are available today:",
        body,
    ),
    Spacer(1, 4),
    rules_table(),
    Spacer(1, 8),
    *shot("guards.png"),
    Paragraph(
        "The Guards page on the demo copy account: each rule shows the limit it "
        "computes right now, live usage against it, the action it will take, and "
        "when it last acted. The header reads: “rules belong to the account, not "
        "the terminal · a safety net, never a named firm”.",
        caption,
    ),
    Paragraph("<b>How enforcement works</b>", body),
    b(
        "<b>Checked before, not after.</b> Every new trade is measured against the "
        "account's rules before it is sent. A declined trade is simply never placed; "
        "a shrunk trade is reduced until it fits every applicable cap."
    ),
    b(
        "<b>An early-action buffer.</b> Money-based rules act at a configurable "
        "fraction of the limit — 80% by default — so the application intervenes "
        "before the account reaches the actual boundary, not at it. Count-based "
        "rules are exact (the application itself does the counting) and act "
        "precisely at their cap."
    ),
    b(
        "<b>Breaches hold.</b> A daily-loss breach keeps holding new trades until "
        "the configured daily reset; a max-drawdown breach holds until the trader "
        "clears it by hand on the Guards page. A rule that measures live state "
        "releases by itself when the account recovers."
    ),
    b(
        "<b>Unknowns fail safe.</b> If a rule cannot measure — equity not yet read, "
        "news calendar unreachable — it says so and the configurable default is to "
        "hold new trades, never to guess that trading is fine."
    ),
    b(
        "<b>Closing actions reduce only.</b> “Close the worst copy” closes the "
        "deepest floating loss one position at a time, re-measuring after each "
        "close; “close every copy” flattens and cancels resting orders. No guard "
        "action ever opens or enlarges a position."
    ),
    b(
        "<b>Everything is visible.</b> Each rule row shows its live measurement and "
        "its last action; declines surface as toasts in the moment, and guard "
        "actions are listed on the Guards page. The limits above are the trader's "
        "own safety margins, set tighter than the obligations they trade under."
    ),
    Spacer(1, 6),
    *shot("catalog.png"),
    Paragraph(
        "Adding a rule: the searchable catalog, grouped into account-level limits "
        "and per-trade limits, each with a one-line description.",
        caption,
    ),
    *shot("ruleform.png"),
    Paragraph(
        "Every rule form is generated from the rule's parameters and ends with a "
        "plain-language “reads as” sentence — here: “Lose at most 5% of the "
        "initial balance in a day, from the balance at the reset; the day resets "
        "at 00:00 UTC”, acting at 80% of that limit by taking no new trades.",
        caption,
    ),
    Paragraph("4 — News protection", h1),
    Paragraph(
        "The high-impact news rule reads the public Forex Factory weekly calendar "
        "and refuses new trades in a window the trader chooses around qualifying "
        "releases — either only trades in the release's currency, or every trade. "
        "Optionally, a set number of minutes before the release it can also "
        "protect what is already open: move the affected copies' stops to "
        "breakeven (closing those in loss) or close them, and cancel resting "
        "orders. It acts only before a release — after it, a close no longer "
        "avoids the spike and many firms forbid one inside the window. If the "
        "calendar cannot be read, the default is to take no new trades until it "
        "can be.",
        body,
    ),
    *shot("news.png"),
    Paragraph(
        "The Upcoming news page: the week's releases with impact, forecast and "
        "previous values, and — per release — what the account's news rule says "
        "about it.",
        caption,
    ),
    Paragraph("5 — Account rotation", h1),
    Paragraph(
        "Accounts can take turns trading. The trader may group copy accounts into "
        "bins; one bin trades at a time while the others rest — a resting account "
        "takes no new trades, and any copies it still holds are managed to their "
        "natural close, never abandoned. The handover to the next bin happens by "
        "hand, or — if the trader ticks it — by itself when the configured period "
        "(counted in calendar days) is up, and only at a moment the outgoing bin "
        "is flat.",
        body,
    ),
    Paragraph(
        "Rotation exists for two reasons a reviewing firm will recognise: it "
        "limits how much of the trader's fleet one bad week can touch, and it "
        "keeps each account's inactivity clock fresh — firms commonly close "
        "accounts unused for around 30 days — through the trader's ordinary "
        "trading itself, so no throwaway “heartbeat” trades are ever placed for "
        "activity's sake. The rotation machinery schedules which accounts receive "
        "the trader's trades; like everything else in the application, it never "
        "originates one. Accounts left out of the rotation are untouched by it.",
        body,
    ),
    Paragraph("6 — Properties relevant to a reviewing firm", h1),
    b(
        "<b>No autonomous trade origination.</b> There is no code path from market "
        "data to a new position. The only inputs that create a trade are a human's "
        "manual trade in their own terminal (copy mode) or a human-submitted ticket "
        "(direct mode)."
    ),
    b(
        "<b>All automation is one-sided.</b> Sizing, mirroring, breakeven moves, "
        "rotation and guard interventions execute or restrict the human's decision; "
        "none of them can increase exposure beyond what the trader asked for."
    ),
    b(
        "<b>The trader's own accounts only.</b> The application drives terminals "
        "installed and logged in on the trader's machine. It is single-operator "
        "software — not a signal service, not account management for third "
        "parties."
    ),
    b(
        "<b>Deliberate live-trading friction.</b> The application runs against demo "
        "accounts freely, but live trading is a deliberate, explicit choice: live "
        "mode and live-account logins require typed confirmation, each account must "
        "individually be allowed to trade live, and a dry-run mode exists that logs "
        "what would be done without sending anything."
    ),
    b(
        "<b>A visible kill switch.</b> “Halt all” sits in the title bar on every "
        "page and stops all copying at once; individual accounts can be paused or "
        "detached at any time."
    ),
    b(
        "<b>Honest bookkeeping.</b> Trade history, guard actions and logs are kept "
        "locally and shown in the application; nothing is hidden from the operator, "
        "and nothing is sent anywhere — the application has no server side and "
        "phones nothing home. Its only network contacts are the trader's own "
        "brokers and the public news feed."
    ),
    Spacer(1, 10),
    Paragraph(
        "<i>In one sentence: the trades are the trader's — discretionary, "
        "human-initiated, human-reasoned — and the application exists to place "
        "them conveniently across the trader's own accounts and to enforce the "
        "trader's own risk limits more reliably than willpower alone.</i>",
        body,
    ),
]


def _page(canvas, doc):  # type: ignore[no-untyped-def]
    canvas.saveState()
    canvas.setFont("Helvetica", 7.5)
    canvas.setFillColor(MUTED)
    canvas.drawString(20 * mm, 10 * mm, "Copier — functional overview")
    canvas.drawRightString(A4[0] - 20 * mm, 10 * mm, f"page {doc.page}")
    canvas.restoreState()


doc = BaseDocTemplate(
    str(OUT),
    pagesize=A4,
    leftMargin=20 * mm,
    rightMargin=20 * mm,
    topMargin=16 * mm,
    bottomMargin=18 * mm,
    title="Copier — functional overview",
    author="Copier",
)
frame = Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height, id="main")
doc.addPageTemplates([PageTemplate(id="page", frames=[frame], onPage=_page)])
doc.build(story)
print(f"wrote {OUT} · version {VERSION} · {TODAY}")
