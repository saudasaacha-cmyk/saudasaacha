"""Recover a shortfall the house absorbed, once the client has funds again.

When a losing close is bigger than the wallet can pay, the wallet floors at
zero and the shortfall goes to `Wallet.total_written_off` — the house eats it,
and nothing ever recovers it (that is what negative-balance protection means).
`settlement_outstanding` is the recoverable bucket and is netted off the next
deposit automatically; `total_written_off` is NOT, by design.

So reclaiming one is a deliberate, manual act: the client was forgiven a debt
and is now being asked to pay it after all. That is a commercial decision, not
a correction, and the client has to be told. This script exists so the act is
done correctly rather than as a bare `ADJUSTMENT`:

  • a plain ADJUSTMENT moves the cash but leaves `total_written_off` standing,
    so the dashboard, the Users list and the new trade-book settlement section
    all keep reporting the house as out of pocket for money it got back;
  • a SETTLEMENT_OUTSTANDING_RECOVERY row moves the cash AND decrements
    `total_written_off`, so every one of those reads correctly afterwards.

DRY RUN by default. Pass --apply to write.

  python -m scripts.recover_writeoff --user CL02250047
  python -m scripts.recover_writeoff --user CL02250047 --amount 84935.67 --apply
"""

from __future__ import annotations

import argparse
import asyncio
from decimal import Decimal

from bson.decimal128 import Decimal128

from app.core.database import init_database
from app.models.transaction import (
    TransactionStatus,
    TransactionType,
    WalletTransaction,
)
from app.models.user import User
from app.models.wallet import Wallet
from app.utils.decimal_utils import quantize_money, to_decimal

ZERO = Decimal("0")


def _refuse(avail: Decimal, written: Decimal, want: Decimal) -> str | None:
    """Why this recovery must not happen, or None if it may.

    Each case refuses rather than clamping: a silent clamp on a money path is
    how you find out months later that the wrong sum moved.
    """
    if want <= ZERO:
        return "nothing to recover"
    if want > written:
        return f"REFUSED: only {written:,.2f} was ever written off for this user"
    if want > avail:
        return (f"REFUSED: balance is {avail:,.2f}; recovering {want:,.2f} would "
                f"push it negative, which a wallet must never be")
    return None


async def _run(code: str, amount: Decimal | None, apply: bool) -> int:
    await init_database()

    user = await User.find_one({"user_code": code})
    if user is None:
        print(f"!! no user with code {code}")
        return 1
    wallet = await Wallet.find_one({"user_id": user.id})
    if wallet is None:
        print(f"!! {code} has no wallet")
        return 1

    avail = to_decimal(wallet.available_balance)
    written = to_decimal(wallet.total_written_off)
    want = quantize_money(amount) if amount is not None else written

    print(f"user              {code}  {user.full_name}")
    print(f"available_balance {avail:>16,.2f}")
    print(f"total_written_off {written:>16,.2f}")
    print(f"asking to recover {want:>16,.2f}\n")

    refusal = _refuse(avail, written, want)
    if refusal:
        print(f"!! {refusal}")
        return 1

    new_avail = quantize_money(avail - want)
    new_written = quantize_money(written - want)
    print(f"available_balance {avail:>16,.2f}  ->  {new_avail:>16,.2f}")
    print(f"total_written_off {written:>16,.2f}  ->  {new_written:>16,.2f}")
    print("ledger row        SETTLEMENT_OUTSTANDING_RECOVERY "
          f"{-want:,.2f}  (reference_type=MANUAL)")

    if not apply:
        print("\nDRY RUN — nothing written. Re-run with --apply to commit.")
        return 0

    # Version-guarded, like every other wallet write: a concurrent close must
    # not be able to lose to this, or the balance it computed is stale.
    res = await Wallet.get_motor_collection().update_one(
        {"_id": wallet.id, "version": wallet.version},
        {
            "$set": {
                "available_balance": Decimal128(str(new_avail)),
                "total_written_off": Decimal128(str(new_written)),
            },
            "$inc": {"version": 1},
        },
    )
    if res.modified_count != 1:
        print("\n!! wallet changed underneath this script — nothing written. Re-run.")
        return 1

    await WalletTransaction(
        user_id=user.id,
        transaction_type=TransactionType.SETTLEMENT_OUTSTANDING_RECOVERY,
        amount=Decimal128(str(-want)),
        balance_before=Decimal128(str(avail)),
        balance_after=Decimal128(str(new_avail)),
        reference_type="MANUAL",
        narration=(
            f"Shortfall of ₹{want} previously absorbed by the house, "
            f"recovered manually"
        ),
        status=TransactionStatus.COMPLETED,
    ).insert()

    print("\nDONE — wallet updated and ledger row written.")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--user", required=True, help="user_code, e.g. CL02250047")
    ap.add_argument("--amount", type=Decimal, default=None,
                    help="how much to recover; defaults to the whole written-off total")
    ap.add_argument("--apply", action="store_true", help="actually write (default: dry run)")
    a = ap.parse_args()
    raise SystemExit(asyncio.run(_run(a.user, a.amount, a.apply)))


if __name__ == "__main__":
    main()
