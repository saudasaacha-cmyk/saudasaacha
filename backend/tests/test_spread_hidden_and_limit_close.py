"""The two Segment Settings spread toggles.

`spreadHiddenFromFeed` — publish the real BID/ASK and still fill at the spread
price. This works because display and execution were already independent: the
feed overlay only moves bid/ask and never the LTP, and the matching engine
marks the fill up off that same untouched LTP. The flag suppresses the display
half only.

`spreadOnLimitClose` — take the spread on a CLOSING parked order too, measured
off the user's own limit price. Bracket SL/TP fires stay excluded: they exit at
exactly the trigger the user set (operator decision, 2026-06-23).

Both default OFF, so an untouched segment behaves exactly as it did before.
"""

from decimal import Decimal

import pytest

from app.models._base import OrderAction
from app.models.netting import NettingFieldsBase, NettingFieldsRequired
from app.services.matching_engine import close_spread_price


# ── Defaults: nothing changes until an operator opts in ───────────────
def test_both_toggles_default_off_on_the_base_segment():
    seg = NettingFieldsRequired()
    assert seg.spreadHiddenFromFeed is False
    assert seg.spreadOnLimitClose is False


def test_override_layers_inherit_rather_than_force():
    """NULL on an override means "inherit", not "off" — otherwise every
    untouched user row would silently override the segment."""
    override = NettingFieldsBase()
    assert override.spreadHiddenFromFeed is None
    assert override.spreadOnLimitClose is None


def test_both_toggles_reach_the_resolver_field_list():
    """NETTING_FIELDS is derived from the model, and every merge, save and
    cascade step filters on it — a field missing from it is silently dropped
    at every tier (the dead `expiryNoNewTradeDays` bug)."""
    from app.services.netting_service import NETTING_FIELDS

    assert "spreadHiddenFromFeed" in NETTING_FIELDS
    assert "spreadOnLimitClose" in NETTING_FIELDS


# ── close_spread_price: the money decision ────────────────────────────
def test_sell_close_receives_less():
    """Client closes a long: SELL LIMIT 105, spread 10 pips → fills at 100."""
    assert close_spread_price(
        fill_price=Decimal("105"), action=OrderAction.SELL, spread_pips=Decimal("10")
    ) == (Decimal("100.00"), Decimal("5.00"))


def test_buy_close_pays_more():
    """Client closes a short: BUY LIMIT 105, spread 10 pips → fills at 110."""
    assert close_spread_price(
        fill_price=Decimal("105"), action=OrderAction.BUY, spread_pips=Decimal("10")
    ) == (Decimal("110.00"), Decimal("5.00"))


def test_measured_off_the_limit_not_the_ltp():
    """The decisive property of the operator's choice: the function is never
    given the LTP, so a tick that moved away from the limit before the poller
    fired cannot drag the fill with it."""
    import inspect

    params = inspect.signature(close_spread_price).parameters
    assert set(params) == {"fill_price", "action", "spread_pips"}
    # Same limit, wildly different market — same answer.
    for _ltp_that_is_not_passed in (Decimal("90"), Decimal("200")):
        assert close_spread_price(
            fill_price=Decimal("105"),
            action=OrderAction.SELL,
            spread_pips=Decimal("10"),
        ) == (Decimal("100.00"), Decimal("5.00"))


@pytest.mark.parametrize("pips", [Decimal("0"), Decimal("-5")])
def test_no_spread_configured_leaves_the_fill_alone(pips):
    assert (
        close_spread_price(
            fill_price=Decimal("105"), action=OrderAction.SELL, spread_pips=pips
        )
        is None
    )


def test_a_fat_fingered_spread_is_refused_not_applied():
    """Beyond 20 % of the price the spread is misconfigured. This is the guard
    that stopped a GOLD fill booking 1.38 cr of phantom profit on the MARKET
    path; the close path gets the same band."""
    assert (
        close_spread_price(
            fill_price=Decimal("100"),
            action=OrderAction.SELL,
            spread_pips=Decimal("50000"),
        )
        is None
    )


def test_half_spread_wider_than_the_price_never_flips_it_negative():
    assert (
        close_spread_price(
            fill_price=Decimal("2"), action=OrderAction.SELL, spread_pips=Decimal("10")
        )
        is None
    )


def test_exactly_at_the_band_edge_is_allowed():
    # half = 20 → exactly 20 % of 100.
    assert close_spread_price(
        fill_price=Decimal("100"), action=OrderAction.SELL, spread_pips=Decimal("40")
    ) == (Decimal("80.00"), Decimal("20.00"))


def test_spread_taken_is_always_positive():
    """It is stamped on `Trade.spread_applied`, which the report sums without
    re-deriving a sign. A negative there would subtract from revenue."""
    for action in (OrderAction.BUY, OrderAction.SELL):
        _price, taken = close_spread_price(
            fill_price=Decimal("105"), action=action, spread_pips=Decimal("10")
        )
        assert taken > 0


# ── The engine wires the toggle to the pure function ──────────────────
def test_engine_gates_the_close_spread_on_all_four_conditions():
    """Source-level guard. A close spread must apply ONLY to a closing, parked,
    non-bracket, non-manual fill — each clause here was a deliberate carve-out
    and dropping any one silently changes live fills."""
    import inspect

    from app.services import matching_engine

    src = inspect.getsource(matching_engine.execute_market_order)
    block = src[src.index("Spread on a CLOSING parked order") :]
    block = block[: block.index("charge_on = (")]
    assert "is_closing" in block
    assert "order.order_type != OrderType.MARKET" in block
    assert "not _exact_close" in block  # bracket SL/TP keep their exact price
    assert "force_fill_price" in block  # admin MANUAL price stays exact
    assert 'spread_on_limit_close' in block
    assert "close_spread_price(" in block


def test_hidden_flag_does_not_reach_the_execution_path():
    """`spreadHiddenFromFeed` is display-only. If the engine ever read it, the
    markup would stop being taken and the feature would quietly become
    "give the spread away" instead of "hide it"."""
    import inspect

    from app.services import matching_engine

    assert "spread_hidden" not in inspect.getsource(matching_engine)


@pytest.mark.parametrize(
    "module,symbol",
    [
        ("app.services.market_data_service", "_apply_admin_spread"),
        ("app.api.ws.market_ws", "_apply_user_spread"),
        ("app.core.ws_hub", "MarketTickHub"),
    ],
)
def test_every_display_overlay_honours_the_hidden_flag(module, symbol):
    """Three separate code paths widen bid/ask — the global feed overlay, the
    per-user snapshot/pump frames, and the per-user hub frames. A flag that
    only reaches two of them leaks the spread on whichever frames the client
    happens to receive."""
    import importlib
    import inspect

    src = inspect.getsource(getattr(importlib.import_module(module), symbol))
    assert "hidden" in src
