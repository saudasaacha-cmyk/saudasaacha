"""One-shot: write off every pre-existing `settlement_outstanding` balance.

`SETTLEMENT_WRITEOFF` (commit 092f420) made the house absorb new shortfalls
instead of billing the user, but only going forward. This clears the debt that
accrued BEFORE that change, so no user is left carrying a balance the platform
has stopped creating.

Per wallet with `settlement_outstanding > 0`:
  • insert one SETTLEMENT_WRITEOFF ledger row for the full amount
  • Wallet.total_written_off  += that amount
  • Wallet.settlement_outstanding → 0

The existing SETTLEMENT_OUTSTANDING_BOOKED / _RECOVERY rows are KEPT — they are
the audit trail for how the debt arose. (`clear_user_settlement.py` deletes
them; use this script instead when the debt is being absorbed, not erased.)

No money moves: `balance_before == balance_after`, matching how
`wallet_service` writes its own write-off rows. Only the owner of the
shortfall changes, from the user to the house.

Idempotent — a second run finds nothing, because the first set every
`settlement_outstanding` to 0.

MUST RUN AFTER the 092f420 backend is deployed. `WalletTransaction.
transaction_type` is a strict enum, so a pre-092f420 process reading a
SETTLEMENT_WRITEOFF row raises a validation error.

Run from `backend/`:

    source .venv/bin/activate
    python -m scripts.writeoff_legacy_settlement            # prints, then asks
    python -m scripts.writeoff_legacy_settlement --yes      # no prompt

Accounting note: each row is stamped `now`, so the write-off lands in the
CURRENT settlement period — `net_house_pnl` subtracts it from this period, not
from the periods the debt accrued in (those are already settled and paid out).
This is deliberate: a bad debt is recognised when it is written off.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import sys

from beanie import PydanticObjectId
from bson import Decimal128

from app.core.database import close_database, init_database
from app.models.transaction import TransactionStatus, TransactionType, WalletTransaction
from app.models.user import User
from app.models.wallet import Wallet
from app.utils.decimal_utils import ZERO, add, to_decimal

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("writeoff_legacy_settlement")


async def main(assume_yes: bool) -> int:
    await init_database()
    print("✅ MongoDB connected\n")

    wallets = await Wallet.find(Wallet.settlement_outstanding > Decimal128("0")).to_list()
    targets = [(w, to_decimal(w.settlement_outstanding)) for w in wallets]
    targets = [(w, amt) for w, amt in targets if amt > ZERO]

    if not targets:
        print("✅ No wallet carries a settlement_outstanding balance — nothing to do.")
        return 0

    targets.sort(key=lambda t: t[1], reverse=True)
    total = sum((amt for _, amt in targets), ZERO)

    print("=" * 74)
    print(f"{'USER':<14} {'NAME':<26} {'TO WRITE OFF':>14} {'AVAILABLE':>14}")
    print("-" * 74)
    for w, amt in targets:
        user = await User.get(w.user_id)
        print(
            f"{(user.user_code if user else '?'):<14} "
            f"{(str(user.full_name) if user and user.full_name else '—')[:26]:<26} "
            f"{amt:>14,.2f} {to_decimal(w.available_balance):>14,.2f}"
        )
    print("-" * 74)
    print(f"{'TOTAL':<14} {len(targets):<26} {total:>14,.2f}")
    print("=" * 74)
    print(
        "\nThe house absorbs this. It is subtracted from the CURRENT settlement\n"
        "period's net_house_pnl, so this period's sub-admin shares drop by it."
    )

    if not assume_yes:
        # to_thread: input() blocks, and the event loop is live here.
        reply = await asyncio.to_thread(input, "\nWrite off all of the above? [yes/NO] : ")
        ans = reply.strip().lower()
        if ans not in ("yes", "y"):
            print("❌ Cancelled — no changes made.")
            return 1

    written = ZERO
    for w, amt in targets:
        balance = Decimal128(str(to_decimal(w.available_balance)))
        await WalletTransaction(
            user_id=PydanticObjectId(w.user_id),
            transaction_type=TransactionType.SETTLEMENT_WRITEOFF,
            amount=Decimal128(str(-amt)),
            balance_before=balance,
            balance_after=balance,
            reference_type="MANUAL",
            reference_id=None,
            narration=(
                f"Legacy settlement outstanding ₹{amt} absorbed by the house "
                "(negative-balance protection applied retroactively)"
            ),
            status=TransactionStatus.COMPLETED,
        ).insert()

        w.total_written_off = Decimal128(str(add(to_decimal(w.total_written_off), amt)))
        w.settlement_outstanding = Decimal128("0")
        await w.save()

        written = add(written, amt)
        logger.info("wrote_off user_id=%s amount=%s", w.user_id, amt)

    print(f"\n✅ Wrote off ₹{written:,.2f} across {len(targets)} wallets.")
    print("✅ settlement_outstanding is now 0 everywhere.")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Write off all legacy settlement_outstanding balances")
    ap.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    args = ap.parse_args()

    try:
        rc = asyncio.run(main(assume_yes=args.yes))
    finally:
        with contextlib.suppress(Exception):
            asyncio.run(close_database())
    sys.exit(rc)
