"""The recovery script must refuse rather than clamp.

It takes real money off a live client, so every way of asking for the wrong
amount has to stop the script instead of quietly moving a different sum.
"""

from decimal import Decimal

import pytest

from scripts.recover_writeoff import _refuse

AVAIL = Decimal("1529367.60")
WRITTEN = Decimal("277737.57")


def test_a_normal_recovery_is_allowed():
    assert _refuse(AVAIL, WRITTEN, Decimal("84935.67")) is None


def test_recovering_the_whole_written_off_total_is_allowed():
    assert _refuse(AVAIL, WRITTEN, WRITTEN) is None


@pytest.mark.parametrize("want", [Decimal("0"), Decimal("-1")])
def test_nothing_or_negative_is_refused(want):
    assert _refuse(AVAIL, WRITTEN, want) == "nothing to recover"


def test_more_than_was_ever_written_off_is_refused():
    """The house cannot take back more than it gave up."""
    msg = _refuse(AVAIL, WRITTEN, WRITTEN + Decimal("0.01"))
    assert msg and msg.startswith("REFUSED: only")


def test_more_than_the_balance_is_refused():
    """A wallet must never go negative -- that is the whole point of the
    write-off this script is reversing."""
    poor = Decimal("1000.00")
    msg = _refuse(poor, WRITTEN, Decimal("84935.67"))
    assert msg and "push it negative" in msg


def test_the_balance_guard_beats_the_written_off_guard_when_both_would_fire():
    """Order matters only for the message; both must still refuse."""
    assert _refuse(Decimal("10"), Decimal("5"), Decimal("100")) is not None
