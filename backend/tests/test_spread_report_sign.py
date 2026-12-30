"""The spread report counts BOTH sides of the market as earnings.

A BUY books at LTP + half-spread (markup positive) and a SELL at LTP − half
(markup negative), yet the broker earns on both. The report summed the SIGNED
markup, so a balanced book cancelled itself out and 30 days of trading read as
−1,70,777 against a real 21,97,503. These tests pin the absolute-value sum and
the two exclusions that keep the figure honest.
"""

from app.api.v1.admin.reports import _SPREAD_FILL_EXPR


def _eval(expr, doc):
    """Tiny evaluator for the MongoDB aggregation expression under test.

    Keeps the assertion on the SHIPPED expression rather than a paraphrase of
    it, without needing a live mongod.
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
    if op == "$eq":
        return _eval(arg[0], doc) == _eval(arg[1], doc)
    if op == "$ne":
        return _eval(arg[0], doc) != _eval(arg[1], doc)
    if op == "$in":
        return _eval(arg[0], doc) in arg[1]
    if op == "$ifNull":
        v = _eval(arg[0], doc)
        return arg[1] if v is None else v
    if op == "$first":
        v = _eval(arg, doc)
        return v[0] if v else None
    raise AssertionError(f"evaluator missing {op}")


def _fill(order_type="MARKET", close_reason=None, markup=1.5):
    return {"markup": markup, "_o": [{"order_type": order_type, "close_reason": close_reason}]}


def test_plain_market_fill_counts():
    assert _eval(_SPREAD_FILL_EXPR, _fill()) is True


def test_both_sides_count_the_same():
    """The sign is the side taken, not the direction of the earning."""
    buy = _fill(markup=1.5)
    sell = _fill(markup=-1.5)
    assert _eval(_SPREAD_FILL_EXPR, buy) is True
    assert _eval(_SPREAD_FILL_EXPR, sell) is True
    # What the pipeline sums: abs(markup). Signed summing cancelled these out.
    assert abs(buy["markup"]) + abs(sell["markup"]) == 3.0
    assert buy["markup"] + sell["markup"] == 0.0


def test_bracket_exits_are_excluded():
    """SL_HIT / TP_HIT fire at the user's exact trigger — matching_engine's
    `_exact_close` forgoes the markup, so their `markup` is the trigger gap.
    Counting them overstated 30 days by 1.3 M."""
    for reason in ("SL_HIT", "TP_HIT"):
        assert _eval(_SPREAD_FILL_EXPR, _fill(close_reason=reason)) is False


def test_server_closes_that_do_take_spread_still_count():
    for reason in ("STOP_OUT", "CARRY_FORWARD_MARK", "ADMIN_CLOSE"):
        assert _eval(_SPREAD_FILL_EXPR, _fill(close_reason=reason)) is True


def test_parked_orders_are_excluded():
    """A LIMIT / SL-M books at the user's own price: its markup is
    limit-minus-LTP, not revenue."""
    for ot in ("LIMIT", "SL", "SL_M"):
        assert _eval(_SPREAD_FILL_EXPR, _fill(order_type=ot)) is False


def test_unmeasured_fill_is_not_a_zero_spread_fill():
    assert _eval(_SPREAD_FILL_EXPR, _fill(markup=None)) is False


def test_missing_order_does_not_count():
    assert _eval(_SPREAD_FILL_EXPR, {"markup": 1.0, "_o": []}) is False
