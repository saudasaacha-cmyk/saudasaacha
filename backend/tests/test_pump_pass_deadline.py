"""One wedged token must not stop the pump refreshing everyone else's `mdlive`.

The live failure: `tick_loop` fanned every subscribed token's overlay out with
`asyncio.gather`, which waits for its SLOWEST member. The admin-spread leg of
`_overlay_all` reads Mongo (`Instrument` / `NettingSegment` /
`SuperAdminSegmentOverride` / `NettingScriptOverride`) whenever a token's Redis
spread entry has just expired, and a Motor read has no socket timeout — so one
token against a stalled Mongo blocked `_write_mdlive_batch` for the WHOLE batch.
Every subscribed token then lost its `mdlive` key at the 30 s TTL and the risk
enforcer logged `risk_ltp_fetch_failed` with `raw_ltp: null` for all of them in
the same minute, skipping SL/TP/stop-out across the book.

    pytest -q backend/tests/test_pump_pass_deadline.py
"""

from __future__ import annotations

import asyncio

import pytest

from app.services import market_data_service as mds


@pytest.fixture
def pump(monkeypatch):
    """Run the pump over two tokens — one healthy, one that never returns.

    Yields the list of tokens handed to `_write_mdlive_batch`.
    """
    written: list[str] = []

    async def _fake_write(items):
        written.extend(tok for tok, _ in items)

    async def _fake_publish_batch(items):
        return None

    async def _fake_warm():
        return None

    async def _fake_overlay(token, base, *, allow_rest: bool = True):
        if token == "WEDGED":
            await asyncio.sleep(3600)  # a Motor read against a stalled Mongo
        return {**base, "ltp": 101.5, "bid": 101.0, "ask": 102.0}

    monkeypatch.setattr(mds, "_write_mdlive_batch", _fake_write)
    monkeypatch.setattr(mds, "publish_batch", _fake_publish_batch)
    monkeypatch.setattr(mds, "_warm_token_symbol_cache", _fake_warm)
    monkeypatch.setattr(mds, "_overlay_all", _fake_overlay)
    # Keep the test quick; the real deadline is 2.5 s.
    monkeypatch.setattr(mds, "_PASS_DEADLINE_SEC", 0.2)
    monkeypatch.setattr(mds, "_subscribed", {"HEALTHY", "WEDGED"})
    monkeypatch.setattr(
        mds,
        "_state",
        {"HEALTHY": mds._empty_quote("HEALTHY"), "WEDGED": mds._empty_quote("WEDGED")},
    )
    monkeypatch.setattr(mds, "_cold_tokens", set())
    monkeypatch.setattr(mds, "_last_pub", {})
    monkeypatch.setattr(mds, "_running", False)

    return written


@pytest.mark.asyncio
async def test_wedged_token_does_not_block_the_batch(pump):
    task = asyncio.create_task(mds.tick_loop(interval_sec=0.01))
    try:
        await asyncio.sleep(0.6)  # ~2 passes at a 0.2 s deadline
    finally:
        mds.stop_tick_loop()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert "HEALTHY" in pump, (
        "the healthy token's mdlive was never refreshed — one token stuck in "
        "its overlay stalled the whole pass, so every subscribed token's "
        "mdlive key expires and the risk enforcer goes blind on the book"
    )
    # The late token is DROPPED, not republished from its cached quote: a
    # re-stamped `ts` would let the enforcer mark a book at a price the overlay
    # could no longer confirm.
    assert "WEDGED" not in pump


@pytest.mark.asyncio
async def test_deadline_stays_under_the_cold_token_mdlive_budget():
    """A cold token gets a turn once per `_COLD_EVERY` passes, so the pass
    deadline has to leave its `mdlive` key alive between two turns."""
    assert mds._PASS_DEADLINE_SEC * mds._COLD_EVERY < mds._MDLIVE_TTL_SEC
