"""Exposure P&L: marked live, converted to INR, and never faked when unpriced.

The endpoint deliberately had no P&L column, because `Position.unrealized_pnl`
is only written when the risk loop marks a row — in Mongo it reads 0.00 for
most of the book, so a column fed from it would be a confident lie. These
cover the replacement: mark each leg against the live feed, convert so the
total means something, and keep "no price" distinguishable from "no loss".

That last one is not pedantry. On 22-Dec a book that read flat because an
unpriced position contributed zero let a client's loss run five times past his
balance, 67,789.24 of which the house absorbed.
"""

import pytest

from app.api.v1.admin.trading import _fold_exposure, _leg_mark

USD_INR = 88.0


def leg(**kw):
    base = {
        "token": "T1", "symbol": "SYM", "exchange": "NSE", "segment": "NSE_FUT",
        "user_id": "u1", "net_qty": 0.0, "cost": 0.0, "ltp": 0.0,
        "long_qty": 0.0, "short_qty": 0.0, "long_positions": 0,
        "short_positions": 0, "positions": 1, "margin_used": 0.0, "notional": 0.0,
    }
    base.update(kw)
    return base


# ── _leg_mark: the arithmetic ────────────────────────────────────────
def test_long_profits_when_price_rises():
    # 10 @ 100, now 110 → +100
    _, pnl = _leg_mark(leg(net_qty=10, cost=1000.0), {"T1": 110}, USD_INR)
    assert pnl == 100.0


def test_short_profits_when_price_falls():
    # short 5 @ 100 → net_qty -5, cost -500. At 90: 90*-5 - -500 = +50
    _, pnl = _leg_mark(leg(net_qty=-5, cost=-500.0), {"T1": 90}, USD_INR)
    assert pnl == 50.0


def test_short_loses_when_price_rises():
    """CL02250047's 22-Dec shape: short BTCUSD, price up, real loss."""
    _, pnl = _leg_mark(leg(net_qty=-300, cost=-13617870.0), {"T1": 45666}, USD_INR)
    assert pnl == pytest.approx(-81_930.0, abs=1.0)


def test_mixed_long_and_short_legs_fold_without_a_weighted_average():
    """Signed cost is exact where one average price would not be."""
    # long 10 @ 100 and short 4 @ 120 → net 6, cost 1000 - 480 = 520
    _, pnl = _leg_mark(leg(net_qty=6, cost=520.0), {"T1": 110}, USD_INR)
    assert pnl == pytest.approx(110 * 6 - 520)


def test_infoway_prices_are_already_inr_so_nothing_is_scaled():
    """Pins the broker's spec, which is easy to get backwards.

    `market_data_service.is_usd_quoted_segment` always returns False: forex,
    crypto, spot metals and energy prices are treated as INR directly, with no
    USD->INR multiplication anywhere. The wallet agrees — CL02250047's BTCUSD
    close on 22-Dec realised -81,930 and the wallet was debited Rs 81,930, not
    that times a dollar rate. Exposure must read the same way the ledger does,
    so a crypto leg and an NSE leg of the same size mark identically.

    The `usd_inr` argument is kept because the rest of the codebase keeps its
    `is_usd_quoted_segment` call sites: if the spec ever flips back, it flips
    here with them rather than leaving this page silently unconverted.
    """
    usd = _leg_mark(leg(segment="CRYPTO_SPOT", net_qty=1, cost=100.0), {"T1": 110}, USD_INR)[1]
    inr = _leg_mark(leg(segment="NSE_FUT", net_qty=1, cost=100.0), {"T1": 110}, USD_INR)[1]
    assert inr == 10.0
    assert usd == 10.0


def test_live_price_beats_the_rows_stored_mark():
    ltp, pnl = _leg_mark(leg(net_qty=1, cost=100.0, ltp=105), {"T1": 110}, USD_INR)
    assert (ltp, pnl) == (110.0, 10.0)


def test_stored_mark_is_the_fallback_when_the_feed_is_silent():
    ltp, pnl = _leg_mark(leg(net_qty=1, cost=100.0, ltp=105), {}, USD_INR)
    assert (ltp, pnl) == (105.0, 5.0)


@pytest.mark.parametrize("live", [{}, {"T1": None}, {"T1": 0}, {"T1": "0"}, {"T1": "junk"}])
def test_unpriced_is_none_never_zero(live):
    """The whole point — 'I don't know' must not render as 'no loss'."""
    _, pnl = _leg_mark(leg(net_qty=-300, cost=-13617870.0), live, USD_INR)
    assert pnl is None


# ── _fold_exposure: the roll-up ──────────────────────────────────────
def test_folds_per_symbol_and_per_user():
    legs = [
        leg(token="A", symbol="GOLD", user_id="u1", net_qty=2, cost=200.0, positions=1),
        leg(token="A", symbol="GOLD", user_id="u2", net_qty=3, cost=300.0, positions=2),
        leg(token="B", symbol="ZINC", user_id="u1", net_qty=-1, cost=-50.0, positions=1),
    ]
    live = {"A": 110, "B": 40}
    who = {"u1": ("CL01", "Asha"), "u2": ("CL02", "Bhanu")}
    rows, users = _fold_exposure(legs, live, USD_INR, who)

    gold = next(r for r in rows if r["symbol"] == "GOLD")
    assert gold["pnl"] == pytest.approx(110 * 5 - 500)
    assert gold["users"] == 2
    assert gold["positions"] == 3
    assert {b["user_code"] for b in gold["by_user"]} == {"CL01", "CL02"}

    u1 = next(u for u in users if u["user_code"] == "CL01")
    # u1: GOLD 110*2-200 = 20, ZINC 40*-1 - -50 = 10
    assert u1["pnl"] == pytest.approx(30.0)
    assert u1["symbols"] == 2


def test_one_unpriced_leg_poisons_its_symbol_and_names_the_user():
    legs = [
        leg(token="A", symbol="GOLD", user_id="u1", net_qty=2, cost=200.0),
        leg(token="B", symbol="BTCUSD", user_id="u1", net_qty=-300, cost=-13617870.0),
    ]
    rows, users = _fold_exposure(legs, {"A": 110}, USD_INR, {"u1": ("CL01", "Asha")})

    btc = next(r for r in rows if r["symbol"] == "BTCUSD")
    assert btc["priced"] is False
    assert btc["pnl"] is None, "an unpriced symbol must not report a number"

    gold = next(r for r in rows if r["symbol"] == "GOLD")
    assert gold["priced"] is True and gold["pnl"] == 20.0

    assert users[0]["unpriced"] == ["BTCUSD"]
    assert users[0]["pnl"] == 20.0, "only the priced leg counts toward the user total"


def test_empty_book_is_empty_not_zero_rows():
    assert _fold_exposure([], {}, USD_INR, {}) == ([], [])
