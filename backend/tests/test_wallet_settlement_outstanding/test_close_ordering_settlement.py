"""Regression: a shortfall booked only because a SIBLING position's margin
hadn't been released yet is not a real shortfall.

Production shape (CL02250047, 27-Nov-2026, millisecond ledger):

    12:59:12.165  CHARGES                         -1,000.00   62,625 -> 61,625
    12:59:12.179  PNL                            -61,625.00   61,625 ->      0
    12:59:12.184  SETTLEMENT_OUTSTANDING_BOOKED  -16,475.00        0 ->      0
    12:59:12.938  CHARGES                         -1,250.00   75,000 -> 73,750
    12:59:12.960  PNL                            -29,250.00   73,750 -> 44,500

The COPPER loss was 78,100 against 62,625 of free cash — the other 75,000 was
margin locked on the ZINC position, which closed 0.754 s later and released
it. The shortfall was an artifact of close ORDERING, not of an empty wallet.

`risk_enforcer` already corrected this inside the stop-out batch, but stop-out
fires ~4 times to ~133 auto-squareoffs — SL, TP and user-initiated closes (so,
essentially all closes) had no correction. The guard now sits in
`wallet_service.release_margin`, which every close path routes through.
"""

from decimal import Decimal

import pytest
from bson import Decimal128

from app.models.transaction import TransactionType, WalletTransaction
from app.models.wallet import Wallet
from app.services import wallet_service


def _d(v) -> Decimal:
    return Decimal(str(v))


async def _set(wallet: Wallet, **fields) -> None:
    await Wallet.get_motor_collection().update_one(
        {"_id": wallet.id},
        {"$set": {k: Decimal128(str(v)) for k, v in fields.items()}},
    )


async def _settlement_rows(user_id) -> list[WalletTransaction]:
    return await WalletTransaction.find(
        WalletTransaction.user_id == user_id,
        {
            "transaction_type": {
                "$in": [
                    TransactionType.SETTLEMENT_WRITEOFF.value,
                    TransactionType.SETTLEMENT_OUTSTANDING_BOOKED.value,
                    TransactionType.SETTLEMENT_OUTSTANDING_RECOVERY.value,
                ]
            }
        },
    ).to_list()


@pytest.mark.asyncio
async def test_sibling_margin_release_nets_close_ordering_shortfall(db, user, wallet):
    """The CL02250047 sequence, to the rupee. No shortfall may survive it."""
    # COPPER's own margin is already back (matching_engine releases the
    # closing position's margin before booking its charges / P&L); ZINC's
    # 75,000 is still locked.
    await _set(wallet, available_balance=62625, used_margin=75000)

    await wallet_service.adjust(
        user.id,
        Decimal("-1000"),
        transaction_type=TransactionType.CHARGES,
        narration="COPPER close charges",
    )
    await wallet_service.adjust(
        user.id,
        Decimal("-78100"),
        transaction_type=TransactionType.PNL,
        narration="Realized loss on COPPER close",
    )

    # ZINC closes 0.754 s later — its margin comes back first, then charges
    # and P&L, exactly as execute_market_order orders them.
    await wallet_service.release_margin(user.id, Decimal("75000"))
    await wallet_service.adjust(
        user.id,
        Decimal("-1250"),
        transaction_type=TransactionType.CHARGES,
        narration="ZINC close charges",
    )
    await wallet_service.adjust(
        user.id,
        Decimal("-29250"),
        transaction_type=TransactionType.PNL,
        narration="Realized loss on ZINC close",
    )

    w = await Wallet.find_one(Wallet.user_id == user.id)
    # 137,625 of cash in, 109,600 of charges + losses out.
    assert _d(w.available_balance) == Decimal("28025"), (
        "the whole loss had to come off cash — 44,500 means the shortfall "
        "was written off while the sibling's margin was still locked"
    )
    assert _d(w.total_written_off) == Decimal("0")
    assert _d(w.settlement_outstanding) == Decimal("0")
    assert _d(w.settlement_provisional) == Decimal("0")
    assert _d(w.used_margin) == Decimal("0")

    # Ledger: whatever was booked has to carry a matching reversal, so an
    # operator sweeping for live shortfalls finds nothing standing. (The
    # booking row itself cannot be suppressed — see the module docstring of
    # wallet_service.net_phantom_settlement.)
    rows = await _settlement_rows(user.id)
    booked = [
        _d(r.amount)
        for r in rows
        if r.transaction_type != TransactionType.SETTLEMENT_OUTSTANDING_RECOVERY
    ]
    recovered = [
        _d(r.amount)
        for r in rows
        if r.transaction_type == TransactionType.SETTLEMENT_OUTSTANDING_RECOVERY
    ]
    assert sum(booked, Decimal("0")) == sum(recovered, Decimal("0")), (
        f"booked shortfall was not reversed: "
        f"{[(r.transaction_type.value, str(r.amount)) for r in rows]}"
    )


@pytest.mark.asyncio
async def test_genuine_shortfall_still_writes_off(db, user, wallet):
    """A client who really is out of money still accrues the write-off — and
    no later margin release claws it back (that would be the deliberately
    removed "recover settlement from the next deposit" behaviour)."""
    # Nothing locked anywhere: the money genuinely is not there.
    await _set(wallet, available_balance=1000, used_margin=0)

    await wallet_service.adjust(
        user.id,
        Decimal("-1500"),
        transaction_type=TransactionType.PNL,
        narration="Realized loss, wallet exhausted",
    )

    w = await Wallet.find_one(Wallet.user_id == user.id)
    assert _d(w.available_balance) == Decimal("0")
    assert _d(w.total_written_off) == Decimal("500")
    assert _d(w.settlement_provisional) == Decimal("0")

    # The client tops up and trades again. Blocking then releasing margin
    # must NOT reclaim the house's write-off.
    await wallet_service.adjust(
        user.id,
        Decimal("5000"),
        transaction_type=TransactionType.DEPOSIT,
        narration="Top-up",
    )
    await wallet_service.block_margin(user.id, Decimal("2000"))
    await wallet_service.release_margin(user.id, Decimal("2000"))

    w = await Wallet.find_one(Wallet.user_id == user.id)
    assert _d(w.available_balance) == Decimal("5000")
    assert _d(w.total_written_off) == Decimal("500")


@pytest.mark.asyncio
async def test_only_the_locked_slice_is_reclaimed(db, user, wallet):
    """Mixed case: the sibling's margin covers part of the shortfall. That
    part nets; the rest is genuine and the house keeps eating it."""
    await _set(wallet, available_balance=1000, used_margin=2000)

    await wallet_service.adjust(
        user.id,
        Decimal("-10000"),
        transaction_type=TransactionType.PNL,
        narration="Realized loss far past the book",
    )
    w = await Wallet.find_one(Wallet.user_id == user.id)
    assert _d(w.total_written_off) == Decimal("9000")
    # Only what the locked margin could ever cover is provisional.
    assert _d(w.settlement_provisional) == Decimal("2000")

    await wallet_service.release_margin(user.id, Decimal("2000"))

    w = await Wallet.find_one(Wallet.user_id == user.id)
    assert _d(w.available_balance) == Decimal("0")
    assert _d(w.total_written_off) == Decimal("7000")
    # Book is flat — the leftover is genuine, so the marker is gone for good.
    assert _d(w.settlement_provisional) == Decimal("0")
