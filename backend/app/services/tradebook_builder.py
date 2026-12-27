"""Shared FIFO tradebook rows.

The SINGLE source both the user and the admin "Full Tradebook" PDFs render for
their closed-trade section. It is the EXACT same FIFO reconstruction the app's
Closed tab uses (``position_service.list_closed_trade_events_fifo``), so the
PDF matches the Closed tab **entry-by-entry** with the **same net P&L** — no
average-cost drift, no "tradebook aur closed-trade alag" mismatch.

Why not the per-``Trade.pnl_inr`` list the reports used before: ``pnl_inr`` is
booked off the NETTED position's weighted-average price, while the Closed tab
walks a FIFO queue (sell matched to the oldest buy lot). Totals agree only for
fully-flat positions; per-row entry price + P&L attribution diverged. Rendering
the FIFO events makes every row identical to what the user sees in the app.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from bson import ObjectId
from bson.errors import InvalidId


def _fmt_dt(dt: datetime | None) -> str:
    # Identical to the format both reports.py files already use, so nothing
    # else on the PDF shifts.
    if dt is None:
        return ""
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _naive(dt: datetime | None) -> datetime | None:
    """Strip tz so a tz-aware query bound and a tz-naive stored close time
    compare cleanly (everything here is UTC)."""
    return dt.replace(tzinfo=None) if (dt is not None and dt.tzinfo is not None) else dt


async def fifo_closed_rows(
    user_id: Any, from_date: datetime | None, to_date: datetime | None
) -> tuple[list[dict[str, Any]], float, float]:
    """Return ``(closed_rows, net_pnl, sum_brokerage)`` for the tradebook PDF.

    Rows are the FIFO closed-trade events whose CLOSE falls inside
    ``[from_date, to_date]`` (the FIFO basis is still computed over the user's
    full trade history, so a sell inside the window pairs against its real
    earlier buy). Each row carries every key both PDF builders read (superset;
    the user builder ignores the extra ``open_time`` / ``open_com``).

    ``net_pnl`` is Σ gross P&L — the SAME per-row figure the Closed tab shows
    (``realized_pnl = gross``, brokerage listed separately).
    """
    from app.services import position_service

    # limit huge → every event (the function itself caps input trades at 3000).
    events, _total = await position_service.list_closed_trade_events_fifo(
        user_id, skip=0, limit=1_000_000
    )

    lo = _naive(from_date)
    hi = _naive(to_date)
    rows: list[dict[str, Any]] = []
    net_pnl = 0.0
    sum_brokerage = 0.0

    for ev in events:
        closed_at = ev.get("closed_at")
        c = _naive(closed_at)
        if lo is not None and c is not None and c < lo:
            continue
        if hi is not None and c is not None and c > hi:
            continue

        inst = ev["instrument"]
        entry = float(ev["entry_price"])
        close = float(ev["close_price"])
        qty = float(ev["qty"])
        gross = float(ev["gross_pnl"])
        brk = float(ev["brokerage"])
        net_pnl += gross
        sum_brokerage += brk

        rows.append(
            {
                "time": _fmt_dt(closed_at),
                "type": "Close",
                "ticket_id": str(ev.get("_row_id") or "")[-8:],
                "script": inst.symbol,
                "amount": f"{qty:,.2f}",
                "type_detail": ev["opened_side"],
                "open_time": _fmt_dt(ev.get("opened_at")),
                "open_price": f"{entry:,.2f}",
                "close_price": f"{close:,.2f}",
                "dp_wd_aj": "",
                "brokerage": brk,
                "commission": brk,
                "open_com": brk,
                "total_pnl": gross,
                "comment": (
                    "Weekly settlement"
                    if ev.get("close_reason") == "WEEKLY_SETTLEMENT"
                    else ""
                ),
            }
        )

    return rows, round(net_pnl, 2), round(sum_brokerage, 2)


# ── Settlement (short margin) ───────────────────────────────────────
# Rows for the trade book's closing section, and the figure that reconciles
# it: when a losing close is bigger than the wallet can pay, the wallet floors
# at zero and the shortfall is booked separately. Those rows never move cash,
# so a reader comparing "P&L" against the balance finds a gap exactly this
# size and concludes the report is broken. CL02250047 on 22-Dec: a Rs 81,930
# BTCUSD loss against Rs 14,140.76 of balance left Rs 67,789.24 here.
SETTLEMENT_TYPES: tuple[str, ...] = (
    "SETTLEMENT_WRITEOFF",
    "SETTLEMENT_OUTSTANDING_BOOKED",
    "SETTLEMENT_OUTSTANDING_RECOVERY",
)

# What each row means in the client's words, not the ledger's.
_SETTLEMENT_LABEL = {
    "SETTLEMENT_WRITEOFF": "House paid",
    "SETTLEMENT_OUTSTANDING_BOOKED": "Carried as dues",
    "SETTLEMENT_OUTSTANDING_RECOVERY": "Recovered",
}


async def settlement_rows(txs: list[Any]) -> tuple[list[dict[str, Any]], float]:
    """Settlement rows for the period, newest last, plus the net shortfall.

    `txs` is the wallet-transaction list the caller already fetched for the
    same window — no second query for them. Script names come from one batched
    Order lookup, because `narration` carries the symbol only as prose and
    parsing it back out would break the first time the wording changes.

    The returned total is what the house ABSORBED (write-offs net of anything
    later recovered); dues carried against the client are listed in the rows
    but excluded, since the house is not out of pocket for those.
    """
    from app.models.order import Order

    rows = [t for t in txs if getattr(t.transaction_type, "value", t.transaction_type)
            in SETTLEMENT_TYPES]
    if not rows:
        return [], 0.0

    # `reference_id` is a str on the transaction but Order._id is an ObjectId,
    # so the lookup has to convert or it silently matches nothing and every
    # script column renders blank.
    order_ids = []
    for t in rows:
        if getattr(t, "reference_type", None) != "ORDER" or not t.reference_id:
            continue
        try:
            order_ids.append(ObjectId(str(t.reference_id)))
        except (InvalidId, TypeError):
            continue
    symbols: dict[str, str] = {}
    if order_ids:
        for o in await Order.find({"_id": {"$in": order_ids}}).to_list():
            symbols[str(o.id)] = o.instrument.symbol

    out: list[dict[str, Any]] = []
    absorbed = 0.0
    for t in sorted(rows, key=lambda r: r.created_at):
        kind = getattr(t.transaction_type, "value", t.transaction_type)
        amt = abs(float(str(t.amount)))
        if kind == "SETTLEMENT_WRITEOFF":
            absorbed += amt
        elif kind == "SETTLEMENT_OUTSTANDING_RECOVERY":
            absorbed -= amt
        out.append({
            "time": _fmt_dt(t.created_at),
            "kind": _SETTLEMENT_LABEL.get(kind, kind),
            "script": symbols.get(str(t.reference_id), ""),
            "ticket_id": str(t.reference_id)[-8:] if t.reference_id else "",
            "amount": amt,
        })
    return out, round(absorbed, 2)
