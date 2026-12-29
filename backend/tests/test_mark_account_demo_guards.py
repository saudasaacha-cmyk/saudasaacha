"""Reclassifying an account out of the reports cannot catch a real client.

`--user` takes a typed code, and the whole point of the script is that the
account keeps trading afterwards — so a wrong code would quietly remove a
paying client from every P&L the operator reads. These are the two states
that say "this is somebody real".

    pytest -q backend/tests/test_mark_account_demo_guards.py
"""

from __future__ import annotations

from decimal import Decimal

from scripts.mark_account_demo import _refuse

D = Decimal


def test_the_pentest_account_is_allowed():
    """G3RVM6 after its bogus profit was clawed back: nothing owed, nothing open."""
    assert _refuse(balance=D("0"), open_positions=0, to_demo=True) is None


def test_a_funded_account_is_refused():
    msg = _refuse(balance=D("52000.25"), open_positions=0, to_demo=True)
    assert msg is not None and "real" in msg


def test_an_account_with_an_open_position_is_refused():
    msg = _refuse(balance=D("0"), open_positions=2, to_demo=True)
    assert msg is not None and "open position" in msg


def test_undo_is_never_blocked():
    """Putting an account back to live is the fix for a mistake, so neither
    guard may stand in its way."""
    assert _refuse(balance=D("52000.25"), open_positions=3, to_demo=False) is None
