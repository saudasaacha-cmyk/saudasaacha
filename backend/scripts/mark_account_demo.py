"""Take a non-client account out of the reports without taking it offline.

A pentest or staff account trades the LIVE path on purpose, so it cannot be
CLOSED and it must not be blocked — but its made-up trades land in the
operator's P&L. `is_demo` is already the platform's answer to exactly this:
it is a tag, not a behaviour switch (nothing in order placement, validation
or the matching engine branches on it), and fourteen reporting pools already
exclude a demo user.

Flipping the USER alone is not enough. The admin Positions / Orders pages
filter the DOCUMENT's own `is_demo`, which was stamped at placement time, so
old rows keep showing as live. This tags those too — they move to the DEMO
tab rather than disappear, which is the honest outcome: the data is still
there, just filed correctly.

Refuses on a wallet with money or an open position, so a real client cannot
be reclassified by a typo in --user.

DRY RUN by default. Pass --apply to write.

  python -m scripts.mark_account_demo --user G3RVM6
  python -m scripts.mark_account_demo --user G3RVM6 --apply
  python -m scripts.mark_account_demo --user G3RVM6 --undo --apply
"""

from __future__ import annotations

import argparse
import asyncio
from decimal import Decimal

from app.core.database import init_database
from app.models.order import Order
from app.models.position import Position, PositionStatus
from app.models.trade import Trade
from app.models.user import User
from app.models.wallet import Wallet
from app.utils.decimal_utils import to_decimal

ZERO = Decimal("0")


def _refuse(balance: Decimal, open_positions: int, to_demo: bool) -> str | None:
    """Why this reclassification must not happen, or None if it may.

    Only guards the demote direction: putting an account BACK to live is how
    you undo a mistake, and must never itself be blocked.
    """
    if not to_demo:
        return None
    if balance > ZERO:
        return (
            f"REFUSED: wallet holds {balance:,.2f}. A funded account is a real "
            f"client — settle or reverse the balance first."
        )
    if open_positions:
        return (
            f"REFUSED: {open_positions} open position(s). Close them first, or the "
            f"margin state is split across the live/demo reporting split."
        )
    return None


async def _run(code: str, undo: bool, apply: bool) -> int:
    await init_database()
    to_demo = not undo

    user = await User.find_one({"user_code": code})
    if user is None:
        print(f"!! no user with code {code}")
        return 1
    wallet = await Wallet.find_one({"user_id": user.id})
    balance = to_decimal(wallet.available_balance) if wallet else ZERO
    open_n = await Position.find(
        {"user_id": user.id, "status": PositionStatus.OPEN.value}
    ).count()

    print(f"user              {code}  {user.full_name}  <{user.email}>")
    print(f"is_demo           {bool(user.is_demo)}  ->  {to_demo}")
    print(f"available_balance {balance:>16,.2f}")
    print(f"open positions    {open_n}")

    refusal = _refuse(balance, open_n, to_demo)
    if refusal:
        print(f"\n!! {refusal}")
        return 1

    # Tag the rows the admin Positions / Orders pages filter on. They read the
    # DOCUMENT's is_demo, stamped at placement, not the user's.
    counts = {}
    for name, model in (("orders", Order), ("trades", Trade), ("positions", Position)):
        counts[name] = await model.find(
            {"user_id": user.id, "is_demo": {"$ne": to_demo}}
        ).count()
    print("\nrows to retag     " + ", ".join(f"{v} {k}" for k, v in counts.items()))

    if not apply:
        print("\nDRY RUN — nothing written. Re-run with --apply to commit.")
        return 0

    user.is_demo = to_demo
    await user.save()
    for model in (Order, Trade, Position):
        await model.get_motor_collection().update_many(
            {"user_id": user.id}, {"$set": {"is_demo": to_demo}}
        )
    print(f"\nDONE — {code} is now {'DEMO' if to_demo else 'LIVE'}, and its history with it.")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--user", required=True, help="user_code, e.g. G3RVM6")
    ap.add_argument("--undo", action="store_true", help="put the account back to live")
    ap.add_argument("--apply", action="store_true", help="actually write (default: dry run)")
    a = ap.parse_args()
    raise SystemExit(asyncio.run(_run(a.user, a.undo, a.apply)))


if __name__ == "__main__":
    main()
