"""Recovering each account's last login device from the audit log.

The backfill reads `audit_logs` and writes `User.last_login_user_agent`, which
the Users list turns into an icon. Two ways it could be quietly wrong, both
pinned here: picking the WRONG login row (an old one, or a non-login action
that happens to carry a User-Agent), and trampling a value a real login has
already written.
"""

from __future__ import annotations

from datetime import timedelta
from itertools import count

import pytest
import pytest_asyncio
from beanie import init_beanie
from motor.motor_asyncio import AsyncIOMotorClient

from app.core.config import settings
from app.models.audit_log import AuditAction, AuditLog
from app.models.user import User, UserRole, UserStatus
from app.utils.time_utils import now_utc
from scripts import backfill_login_device as bf

IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) Safari/604"
ANDROID = "Mozilla/5.0 (Linux; Android 14; Pixel 8) Chrome/120 Mobile Safari/537"
NOW = now_utc()


@pytest_asyncio.fixture(scope="function")
async def db():
    client = AsyncIOMotorClient(settings.MONGODB_URL, tz_aware=True)
    test_db = client[f"{settings.MONGODB_DB_NAME}_test_backfill_device"]
    await init_beanie(database=test_db, document_models=[User, AuditLog])
    yield test_db
    await client.drop_database(test_db.name)
    client.close()


@pytest.fixture(autouse=True)
def _no_db_bootstrap(monkeypatch):
    async def _noop() -> None:
        return

    monkeypatch.setattr(bf, "init_database", _noop)
    monkeypatch.setattr(bf, "close_database", _noop)


_seq = count(1)


async def _user(ua: str | None = None) -> User:
    n = next(_seq)
    u = User(
        user_code=f"BFD{n:05d}",
        email=f"bfd{n:05d}@example.com",
        mobile=f"9555{n:06d}",
        full_name=f"Backfill {n}",
        password_hash="x",
        role=UserRole.CLIENT,
        status=UserStatus.ACTIVE,
        last_login_user_agent=ua,
    )
    await u.insert()
    return u


async def _log(user: User, ua: str | None, *, age_sec: int, action=AuditAction.LOGIN) -> None:
    row = AuditLog(user_id=user.id, action=action, user_agent=ua, entity_type="User")
    await row.insert()
    await AuditLog.find_one(AuditLog.id == row.id).update(
        {"$set": {"created_at": NOW - timedelta(seconds=age_sec)}}
    )


async def _ua_of(u: User) -> str | None:
    return (await User.get(u.id)).last_login_user_agent


@pytest.mark.asyncio
async def test_fills_a_blank_account_from_its_login_row(db):
    u = await _user()
    await _log(u, ANDROID, age_sec=10)

    assert await bf.main(assume_yes=True) == 0
    assert await _ua_of(u) == ANDROID


@pytest.mark.asyncio
async def test_takes_the_most_recent_login_not_just_any(db):
    """Someone who switched phones must read as the phone they switched TO."""
    u = await _user()
    await _log(u, ANDROID, age_sec=900)
    await _log(u, IPHONE, age_sec=5)

    await bf.main(assume_yes=True)
    assert await _ua_of(u) == IPHONE


@pytest.mark.asyncio
async def test_never_overwrites_what_a_real_login_already_wrote(db):
    """A live login is better evidence than the audit trail, whatever the
    dates say — so running this late, or twice, cannot move anyone back.

    A BLANK account sits alongside on purpose. With only the filled one the
    script finds nothing to do and returns before writing anything, so the
    test would pass without the scoping it is meant to prove.
    """
    filled = await _user(IPHONE)
    blank = await _user()
    await _log(filled, ANDROID, age_sec=1)
    await _log(blank, ANDROID, age_sec=1)

    await bf.main(assume_yes=True)
    assert await _ua_of(filled) == IPHONE, "a stored value must survive the run"
    assert await _ua_of(blank) == ANDROID, "...while the blank one is still filled"


@pytest.mark.asyncio
async def test_ignores_actions_that_are_not_logins(db):
    """ORDER_PLACE rows carry a User-Agent too — many more of them than
    logins — but this field means "last LOGIN device"."""
    u = await _user()
    await _log(u, ANDROID, age_sec=5, action=AuditAction.ORDER_PLACE)

    await bf.main(assume_yes=True)
    assert await _ua_of(u) is None


@pytest.mark.asyncio
async def test_ignores_login_rows_with_no_user_agent(db):
    u = await _user()
    await _log(u, None, age_sec=5)

    await bf.main(assume_yes=True)
    assert await _ua_of(u) is None


@pytest.mark.asyncio
async def test_truncates_an_overlong_user_agent(db):
    u = await _user()
    await _log(u, "X" * 5000, age_sec=5)

    await bf.main(assume_yes=True)
    stored = await _ua_of(u)
    assert stored is not None and len(stored) == 512


@pytest.mark.asyncio
async def test_each_account_gets_its_own_device(db):
    a, b = await _user(), await _user()
    await _log(a, IPHONE, age_sec=5)
    await _log(b, ANDROID, age_sec=5)

    await bf.main(assume_yes=True)
    assert (await _ua_of(a), await _ua_of(b)) == (IPHONE, ANDROID)


@pytest.mark.asyncio
async def test_a_second_run_changes_nothing(db):
    u = await _user()
    await _log(u, ANDROID, age_sec=5)

    await bf.main(assume_yes=True)
    await _log(u, IPHONE, age_sec=1)
    await bf.main(assume_yes=True)
    assert await _ua_of(u) == ANDROID, "already filled, so the second run must skip it"


@pytest.mark.asyncio
async def test_an_account_with_no_login_history_is_left_alone(db):
    u = await _user()
    assert await bf.main(assume_yes=True) == 0
    assert await _ua_of(u) is None
