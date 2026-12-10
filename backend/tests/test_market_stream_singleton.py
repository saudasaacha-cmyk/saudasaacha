"""One market-data socket per browser tab, shared by every panel.

The hook has ten-odd callers and the terminal mounts four of them at once.
While the socket lived in a `useRef` each of those components held its own
connection, with its own handshake, heartbeat and subscription set, and every
sheet that opened or closed tore some down and built others.

Measured on production before the change: 2163 `/ws/marketdata` handshakes in
ten minutes against 68 live connections — an average socket life of about
nineteen seconds, with one session opening a new one every 2.3 s. Each of
those costs the server a JWT decode, a user-row read, a subscribe and a
snapshot, which is what had the API answering in over a second.

Pinned from Python because the invariant is cross-language and there is no JS
test runner here — the same reason `test_ws_subscription_cap.py` reads this
file. Whitespace is stripped before matching so a reformat does not break a
pin that still holds.

    pytest -q backend/tests/test_market_stream_singleton.py
"""

from __future__ import annotations

import pathlib

import pytest

HOOK = (
    pathlib.Path(__file__).resolve().parents[2]
    / "frontend-user"
    / "lib"
    / "useMarketStream.ts"
)


@pytest.fixture(scope="module")
def src() -> str:
    return HOOK.read_text()


@pytest.fixture(scope="module")
def flat(src: str) -> str:
    return "".join(src.split())


def test_the_socket_is_module_state_not_per_component(flat: str):
    """THE regression. A `useRef<WebSocket>` is one connection per mounted
    component, which is the shape that produced the handshake flood."""
    assert "useRef<WebSocket" not in flat
    assert "letws:WebSocket|null=null;" in flat


def test_consumers_share_one_connection_through_a_listener_set(flat: str):
    """Each panel registers for updates rather than owning a socket, so the
    count of connections stops tracking the count of panels."""
    assert "constlisteners=newSet<Listener>();" in flat
    assert "listeners.add(notify)" in flat
    assert "listeners.delete(notify)" in flat


def test_subscriptions_are_reference_counted(flat: str):
    """Two panels watching NIFTY must cost one subscription, and the token
    must survive one of them unmounting."""
    assert "constwanted=newMap<string,number>();" in flat
    assert "functionretain(" in flat
    assert "functionrelease(" in flat


def test_a_shared_token_is_retained_before_it_is_released(src: str):
    """Order matters and is invisible at a glance: release-then-retain drops
    a kept token to zero in between, the diff unsubscribes it, and that
    panel's prices stop arriving with nothing in the log to say why."""
    body = src[src.index("const prev = mineRef.current;") :]
    retain_at = body.index("retain(trimmed);")
    release_at = body.index("release(prev);")
    assert retain_at < release_at


def test_an_in_flight_handshake_blocks_a_second_one(flat: str):
    """`connect` awaits a token refresh before it can assign `ws`. Without a
    guard over that await two panels mounting together each open a socket —
    the duplication this file exists to remove, reintroduced by its own
    async gap."""
    assert "letconnecting=false;" in flat
    assert "if(connecting)return;" in flat


def test_the_socket_outlives_a_navigation(flat: str):
    """Closing on the last unmount would reopen on the next page and keep
    most of the churn — and React's development StrictMode would double
    every handshake on its own."""
    assert "constIDLE_CLOSE_MS=" in flat
    assert "functionscheduleIdleClose()" in flat


def test_a_superseded_socket_cannot_drive_the_shared_state(flat: str):
    """A reconnect leaves the old socket's handlers alive until it finishes
    closing. Without this they would write ticks, reset the watchdog and
    schedule reconnects for a connection nobody is using."""
    assert flat.count("if(ws!==sock)return;") >= 4


def test_the_hook_still_exposes_only_what_callers_import(src: str):
    """Ten components import it; the rewrite must not have changed what they
    get back."""
    assert "export function useMarketStream(tokens: string[]): Map<string, MarketQuote>" in src
    assert "export type MarketQuote" in src
