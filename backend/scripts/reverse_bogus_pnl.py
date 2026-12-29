"""Claw back profit the platform booked from a fill it should never have made.

A fill at a price the server never validated is not a trade, it is a bug
paying out. The money has to come back, but a bare negative ADJUSTMENT is the
wrong instrument for it:

  • ADJUSTMENT with a negative amount is how an admin "Deduct Fund" is
    recorded, so the accounts dashboard counts it in TOTAL WITHDRAWALS — the
    clawback would show up as the client having taken money out;
  • REVERSAL is in `REALISED_PNL_TYPES`, so it nets the bogus profit back out
    of every P&L read that sums wallet transactions, which is what should
    happen: the profit never existed.

Known limitation: the accounts dashboard and the Scripts tab compute P&L from
`Position.realized_pnl`, NOT from wallet transactions, so the bogus figure
keeps showing there against the symbol. This script deliberately does not
touch the positions — rewriting booked trade history is a separate decision.

DRY RUN by default. Pass --apply to write.

  python -m scripts.reverse_bogus_pnl --user G3RVM6 --symbol 1000000BOB --symbol EPIC
  python -m scripts.reverse_bogus_pnl --user G3RVM6 --symbol 1000000BOB --symbol EPIC \
      --amount 1099909.60 --reason "zero-quote fill exploit" --apply
"""

from __future__ import annotations

import argparse
import asyncio
from decimal import Decimal

from bson.decimal128 import Decimal128

from app.core.database import init_database
from app.models.position import Position, PositionStatus
from app.models.transaction import (
    TransactionStatus,
    TransactionType,
    WalletTransaction,
)
from app.models.user import User
from app.models.wallet import Wallet
from app.utils.decimal_utils import quantize_money, to_decimal

ZERO = Decimal("0")


def _refuse(avail: Decimal, booked: Decimal, want: Decimal) -> str | None:
    """Why this clawback must not happen, or None if it may.

    Every case refuses instead of clamping. A silent clamp on a money path is
    how you discover months later that the wrong sum moved.
    """
    if want <= ZERO:
        return "nothing to reverse"
    if booked <= ZERO:
        return "those symbols booked no profit for this user — check the --symbol list"
    if want > booked:
        return f"REFUSED: only {booked:,.2f} was ever booked from those symbols"
    if want > avail:
        return (
            f"REFUSED: balance is {avail:,.2f}; reversing {want:,.2f} would push it "
            f"negative, which a wallet must never be. The gap is usually brokerage "
            f"already charged on the bogus fills — pass an explicit --amount."
        )
    return None


async def _run(code: str, symbols: list[str], amount: Decimal | None, reason: str, apply: bool) -> int:
    await init_database()

    user = await User.find_one({"user_code": code})
    if user is None:
        print(f"!! no user with code {code}")
        return 1
    wallet = await Wallet.find_one({"user_id": user.id})
    if wallet is None:
        print(f"!! {code} has no wallet")
        return 1

    rows = await Position.find(
        {
            "user_id": user.id,
            "status": PositionStatus.CLOSED.value,
            "instrument.symbol": {"$in": symbols},
        }
    ).to_list()
    booked = quantize_money(sum((to_decimal(p.realized_pnl) for p in rows), ZERO))

    print(f"user              {code}  {user.full_name}")
    print(f"symbols           {', '.join(symbols)}")
    print(f"closed positions  {len(rows)}")
    for p in sorted(rows, key=lambda r: r.closed_at or r.created_at):
        print(
            f"    {p.closed_at:%d-%b %H:%M}  {p.instrument.symbol:<13} "
            f"qty={p.opening_quantity:<8} avg={p.avg_price} close={p.ltp} "
            f"pnl={to_decimal(p.realized_pnl):>14,.2f}"
        )

    avail = to_decimal(wallet.available_balance)
    want = quantize_money(amount) if amount is not None else booked
    print(f"\nbooked from those {booked:>16,.2f}")
    print(f"available_balance {avail:>16,.2f}")
    print(f"asking to reverse {want:>16,.2f}\n")

    refusal = _refuse(avail, booked, want)
    if refusal:
        print(f"!! {refusal}")
        return 1

    new_avail = quantize_money(avail - want)
    print(f"available_balance {avail:>16,.2f}  ->  {new_avail:>16,.2f}")
    print(f"ledger row        REVERSAL {-want:,.2f}  (reference_type=MANUAL)")

    if not apply:
        print("\nDRY RUN — nothing written. Re-run with --apply to commit.")
        return 0

    # Version-guarded like every other wallet write: a concurrent close must
    # not lose to this, or the balance it computed is stale.
    res = await Wallet.get_motor_collection().update_one(
        {"_id": wallet.id, "version": wallet.version},
        {
            "$set": {"available_balance": Decimal128(str(new_avail))},
            "$inc": {"version": 1},
        },
    )
    if res.modified_count != 1:
        print("\n!! wallet changed underneath this script — nothing written. Re-run.")
        return 1

    await WalletTransaction(
        user_id=user.id,
        transaction_type=TransactionType.REVERSAL,
        amount=Decimal128(str(-want)),
        balance_before=Decimal128(str(avail)),
        balance_after=Decimal128(str(new_avail)),
        reference_type="MANUAL",
        narration=f"Reversal of profit booked from an invalid fill ({reason})",
        status=TransactionStatus.COMPLETED,
    ).insert()

    print("\nDONE — wallet updated and ledger row written.")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--user", required=True, help="user_code, e.g. G3RVM6")
    ap.add_argument("--symbol", action="append", required=True,
                    help="symbol the bogus fills were on; repeat for several")
    ap.add_argument("--amount", type=Decimal, default=None,
                    help="how much to reverse; defaults to everything those symbols booked")
    ap.add_argument("--reason", default="invalid fill",
                    help="short phrase stored in the ledger narration")
    ap.add_argument("--apply", action="store_true", help="actually write (default: dry run)")
    a = ap.parse_args()
    raise SystemExit(asyncio.run(_run(a.user, a.symbol, a.amount, a.reason, a.apply)))


if __name__ == "__main__":
    main()
