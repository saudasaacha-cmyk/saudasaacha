"""A price you cannot date must never move money.

Production, 2026-11-30 16:30 IST: user CL02250047 was stopped out of
COPPER26DECFUT and ZINC26DECFUT at 1137.35 and 359.50. Neither price existed
that day — the lowest bid printed was 1154.75 and 367.10, and both fills sat
below the whole day's traded range. They were real quotes on 26 Nov, four days
earlier, still sitting in the risk-enforcer worker's in-memory `_state`, which
carries a `ts` but never expired and was never age-checked. The enforcer
marked the book at them, invented a Rs 3.22 lakh floating loss and force-closed
at the same stale prices.
"""

import time

import pytest

from app.services import market_data_service as mds

TOKEN = "148918791"  # COPPER26DECFUT
STALE = {"ltp": 1137.35, "bid": 1137.35, "ask": 1137.60}   # 26 Nov
FRESH = {"ltp": 1159.15, "bid": 1159.15, "ask": 1159.50}   # 30 Nov


@pytest.fixture(autouse=True)
def _clean_state():
    mds._state.pop(TOKEN, None)
    yield
    mds._state.pop(TOKEN, None)


def _put(quote: dict, age_ms: float) -> None:
    mds._state[TOKEN] = {**quote, "ts": time.time() * 1000 - age_ms}


def test_a_four_day_old_quote_is_not_a_live_price():
    _put(STALE, age_ms=4 * 24 * 60 * 60 * 1000)
    assert mds._state_if_fresh(TOKEN) is None
    assert mds.get_ltp_instant(TOKEN) is None, (
        "returning 1137.35 here is what force-closed the account"
    )
    assert mds.get_quote_instant(TOKEN) == {}


def test_a_current_quote_still_comes_through():
    _put(FRESH, age_ms=500)
    assert float(mds.get_ltp_instant(TOKEN)) == pytest.approx(1159.15)
    assert mds.get_quote_instant(TOKEN)["bid"] == pytest.approx(1159.15)


def test_the_cutoff_matches_the_mdlive_ttl():
    """`mdlive` expires after 30 s; an in-memory slot may not outlive it."""
    _put(FRESH, age_ms=mds._STATE_MAX_AGE_MS - 1_000)
    assert mds.get_ltp_instant(TOKEN) is not None
    _put(FRESH, age_ms=mds._STATE_MAX_AGE_MS + 1_000)
    assert mds.get_ltp_instant(TOKEN) is None


def test_an_undated_slot_is_rejected():
    """No `ts` means no proof of freshness — the safe reading is 'unknown',
    not 'current'."""
    mds._state[TOKEN] = dict(STALE)
    assert mds._state_if_fresh(TOKEN) is None
    assert mds.get_ltp_instant(TOKEN) is None


def test_the_enforcer_can_tell_whether_the_pump_is_local():
    """Its zero-network path is only valid where the tick loop runs. The old
    `num_shards > 1` test could not see that the pump was on another worker."""
    before = mds._running
    try:
        mds._running = False
        assert mds.tick_loop_is_local() is False
        mds._running = True
        assert mds.tick_loop_is_local() is True
    finally:
        mds._running = before


# ── the quote path (what the screen polls) ──────────────────────────────
# 2026-12-04: the stale-price guard above only covered the risk enforcer.
# `get_quote` decided "cold" by asking whether `_state` held a price at all,
# so an old-but-positive slot counted as warm, the shared `mdlive` read was
# skipped, and the overlay handed that slot back as the live quote. 2 of 40
# polls for GOLD26DECFUT returned 128040 against a live 124531.

@pytest.mark.asyncio
async def test_a_stale_slot_does_not_shadow_the_shared_price(monkeypatch):
    """An aged slot must fall through to `mdlive`, which every worker shares
    and which expires, instead of being served as current."""
    _put(STALE, age_ms=4 * 24 * 60 * 60 * 1000)
    shared = {"token": TOKEN, "ltp": 1157.5, "bid": 1156.85, "ask": 1157.3}

    async def _fake_mdlive(tok):
        return dict(shared) if str(tok) == TOKEN else None

    monkeypatch.setattr(mds, "_read_mdlive", _fake_mdlive)
    mds._quote_cache.pop(TOKEN, None)
    q = await mds.get_quote(TOKEN)
    assert q["ltp"] == pytest.approx(1157.5), "served the 26-Nov price again"


@pytest.mark.asyncio
async def test_a_current_slot_still_wins_without_a_redis_round_trip(monkeypatch):
    async def _boom(tok):
        raise AssertionError("fresh state must not go to Redis")

    monkeypatch.setattr(mds, "_read_mdlive", _boom)
    _put(FRESH, age_ms=200)
    mds._quote_cache.pop(TOKEN, None)
    q = await mds.get_quote(TOKEN)
    assert q["ltp"] == pytest.approx(1159.15)


@pytest.mark.asyncio
async def test_with_no_live_price_anywhere_the_slot_stops_claiming_one(monkeypatch):
    """No tick here, none on the leader: the answer is "no price", not a
    four-day-old one. `get_ltp` then returns 0 and the STALE_FEED guard keeps
    a fill off a dead feed."""
    _put(STALE, age_ms=4 * 24 * 60 * 60 * 1000)

    async def _none(tok):
        return None

    async def _passthrough(token, base, **kw):
        return base  # what a silent feed actually does

    monkeypatch.setattr(mds, "_read_mdlive", _none)
    monkeypatch.setattr(mds, "_overlay_all", _passthrough)
    mds._quote_cache.pop(TOKEN, None)
    q = await mds.get_quote(TOKEN)
    assert float(q.get("ltp") or 0) == 0.0, "1137.35 leaked through as live"
    assert float(q.get("bid") or 0) == 0.0
