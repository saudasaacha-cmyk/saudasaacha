"""A sub-admin's share is not paid on money that never arrived.

`net_house_pnl` counted `gross_user_loss` — every rupee a closed position
lost — as house gain. When a loss exceeded the user's wallet, the excess was
ALSO carried as a debt on that wallet. The same rupees sat in both places:
collected profit here, receivable there.

Negative-balance protection settles the question — the house absorbs the
shortfall, nobody is billed — which makes the double count visible and wrong
in one direction only: the house was paying shares on income it never
received. ~Rs 4.97 lakh of it had accumulated across 27 users.

So the formula now carries a fourth term::

    net_house_pnl = gross_user_loss - gross_user_profit + brokerage - written_off

These tests pin that the term is wired in, scoped to the window and the
sub-admin's own users, and that it leaves an ordinary week untouched.

    pytest -q backend/tests/test_admin_settlement_writeoff.py
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from beanie import PydanticObjectId, init_beanie
from bson import Decimal128
from motor.motor_asyncio import AsyncIOMotorClient

from app.core.config import settings
from app.models.admin_settlement import AdminSettlement
from app.models.position import Position, PositionStatus
from app.models.transaction import TransactionType, WalletTransaction
from app.models.user import User, UserRole, UserStatus
from app.services import admin_settlement_service as svc

WEEK_START = datetime(2026, 12, 7, tzinfo=UTC)
CLIENT_ID = PydanticObjectId()
SUB_ADMIN_ID = PydanticObjectId()


@pytest_asyncio.fixture(scope="function")
async def db():
    client = AsyncIOMotorClient(settings.MONGODB_URL, tz_aware=True)
    test_db = client[f"{settings.MONGODB_DB_NAME}_test_admin_writeoff"]
    await init_beanie(
        database=test_db,
        document_models=[User, Position, WalletTransaction, AdminSettlement],
    )
    yield test_db
    await client.drop_database(test_db.name)
    client.close()


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    """Pin the admin's book and silence the audit trail / spot rate.

    `scoped_user_ids` resolves an ownership subtree this test has no reason to
    build, and `log_event` writes to a collection it has no reason to own.
    Everything the assertions depend on — the position scan, the brokerage
    scan and the new write-off scan — still runs for real against Mongo.
    """

    async def _ids(_sa):
        return [CLIENT_ID]

    async def _noop(**_kw):
        return None

    monkeypatch.setattr(svc, "_sub_admin_user_ids", _ids)
    monkeypatch.setattr(svc, "log_event", _noop)
    monkeypatch.setattr(svc.market_data_service, "get_usd_inr_rate", lambda: 1)


@pytest_asyncio.fixture
async def sub_admin(db) -> User:
    sa = User(
        id=SUB_ADMIN_ID,
        user_code="SA0001",
        email="sa@example.com",
        full_name="Sub Admin",
        mobile="9000000001",
        password_hash="x",
        role=UserRole.ADMIN,
        status=UserStatus.ACTIVE,
        pnl_share_pct=Decimal128("50"),
    )
    await sa.insert()
    return sa


async def _closed_loss(amount: str, *, at: datetime) -> None:
    """One closed position that lost `amount`."""
    await Position.get_motor_collection().insert_one(
        {
            "user_id": CLIENT_ID,
            "status": PositionStatus.CLOSED.value,
            "closed_at": at,
            "realized_pnl": Decimal128(f"-{amount}"),
            "segment_type": "CRYPTO_SPOT",
            "product_type": "MIS",
            "instrument": {
                "symbol": "BTCUSD",
                "token": "1",
                "segment": "CRYPTO_SPOT",
                "exchange": "CRYPTO",
            },
        }
    )


async def _writeoff(amount: str, *, at: datetime, user_id=CLIENT_ID) -> None:
    await WalletTransaction.get_motor_collection().insert_one(
        {
            "user_id": user_id,
            "transaction_type": TransactionType.SETTLEMENT_WRITEOFF.value,
            "amount": Decimal128(f"-{amount}"),
            "narration": "shortfall absorbed by the house",
            "created_at": at,
        }
    )


async def _compute(sub_admin) -> AdminSettlement:
    row, _ = await svc.compute_settlement(sub_admin.id, WEEK_START)
    return row


@pytest.mark.asyncio
async def test_an_absorbed_shortfall_leaves_the_house_pnl(db, sub_admin):
    """Rs 1000 lost, Rs 400 of it never collected: the house made Rs 600."""
    at = WEEK_START + timedelta(days=1)
    await _closed_loss("1000", at=at)
    await _writeoff("400", at=at)

    row = await _compute(sub_admin)
    assert Decimal(str(row.gross_user_loss_inr)) == Decimal("1000")
    assert Decimal(str(row.written_off_inr)) == Decimal("400")
    assert Decimal(str(row.net_house_pnl_inr)) == Decimal("600")


@pytest.mark.asyncio
async def test_the_share_is_paid_on_the_corrected_figure(db, sub_admin):
    """50% of Rs 600, not 50% of Rs 1000. This is the rupees the fix is about."""
    at = WEEK_START + timedelta(days=1)
    await _closed_loss("1000", at=at)
    await _writeoff("400", at=at)

    row = await _compute(sub_admin)
    assert Decimal(str(row.sub_admin_share_inr)) == Decimal("300")


@pytest.mark.asyncio
async def test_an_ordinary_week_is_unchanged(db, sub_admin):
    """No shortfall, no new term — the fix must not move a normal settlement."""
    await _closed_loss("1000", at=WEEK_START + timedelta(days=1))

    row = await _compute(sub_admin)
    assert Decimal(str(row.written_off_inr)) == Decimal("0")
    assert Decimal(str(row.net_house_pnl_inr)) == Decimal("1000")
    assert Decimal(str(row.sub_admin_share_inr)) == Decimal("500")


@pytest.mark.asyncio
async def test_a_writeoff_from_another_week_is_not_pulled_in(db, sub_admin):
    """Scoped to the window, like every other term. A settlement is the
    record of one period — last week's absorbed loss belongs to last week."""
    await _closed_loss("1000", at=WEEK_START + timedelta(days=1))
    await _writeoff("400", at=WEEK_START - timedelta(days=3))

    row = await _compute(sub_admin)
    assert Decimal(str(row.written_off_inr)) == Decimal("0")
    assert Decimal(str(row.net_house_pnl_inr)) == Decimal("1000")


@pytest.mark.asyncio
async def test_another_admins_client_is_not_pulled_in(db, sub_admin):
    """Scoped to this admin's book — a stranger's absorbed loss is not a
    deduction from this admin's share."""
    at = WEEK_START + timedelta(days=1)
    await _closed_loss("1000", at=at)
    await _writeoff("400", at=at, user_id=PydanticObjectId())

    row = await _compute(sub_admin)
    assert Decimal(str(row.written_off_inr)) == Decimal("0")
    assert Decimal(str(row.net_house_pnl_inr)) == Decimal("1000")


@pytest.mark.asyncio
async def test_a_fully_absorbed_loss_earns_the_house_nothing(db, sub_admin):
    """The user had nothing: the whole loss was the house's to eat."""
    at = WEEK_START + timedelta(days=1)
    await _closed_loss("1000", at=at)
    await _writeoff("1000", at=at)

    row = await _compute(sub_admin)
    assert Decimal(str(row.net_house_pnl_inr)) == Decimal("0")
    assert Decimal(str(row.sub_admin_share_inr)) == Decimal("0")
