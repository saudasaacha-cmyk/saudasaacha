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

from datetime import datetime, timedelta
from typing import Any

from beanie import PydanticObjectId
from bson import ObjectId
from bson.errors import InvalidId

from app.models.transaction import WalletTransaction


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


def _parse_iso(v: Any) -> datetime | None:
    """`closed_at` is an ISO string on an API row and a datetime on an event."""
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None


def _settled_stamps(settlements: list[dict[str, Any]]) -> list[tuple[str, datetime]]:
    return [
        (s["script"], _naive(s["_at"]))
        for s in settlements
        if s.get("_at") is not None and s.get("script")
    ]


def _is_settled(
    script: Any,
    at: datetime,
    stamps: list[tuple[str, datetime]],
    window_sec: int,
) -> bool:
    return any(
        sc == script and abs((at - st).total_seconds()) <= window_sec
        for sc, st in stamps
    )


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

    The returned total is what the house ABSORBED. Dues carried against the
    client are listed in the rows but excluded, since the house is not out of
    pocket for those. Recoveries are netted off only when they reverse a
    close-ordering phantom (`reference_type=CLOSE`) — one booked while a
    sibling position still held the covering margin, which the house never
    really ate. A MANUAL recovery is money collected back afterwards and is
    NOT netted off: the house did absorb it at the time, and netting it would
    silently cut the shortfall out of whichever period the recovery landed in,
    breaking the one identity every surface now relies on —

        P&L  +  settlement  =  balance movement

    This mirrors `accounts_dashboard_service._written_off_in_window`, which
    draws the same distinction; the two must agree.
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
        elif (
            kind == "SETTLEMENT_OUTSTANDING_RECOVERY"
            and getattr(t, "reference_type", None) == "CLOSE"
        ):
            absorbed -= amt
        out.append({
            "time": _fmt_dt(t.created_at),
            "_at": t.created_at,   # raw, for `mark_settled_rows`
            "kind": _SETTLEMENT_LABEL.get(kind, kind),
            "script": symbols.get(str(t.reference_id), ""),
            "ticket_id": str(t.reference_id)[-8:] if t.reference_id else "",
            "amount": amt,
        })
    # A phantom netted in this window whose booking fell in an earlier one
    # would otherwise print a negative "house paid" on a client's PDF.
    return out, round(max(absorbed, 0.0), 2)


SETTLED_REMARK = "Settled — short margin"


def mark_settled_rows(
    closed_rows: list[dict[str, Any]],
    settlements: list[dict[str, Any]],
    window_sec: int = 5,
) -> int:
    """Stamp `SETTLED_REMARK` on every closed row the wallet could not fully pay.

    Matched on (script, close time) rather than id, deliberately. The
    settlement row references the ORDER; a closed row references its FIFO
    trade leg; and the two ids are minted microseconds apart so they differ in
    the last character (`…54c2` vs `…54c3`). A single close also splits into
    one row per FIFO leg — the 22-Dec BTCUSD close is three rows against one
    settlement — so there is no one-to-one id to join on anyway. Every leg of
    that close is short-margin, so every leg gets the remark.

    `window_sec` absorbs the gap between the fill and the ledger write (0.16 s
    on the 22-Dec close); it is not a fuzzy match on unrelated trades, because
    the script has to agree too.

    Returns how many rows were marked, so a caller can log it.
    """
    stamps = _settled_stamps(settlements)
    if not stamps:
        return 0

    marked = 0
    for row in closed_rows:
        if row.get("type") != "Close" or row.get("comment"):
            continue  # money rows, and rows already carrying a remark
        try:
            at = datetime.strptime(row.get("time", ""), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if _is_settled(row.get("script"), at, stamps, window_sec):
            row["comment"] = SETTLED_REMARK
            marked += 1
    return marked


async def mark_settled_blotter(
    user_id: Any,
    rows: list[dict[str, Any]],
    window_sec: int = 5,
) -> int:
    """Stamp `settled` on FIFO closed-blotter rows the wallet could not pay.

    The web Closed tab, not the PDF. Both the user's blotter and the admin's
    read the same rows from `_format_closed_fifo_rows` / the user mapping, so
    one call in each route puts the same mark in front of the client and the
    desk arguing with them.

    Matched exactly as `mark_settled_rows` does, and for the same reasons —
    see its docstring. Only the row shape differs: `symbol` and an ISO
    `closed_at` here, against `script` and a formatted `time` there.

    One query, bounded to the page's own span, so paging a long history does
    not drag the whole ledger along.
    """
    times = [_naive(_parse_iso(r.get("closed_at"))) for r in rows]
    times = [t for t in times if t is not None]
    if not times:
        return 0
    pad = timedelta(seconds=window_sec)
    txs = await WalletTransaction.find({
        "user_id": PydanticObjectId(str(user_id)),
        "transaction_type": {"$in": list(SETTLEMENT_TYPES)},
        "created_at": {"$gte": min(times) - pad, "$lte": max(times) + pad},
    }).to_list()
    settlements, _absorbed = await settlement_rows(txs)
    stamps = _settled_stamps(settlements)
    if not stamps:
        return 0

    marked = 0
    for row in rows:
        at = _naive(_parse_iso(row.get("closed_at")))
        if at is None:
            continue
        if _is_settled(row.get("symbol"), at, stamps, window_sec):
            row["settled"] = True
            marked += 1
    return marked
