"""The spread report counts BOTH sides of the market, and trusts the record.

A BUY books above the market (markup positive) and a SELL below it (markup
negative), yet the broker earns on both. The report summed the SIGNED markup,
so a balanced book cancelled itself out and 30 days of trading read as
-1,70,777 against a real 21,97,503.

Since 31-Dec the engine stamps `Trade.spread_applied` — what it actually took
— and the report prefers it. That matters because the old inference read
`order_type` + `close_reason`, and once `spreadOnLimitClose` can be toggled per
segment those two fields no longer decide anything: the settings that governed
a historical fill are gone by the time a report runs. The inference survives
only as the fallback for fills booked before the field existed.
"""

import pytest

from app.api.v1.admin.reports import (
    _INFERRED_SPREAD_FILL,
    _IS_SPREAD_FILL,
    _SPREAD_PER_UNIT,
)


def _eval(expr, doc):
    """Tiny evaluator for the MongoDB aggregation expressions under test.

    Keeps the assertions on the SHIPPED expressions rather than a paraphrase
    of them, without needing a live mongod.
    """
    if isinstance(expr, str) and expr.startswith("$"):
        cur = doc
        for part in expr[1:].split("."):
            if isinstance(cur, list):
                cur = [c.get(part) for c in cur]
            else:
                cur = (cur or {}).get(part)
        return cur
    if not isinstance(expr, dict):
        return expr
    (op, arg), = expr.items()
    if op == "$and":
        return all(_eval(a, doc) for a in arg)
    if op == "$not":
        return not _eval(arg[0] if isinstance(arg, list) else arg, doc)
    if op == "$cond":
        return _eval(arg[1], doc) if _eval(arg[0], doc) else _eval(arg[2], doc)
    if op == "$eq":
        return _eval(arg[0], doc) == _eval(arg[1], doc)
    if op == "$ne":
        return _eval(arg[0], doc) != _eval(arg[1], doc)
    if op == "$gt":
        return _eval(arg[0], doc) > _eval(arg[1], doc)
    if op == "$in":
        return _eval(arg[0], doc) in arg[1]
    if op == "$abs":
        return abs(_eval(arg, doc))
    if op == "$toDouble":
        return float(_eval(arg, doc) or 0)
    if op == "$ifNull":
        v = _eval(arg[0], doc)
        return arg[1] if v is None else v
    if op == "$first":
        v = _eval(arg, doc)
        return v[0] if v else None
    raise AssertionError(f"evaluator missing {op}")


def _fill(order_type="MARKET", close_reason=None, markup=1.5, spread_applied=None):
    return {
        "markup": markup,
        "spread_applied": spread_applied,
        "_o": [{"order_type": order_type, "close_reason": close_reason}],
    }


# ── The recorded value wins ───────────────────────────────────────────
def test_recorded_spread_is_used_verbatim():
    fill = _fill(markup=1.5, spread_applied=4.0)
    assert _eval(_IS_SPREAD_FILL, fill) is True
    assert _eval(_SPREAD_PER_UNIT, fill) == 4.0


def test_a_recorded_limit_close_counts_even_though_it_is_not_a_market_fill():
    """The whole reason the field exists. Under `spreadOnLimitClose` a closing
    LIMIT fill earns real money; the old inference scored it zero."""
    fill = _fill(order_type="LIMIT", markup=-2.0, spread_applied=5.0)
    assert _eval(_INFERRED_SPREAD_FILL, fill) is False  # the old answer
    assert _eval(_IS_SPREAD_FILL, fill) is True  # the right one
    assert _eval(_SPREAD_PER_UNIT, fill) == 5.0


def test_recorded_zero_is_not_counted_as_a_spread_fill():
    fill = _fill(spread_applied=0.0)
    assert _eval(_IS_SPREAD_FILL, fill) is False
    assert _eval(_SPREAD_PER_UNIT, fill) == 0.0


# ── Fallback for fills booked before the field existed ────────────────
def test_plain_market_fill_counts():
    assert _eval(_IS_SPREAD_FILL, _fill()) is True
    assert _eval(_SPREAD_PER_UNIT, _fill()) == 1.5


def test_both_sides_count_the_same():
    """The sign is the side taken, not the direction of the earning."""
    buy, sell = _fill(markup=1.5), _fill(markup=-1.5)
    assert _eval(_SPREAD_PER_UNIT, buy) == _eval(_SPREAD_PER_UNIT, sell) == 1.5
    # Signed summing cancelled these out; absolute summing does not.
    assert buy["markup"] + sell["markup"] == 0.0


def test_bracket_exits_are_excluded():
    """SL_HIT / TP_HIT fire at the user's exact trigger — the engine's
    `_exact_close` guard forgoes the markup, so their `markup` is the trigger
    gap. Counting them overstated 30 days by 1.3 M."""
    for reason in ("SL_HIT", "TP_HIT"):
        assert _eval(_IS_SPREAD_FILL, _fill(close_reason=reason)) is False
        assert _eval(_SPREAD_PER_UNIT, _fill(close_reason=reason)) == 0


def test_server_closes_that_do_take_spread_still_count():
    for reason in ("STOP_OUT", "CARRY_FORWARD_MARK", "ADMIN_CLOSE"):
        assert _eval(_IS_SPREAD_FILL, _fill(close_reason=reason)) is True


def test_parked_orders_are_excluded_when_nothing_was_recorded():
    """A LIMIT / SL-M booked before `spreadOnLimitClose` existed took no
    spread: its markup is limit-minus-LTP, not revenue."""
    for ot in ("LIMIT", "SL", "SL_M"):
        assert _eval(_IS_SPREAD_FILL, _fill(order_type=ot)) is False
        assert _eval(_SPREAD_PER_UNIT, _fill(order_type=ot)) == 0


def test_unmeasured_fill_is_not_a_zero_spread_fill():
    assert _eval(_IS_SPREAD_FILL, _fill(markup=None)) is False


def test_missing_order_does_not_count():
    assert _eval(_IS_SPREAD_FILL, {"markup": 1.0, "spread_applied": None, "_o": []}) is False


# ── Whole-report invariant ────────────────────────────────────────────
@pytest.mark.parametrize(
    "fill",
    [
        _fill(),
        _fill(markup=-1.5),
        _fill(order_type="LIMIT"),
        _fill(order_type="LIMIT", spread_applied=5.0),
        _fill(close_reason="SL_HIT"),
        _fill(close_reason="SL_HIT", spread_applied=3.0),
        _fill(markup=None),
        _fill(spread_applied=0.0),
    ],
)
def test_the_two_expressions_never_disagree(fill):
    """`is_spread` drives the fill COUNT and `spread` drives the MONEY. A fill
    counted but valued at zero drags the "avg per fill" tile down; a fill
    valued but not counted inflates it. They must agree on every shape."""
    counted = _eval(_IS_SPREAD_FILL, fill)
    value = _eval(_SPREAD_PER_UNIT, fill)
    assert counted == (value > 0)
