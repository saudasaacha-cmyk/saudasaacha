"""Wallet — single document per user holding all balance figures.

Money is stored as Decimal128. Updates must occur inside MongoDB transactions
(see services/wallet_service.py).
"""

from __future__ import annotations

from beanie import Indexed, PydanticObjectId
from bson import Decimal128
from pydantic import Field
from pymongo import ASCENDING, IndexModel

from app.models._base import TimestampMixin
from app.models._types import Money


def _zero() -> Decimal128:
    return Decimal128("0")


class Wallet(TimestampMixin):
    user_id: Indexed(PydanticObjectId, unique=True)  # type: ignore[valid-type]

    available_balance: Money = Field(default_factory=_zero)
    used_margin: Money = Field(default_factory=_zero)
    realized_pnl: Money = Field(default_factory=_zero)
    unrealized_pnl: Money = Field(default_factory=_zero)
    credit_limit: Money = Field(default_factory=_zero)

    # Bonus credit pool (Bonus Management, gated by settings.BONUSES_ENABLED).
    # Phantom credit granted by a bonus. Counts toward the stop-out / free-
    # margin base like credit_limit, but ALSO absorbs realized losses — AFTER
    # real available_balance is exhausted (deposit-first), BEFORE
    # settlement_outstanding. `credit` holds the FREE (unlocked) bonus:
    # opening a trade locks bonus BEFORE cash (operator policy), moving the
    # locked amount into `bonus_locked` and back on close. Total bonus value
    # granted = credit + bonus_locked = Σ active UserBonus.current_credit.
    # Zero when bonuses are off.
    credit: Money = Field(default_factory=_zero)

    # Bonus currently tied up in open-position margin (Bonus Management).
    # Restored to `credit` when that margin is released on close.
    bonus_locked: Money = Field(default_factory=_zero)

    # Unrecovered settlement loss — when a stop-out force-close booked a
    # realized loss that exceeded available_balance + credit_limit, the
    # uncoverable shortfall sits here. Recovered automatically against the
    # next DEPOSIT (deducted before crediting available_balance). Read-only
    # for the user; modified only by wallet_service.force_debit and the
    # DEPOSIT recovery branch in wallet_service.adjust.
    settlement_outstanding: Money = Field(default_factory=_zero)

    # Running total the house has absorbed for this user under
    # negative-balance protection. The counterpart to
    # `settlement_outstanding`: a shortfall lands in exactly one of the
    # two, never both. Admin-only — the user is never shown a figure they
    # are not being asked to pay.
    total_written_off: Money = Field(default_factory=_zero)

    # Of the shortfall sitting in settlement_outstanding / total_written_off,
    # how much was booked while the user still had `used_margin` locked on
    # OTHER open positions — i.e. the money existed, it just wasn't in cash
    # form yet. That part is a close-ORDERING artifact, not a real shortfall,
    # and `release_margin` reclaims it from the freed cash
    # (`net_phantom_settlement`). Anything still here once `used_margin`
    # reaches 0 is a GENUINE shortfall and the marker is cleared, so this
    # never becomes "recover settlement from the next deposit" — the
    # behaviour the operator deliberately removed.
    settlement_provisional: Money = Field(default_factory=_zero)

    total_deposits: Money = Field(default_factory=_zero)
    total_withdrawals: Money = Field(default_factory=_zero)
    total_brokerage: Money = Field(default_factory=_zero)
    total_charges: Money = Field(default_factory=_zero)

    # Optimistic-locking version. Increment on each financial mutation.
    version: int = 0

    class Settings:
        name = "wallets"
        indexes = [IndexModel([("user_id", ASCENDING)], unique=True)]
