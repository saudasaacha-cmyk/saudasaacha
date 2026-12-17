"""One-shot: give every EXISTING sub-admin access to all admin sections.

Why: sections were added to `AdminPermissions` over time. Sub-admins created
BEFORE a section existed have that field missing → it defaults to False, so the
section silently disappears from their admin panel AND from the permission grid
when they create an Employee. The operator wants all already-created admins to
have the full section set the super-admin has; NEW admins keep being configured
explicitly by the super-admin at creation time (this script does NOT touch that
flow — it only backfills the admins that already exist).

Run from the backend folder:

    source .venv/bin/activate
    python -m scripts.grant_all_sections_to_existing_admins

Idempotent — re-running just re-asserts all-True on every existing sub-admin
(the SUPER_ADMIN_ONLY sections below keep whatever the row already has).
Only role == ADMIN rows are touched (super-admin ignores admin_permissions;
brokers use broker_permissions; employees are configured per-employee).
"""

from __future__ import annotations

import asyncio
import logging

from app.core.database import close_database, init_database
from app.models.user import AdminPermissions, User, UserRole

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("grant_all_sections")


# Sections this backfill must never hand out, however broad it is.
# Both are explicit per-admin decisions by the super admin:
#   active_users  — the Active Users roster.
#   user_contacts — reads users' real email + phone instead of the mask.
#   trade_edit    — edit / reopen / delete a trade.
# Granting any of them to every existing sub-admin in one sweep would quietly
# undo a safe default and let each of them pass it to their own
# employees and brokers.
SUPER_ADMIN_ONLY = {"active_users", "user_contacts", "trade_edit"}


def _merged(existing: AdminPermissions | None) -> AdminPermissions:
    """All sections True, with the SUPER_ADMIN_ONLY ones left exactly as the
    row already has them.

    Writing False there would make a re-run a REVOKE, not the re-assert the
    docstring promises: a super admin's explicit `user_contacts` grant would
    vanish, and with it contact access for that admin's whole downline (see
    ``user_service.can_read_contacts`` — a broker's grant only counts while
    the parent admin holds it). A row with no permissions yet has nothing to
    preserve, so those keys stay False — deny by default.
    """
    current = existing.model_dump() if existing else {}
    return AdminPermissions(
        **{
            f: current.get(f, False) if f in SUPER_ADMIN_ONLY else True
            for f in AdminPermissions.model_fields
        }
    )


async def main() -> None:
    await init_database()
    try:
        admins = await User.find(User.role == UserRole.ADMIN).to_list()
        logger.info("found %d existing sub-admins", len(admins))
        changed = 0
        for a in admins:
            before = a.admin_permissions.model_dump() if a.admin_permissions else None
            target = _merged(a.admin_permissions)
            if before == target.model_dump():
                continue
            a.admin_permissions = target
            await a.save()
            changed += 1
            logger.info("granted all sections -> %s (%s)", a.user_code, a.email)
        logger.info("done: %d/%d sub-admins updated", changed, len(admins))
    finally:
        await close_database()


if __name__ == "__main__":
    asyncio.run(main())
