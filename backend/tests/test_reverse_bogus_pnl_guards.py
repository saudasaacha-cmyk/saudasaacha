"""The clawback refuses rather than clamps.

Reversing a bogus payout moves real money out of a real wallet, so every way
of getting the sum wrong has to stop the script instead of quietly adjusting
it — the failure mode being guarded against is discovering months later that
a number nobody chose was the one that moved.

    pytest -q backend/tests/test_reverse_bogus_pnl_guards.py
"""

from __future__ import annotations

from decimal import Decimal

from scripts.reverse_bogus_pnl import _refuse

D = Decimal


def test_the_real_case_is_allowed():
    """G3RVM6: Rs 11,00,021.56 booked from the zero-quote fills, balance
    Rs 10,99,909.60 after brokerage. Reversing the balance lands on zero."""
    assert _refuse(avail=D("1099909.60"), booked=D("1100021.56"), want=D("1099909.60")) is None


def test_reversing_more_than_was_booked_is_refused():
    msg = _refuse(avail=D("5000"), booked=D("1000"), want=D("2000"))
    assert msg is not None and "only 1,000.00" in msg


def test_a_reversal_that_would_go_negative_is_refused():
    """The whole booked profit exceeds the balance by the brokerage already
    charged on the bogus fills. That must stop the script, not float the
    wallet below zero."""
    msg = _refuse(avail=D("1099909.60"), booked=D("1100021.56"), want=D("1100021.56"))
    assert msg is not None and "negative" in msg


def test_wrong_symbol_list_is_refused_not_treated_as_zero():
    msg = _refuse(avail=D("5000"), booked=D("0"), want=D("100"))
    assert msg is not None and "--symbol" in msg


def test_nothing_to_do_is_refused():
    assert _refuse(avail=D("5000"), booked=D("1000"), want=D("0")) is not None


def test_a_negative_amount_cannot_be_used_to_credit_the_wallet():
    assert _refuse(avail=D("5000"), booked=D("1000"), want=D("-500")) is not None
