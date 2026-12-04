"""A liquidation must not happen at a price the feed does not recognise.

2026-11-30, user CL02250047: the enforcer marked COPPER26DECFUT and
ZINC26DECFUT at quotes from 26 Nov (1137.35 / 359.50) and force-closed at
them. COPPER's own range that day was 1152.00-1175.00 and ZINC's 366.30-371.25
— the fills sat below both. The stale-price guards stop that mark being
produced; this is the last line of defence if one ever is again.
"""

from decimal import Decimal

import pytest

from app.services import risk_enforcer as re_


def _feed(low, high):
    async def _batch(tokens):
        return (dict.fromkeys(tokens),
                {t: {"low": low, "high": high} for t in tokens})
    return _batch


@pytest.fixture
def feed(monkeypatch):
    def _install(low, high):
        monkeypatch.setattr(re_.market_data_service,
                            "get_ltp_quote_batch_mdlive", _feed(low, high))
    return _install


@pytest.mark.asyncio
async def test_the_copper_fill_that_wiped_the_account_is_refused(feed):
    feed(1152.0, 1175.0)
    assert await re_._price_contradicts_the_feed("148918791", Decimal("1137.35"))


@pytest.mark.asyncio
async def test_the_zinc_fill_too(feed):
    feed(366.30, 371.25)
    assert await re_._price_contradicts_the_feed("148920071", Decimal("359.50"))


@pytest.mark.asyncio
async def test_a_real_stop_out_still_goes_through(feed):
    """A genuine crash carries the day's low down with it, so the mark the
    enforcer acts on is inside the range by the time it acts."""
    feed(1137.0, 1175.0)
    assert await re_._price_contradicts_the_feed("148918791", Decimal("1137.35")) is None


@pytest.mark.asyncio
async def test_the_edges_are_not_knife_edge(feed):
    """Tick rounding and the spread markup must not block a close."""
    feed(1152.0, 1175.0)
    just_under = Decimal("1152.0") * (Decimal(1) - re_._LIQUIDATION_BAND_SLACK)
    assert await re_._price_contradicts_the_feed("x", just_under) is None
    assert await re_._price_contradicts_the_feed("x", just_under - Decimal("1"))


@pytest.mark.asyncio
async def test_no_range_means_no_verdict(feed):
    """Blocking on missing data would strand a real stop-out — costlier than
    the case it guards. Unknown reads as 'proceed', deliberately."""
    feed(0.0, 0.0)
    assert await re_._price_contradicts_the_feed("x", Decimal("1137.35")) is None
    feed(1175.0, 1152.0)  # crossed → nonsense, judge nothing
    assert await re_._price_contradicts_the_feed("x", Decimal("1137.35")) is None


@pytest.mark.asyncio
async def test_a_cache_failure_never_blocks_a_close(monkeypatch):
    async def _boom(tokens):
        raise RuntimeError("redis down")
    monkeypatch.setattr(re_.market_data_service,
                        "get_ltp_quote_batch_mdlive", _boom)
    assert await re_._price_contradicts_the_feed("x", Decimal("1137.35")) is None
