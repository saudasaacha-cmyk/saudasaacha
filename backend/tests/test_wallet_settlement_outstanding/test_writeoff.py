"""Negative-balance protection: the house absorbs a shortfall, nobody is billed.

The operator's client kept asking the same question — "stop-out is set at
100%, so how does the user lose more than their balance?" — and kept being
told it was market movement. Both are right: at 100% the trigger IS the zero
line, so anything that happens between the decision and the fill lands past
it. The shortfall is arithmetic, not a defect.

What was a defect is who owned it. The same rupees were counted twice: as a
debt on the user's wallet AND as collected profit inside `net_house_pnl`,
which is what sub-admin shares are paid from. Both cannot be true. The house
was paying out shares on money that never arrived.

So a shortfall now lands in exactly ONE place, and these tests pin that
boundary:

  * protection ON  (default) -> `total_written_off`, ledger says WRITEOFF
  * protection OFF (admin)   -> `settlement_outstanding`, user still owes it

`available_balance` floors at 0 on both paths — it never went negative and
still doesn't. That part of the client's ask was already satisfied; what they
were actually objecting to was the debt, not the sign.

    pytest -q backend/tests/test_wallet_settlement_outstanding/test_writeoff.py
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from bson import Decimal128

from app.models.transaction import TransactionType, WalletTransaction
from app.models.wallet import Wallet
from app.services import wallet_service


async def _wallet_of(user) -> Wallet:
    return await Wallet.find_one(Wallet.user_id == user.id)


# ── protection ON (the default) ──────────────────────────────────────


@pytest.mark.asyncio
async def test_the_house_absorbs_a_shortfall_instead_of_billing_it(db, user, wallet):
    """Wallet holds 1000, a 1500 loss lands: 500 is the house's, not the user's."""
    await wallet_service.force_debit(
        user_id=user.id,
        amount=Decimal("1500"),
        transaction_type=TransactionType.TRADE,
        narration="stop-out close",
    )
    w = await _wallet_of(user)
    assert Decimal(str(w.available_balance)) == Decimal("0")
    assert Decimal(str(w.settlement_outstanding)) == Decimal("0")
    assert Decimal(str(w.total_written_off)) == Decimal("500")


@pytest.mark.asyncio
async def test_the_ledger_says_who_paid(db, user, wallet):
    """A WRITEOFF row, not a BOOKED one — the admin needs to tell them apart."""
    await wallet_service.force_debit(
        user_id=user.id,
        amount=Decimal("1500"),
        transaction_type=TransactionType.TRADE,
        narration="stop-out close",
    )
    kinds = [
        t.transaction_type
        for t in await WalletTransaction.find(WalletTransaction.user_id == user.id).to_list()
    ]
    assert TransactionType.SETTLEMENT_WRITEOFF in kinds
    assert TransactionType.SETTLEMENT_OUTSTANDING_BOOKED not in kinds


@pytest.mark.asyncio
async def test_a_realised_loss_through_adjust_is_absorbed_too(db, user, wallet):
    """`adjust` is the live stop-out path — the P&L debit, not force_debit.
    `matching_engine` calls it for every close, and for PNL it floors at 0
    rather than raising, so this is where a stop-out shortfall is really born."""
    await wallet_service.adjust(
        user_id=user.id,
        amount=Decimal("-1800"),
        transaction_type=TransactionType.PNL,
        narration="Realized loss on BTCUSD close",
    )
    w = await _wallet_of(user)
    assert Decimal(str(w.available_balance)) == Decimal("0")
    assert Decimal(str(w.settlement_outstanding)) == Decimal("0")
    assert Decimal(str(w.total_written_off)) == Decimal("800")


@pytest.mark.asyncio
async def test_a_debt_booked_before_protection_is_left_alone(db, user, wallet):
    """Protection is not a reversal. An existing debt stays until someone
    decides to clear it — a new shortfall must not quietly absorb the old one
    (or, worse, double-count it in both buckets)."""
    w = await _wallet_of(user)
    w.settlement_outstanding = Decimal128("300")
    await w.save()

    await wallet_service.force_debit(
        user_id=user.id,
        amount=Decimal("1500"),
        transaction_type=TransactionType.TRADE,
        narration="stop-out close",
    )
    w = await _wallet_of(user)
    assert Decimal(str(w.settlement_outstanding)) == Decimal("300")  # untouched
    assert Decimal(str(w.total_written_off)) == Decimal("500")  # the new one


@pytest.mark.asyncio
async def test_a_loss_inside_the_balance_costs_the_house_nothing(db, user, wallet):
    """The common case must not touch either bucket."""
    await wallet_service.force_debit(
        user_id=user.id,
        amount=Decimal("400"),
        transaction_type=TransactionType.TRADE,
        narration="ordinary close",
    )
    w = await _wallet_of(user)
    assert Decimal(str(w.available_balance)) == Decimal("600")
    assert Decimal(str(w.total_written_off)) == Decimal("0")
    assert Decimal(str(w.settlement_outstanding)) == Decimal("0")


# ── the two paths never overlap ──────────────────────────────────────


@pytest.mark.asyncio
async def test_billing_mode_still_bills(db, user, wallet, bills_the_user):
    """The admin can go back. Same shortfall, the other bucket — and the
    write-off total stays clean, so the house's cost is never overstated."""
    await wallet_service.force_debit(
        user_id=user.id,
        amount=Decimal("1500"),
        transaction_type=TransactionType.TRADE,
        narration="stop-out close",
    )
    w = await _wallet_of(user)
    assert Decimal(str(w.settlement_outstanding)) == Decimal("500")
    assert Decimal(str(w.total_written_off)) == Decimal("0")


@pytest.mark.asyncio
async def test_the_balance_floors_at_zero_whichever_mode_is_on(db, user, wallet):
    """The user's balance never goes negative. It never did — the debt, not
    the sign, is what the client was objecting to."""
    await wallet_service.force_debit(
        user_id=user.id,
        amount=Decimal("99999"),
        transaction_type=TransactionType.TRADE,
        narration="catastrophic close",
    )
    w = await _wallet_of(user)
    assert Decimal(str(w.available_balance)) == Decimal("0")


@pytest.mark.asyncio
async def test_protection_is_on_when_nobody_has_configured_it(db):
    """Absent setting row must read as ON: a fresh deploy protects users
    rather than silently billing them until an admin notices."""
    assert await wallet_service.is_settlement_writeoff_on() is True
