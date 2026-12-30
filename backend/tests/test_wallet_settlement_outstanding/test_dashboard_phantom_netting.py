"""A netted phantom must not be added back into the client's P&L.

`get_entity_users` builds each row's `net_pnl` as
`Position.realized_pnl + written_off` — the position carries the whole loss,
so adding back the part the wallet never paid turns it into the cash view.
That is right only if `written_off` really is unpaid. A shortfall booked
while a sibling position still held the covering margin is netted back as a
`reference_type=CLOSE` recovery minutes later, and the wallet DOES pay it.
Adding it back cancelled a debit that really happened and shrank the
client's loss by exactly that amount, while the KPI tile above the table
(`_written_off_in_window`, which nets) showed the other number.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from beanie import init_beanie
from bson import Decimal128
from motor.motor_asyncio import AsyncIOMotorClient

from app.core.config import settings
from app.models._base import Exchange, OrderAction, ProductType
from app.models.instrument import Instrument
from app.models.order import InstrumentRef, Order
from app.models.position import Position, PositionStatus
from app.models.trade import Trade
from app.models.transaction import TransactionType, WalletTransaction
from app.models.user import User, UserRole, UserStatus
from app.models.wallet import Wallet
from app.services.accounts_dashboard_service import get_entity_users
from app.utils.time_utils import now_utc


@pytest_asyncio.fixture(scope="function")
async def db():
    client = AsyncIOMotorClient(settings.MONGODB_URL, tz_aware=True)
    test_db = client[f"{settings.MONGODB_DB_NAME}_test_phantom_netting"]
    await init_beanie(
        database=test_db,
        document_models=[User, Wallet, WalletTransaction, Position, Trade, Order, Instrument],
    )
    yield test_db
    await client.drop_database(test_db.name)
    client.close()


async def _seed(db, *, writeoff: str, netted: str | None, netted_ref: str = "CLOSE"):
    """One admin, one client who lost 1,00,000 and paid 5,000 of brokerage."""
    admin = User(
        user_code="ADM001", email="adm@example.com", mobile="9000000001",
        full_name="Owner", password_hash="x",
        role=UserRole.ADMIN, status=UserStatus.ACTIVE,
    )
    await admin.insert()
    client_u = User(
        user_code="CLI001", email="cli@example.com", mobile="9000000002",
        full_name="Client", password_hash="x",
        role=UserRole.CLIENT, status=UserStatus.ACTIVE,
        assigned_admin_id=admin.id,
    )
    await client_u.insert()
    await Wallet(user_id=client_u.id, available_balance=Decimal128("0")).insert()

    now = now_utc()
    instrument = InstrumentRef(
        token="3045", symbol="SBIN", trading_symbol="SBIN-EQ",
        exchange=Exchange.NSE, segment="NSE_EQUITY",
        lot_size=1, tick_size=Decimal128("0.05"),
    )
    await Position(
        user_id=client_u.id, instrument=instrument,
        segment_type="NSE_EQUITY", product_type=ProductType.MIS,
        status=PositionStatus.CLOSED, quantity=0.0, opening_quantity=1.0,
        realized_pnl=Decimal128("-100000"),
        closed_at=now, opened_at=now - timedelta(hours=1),
    ).insert()
    await Trade(
        user_id=client_u.id, instrument=instrument,
        trade_number="T1", order_id=client_u.id,
        action=OrderAction.SELL, product_type=ProductType.MIS, quantity=1.0,
        price=Decimal128("100"), value=Decimal128("100"),
        brokerage=Decimal128("5000"), total_charges=Decimal128("5000"),
        net_amount=Decimal128("100"), executed_at=now,
    ).insert()

    async def _tx(kind, amount, ref_type):
        await WalletTransaction(
            user_id=client_u.id, transaction_type=kind,
            amount=Decimal128(amount),
            balance_before=Decimal128("0"), balance_after=Decimal128("0"),
            reference_type=ref_type, created_at=now,
            narration=f"{kind.value} {amount}",
        ).insert()

    await _tx(TransactionType.SETTLEMENT_WRITEOFF, writeoff, "POSITION")
    if netted is not None:
        await _tx(TransactionType.SETTLEMENT_OUTSTANDING_RECOVERY, netted, netted_ref)
    return admin, now


async def _row(db, admin, now):
    res = await get_entity_users(
        admin.id, UserRole.ADMIN.value,
        now - timedelta(days=1), now + timedelta(days=1),
    )
    assert len(res["items"]) == 1, res["items"]
    return res["items"][0]


@pytest.mark.asyncio
async def test_netted_phantom_is_not_added_back(db):
    """30,000 booked, 25,000 netted back: only 5,000 was ever unpaid."""
    admin, now = await _seed(db, writeoff="-30000", netted="-25000")
    row = await _row(db, admin, now)

    assert row["written_off"] == "5000.00", "the netting is not house cost"
    # -1,00,000 of loss, 5,000 of it never collected -> 95,000 left the wallet.
    assert row["net_pnl"] == "-95000.00"
    assert row["net_bkg"] == "5000.00"
    assert row["total_pnl"] == "-100000.00", "the figure the client checks"


@pytest.mark.asyncio
async def test_manual_recovery_is_not_netted(db):
    """Collecting an old debt is not a phantom — the house did absorb it."""
    admin, now = await _seed(db, writeoff="-30000", netted="-25000", netted_ref="MANUAL")
    row = await _row(db, admin, now)

    assert row["written_off"] == "30000.00"
    assert row["net_pnl"] == "-70000.00"
    assert row["total_pnl"] == "-75000.00"


@pytest.mark.asyncio
async def test_written_off_column_never_goes_negative(db):
    """A phantom netted here whose booking fell in an earlier window."""
    admin, now = await _seed(db, writeoff="-1000", netted="-9000")
    row = await _row(db, admin, now)

    assert row["written_off"] == "0.00", "clamped, never a negative house cost"
    # net_pnl keeps the signed value: that 8,000 really did leave the wallet.
    assert row["net_pnl"] == "-108000.00"
