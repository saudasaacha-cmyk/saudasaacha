"""User ledger — wallet transactions formatted as a running ledger.

Each row carries:
  • `type` — machine-readable transaction_type (DEPOSIT, CHARGES,
    PNL, SETTLEMENT_OUTSTANDING_BOOKED, …) for the UI to colour-code
  • `is_settlement` — fast flag so the row stands out in the table
  • `label` — human-readable category (e.g. "Brokerage", "Trade loss",
    "Settlement booked") that the user reads at a glance
  • `particulars` — long-form description with the underlying narration
  • `debit` / `credit` — split signed amount into the two columns
  • `balance` — available_balance after this txn (continuous across rows)

The aggregate fields the dashboard cards lean on:
  • `opening_balance` — first row's balance_before
  • `closing_balance` — last row's balance_after
  • `total_settlement_booked` — shortfall booked over this window
    (SETTLEMENT_OUTSTANDING_BOOKED + SETTLEMENT_WRITEOFF, less any
    close-ordering phantom netted back), so the user sees the
    SETTLEMENT total prominently even if the ledger spans multiple
    trades.
  • `total_realised_pnl` — the CASH view of the trade result over this
    window: what actually moved through the wallet, phantom-settlement
    recoveries included. Reported BESIDE the shortfall above, never with
    it folded in — `P&L + settlement = balance movement`.

Both aggregates cover the whole window, not just the rows returned:
`limit` and `types` shape the table, not the totals.

Sanitisation: admin-internal transactions (REVERSAL of reopens,
SETTLEMENT_OUTSTANDING_RECOVERY from reopen unwinds, manual ADJUSTMENT
corrections) get their narrations stripped of internal terminology
("Reopen", "admin user code", "STOP_OUT", etc.) and shown to the user
as generic "Trade adjustment" rows so the user doesn't see when an
admin has corrected a position. Symbol is preserved so the user can
identify which instrument the row relates to.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Query

from app.core.dependencies import CurrentUser
from app.models.transaction import TransactionType, WalletTransaction
from app.schemas.common import APIResponse
from app.utils.decimal_utils import to_decimal

router = APIRouter(prefix="/ledger", tags=["user-ledger"])


# Human-readable label for each transaction type. Kept locally so the
# wording can iterate without a frontend deploy.
_LABELS: dict[TransactionType, str] = {
    TransactionType.DEPOSIT: "Deposit",
    TransactionType.WITHDRAWAL: "Withdrawal",
    TransactionType.TRADE: "Trade",
    TransactionType.BROKERAGE: "Brokerage",
    TransactionType.CHARGES: "Brokerage / charges",
    TransactionType.PNL: "Realised P&L",
    TransactionType.ADJUSTMENT: "Adjustment",
    TransactionType.BONUS: "Bonus credit",
    TransactionType.PENALTY: "Penalty debit",
    TransactionType.PROMO: "Promo credit",
    TransactionType.INTER_USER: "Inter-user transfer",
    # REVERSAL gets a neutral label on the user side. Internally a
    # REVERSAL row is written when an admin reopens a closed position,
    # but the user doesn't need to know that — to them it's just a
    # trade-side adjustment that brings the ledger back in line.
    TransactionType.REVERSAL: "Trade adjustment",
    TransactionType.PNL_SHARING_PAYOUT: "P&L sharing payout",
    TransactionType.PNL_SHARING_RECEIPT: "P&L sharing receipt",
    TransactionType.SETTLEMENT_OUTSTANDING_BOOKED: "Settlement booked",
    TransactionType.SETTLEMENT_OUTSTANDING_RECOVERY: "Settlement recovered",
    # Phrased as "settled", not "written off": to the client this row is the
    # answer to "my loss was bigger than my account — where did the rest go?",
    # and nothing is owed on it. It carries no cash (balance_before equals
    # balance_after), which is exactly why the balance appears to stop dead at
    # zero with no explanation when the row is hidden.
    TransactionType.SETTLEMENT_WRITEOFF: "Settled (short margin)",
}

# Both ways a shortfall can be recorded. WRITEOFF is the default (the house
# absorbs it); BOOKED is the same money carried as a debt instead. Either one
# means the same thing to the client — the loss ran past the balance — so the
# ledger treats them alike.
_SHORTFALL_TYPES: frozenset[TransactionType] = frozenset({
    TransactionType.SETTLEMENT_OUTSTANDING_BOOKED,
    TransactionType.SETTLEMENT_WRITEOFF,
})

_SHORTFALL_TYPE_NAMES: frozenset[str] = frozenset(t.value for t in _SHORTFALL_TYPES)

# Trade result the wallet actually paid, as opposed to what was booked.
_CASH_PNL_TYPE_NAMES: frozenset[str] = frozenset({
    TransactionType.PNL.value,
    TransactionType.CHARGES.value,
})


async def _window_totals(
    user_id: Any,
    date_q: dict[str, Any] | None,
) -> tuple[Decimal, Decimal]:
    """Cash-view realised P&L and net settlement booked for the whole window.

    Aggregated independently of the returned row list on purpose: `rows` is
    capped at `limit` and the ledger page filters it down to money movements,
    so a total summed from those rows silently truncates the moment an account
    outgrows one page — and reads 0 for P&L whenever the type filter is on.

    A `reference_type=CLOSE` recovery is a close-ordering phantom: booked while
    a sibling position still held the covering margin, netted back the moment
    that margin freed. It DOES debit the wallet, so the cash view owes it, and
    it cancels its own booking rather than standing as a shortfall. A MANUAL
    recovery is money collected back afterwards and is left alone on both
    counts. Same distinction as `tradebook_builder.settlement_rows` and
    `accounts_dashboard_service._written_off_in_window` — all three must agree,
    or `P&L + settlement = balance movement` stops holding.
    """
    match: dict[str, Any] = {"user_id": user_id}
    if date_q:
        match["created_at"] = date_q
    grouped = await WalletTransaction.aggregate([
        {"$match": match},
        {"$group": {
            "_id": {"t": "$transaction_type", "r": "$reference_type"},
            "amount": {"$sum": {"$toDecimal": "$amount"}},
        }},
    ]).to_list()

    pnl = Decimal("0")
    booked = Decimal("0")
    for g in grouped:
        key = g.get("_id") or {}
        amt = to_decimal(g["amount"])
        ttype = key.get("t")
        if ttype in _CASH_PNL_TYPE_NAMES:
            pnl += amt
        elif ttype in _SHORTFALL_TYPE_NAMES:
            booked += abs(amt)
        elif (
            ttype == TransactionType.SETTLEMENT_OUTSTANDING_RECOVERY.value
            and key.get("r") == "CLOSE"
        ):
            pnl += amt
            booked -= abs(amt)
    # A phantom netted in this window whose booking fell in an earlier one
    # would otherwise render a negative shortfall on the card.
    return pnl, max(booked, Decimal("0"))


# Manual balance changes an ADMIN makes on a user's wallet (the admin
# `wallet-adjust` action defaults to ADJUSTMENT and also offers BONUS / PENALTY
# / PROMO). To the user these are simply money the admin put in or took out, so
# the ledger relabels them by direction — "Deposit by admin" for a credit,
# "Withdrawal by admin" for a debit — instead of the internal type name.
_ADMIN_MANUAL_TYPES: frozenset[TransactionType] = frozenset({
    TransactionType.ADJUSTMENT,
    TransactionType.BONUS,
    TransactionType.PENALTY,
    TransactionType.PROMO,
})


# Words / patterns that leak internal admin actions into the user's
# ledger. When any of these appears in a row's narration on a sensitive
# transaction type (REVERSAL / ADJUSTMENT / SETTLEMENT_OUTSTANDING_*),
# we strip the original narration and emit a generic replacement.
_LEAK_PATTERNS = re.compile(
    r"(reopen|stop[\s_-]?out|reopened by|admin |unwind|over-credit|"
    r"double-count|counter-reversal|by ADM\d+|by SUP\d+|by BRK\d+|"
    r"ADM\d+|SUP\d+|BRK\d+|closed by [A-Z_]+)",
    re.IGNORECASE,
)

# Extracts an instrument symbol from a narration like
# "Reopen DIVISLAB26MAYFUT — reverse cash portion only ..." or
# "Realized loss on NIFTY26MAY23950CE close" — anything in CAPS with
# digits, optionally ending in CE/PE/FUT. Used to preserve the
# user-visible identifier when we strip the rest of the line.
_SYMBOL_RE = re.compile(r"\b([A-Z]+\d[A-Z0-9]*(?:CE|PE|FUT)?)\b")


def _sanitize_narration(t: WalletTransaction) -> str:
    """Return a user-safe narration for the ledger row.

    Most transaction types pass through unchanged — DEPOSIT, CHARGES,
    PNL, SETTLEMENT_OUTSTANDING_BOOKED all carry information the user
    legitimately needs. Only the admin-internal types get rewritten:

      • REVERSAL — used both for SL/TP-bracket close reversals AND for
        admin reopens. We can't distinguish them from the row alone,
        so both get the generic "Trade adjustment" line.
      • ADJUSTMENT — used for manual admin corrections (wallet credits,
        bug fixes). Show as generic "Adjustment" unless it's a
        user-facing deposit narration (which keeps DEPOSIT type).
      • SETTLEMENT_OUTSTANDING_RECOVERY — written when settlement debt
        clears either against a deposit OR via a reopen unwind. The
        deposit-driven recovery is fine to surface; the reopen-driven
        one leaks the admin action and gets scrubbed.
    """
    raw = t.narration or ""
    ttype = t.transaction_type

    if ttype not in (
        TransactionType.REVERSAL,
        TransactionType.ADJUSTMENT,
        TransactionType.SETTLEMENT_OUTSTANDING_RECOVERY,
    ):
        return raw

    if not _LEAK_PATTERNS.search(raw):
        # No admin-action terminology in the narration; safe to keep.
        return raw

    # Pull the symbol so the user can still identify which instrument
    # the adjustment relates to (otherwise the row looks orphan).
    sym_match = _SYMBOL_RE.search(raw)
    sym = sym_match.group(1) if sym_match else None

    if ttype == TransactionType.REVERSAL:
        return f"Trade adjustment — {sym}" if sym else "Trade adjustment"
    if ttype == TransactionType.SETTLEMENT_OUTSTANDING_RECOVERY:
        return "Settlement adjustment"
    # ADJUSTMENT
    return "Adjustment"


@router.get("", response_model=APIResponse[dict])
async def ledger(
    user: CurrentUser,
    from_date: datetime | None = None,
    to_date: datetime | None = None,
    limit: int = Query(default=200, le=1000),
    types: str | None = Query(
        default=None,
        description="Comma-separated transaction_type filter (e.g. "
        "DEPOSIT,WITHDRAWAL,SETTLEMENT_OUTSTANDING_BOOKED). Omit for all types.",
    ),
):
    q: dict[str, Any] = {"user_id": user.id}
    date_q: dict[str, Any] | None = None
    if from_date or to_date:
        date_q = {}
        if from_date:
            date_q["$gte"] = from_date
        if to_date:
            date_q["$lte"] = to_date
        q["created_at"] = date_q
    # Optional server-side type filter. The user ledger page requests only
    # DEPOSIT / WITHDRAWAL / SETTLEMENT_* so those rows can't be crowded out of
    # the `limit` window by a busy account's TRADE / BROKERAGE / PNL rows.
    # Backward-compatible: no `types` param → every transaction type as before.
    if types:
        wanted = [x.strip() for x in types.split(",") if x.strip()]
        if wanted:
            q["transaction_type"] = {"$in": wanted}
    rows = await WalletTransaction.find(q).sort("+created_at").limit(limit).to_list()

    realised_pnl, total_settlement_booked = await _window_totals(user.id, date_q)

    out = []
    opening = None
    closing = None
    for t in rows:
        d = float(str(t.amount))
        if opening is None:
            opening = float(str(t.balance_before))
        closing = float(str(t.balance_after))

        is_settlement = t.transaction_type in _SHORTFALL_TYPES

        label = _LABELS.get(t.transaction_type, t.transaction_type.value)
        # Admin manual wallet changes → show as a plain admin-initiated
        # deposit / withdrawal, chosen by the sign of the amount.
        if t.transaction_type in _ADMIN_MANUAL_TYPES:
            label = "Deposit by admin" if d > 0 else "Withdrawal by admin"
        particulars = _sanitize_narration(t)

        out.append(
            {
                "id": str(t.id),
                "date": t.created_at,
                "type": t.transaction_type.value,
                "label": label,
                "is_settlement": is_settlement,
                "particulars": particulars,
                "debit": -d if d < 0 else 0.0,
                "credit": d if d > 0 else 0.0,
                "balance": float(str(t.balance_after)),
                "reference_type": t.reference_type,
                "reference_id": t.reference_id,
            }
        )
    return APIResponse(
        data={
            "rows": out,
            "opening_balance": opening or 0.0,
            "closing_balance": closing or 0.0,
            "total_settlement_booked": float(total_settlement_booked),
            "total_realised_pnl": float(realised_pnl),
            "count": len(out),
        }
    )
