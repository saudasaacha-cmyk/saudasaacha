"""The legacy-debt migration moves the shortfall's owner, and keeps the trail.

`scripts/writeoff_legacy_settlement` is a one-shot against production money, so
the things worth pinning are the ones that would be silent if wrong: that the
debt actually reaches zero, that the amount lands in `total_written_off` rather
than vanishing, that no wallet balance moves, that the BOOKED rows survive as
audit, and that a second run is a no-op.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from bson import Decimal128

from app.models.transaction import TransactionStatus, TransactionType, WalletTransaction
from app.models.user import User, UserRole, UserStatus
from app.models.wallet import Wallet
from app.utils.decimal_utils import to_decimal
from scripts import writeoff_legacy_settlement as mig


@pytest.fixture(autouse=True)
def _no_db_bootstrap(monkeypatch):
    """The `db` fixture already ran init_beanie; the script must not reconnect."""

    async def _noop() -> None:
        return

    monkeypatch.setattr(mig, "init_database", _noop)
    monkeypatch.setattr(mig, "close_database", _noop)


async def _mk(code: str, outstanding: str, balance: str) -> Wallet:
    u = User(
        user_code=code,
        email=f"{code.lower()}@example.com",
        mobile=f"99999{code[-5:]}",
        full_name=f"User {code}",
        password_hash="x",
        role=UserRole.CLIENT,
        status=UserStatus.ACTIVE,
    )
    await u.insert()
    w = Wallet(
        user_id=u.id,
        available_balance=Decimal128(balance),
        settlement_outstanding=Decimal128(outstanding),
    )
    await w.insert()
    return w


@pytest_asyncio.fixture
async def debtors(db):
    """Two wallets carrying debt, one clean — the clean one must stay untouched."""
    indebted = await _mk("MIGDEBT01", "287918.03", "104434.07")
    small = await _mk("MIGDEBT02", "0.01", "7.58")
    clean = await _mk("MIGCLEAN01", "0", "5000")
    return indebted, small, clean


@pytest.mark.asyncio
async def test_debt_is_zeroed_and_absorbed_by_the_house(debtors):
    indebted, small, _ = debtors

    assert await mig.main(assume_yes=True) == 0

    for w, owed in ((indebted, "287918.03"), (small, "0.01")):
        fresh = await Wallet.get(w.id)
        assert to_decimal(fresh.settlement_outstanding) == 0, "debt must reach zero"
        assert str(to_decimal(fresh.total_written_off)) == owed, (
            "the amount has to land in total_written_off, not just disappear"
        )


@pytest.mark.asyncio
async def test_no_wallet_balance_moves(debtors):
    indebted, small, clean = debtors
    before = {w.id: to_decimal(w.available_balance) for w in (indebted, small, clean)}

    await mig.main(assume_yes=True)

    for wid, bal in before.items():
        assert to_decimal((await Wallet.get(wid)).available_balance) == bal, (
            "a write-off changes who owns the shortfall, never the cash balance"
        )


@pytest.mark.asyncio
async def test_writes_one_signed_writeoff_row_per_debtor(debtors):
    indebted, small, clean = debtors

    await mig.main(assume_yes=True)

    rows = await WalletTransaction.find(
        WalletTransaction.transaction_type == TransactionType.SETTLEMENT_WRITEOFF
    ).to_list()
    assert len(rows) == 2, "one row per indebted wallet, and none for the clean one"
    assert {r.user_id for r in rows} == {indebted.user_id, small.user_id}

    by_user = {r.user_id: r for r in rows}
    assert str(to_decimal(by_user[indebted.user_id].amount)) == "-287918.03", (
        "the ledger amount is a debit, so it must be negative"
    )
    for r in rows:
        assert to_decimal(r.balance_before) == to_decimal(r.balance_after)
        assert r.status == TransactionStatus.COMPLETED
        assert "absorbed by the house" in r.narration


@pytest.mark.asyncio
async def test_booked_audit_rows_are_kept(debtors):
    """Unlike clear_user_settlement.py, this absorbs the debt without erasing it."""
    indebted, _, _ = debtors
    await WalletTransaction(
        user_id=indebted.user_id,
        transaction_type=TransactionType.SETTLEMENT_OUTSTANDING_BOOKED,
        amount=Decimal128("-287918.03"),
        narration="how the debt arose",
    ).insert()

    await mig.main(assume_yes=True)

    kept = await WalletTransaction.find(
        WalletTransaction.transaction_type == TransactionType.SETTLEMENT_OUTSTANDING_BOOKED
    ).to_list()
    assert len(kept) == 1, "the accrual trail is the audit record — it must survive"


@pytest.mark.asyncio
async def test_second_run_is_a_noop(debtors):
    assert await mig.main(assume_yes=True) == 0
    after_first = await WalletTransaction.find().count()

    assert await mig.main(assume_yes=True) == 0
    assert await WalletTransaction.find().count() == after_first, (
        "re-running must not double-write off an already-cleared debt"
    )


@pytest.mark.asyncio
async def test_clean_database_exits_cleanly(db):
    await _mk("MIGNONE01", "0", "100")
    assert await mig.main(assume_yes=True) == 0
    assert await WalletTransaction.find().count() == 0
