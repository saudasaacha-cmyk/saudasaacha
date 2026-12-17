"""Every permission name an endpoint asks for must exist on a permission model.

`require_perm` resolves the name with `getattr(perms, name, False)`, so a name
that is not a field is not an error — it is a silent, permanent False. The
endpoint then works for SUPER_ADMIN (who returns early) and 403s for every
admin, employee and broker no matter what the panel grants them, which is
unfixable from the UI because there is no checkbox to tick.

That is exactly what `require_perm("payments", "write")` did to the withdrawal
payment-proof upload: approve and reject on the same row used "withdrawals"
and worked, while the upload beside them answered "Permission 'payments' not
granted" forever.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.models.user import AdminPermissions, BrokerPermissions

API = Path(__file__).resolve().parents[1] / "app" / "api"
PAYIN_OUT = API / "v1" / "admin" / "payin_out.py"

_CALL = re.compile(
    r'require_(?:perm|admin_permission|broker_permission)\(\s*["\']([a-z_]+)["\']'
)


def _names_by_file() -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for path in API.rglob("*.py"):
        for name in _CALL.findall(path.read_text()):
            out.setdefault(name, set()).add(str(path.relative_to(API.parent.parent)))
    return out


def test_every_permission_name_is_a_real_field():
    known = set(AdminPermissions.model_fields) | set(BrokerPermissions.model_fields)
    unknown = {n: f for n, f in _names_by_file().items() if n not in known}
    assert not unknown, (
        "these names exist on NEITHER permission model, so no grant can ever "
        f"satisfy them: {unknown}"
    )


def test_the_sweep_would_notice_a_bad_name():
    """Guard the guard — a regex that matched nothing would pass vacuously."""
    names = _names_by_file()
    assert len(names) >= 10, f"the scan found only {len(names)} names; regex rotted?"
    assert "withdrawals" in names and "deposits" in names
    known = set(AdminPermissions.model_fields) | set(BrokerPermissions.model_fields)
    assert "payments" not in known, "a 'payments' field appeared; revisit the fix"


def test_proof_upload_asks_for_the_same_permission_as_approve_and_reject():
    """Attaching the proof is part of paying out — it cannot need a rarer grant.

    Pinned by source because the dependency is a closure: the name is captured
    in `require_perm(...)` and is not readable off the route object.
    """
    src = PAYIN_OUT.read_text()

    def guards(fn: str) -> list[str]:
        i = src.index(f"async def {fn}")
        end = src.find("\n@router", i)
        return _CALL.findall(src[i : end if end != -1 else len(src)])

    found = guards("upload_withdrawal_proof")
    assert found == ["withdrawals"], f"proof upload guards on {found}"
    for fn in ("approve_withdrawal", "reject_withdrawal"):
        assert guards(fn) == found, f"{fn} guards on {guards(fn)}, proof upload on {found}"


def test_both_tiers_can_actually_hold_that_permission():
    """A broker-only or admin-only name would lock the other tier out."""
    assert "withdrawals" in AdminPermissions.model_fields
    assert "withdrawals" in BrokerPermissions.model_fields
