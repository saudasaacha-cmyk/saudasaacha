"""One copy of the display-side bid/ask spread math.

Three separate paths widen a quote before a client sees it — the per-user hub
frames (`ws_hub.MarketTickHub._frame_for_ws`), the WS snapshot / pump frames
(`market_ws._apply_user_spread`) and the REST seed the instruments panel
renders first (`/user/instruments/quotes/batch`). They had two copies of this
arithmetic between them and the REST one had none at all, which is how a
`spreadHiddenFromFeed` fix could land in some frames and not others: the panel
showed the real book, then a tick overwrote it with the spread one.

Display only. The matching engine takes its markup off the LTP, which this
never touches — that separation is what lets `spreadHiddenFromFeed` publish a
real book and still charge the spread.
"""

from __future__ import annotations

from typing import Any

__all__ = ["apply_display_spread"]


def apply_display_spread(
    quote: dict[str, Any], cfg: dict[str, Any] | None
) -> dict[str, Any]:
    """Return `quote` with bid/ask moved to the configured spread.

    `cfg` is ``{"pips": float, "type": "fixed"|"floating", "hidden": bool}``.
    Returns the quote UNCHANGED — the same object, not a copy — whenever no
    adjustment applies, so a caller can cheaply tell "nothing happened".

        fixed     → bid = ltp - pips/2, ask = ltp + pips/2, exchange book ignored
        floating  → keep the live book while it is wider than pips, else widen
        hidden    → publish the book untouched; the fill still gets marked up

    A non-positive `pips` or `ltp` is "no spread configured", not an error:
    admins opt out by leaving the field blank.
    """
    if not cfg or cfg.get("hidden"):
        return quote
    try:
        pips = float(cfg.get("pips") or 0)
        ltp = float(quote.get("ltp") or 0)
    except (TypeError, ValueError):
        return quote
    if pips <= 0 or ltp <= 0:
        return quote

    half = pips / 2.0
    if str(cfg.get("type") or "fixed").lower() != "floating":
        return {**quote, "bid": round(ltp - half, 8), "ask": round(ltp + half, 8)}

    try:
        live_bid = float(quote.get("bid") or 0)
        live_ask = float(quote.get("ask") or 0)
    except (TypeError, ValueError):
        live_bid = live_ask = 0.0
    live_spread = (live_ask - live_bid) if (live_bid > 0 and live_ask > 0) else 0.0
    if live_spread < pips:
        return {**quote, "bid": round(ltp - half, 8), "ask": round(ltp + half, 8)}
    return quote
