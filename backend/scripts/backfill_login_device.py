"""Fill `User.last_login_user_agent` from the audit log's LOGIN rows.

The field is written on login, so when it shipped every one of the ~1500
accounts read as "never logged in" in the admin Users list and would have
trickled in over days as people signed back in.

`audit_logs` already recorded the User-Agent of every LOGIN, so the answer was
on disk the whole time. This copies each user's MOST RECENT one across.

Only fills accounts that have nothing stored. A value written by a real login
always wins — this never overwrites one, so running it late, twice, or after
people have started logging in cannot move anyone backwards.

Stores the User-Agent verbatim, exactly as the login path does: the admin
bundle's `shortDevice()` / `deviceKind()` decide what it means. Nothing here
classifies anything, so there is no second copy of that rule to drift.

The audit collection has a 1-year TTL, so accounts whose last login predates
that window stay empty and fill on their next sign-in, as before.

Run from `backend/`:

    source .venv/bin/activate
    python -m scripts.backfill_login_device           # prints, then asks
    python -m scripts.backfill_login_device --yes     # no prompt
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import sys

from beanie.operators import In

from app.core.database import close_database, init_database
from app.models.audit_log import AuditAction, AuditLog
from app.models.user import User

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("backfill_login_device")

BATCH = 500


async def main(assume_yes: bool) -> int:
    await init_database()
    print("✅ MongoDB connected\n")

    # Accounts still carrying nothing. `None` and "field absent" are both
    # "unknown" — a document written before the field existed has neither.
    blank = await User.find(
        {"$or": [{"last_login_user_agent": None}, {"last_login_user_agent": {"$exists": False}}]}
    ).to_list()
    if not blank:
        print("✅ Every account already has a device on record — nothing to do.")
        return 0
    blank_ids = {u.id for u in blank}

    # Newest LOGIN first, so the first row seen per user is the one to keep.
    latest: dict = {}
    async for row in AuditLog.find(
        AuditLog.action == AuditAction.LOGIN,
        In(AuditLog.user_id, list(blank_ids)),
        {"user_agent": {"$ne": None}},
    ).sort("-created_at"):
        if row.user_id is not None and row.user_id not in latest:
            latest[row.user_id] = row

    print("=" * 62)
    print(f"accounts with no device on record : {len(blank)}")
    print(f"of those, found in the audit log  : {len(latest)}")
    print(f"will stay empty until next login  : {len(blank) - len(latest)}")
    print("=" * 62)
    if not latest:
        print("\nNothing recoverable from the audit log.")
        return 0

    if not assume_yes:
        reply = await asyncio.to_thread(input, "\nBackfill these accounts? [yes/NO] : ")
        if reply.strip().lower() not in ("yes", "y"):
            print("❌ Cancelled — no changes made.")
            return 1

    done = 0
    pending: list = []
    for uid, row in latest.items():
        ua = (row.user_agent or "")[:512]
        if not ua:
            continue
        pending.append(
            User.find_one(User.id == uid).update({"$set": {"last_login_user_agent": ua}})
        )
        if len(pending) >= BATCH:
            await asyncio.gather(*pending)
            done += len(pending)
            pending = []
            logger.info("backfilled %d/%d", done, len(latest))
    if pending:
        await asyncio.gather(*pending)
        done += len(pending)

    print(f"\n✅ Backfilled {done} accounts.")
    remaining = await User.find(
        {"$or": [{"last_login_user_agent": None}, {"last_login_user_agent": {"$exists": False}}]}
    ).count()
    print(f"✅ Still without a device on record: {remaining} (fill on their next login).")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Backfill last_login_user_agent from audit LOGIN rows")
    ap.add_argument("--yes", action="store_true", help="Skip confirmation prompt")
    args = ap.parse_args()

    try:
        rc = asyncio.run(main(assume_yes=args.yes))
    finally:
        with contextlib.suppress(Exception):
            asyncio.run(close_database())
    sys.exit(rc)
