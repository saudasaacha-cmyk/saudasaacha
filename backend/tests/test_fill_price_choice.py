"""A MARKET order never books at a price only the client asserts.

`expected_price` is whatever the browser sent. It is honoured within 1% of a
price the SERVER knows, because that keeps the fill identical to the order
panel. The hole this file pins is the case with NO server price to compare
against: on 27-Dec a pentest account traded 1000000BOB — a crypto contract
that has never ticked, so get_ltp() is 0 and there is no depth — buying at
"0.01" and selling at "1000.00" for Rs 9,99,990 on a 1-second hold, repeated
at 0.50 / 1.00 / 100.00 over two days for ~Rs 11 lakh of fabricated profit.
With no reference the client's number must be DROPPED, not trusted, so the
caller's stale-feed guard rejects the order.

    pytest -q backend/tests/test_fill_price_choice.py
"""

from __future__ import annotations

from decimal import Decimal

from app.services.matching_engine import choose_fill_price

ZERO = Decimal("0")
NO_REF = "matching_engine_expected_price_no_reference"
OUTSIDE = "matching_engine_expected_price_outside_cap"


def test_a_dead_feed_does_not_let_the_client_name_its_own_price():
    """The 1000000BOB exit: no LTP, no bid, client says 1000."""
    price, refused = choose_fill_price(
        ltp=ZERO, live_side=None, expected_price=Decimal("1000"), is_squareoff=False
    )
    assert price == ZERO, "a client-asserted price must not become the fill"
    assert refused == NO_REF


def test_a_dead_feed_does_not_let_the_client_name_its_own_entry_either():
    """The matching BUY leg: entering at a made-up 0.01 is the other half of
    the round-trip, so it has to be refused too."""
    price, refused = choose_fill_price(
        ltp=ZERO, live_side=None, expected_price=Decimal("0.01"), is_squareoff=False
    )
    assert price == ZERO
    assert refused == NO_REF


def test_the_panel_price_is_still_honoured_when_the_feed_is_alive():
    """Normal trading must not change: inside 1% of the live side, the user
    fills at exactly what the order panel showed."""
    price, refused = choose_fill_price(
        ltp=Decimal("100"),
        live_side=Decimal("100.50"),
        expected_price=Decimal("100.60"),
        is_squareoff=False,
    )
    assert price == Decimal("100.60")
    assert refused is None


def test_a_tampered_price_falls_back_to_the_live_side():
    price, refused = choose_fill_price(
        ltp=Decimal("100"),
        live_side=Decimal("100.50"),
        expected_price=Decimal("500"),
        is_squareoff=False,
    )
    assert price == Decimal("100.50")
    assert refused == OUTSIDE


def test_ltp_is_a_valid_reference_when_there_is_no_depth():
    """Off-hours / no book: LTP alone is still a server price, so the cap
    applies against it rather than being skipped."""
    price, refused = choose_fill_price(
        ltp=Decimal("250"), live_side=None, expected_price=Decimal("900"), is_squareoff=False
    )
    assert price == Decimal("250")
    assert refused == OUTSIDE


def test_a_bracket_fire_books_at_the_users_own_trigger():
    """A squareoff's expected_price is the stored SL/TP, not a browser value
    — it books exactly, even though the tick has drifted >1% past it."""
    price, refused = choose_fill_price(
        ltp=Decimal("255"),
        live_side=Decimal("255"),
        expected_price=Decimal("260"),
        is_squareoff=True,
    )
    assert price == Decimal("260")
    assert refused is None


def test_a_squareoff_on_a_dead_feed_still_gets_no_free_price():
    """is_squareoff only trusts a price the SERVER set. With none passed,
    a dead feed hands back the zero LTP for the caller's guard to handle —
    which is where the Redis last_ltp fallback lives."""
    price, refused = choose_fill_price(
        ltp=ZERO, live_side=None, expected_price=None, is_squareoff=True
    )
    assert price == ZERO
    assert refused is None


def test_an_admin_manual_price_is_honoured_exactly():
    price, refused = choose_fill_price(
        ltp=Decimal("100"),
        live_side=Decimal("100"),
        expected_price=Decimal("100"),
        is_squareoff=False,
        force_fill_price=Decimal("88.25"),
    )
    assert price == Decimal("88.25")
    assert refused is None


def test_the_live_side_wins_when_the_client_sent_nothing():
    price, refused = choose_fill_price(
        ltp=Decimal("100"), live_side=Decimal("101"), expected_price=None, is_squareoff=False
    )
    assert price == Decimal("101")
    assert refused is None
