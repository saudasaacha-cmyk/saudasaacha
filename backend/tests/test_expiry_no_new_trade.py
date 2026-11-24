"""No new positions in a contract's final days — closing still allowed.

Segment setting `expiryNoNewTradeDays`. Calendar days, expiry day included:
3 on a Thursday expiry blocks Tue, Wed and Thu, so Monday is the last day a
position can be opened.

    pytest -q backend/tests/test_expiry_no_new_trade.py
"""

from __future__ import annotations

import inspect
import re
from datetime import date
from types import SimpleNamespace

import pytest

from app.models.netting import NettingFieldsBase, NettingFieldsRequired
from app.services import order_validator
from app.services.netting_service import _to_legacy_dict
from app.services.order_validator import expiry_window_blocks_new_trade

THURSDAY_EXPIRY = date(2026, 9, 24)


@pytest.mark.parametrize(
    ("today", "blocked"),
    [
        (date(2026, 9, 18), False),  # a week out
        (date(2026, 9, 21), False),  # Monday — last day to open
        (date(2026, 9, 22), True),   # Tuesday — window opens
        (date(2026, 9, 23), True),   # Wednesday
        (date(2026, 9, 24), True),   # expiry day itself
    ],
)
def test_three_day_window_covers_expiry_day_and_the_two_before(today, blocked):
    assert (
        expiry_window_blocks_new_trade(expiry=THURSDAY_EXPIRY, today=today, days=3)
        is blocked
    )


def test_zero_days_turns_the_rule_off():
    assert (
        expiry_window_blocks_new_trade(
            expiry=THURSDAY_EXPIRY, today=date(2026, 9, 24), days=0
        )
        is False
    )


def test_one_day_means_expiry_day_only():
    assert (
        expiry_window_blocks_new_trade(
            expiry=THURSDAY_EXPIRY, today=date(2026, 9, 23), days=1
        )
        is False
    )
    assert (
        expiry_window_blocks_new_trade(
            expiry=THURSDAY_EXPIRY, today=date(2026, 9, 24), days=1
        )
        is True
    )


def test_instruments_without_an_expiry_are_untouched():
    # Cash equity, forex, crypto — nothing to count down to.
    assert (
        expiry_window_blocks_new_trade(expiry=None, today=date(2026, 9, 24), days=3)
        is False
    )


def test_an_already_expired_contract_is_not_this_rule_s_business():
    # The contract-live guard rejects those; this rule must not also claim
    # them, or the user gets the wrong reason.
    assert (
        expiry_window_blocks_new_trade(
            expiry=THURSDAY_EXPIRY, today=date(2026, 9, 25), days=3
        )
        is False
    )


def test_bad_types_never_raise_inside_validation():
    assert (
        expiry_window_blocks_new_trade(expiry="2026-09-24", today=date.today(), days=3)
        is False
    )


# ── Wiring: does the configured number actually REACH the rule? ──────
# Everything above tests the rule in isolation, which is exactly how the
# setting stayed dead: the rule was right and the number never arrived.
# `_to_legacy_dict` is the only channel between an admin's input and the
# window above, and it uses its own snake_case names — so a field present
# on every model layer, merged correctly through NETTING_FIELDS, still
# goes nowhere unless it is also emitted there.
VALIDATOR_KEY = "expiry_no_new_trade_days"


def _resolved(segment_days=None, override_days=None) -> dict:
    """The dict `order_validator` actually sees, built the way the resolver
    builds it. A plain namespace stands in for the Beanie document because
    `_to_legacy_dict` only ever reads attributes off it."""
    seg = SimpleNamespace(**NettingFieldsRequired().model_dump(), name="MCX_FUTURE")
    if segment_days is not None:
        seg.expiryNoNewTradeDays = segment_days
    override = None
    if override_days is not None:
        override = NettingFieldsBase()
        override.expiryNoNewTradeDays = override_days
    return _to_legacy_dict(seg, override)


def test_the_validator_reads_a_key_the_resolver_actually_emits():
    """THE bug, and the only test that could have caught it. Couples the two
    sides so a rename on either fails here instead of silently reading 0."""
    src = inspect.getsource(order_validator)
    m = re.search(r'_expiry_no_new_days = int\(s\.get\("([^"]+)"\)', src)
    assert m, "the validator no longer reads this setting in the expected shape"
    key = m.group(1)
    assert key in _resolved(segment_days=5), f"validator reads {key!r}, which the resolver never emits"


def test_a_segment_level_number_reaches_the_rule():
    assert _resolved(segment_days=5)[VALIDATOR_KEY] == 5


def test_a_script_override_beats_the_segment_number():
    """What the per-script ask needs: GOLDFUT at 7 while MCX_FUTURE sits at
    3, each counted against that contract's own expiry date."""
    assert _resolved(segment_days=3, override_days=7)[VALIDATOR_KEY] == 7


def test_an_untouched_segment_blocks_nothing():
    """The default has to stay off. A stray window on every expiry would be
    a worse bug than the dead setting this replaces."""
    assert _resolved()[VALIDATOR_KEY] == 0


def test_zero_on_a_script_is_a_real_value_but_none_still_inherits():
    """So one script can opt OUT of a segment-wide window, while a script
    row that simply doesn't set the field keeps the segment's number."""
    assert _resolved(segment_days=4, override_days=0)[VALIDATOR_KEY] == 0
    assert _resolved(segment_days=4, override_days=None)[VALIDATOR_KEY] == 4
