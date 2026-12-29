"""The admin API key is issued at login, not baked into the admin bundle.

As `NEXT_PUBLIC_ADMIN_KEY` it was inlined into a JS chunk that anyone could
download without logging in, so the header it feeds — the first of
`get_current_admin`'s three gates — was public and stopped nobody. The key
now rides on the login / refresh response.

Two things have to stay true or every admin is locked out of the panel:

  * the response must actually carry the key, and
  * the endpoints that carry it must themselves be keyless, or there is no
    way to obtain the key in the first place.

    pytest -q backend/tests/test_admin_key_not_in_bundle.py
"""

from __future__ import annotations

import inspect
from pathlib import Path

from app.api.v1.admin import auth as admin_auth
from app.schemas.admin.auth import AdminTokenPair


def test_the_token_pair_can_carry_the_key():
    assert "admin_api_key" in AdminTokenPair.model_fields


def test_every_token_response_sets_it():
    """login, employee_login and refresh — miss one and that path hands back
    a session that cannot call a single admin endpoint."""
    src = inspect.getsource(admin_auth)
    assert src.count("AdminTokenPair(") == src.count("admin_api_key=") == 3


def test_the_endpoints_that_issue_it_do_not_require_it():
    """The bootstrap. `get_current_admin` demands the key, so if login or
    refresh depended on it there would be no way to ever get one."""
    for fn in (admin_auth.admin_login, admin_auth.employee_login, admin_auth.admin_refresh):
        params = inspect.signature(fn).parameters
        anns = " ".join(str(p.annotation) for p in params.values())
        assert "CurrentAdmin" not in anns, f"{fn.__name__} must stay keyless"


def test_the_frontend_no_longer_ships_the_key_in_its_env():
    """.env.example is what a fresh deploy copies. A key listed there is a
    key in the bundle again."""
    env = Path(__file__).resolve().parents[2] / "frontend-admin" / ".env.example"
    if not env.exists():
        return  # backend-only checkout
    assert "NEXT_PUBLIC_ADMIN_KEY" not in env.read_text()
