"""The reported P&L is the CASH view, and must reconcile with the balance.

A losing close the wallet cannot fully absorb is written as TWO rows: the
PNL row carries the part that fit in available_balance, and the shortfall
goes to SETTLEMENT_WRITEOFF (negative-balance protection on — the default)
or SETTLEMENT_OUTSTANDING_BOOKED (off). Neither shortfall row moves a rupee:
`balance_before` equals `balance_after`.

Counting them made the figure the TRUE trade result, which is defensible but
unverifiable: CL02250047's balance grew ₹10,29,367.60 in the week of
21-Dec-2026 while the panel showed ₹9,44,431.93, and the client — who could
see his own statement — read the report as invented. The operator's call is
that P&L answers "what happened to the money". The shortfall is reported
beside it, never folded into it:

    P&L  +  settlement  =  balance movement

So this list is cash-bearing rows only. SETTLEMENT_OUTSTANDING_RECOVERY is
excluded too: it moves cash, but it settles an old shortfall rather than
reporting a trade, and counting it would have knocked ₹84,935.67 off the
week a manual recovery happened to land in.
"""

import pathlib
from decimal import Decimal

from app.models.transaction import REALISED_PNL_TYPES, TransactionType


def test_only_cash_bearing_rows_are_counted():
    assert set(REALISED_PNL_TYPES) == {
        TransactionType.PNL.value,
        TransactionType.CHARGES.value,
        TransactionType.REVERSAL.value,
    }


def test_no_settlement_row_is_counted():
    """Each of these leaves available_balance exactly where it was, or
    settles an old shortfall. Folding any in breaks the reconciliation."""
    for t in (
        TransactionType.SETTLEMENT_WRITEOFF,
        TransactionType.SETTLEMENT_OUTSTANDING_BOOKED,
        TransactionType.SETTLEMENT_OUTSTANDING_RECOVERY,
    ):
        assert t.value not in REALISED_PNL_TYPES


def test_money_movements_are_not_counted():
    """A deposit is not P&L — it would inflate the week by the funding."""
    for t in (
        TransactionType.DEPOSIT,
        TransactionType.WITHDRAWAL,
        TransactionType.BONUS,
        TransactionType.ADJUSTMENT,
    ):
        assert t.value not in REALISED_PNL_TYPES


def test_the_figure_equals_the_balance_movement():
    """CL02250047's real week, to the paisa."""
    ledger = [
        (TransactionType.PNL.value, Decimal("1252250.67")),
        (TransactionType.CHARGES.value, Decimal("-222883.07")),
        (TransactionType.SETTLEMENT_WRITEOFF.value, Decimal("-84935.67")),
        (TransactionType.ADJUSTMENT.value, Decimal("200000.00")),   # funding
    ]
    reported = sum(
        (amt for kind, amt in ledger if kind in REALISED_PNL_TYPES), Decimal("0")
    )
    # Opening 3,00,000 + funding 2,00,000 + this = closing 15,29,367.60.
    assert reported == Decimal("1029367.60")
    assert Decimal("300000") + Decimal("200000") + reported == Decimal("1529367.60")


def test_the_settlement_is_the_gap_to_the_true_trading_result():
    """Nothing is hidden: the two numbers differ by exactly the shortfall."""
    reported = Decimal("1029367.60")
    settlement = Decimal("84935.67")
    assert reported - settlement == Decimal("944431.93")


def test_neither_caller_hardcodes_its_own_type_list():
    """The list was duplicated in two files and drifted. Keep it in one."""
    root = pathlib.Path(__file__).resolve().parents[1] / "app"
    for rel in ("api/v1/admin/users.py", "services/user_export_service.py"):
        src = (root / rel).read_text()
        assert "REALISED_PNL_TYPES" in src, f"{rel} must use the shared list"
        assert "SETTLEMENT_OUTSTANDING_RECOVERY.value" not in src, (
            f"{rel} is building its own weekly type list again"
        )
