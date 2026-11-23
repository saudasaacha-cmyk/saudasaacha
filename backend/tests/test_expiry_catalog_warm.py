"""The sweep must own the catalog it judges by.

Production bug this pins: `catalog_index` reads a PER-PROCESS Kite cache that
only `_zerodha_boot` filled. The hourly sweep runs on whichever worker won
`leader:expiry_cleanup`, and on the live box that worker had never warmed a
catalog — so `warm` was empty, the delisted branch never ran, and
CRUDEOIL26NOVFUT (dropped by Kite ~19 Nov) was still `is_active` on 23 Nov,
showing a frozen last price in every watchlist.
"""

from datetime import date

from app.services.expiry_cleanup import (
    _JUDGED_EXCHANGES,
    is_dead_contract,
    parse_symbol_expiry,
)

TODAY = date(2026, 11, 23)
CRUDE = {"token": "146796039", "symbol": "CRUDEOIL26NOVFUT", "exchange": "MCX"}


def test_delisted_contract_dies_when_the_catalog_is_warm():
    """Kite no longer lists it, so it is dead — even though the stored
    month-end expiry (30 Nov) still looks like the future."""
    assert is_dead_contract(
        **CRUDE,
        expiry=date(2026, 11, 30),
        today=TODAY,
        idx={"999": date(2026, 12, 18)},  # a warm MCX catalog without our token
        warm={"MCX"},
    )


def test_cold_catalog_never_kills_a_contract():
    """No catalog, no verdict — a disconnected Zerodha must not mass-retire
    live contracts."""
    assert not is_dead_contract(
        **CRUDE, expiry=date(2026, 11, 30), today=TODAY, idx={}, warm=set()
    )


def test_listed_contract_survives():
    assert not is_dead_contract(
        **CRUDE,
        expiry=date(2026, 11, 30),
        today=TODAY,
        idx={CRUDE["token"]: date(2026, 11, 30)},
        warm={"MCX"},
    )


def test_real_expiry_beats_the_month_end_guess():
    """GOLD26DECFUT expires 4 Dec; the stored guess said 31 Dec. Once the
    sweep writes the catalog's date, rule A retires it on the 5th instead of
    letting it linger (and quote a settlement price) until the 31st."""
    real, guess = date(2026, 12, 4), parse_symbol_expiry("GOLD26DECFUT")
    assert guess == date(2026, 12, 31) and real < guess
    on_the_5th = date(2026, 12, 5)
    assert is_dead_contract(
        token="126774535", symbol="GOLD26DECFUT", exchange="MCX",
        expiry=real, today=on_the_5th,
        idx={"126774535": real}, warm={"MCX"},
    )
    assert not is_dead_contract(
        token="126774535", symbol="GOLD26DECFUT", exchange="MCX",
        expiry=guess, today=on_the_5th,
        idx={"126774535": real}, warm={"MCX"},
    )


def test_sweep_warms_every_exchange_it_can_condemn():
    """The delisted rule only fires for an exchange in `warm`, and `warm` only
    holds what `_warm_catalogs` fetched. Any derivative exchange missing from
    that tuple is a silent no-op — exactly the shape of the original bug."""
    judged = {"MCX", "NFO", "BFO"}
    assert judged <= set(_JUDGED_EXCHANGES)
