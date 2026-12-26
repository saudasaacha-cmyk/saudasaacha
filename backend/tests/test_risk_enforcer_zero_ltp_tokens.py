"""An unpriced open-position token must be re-subscribed whatever its shape.

Bug this pins: the risk enforcer re-subscribed only tokens matching
`str(t).lstrip("-").isdigit()` — Zerodha's numeric tokens. Crypto, forex,
metals and energy carry SYMBOL-style tokens (`CRYPTO_BTCUSD`, `XAUUSD`), so
they were never re-subscribed, never left the feed pump's cold rotation, and
their `mdlive` key (30 s TTL, refreshed only every 10th cold pass) kept
expiring.

`enforce_user` then skipped `refresh_unrealized_pnl` for that position but
STILL added its stale `unrealized_pnl` to `total_unrealised`, so the book read
flat while the position bled and the stop-out never fired. In production
CL02250047's BTCUSD short ran 273 points past a stop-out line 49 points away.
Over five days the three most frequent `risk_ltp_fetch_failed` symbols were
exactly the ones that could not heal: XAUUSD 473, BTCUSD 451, XAGUSD 308.
"""

from app.services.risk_enforcer import _zero_ltp_tokens


def test_symbol_style_tokens_are_returned():
    """The actual bug: these never matched `.isdigit()`."""
    out = _zero_ltp_tokens({"CRYPTO_BTCUSD": None, "XAUUSD": 0, "XAGUSD": "0"})
    assert set(out) == {"CRYPTO_BTCUSD", "XAUUSD", "XAGUSD"}


def test_numeric_tokens_still_returned():
    assert set(_zero_ltp_tokens({"256265": None, "-12345": 0})) == {"256265", "-12345"}


def test_priced_tokens_are_left_alone():
    """A token with a real price must not be re-subscribed every tick."""
    assert _zero_ltp_tokens({"CRYPTO_BTCUSD": "45392.90", "256265": 25450.0}) == []


def test_every_unpriced_shape_counts():
    ltp = {"a": None, "b": 0, "c": "0", "d": -1, "e": "", "f": "junk", "g": "0.00"}
    assert set(_zero_ltp_tokens(ltp)) == set(ltp)


def test_mixed_book_splits_correctly():
    """A real book: two priced, two not, across both token shapes."""
    out = _zero_ltp_tokens({
        "256265": 25450.0,        # NIFTY fut, priced
        "CRYPTO_BTCUSD": None,    # crypto, feed gone
        "XAUUSD": 0,              # metals, feed gone
        "109876": 1147.04,        # COPPER fut, priced
    })
    assert set(out) == {"CRYPTO_BTCUSD", "XAUUSD"}
