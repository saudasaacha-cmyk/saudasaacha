"""The accounts dashboard reads what the house ate, not what clients owe.

`_written_off_in_window` replaced a BOOKED-minus-RECOVERY read of
`settlement_outstanding`. The two sources are easy to confuse — same money,
opposite owner — and picking the wrong one is silent: both return a plausible
rupee figure. These pin which one it actually reads, on both code paths.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from bson import Decimal128

from app.models.transaction import TransactionType, WalletTransaction
from app.models.user import User, UserRole, UserStatus
from app.models.wallet import Wallet
from app.services.accounts_dashboard_service import _written_off_in_window
from app.utils.time_utils import now_utc


async def _mk(code: str, *, written_off: str, outstanding: str) -> Wallet:
    u = User(
        user_code=code,
        email=f"{code.lower()}@example.com",
        mobile=f"98888{code[-5:]}",
        full_name=f"User {code}",
        password_hash="x",
        role=UserRole.CLIENT,
        status=UserStatus.ACTIVE,
    )
    await u.insert()
    w = Wallet(
        user_id=u.id,
        available_balance=Decimal128("0"),
        total_written_off=Decimal128(written_off),
        settlement_outstanding=Decimal128(outstanding),
    )
    await w.insert()
    return w


@pytest_asyncio.fixture
async def pool(db):
    """Two wallets whose write-off and legacy-debt figures deliberately differ.

    If the helper ever reads `settlement_outstanding` again it returns 999,
    not 700 — the numbers are chosen so a wrong source cannot coincide.
    """
    a = await _mk("DASH00001", written_off="500", outstanding="999")
    b = await _mk("DASH00002", written_off="200", outstanding="999")
    return a, b


@pytest.mark.asyncio
async def test_lifetime_reads_total_written_off(pool):
    a, b = pool
    got = await _written_off_in_window([a.user_id, b.user_id], None)
    assert got == 700, "lifetime must sum total_written_off, not settlement_outstanding"


@pytest.mark.asyncio
async def test_windowed_sums_writeoff_rows_only(pool):
    a, b = pool
    now = now_utc()
    inside = {"$gte": now - timedelta(days=1), "$lte": now + timedelta(days=1)}

    for uid, amt in ((a.user_id, "-120"), (b.user_id, "-30")):
        await WalletTransaction(
            user_id=uid,
            transaction_type=TransactionType.SETTLEMENT_WRITEOFF,
            amount=Decimal128(amt),
            narration="absorbed",
        ).insert()

    # The debt-era row sits in the same window and must be ignored: it is the
    # figure this helper was repointed AWAY from.
    await WalletTransaction(
        user_id=a.user_id,
        transaction_type=TransactionType.SETTLEMENT_OUTSTANDING_BOOKED,
        amount=Decimal128("-5000"),
        narration="legacy debt",
    ).insert()

    got = await _written_off_in_window([a.user_id, b.user_id], inside)
    assert got == 150, "only SETTLEMENT_WRITEOFF rows count toward the house's cost"


@pytest.mark.asyncio
async def test_rows_outside_the_window_are_excluded(pool):
    a, _ = pool
    old = now_utc() - timedelta(days=60)
    t = WalletTransaction(
        user_id=a.user_id,
        transaction_type=TransactionType.SETTLEMENT_WRITEOFF,
        amount=Decimal128("-400"),
        narration="absorbed long ago",
    )
    await t.insert()
    await WalletTransaction.find_one(WalletTransaction.id == t.id).update(
        {"$set": {"created_at": old}}
    )

    now = now_utc()
    recent = {"$gte": now - timedelta(days=7), "$lte": now}
    assert await _written_off_in_window([a.user_id], recent) == 0


@pytest.mark.asyncio
async def test_scoped_to_the_given_users(pool):
    a, b = pool
    assert await _written_off_in_window([a.user_id], None) == 500, (
        "one entity's pool must not pick up another's write-offs"
    )


@pytest.mark.asyncio
async def test_empty_pool_is_zero_not_everyone(db):
    await _mk("DASH00009", written_off="777", outstanding="0")
    assert await _written_off_in_window([], None) == 0
