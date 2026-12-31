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
from app.utils.spread import apply_display_spread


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


# ── Every surface that shows a price routes through ONE helper ────────
@pytest.mark.parametrize(
    "module,symbol",
    [
        # The three server-side paths that widen a quote for display.
        ("app.core.ws_hub", "MarketTickHub"),
        ("app.api.ws.market_ws", "_apply_user_spread"),
        ("app.api.v1.user.instruments", "quotes_batch"),
        # The REST surfaces the Favourites list and the chart seed read from.
        ("app.api.v1.user.instruments", "get_quote"),
        ("app.api.v1.user.marketwatch", "quotes"),
    ],
)
def test_every_display_surface_uses_the_shared_helper(module, symbol):
    """`spreadHiddenFromFeed` shipped honouring the feed overlays and NOT the
    order panel, so the panel kept showing the spread while the instruments
    list showed the real book — the two disagreed about one instrument on one
    screen. The arithmetic now lives in `app.utils.spread`; a surface that
    re-implements it is a surface that will drift again."""
    import importlib
    import inspect

    mod = importlib.import_module(module)
    src = inspect.getsource(getattr(mod, symbol))
    assert "apply_display_spread" in src
    # The giveaway of a re-implementation.
    assert "/ 2.0" not in src, "re-derives the half-spread instead of delegating"
    # Calling it is not importing it. `quotes_batch` shipped to prod calling a
    # name the module never imported: the source string was there, so this test
    # passed, and every request to the endpoint raised NameError. Python only
    # resolves a function-body name when the line runs, so importing the module
    # proves nothing — the name has to be in the module's globals.
    assert "apply_display_spread" in vars(mod), (
        f"{module} calls apply_display_spread but never imports it"
    )


def test_the_global_feed_overlay_honours_the_flag():
    """`_apply_admin_spread` is the platform tier and resolves its own config,
    so it does not take a cfg dict — but it must still bail on hidden."""
    import inspect

    from app.services.market_data_service import _apply_admin_spread

    assert 'cfg.get("spread_hidden")' in inspect.getsource(_apply_admin_spread)


def test_the_panel_prices_the_fill_off_the_spread_even_when_it_is_hidden():
    """`spreadHiddenFromFeed` hides the spread from the QUOTED BOOK only.

    The panel zeroed `spreadPips` when the flag was on, which killed the
    derivation for the displayed book AND for the booking price behind it. The
    optimistic position row then painted the raw ask, and a second later the
    server's real fill (`raw_ltp ± half`, which overwrites choose_fill_price)
    replaced it — a BUY at a 10-pip spread jumped 50,934.72 → 50,939.71 and
    read as the entry price silently changing. Margin and Total value were
    understated by half a spread for the same reason.
    """
    import pathlib

    src = (
        pathlib.Path(__file__).resolve().parents[2]
        / "frontend-user" / "components" / "trading" / "OrderPanel.tsx"
    ).read_text()

    # The booking price must come off the FULL pips, never the hidden-zeroed one.
    assert "const spreadPips = Number(effSettings?.spread_pips ?? 0) || 0;" in src, (
        "spreadPips must not be zeroed by the hidden flag"
    )
    # The hidden flag may only reach the DISPLAYED book.
    assert "const dispBid = spreadHidden ? _rawBid : execBid;" in src
    assert "const dispAsk = spreadHidden ? _rawAsk : execAsk;" in src
    # Notional / margin / optimistic entry read the booking price, not the book.
    assert 'side === "BUY" ? (execAsk || ltp || 0) : (execBid || ltp || 0)' in src

    # expected_price must keep carrying the DISPLAYED side price. It is honoured
    # verbatim inside SLIPPAGE_CAP, and the spread step then re-derives the fill
    # from raw_ltp — feeding it an already-widened price risks a second markup.
    assert "const sellPrice = dispBid;" in src
    assert "const buyPrice = dispAsk;" in src


def test_the_order_panel_is_told_the_flag():
    """The panel never reads the feed's bid/ask — it rebuilds them from the
    mid — so the flag is useless there unless the API sends it."""
    import inspect

    from app.api.v1.user import segment_settings

    assert '"spread_hidden"' in inspect.getsource(segment_settings)


# ── apply_display_spread: the arithmetic itself ───────────────────────
def _quote(ltp=100.0, bid=99.99, ask=100.01):
    return {"ltp": ltp, "bid": bid, "ask": ask}


def test_fixed_mode_ignores_the_exchange_book():
    out = apply_display_spread(_quote(), {"pips": 10, "type": "fixed"})
    assert (out["bid"], out["ask"]) == (95.0, 105.0)


def test_hidden_publishes_the_book_untouched():
    q = _quote()
    out = apply_display_spread(q, {"pips": 10, "type": "fixed", "hidden": True})
    assert out is q, "hidden must return the SAME object, not a widened copy"
    assert (out["bid"], out["ask"]) == (99.99, 100.01)


def test_floating_keeps_a_book_already_wider_than_the_minimum():
    q = _quote(bid=90.0, ask=110.0)  # live spread 20 > 10
    assert apply_display_spread(q, {"pips": 10, "type": "floating"}) is q


def test_floating_widens_a_tighter_book_to_the_minimum():
    out = apply_display_spread(_quote(), {"pips": 10, "type": "floating"})
    assert (out["bid"], out["ask"]) == (95.0, 105.0)


@pytest.mark.parametrize(
    "cfg", [None, {}, {"pips": 0}, {"pips": -5}, {"pips": "abc"}]
)
def test_nothing_configured_is_not_an_error(cfg):
    q = _quote()
    assert apply_display_spread(q, cfg) is q


def test_a_dead_feed_is_left_alone():
    """ltp 0 means the feed is down. Deriving a book from it would publish a
    bid of -5."""
    q = {"ltp": 0, "bid": 0, "ask": 0}
    assert apply_display_spread(q, {"pips": 10, "type": "fixed"}) is q


def test_the_helper_never_mutates_its_input():
    q = _quote()
    apply_display_spread(q, {"pips": 10, "type": "fixed"})
    assert (q["bid"], q["ask"]) == (99.99, 100.01)


def test_the_ltp_is_never_touched():
    """The engine marks up off the LTP. If display math moved it, the markup
    would compound on every tick."""
    out = apply_display_spread(_quote(), {"pips": 10, "type": "fixed"})
    assert out["ltp"] == 100.0


# ── Sockets pick up an admin change without reconnecting ──────────────
def test_a_settings_save_bumps_the_revision_sockets_watch():
    import inspect

    from app.services import netting_service

    src = inspect.getsource(netting_service._wipe_eff_cache_debounced)
    assert "bump_spread_revision" in src


def test_the_pump_rebuilds_the_map_on_a_new_revision():
    import inspect

    from app.api.ws import market_ws

    src = inspect.getsource(market_ws.market_ws)
    assert "spread_revision" in src
    assert "_refresh_spread_meta" in src


def test_the_refresh_swaps_a_finished_map_rather_than_clearing_in_place():
    """Clearing `token_spread` before re-resolving would publish a few hundred
    milliseconds of un-spread quotes on every save."""
    import inspect

    from app.api.ws.market_ws import _refresh_spread_meta

    src = inspect.getsource(_refresh_spread_meta)
    assert ".clear()" not in src
    assert 'meta["token_spread"] = fresh["token_spread"]' in src


def test_a_redis_blip_does_not_stampede_every_socket():
    """`spread_revision` returns None when Redis is unreachable, and the pump
    must read that as "unchanged" — otherwise every open socket re-resolves
    every token the moment Redis hiccups."""
    import inspect

    from app.api.ws import market_ws

    assert "rev is not None and rev != seen_revision" in inspect.getsource(
        market_ws.market_ws
    )


def test_every_cache_invalidator_bumps_the_revision():
    """The segment-tier save bumped and the three pool-tier ones did not, so an
    admin editing their OWN pool — which is how a broker actually sets a
    spread — changed nothing on any open socket. Guard the whole class, not
    the one that was broken: a fourth invalidator added later must either
    delegate or bump."""
    import inspect

    from app.services import netting_service

    # Only the ones that touch a spread / netting cache. The risk-settings
    # wipe has nothing to do with bid/ask.
    invalidators = [
        (name, fn)
        for name, fn in vars(netting_service).items()
        if name.startswith(("_invalidate_", "_wipe_"))
        and callable(fn)
        and ('"spread:*"' in inspect.getsource(fn) or '"netting_eff:*"' in inspect.getsource(fn)
             or "_wipe_pool_caches()" in inspect.getsource(fn))
    ]
    assert len(invalidators) >= 4, "expected the pool + segment invalidators"
    for name, fn in invalidators:
        src = inspect.getsource(fn)
        assert "bump_spread_revision" in src or "_wipe_pool_caches" in src, (
            f"{name} wipes caches but leaves open sockets on a stale spread map"
        )
