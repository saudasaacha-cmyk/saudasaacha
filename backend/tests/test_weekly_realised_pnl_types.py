"""The week's realised P&L must count BOTH halves of a split loss.

Bug this pins (user CL02250047, week of 21-Dec-2026): the users list showed
₹10,29,367.60 for the week while the accounts dashboard showed ₹9,44,431.93
for the same user, same week — a gap of ₹84,935.67 that was exactly the
week's SETTLEMENT_WRITEOFF rows.

Cause: a losing close the wallet cannot fully absorb is written as TWO rows.
The primary PNL row carries only the part that fit in available_balance; the
shortfall goes to SETTLEMENT_WRITEOFF (negative-balance protection on — the
default) or SETTLEMENT_OUTSTANDING_BOOKED (off). The weekly aggregate listed
only the OFF variant, so with protection on the shortfall was never counted
and the week looked better than it was by the whole written-off amount.
"""

from decimal import Decimal

from app.models.transaction import REALISED_PNL_TYPES, TransactionType


def test_both_shortfall_variants_are_counted():
    """Either one missing understates the loss by the whole shortfall."""
    assert TransactionType.SETTLEMENT_WRITEOFF.value in REALISED_PNL_TYPES
    assert TransactionType.SETTLEMENT_OUTSTANDING_BOOKED.value in REALISED_PNL_TYPES


def test_pnl_and_brokerage_are_counted():
    assert TransactionType.PNL.value in REALISED_PNL_TYPES
    assert TransactionType.CHARGES.value in REALISED_PNL_TYPES
    assert TransactionType.REVERSAL.value in REALISED_PNL_TYPES


def test_money_movements_are_not_counted():
    """A deposit is not P&L — it would inflate the week by the funding."""
    for t in (
        TransactionType.DEPOSIT,
        TransactionType.WITHDRAWAL,
        TransactionType.BONUS,
        TransactionType.ADJUSTMENT,
    ):
        assert t.value not in REALISED_PNL_TYPES


def test_split_loss_sums_back_to_the_full_realised_loss():
    """CL02250047's shape: wallet absorbed part, the house ate the rest."""
    # One stop-out: position booked a ₹70,000 loss, the wallet held ₹2,210.76.
    ledger = [
        (TransactionType.PNL.value, Decimal("-2210.76")),
        (TransactionType.SETTLEMENT_WRITEOFF.value, Decimal("-67789.24")),
    ]
    position_realized_pnl = Decimal("-70000.00")

    counted = sum(
        (amt for kind, amt in ledger if kind in REALISED_PNL_TYPES), Decimal("0")
    )
    assert counted == position_realized_pnl

    # The old list — the bug — saw only the part the wallet could absorb.
    old_types = [t for t in REALISED_PNL_TYPES if t != TransactionType.SETTLEMENT_WRITEOFF.value]
    stale = sum((amt for kind, amt in ledger if kind in old_types), Decimal("0"))
    assert stale == Decimal("-2210.76")
    assert stale - position_realized_pnl == Decimal("67789.24")  # the gap


def test_neither_caller_hardcodes_its_own_type_list():
    """The list was duplicated in two files and drifted. Keep it in one."""
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1] / "app"
    for rel in ("api/v1/admin/users.py", "services/user_export_service.py"):
        src = (root / rel).read_text()
        assert "REALISED_PNL_TYPES" in src, f"{rel} must use the shared list"
        assert "SETTLEMENT_OUTSTANDING_RECOVERY.value" not in src, (
            f"{rel} is building its own weekly type list again"
        )
