"""Rewriting a trade is its own grant, not a free rider on `trading_view`.

Before this, any admin or broker who could merely SEE the Positions page could
also edit, reopen and delete trades there: all four handlers sat on
`require_perm("trading_view", "write")`, the same gate the page itself uses.
The super admin had no way to hand out "look at positions" without also handing
out "rewrite the book".

So `trade_edit` is a separate field on both permission models, default
False / OFF, deliberately NOT a child of `trading_view` (a child satisfies its
umbrella — see dependencies._UMBRELLA_CHILDREN — which is exactly what must not
happen here), and kept out of the grant-everything backfill.

These are static / in-memory checks: no DB, no event loop beyond asyncio.run.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.dependencies import (
    _UMBRELLA_CHILDREN,
    max_grantable_perms,
    require_perm,
)
from app.core.exceptions import InsufficientPermissionsError
from app.models.user import AdminPermissions, BrokerPermissions, PermissionLevel, UserRole

BACKEND = Path(__file__).resolve().parents[1]
TRADING = BACKEND / "app" / "api" / "v1" / "admin" / "trading.py"

# Handlers that rewrite trade history → must be behind `trade_edit`.
REWRITES = (
    "admin_edit_position",
    "admin_reopen_position",
    "delete_position",
    "bulk_delete_positions",
)
# Ordinary desk work on a LIVE order/position → stays on `trading_view`.
DESK_WORK = ("force_cancel", "admin_squareoff")


def _guard_of(handler: str) -> str:
    """The permission name the handler's own signature asks for."""
    src = TRADING.read_text()
    start = src.index(f"async def {handler}(")
    end = src.find("\n@router", start)
    sig = src[start : end if end != -1 else len(src)]
    found = re.findall(r'require_perm\(\s*["\']([a-z_]+)["\']\s*,\s*["\'](\w+)["\']', sig)
    assert found, f"{handler} has no require_perm guard at all"
    return "/".join(found[0])


@pytest.mark.parametrize("handler", REWRITES)
def test_rewrite_handlers_require_trade_edit(handler):
    assert _guard_of(handler) == "trade_edit/write", (
        f"{handler} rewrites a settled trade; it must not ride on the same "
        "grant that merely opens the Positions page"
    )


@pytest.mark.parametrize("handler", DESK_WORK)
def test_desk_work_still_rides_trading_view(handler):
    """The flip side: closing a live position or cancelling a pending order is
    not a history rewrite. Moving these too would lock the desk out of its
    day job the moment `trade_edit` is withheld."""
    assert _guard_of(handler) == "trading_view/write"


def test_trade_edit_exists_on_both_tiers():
    assert AdminPermissions().trade_edit is False
    assert BrokerPermissions().trade_edit is PermissionLevel.OFF


def test_trade_edit_is_not_an_umbrella_child():
    """`_admin_bool_perm` accepts any child of an umbrella. If `trade_edit`
    were ever listed as a child of `trading_view`, granting the Positions page
    would silently grant delete again — the whole bug, restored."""
    for umbrella, children in _UMBRELLA_CHILDREN.items():
        assert "trade_edit" not in children, f"trade_edit listed under {umbrella}"


def test_grant_all_backfill_never_hands_it_out():
    mod = BACKEND / "scripts" / "grant_all_sections_to_existing_admins.py"
    src = mod.read_text()
    only = re.search(r"SUPER_ADMIN_ONLY = \{([^}]*)\}", src)
    assert only and "trade_edit" in only.group(1), (
        "the grant-everything sweep would give delete-trade to every existing "
        "sub-admin, and they would pass it to their employees and brokers"
    )


def _check(actor) -> bool:
    """Run the real dependency; True if it admits the actor."""
    try:
        asyncio.run(require_perm("trade_edit", "write")(actor))
        return True
    except InsufficientPermissionsError:
        return False


def test_gate_admits_only_an_explicit_grant():
    # Holding the whole Positions page is not enough.
    viewer = SimpleNamespace(
        role=UserRole.ADMIN,
        admin_permissions=AdminPermissions(trading_view=True, positions=True),
        broker_permissions=None,
    )
    assert _check(viewer) is False

    granted = SimpleNamespace(
        role=UserRole.ADMIN,
        admin_permissions=AdminPermissions(trade_edit=True),
        broker_permissions=None,
    )
    assert _check(granted) is True

    # Super admin is the one who grants it, so it always holds it.
    assert _check(
        SimpleNamespace(
            role=UserRole.SUPER_ADMIN, admin_permissions=None, broker_permissions=None
        )
    ) is True

    # Broker: VIEW is not a read-only form of "rewrite a trade".
    for level, expected in (
        (PermissionLevel.OFF, False),
        (PermissionLevel.VIEW, False),
        (PermissionLevel.EDIT, True),
    ):
        broker = SimpleNamespace(
            role=UserRole.BROKER,
            admin_permissions=None,
            broker_permissions=BrokerPermissions(trade_edit=level),
        )
        assert _check(broker) is expected, f"broker at {level} should be {expected}"


def test_admin_cannot_grant_a_broker_what_it_lacks():
    """Delegation must not be a way around the super admin's decision."""
    without = SimpleNamespace(
        role=UserRole.ADMIN,
        admin_permissions=AdminPermissions(trading_view=True, positions=True),
        broker_permissions=None,
    )
    assert max_grantable_perms(without)["trade_edit"] is PermissionLevel.OFF

    with_it = SimpleNamespace(
        role=UserRole.ADMIN,
        admin_permissions=AdminPermissions(trade_edit=True),
        broker_permissions=None,
    )
    assert max_grantable_perms(with_it)["trade_edit"] is PermissionLevel.EDIT
