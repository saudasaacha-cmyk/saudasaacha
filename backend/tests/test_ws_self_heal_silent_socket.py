"""The self-heal loop has to catch a socket that lies about being alive,
and must not fire while its own reconnect is still in flight.

Both halves come from one night, 18-Nov-2026, with MCX open until 23:55:

  23:18  Kite stops sending. `connected` stays True, so the self-heal loop
         skips every tick. MCX prices freeze; a NATURALGAS order is rejected
         STALE_FEED.
  23:38  The socket itself finally notices ("no close frame received or
         sent") and self-heal repairs it 16 s later — 20 minutes late.
  23:46  A manual reconnect lands. The loop reads `connected` alone, so
         while the fresh socket is still CONNECTING it looks dead, and the
         loop fires another connect_ws(force) on top of it. Four opens in
         one minute, each rebuilding the pool and re-subscribing ~1200
         tokens, and the gaps between them are the price flicker.

`account_healthy` already measured tick age, but only the failover loop
consulted it, and with a single configured account it answers True for
exactly the silent case ("quiet everywhere → connected == healthy").

    pytest -q backend/tests/test_ws_self_heal_silent_socket.py
"""

from __future__ import annotations

import inspect
import time

import pytest

from app.services.zerodha_service import ZerodhaService


@pytest.fixture()
def z():
    return ZerodhaService()


def _window_open(monkeypatch, is_open: bool) -> None:
    """Pin the trading-window gate; the real one reads the IST clock."""
    monkeypatch.setattr(ZerodhaService, "_feed_expected_now", staticmethod(lambda: is_open))


# ── _account_socket_state ────────────────────────────────────────────────
def test_empty_pool_is_neither_connected_nor_connecting(z):
    assert z._account_socket_state("key-a") == (False, False)


def test_a_connecting_socket_is_reported(z):
    """THE flicker regression. A socket mid-connect must not read as absent —
    that is what let the loop stack a second connect on the first."""
    z._tickers = [{"api_key": "key-a", "connected": False, "connecting": True}]
    assert z._account_socket_state("key-a") == (False, True)


def test_a_connected_socket_is_reported(z):
    z._tickers = [{"api_key": "key-a", "connected": True, "connecting": False}]
    assert z._account_socket_state("key-a") == (True, False)


def test_another_accounts_socket_does_not_count(z):
    """A healthy B must never make a dead A look alive."""
    z._tickers = [{"api_key": "key-b", "connected": True, "connecting": False}]
    assert z._account_socket_state("key-a") == (False, False)


def test_blank_api_key_is_not_alive(z):
    z._tickers = [{"api_key": "", "connected": True, "connecting": False}]
    assert z._account_socket_state("") == (False, False)


def test_state_is_or_ed_across_several_entries(z):
    z._tickers = [
        {"api_key": "key-a", "connected": False, "connecting": False},
        {"api_key": "key-a", "connected": False, "connecting": True},
    ]
    assert z._account_socket_state("key-a") == (False, True)


# ── _feed_silent_too_long ────────────────────────────────────────────────
def test_quiet_outside_the_window_is_not_silence(z, monkeypatch):
    """Overnight and weekends a connected socket is silent by design. Healing
    then would reconnect all night for nothing."""
    _window_open(monkeypatch, False)
    z._last_tick_at_by_api_key = {"key-a": time.monotonic() - 10_000}
    assert z._feed_silent_too_long() is False


def test_a_fresh_tick_inside_the_window_is_not_silence(z, monkeypatch):
    _window_open(monkeypatch, True)
    z._last_tick_at_by_api_key = {"key-a": time.monotonic() - 1}
    assert z._feed_silent_too_long() is False


def test_no_tick_for_the_threshold_inside_the_window_is_silence(z, monkeypatch):
    """The 18-Nov case: window open, socket says connected, nothing arriving."""
    _window_open(monkeypatch, True)
    z._last_tick_at_by_api_key = {"key-a": time.monotonic() - (z._SILENCE_HEAL_SEC + 5)}
    assert z._feed_silent_too_long() is True


def test_silence_is_measured_against_the_freshest_account(z, monkeypatch):
    """One dead account among several is failover's problem, not self-heal's —
    tearing down the live socket would make it worse."""
    _window_open(monkeypatch, True)
    now = time.monotonic()
    z._last_tick_at_by_api_key = {
        "key-a": now - (z._SILENCE_HEAL_SEC + 60),
        "key-b": now - 2,
    }
    assert z._feed_silent_too_long() is False


def test_just_below_the_threshold_is_not_silence(z, monkeypatch):
    """Pins the comparison itself: a thin MCX evening goes quiet for seconds,
    and every false positive costs a ~1200-token resubscribe."""
    _window_open(monkeypatch, True)
    z._last_tick_at_by_api_key = {"key-a": time.monotonic() - (z._SILENCE_HEAL_SEC - 10)}
    assert z._feed_silent_too_long() is False


def test_grace_window_after_a_heal_suppresses_a_repeat(z, monkeypatch):
    """The tick clock is still old the instant we reconnect. Without this the
    next loop tick heals again — the storm this change exists to stop."""
    _window_open(monkeypatch, True)
    z._last_tick_at_by_api_key = {"key-a": time.monotonic() - (z._SILENCE_HEAL_SEC + 5)}
    z._last_silence_heal_at = time.monotonic() - 1
    assert z._feed_silent_too_long() is False


def test_silence_is_judged_again_once_the_grace_expires(z, monkeypatch):
    _window_open(monkeypatch, True)
    z._last_tick_at_by_api_key = {"key-a": time.monotonic() - (z._SILENCE_HEAL_SEC + 5)}
    z._last_silence_heal_at = time.monotonic() - (z._SILENCE_HEAL_GRACE_SEC + 5)
    assert z._feed_silent_too_long() is True


def test_a_process_that_never_ticked_is_not_healed_here(z, monkeypatch):
    """Boot owns that case; healing it here would fight the subscribe path on
    every loop tick."""
    _window_open(monkeypatch, True)
    z._last_tick_at_by_api_key = {}
    assert z._feed_silent_too_long() is False


def test_grace_is_longer_than_the_silence_threshold(z):
    """Otherwise a reconnect is judged before ticks could plausibly resume,
    which is the storm by another route."""
    assert z._SILENCE_HEAL_GRACE_SEC > z._SILENCE_HEAL_SEC


# ── the loop actually uses them ──────────────────────────────────────────
def test_the_loop_gates_on_connecting_and_on_silence():
    """The helpers above are only worth anything if the loop consults them.
    Asserted against the source because the decision lives inline in a long
    async loop with a DB read and a live socket on either side of it."""
    src = inspect.getsource(ZerodhaService.ws_self_heal_loop)
    assert "_account_socket_state" in src
    assert "a_connecting and not a_connected" in src
    assert "_feed_silent_too_long" in src
    # The old connected-only read must be gone, not merely supplemented.
    assert 'e.get("api_key") == s.apiKey and e.get("connected")' not in src
