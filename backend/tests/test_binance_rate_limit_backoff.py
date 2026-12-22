"""A Binance rate-limit ban must not be retried through — retrying is what
extends it.

The commodity charts (XAUUSD / XAGUSD / USOIL / NATGAS) went blank on
22 Dec 2026 because three individually reasonable decisions combined into a
self-sustaining loop:

  1. `_fetch_binance_klines` collapsed EVERY failure into `[]`, so a 418 ban
     was indistinguishable from "this symbol has no candles".
  2. `history` deliberately does not cache an empty answer, so a one-off blip
     recovers on the very next poll — which also removed the only backoff.
  3. Binance is the first source and a hard stop (on purpose: falling through
     to Yahoo silently served a DIFFERENT market's shape).

So every chart poll re-hit a banned endpoint and pushed the ban further out.
Binance names the exact expiry in the 418 body; these tests pin that we read it,
honour it, and — crucially — do not spend a request while it holds.

No network: `httpx.AsyncClient` is replaced for every test.
"""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from app.api.v1.user import instruments as inst

REAL_418_BODY = (
    '{"code":-1003,"msg":"Way too many requests; IP(200.234.44.125) banned '
    'until 1797932457939. Please use the websocket for live updates to avoid bans."}'
)


class _FakeResponse:
    def __init__(self, status_code: int, text: str = "", headers=None, payload=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        self._payload = payload if payload is not None else []

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                "err", request=httpx.Request("GET", "https://fapi.binance.com/x"),
                response=self,
            )

    def json(self):
        return self._payload


class _Calls:
    n = 0


def _install_client(monkeypatch, response=None, raise_exc=None):
    """Swap httpx.AsyncClient for one that counts calls and never leaves the box."""
    _Calls.n = 0

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None):
            _Calls.n += 1
            if raise_exc is not None:
                raise raise_exc
            return response

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)


@pytest.fixture(autouse=True)
def _clear_ban():
    inst._binance_ban["until"] = 0.0
    yield
    inst._binance_ban["until"] = 0.0


def _fetch(symbol="XAUUSDT"):
    return asyncio.run(inst._fetch_binance_klines(symbol, "5minute", 5))


def test_a_418_records_the_ban_binance_named(monkeypatch):
    _install_client(monkeypatch, _FakeResponse(418, REAL_418_BODY))
    assert _fetch() == []
    # 1797932457939 ms → epoch seconds, but clamped by the cap.
    assert inst._binance_ban["until"] > 0, "the ban was not recorded at all"


def test_no_request_is_made_while_banned(monkeypatch):
    """The whole fix. A banned worker that keeps calling is the storm."""
    _install_client(monkeypatch, _FakeResponse(418, REAL_418_BODY))
    _fetch()
    assert _Calls.n == 1

    # Every later poll must be answered from the ban flag, not the network.
    for _ in range(25):
        assert _fetch() == []
    assert _Calls.n == 1, f"made {_Calls.n} requests while banned; must stay 1"


def test_429_is_honoured_too(monkeypatch):
    _install_client(
        monkeypatch, _FakeResponse(429, "slow down", headers={"Retry-After": "120"})
    )
    assert _fetch() == []
    remaining = inst._binance_ban["until"] - time.time()
    assert 100 < remaining <= 130, f"Retry-After ignored (got {remaining:.0f}s)"


def test_a_blip_does_not_trigger_a_ban(monkeypatch):
    """A timeout must still retry on the next poll — that behaviour was
    deliberate and this fix must not take it away."""
    _install_client(monkeypatch, raise_exc=httpx.ConnectTimeout("boom"))
    assert _fetch() == []
    assert inst._binance_ban["until"] == 0.0, "a timeout must not look like a ban"
    _fetch()
    assert _Calls.n == 2, "a blip must be retried, not backed off"


def test_an_invalid_symbol_does_not_trigger_a_ban(monkeypatch):
    """Binance answers an unknown symbol with 400 / -1121. That is a permanent
    property of the symbol, not a rate limit — it must not mute every OTHER
    symbol's chart."""
    _install_client(
        monkeypatch, _FakeResponse(400, '{"code":-1121,"msg":"Invalid symbol."}')
    )
    assert _fetch("NOSUCHUSDT") == []
    assert inst._binance_ban["until"] == 0.0


def test_ban_is_capped_against_a_bogus_timestamp(monkeypatch):
    """A malformed expiry must not wedge the feed shut for years."""
    _install_client(
        monkeypatch, _FakeResponse(418, "banned until 9999999999999999")
    )
    _fetch()
    assert inst._binance_ban["until"] <= time.time() + inst._BINANCE_BAN_CAP_SEC + 1


def test_requests_resume_once_the_ban_expires(monkeypatch):
    _install_client(monkeypatch, _FakeResponse(418, REAL_418_BODY))
    _fetch()
    assert _Calls.n == 1

    inst._binance_ban["until"] = time.time() - 1  # ban just lapsed
    _fetch()
    assert _Calls.n == 2, "a lapsed ban must not keep the feed shut"


def test_good_candles_still_parse(monkeypatch):
    """Guard the guard: the happy path must survive the new except clause."""
    row = [1797930000000, "3607.09", "3610.72", "3603.25", "3606.08", "4599.6",
           1797930299999, "16593194.3", 7473, "2449.6", "88373", "0"]
    _install_client(monkeypatch, _FakeResponse(200, payload=[row]))
    out = _fetch()
    assert len(out) == 1
    assert out[0]["time"] == 1797930000
    assert out[0]["open"] == 3607.09 and out[0]["close"] == 3606.08
