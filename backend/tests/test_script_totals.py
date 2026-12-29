"""The Scripts tab must add up to the KPI tiles above it.

Both read the same window and the same pool, so a script breakdown that
disagrees with the Net Client PNL / Net Client BKG cards on the same page is
simply wrong — and wrong in the way nobody notices, because each number looks
plausible alone. These tests pin the identity, the USD conversion that makes
a crypto script's rupee figure meaningful at all, and the client drill-down.

No Mongo: the two finds and the name lookup are monkeypatched.

    pytest -q backend/tests/test_script_totals.py
"""

from __future__ import annotations

from decimal import Decimal

import pytest

import app.models.position as pos_mod
import app.models.trade as trade_mod
import app.models.user as user_mod
from app.services import accounts_dashboard_service as ads


class _Inst:
    def __init__(self, symbol, segment):
        self.symbol = symbol
        self.segment = segment


class _Pos:
    """Enough of a Position for `_realised_inr` and the grouping."""

    def __init__(self, user_id, symbol, segment, pnl, rate=None):
        self.user_id = user_id
        self.instrument = _Inst(symbol, segment)
        self.segment_type = segment
        self.realized_pnl = str(pnl)
        self.open_usd_inr_rate = rate


class _Trade:
    def __init__(self, user_id, symbol, segment, brokerage):
        self.user_id = user_id
        self.instrument = _Inst(symbol, segment)
        self.brokerage = str(brokerage)


class _U:
    def __init__(self, uid, code, name):
        self.id = uid
        self.user_code = code
        self.full_name = name


class _Res:
    def __init__(self, items):
        self._items = items

    async def to_list(self):
        return self._items


def _wire(monkeypatch, positions, trades, users=()):
    monkeypatch.setattr(pos_mod.Position, "find",
                        classmethod(lambda cls, q: _Res(positions)))
    monkeypatch.setattr(trade_mod.Trade, "find",
                        classmethod(lambda cls, q: _Res(trades)))
    monkeypatch.setattr(user_mod.User, "find",
                        classmethod(lambda cls, q: _Res(list(users))))


def _by_symbol(rows):
    return {r["symbol"]: r for r in rows}


# ── the identity that matters ────────────────────────────────────────
@pytest.mark.asyncio
async def test_the_scripts_add_up_to_the_kpi_tiles(monkeypatch):
    """Sum the per-script rows and you must land on `client_totals_for_users`.

    If this fails the Scripts tab and the cards above it are telling the
    operator two different stories about the same week.
    """
    positions = [
        _Pos("u1", "NIFTY26JANFUT", "FUTIDX", "12000.00"),
        _Pos("u2", "NIFTY26JANFUT", "FUTIDX", "-4500.00"),
        _Pos("u1", "CRUDEOIL26JANFUT", "FUTCOM", "-8250.50"),
    ]
    trades = [
        _Trade("u1", "NIFTY26JANFUT", "FUTIDX", "120.00"),
        _Trade("u2", "NIFTY26JANFUT", "FUTIDX", "80.00"),
        _Trade("u1", "CRUDEOIL26JANFUT", "FUTCOM", "45.50"),
    ]
    _wire(monkeypatch, positions, trades,
          [_U("u1", "AAA111", "One"), _U("u2", "BBB222", "Two")])

    rows = await ads.script_totals_for_users(["u1", "u2"], None, None)
    tiles = await ads.client_totals_for_users(["u1", "u2"], None, None)

    assert sum(Decimal(r["net_pnl"]) for r in rows) == tiles["net_client_pnl"]
    assert sum(Decimal(r["net_bkg"]) for r in rows) == tiles["net_client_bkg"]
    # And the broker-view column matches the Actual P&L card's convention.
    assert sum(Decimal(r["broker_view"]) for r in rows) == tiles["total_of_both"]


@pytest.mark.asyncio
async def test_pnl_goes_through_the_same_conversion_helper_as_the_tiles(monkeypatch):
    """`_realised_inr` is the one place a position's P&L becomes a rupee
    figure. Today it is an identity — `is_usd_quoted_segment` returns False
    by broker spec, since Infoway prices are already INR — so reading
    `realized_pnl` raw would pass every test and quietly diverge from the
    tiles the day that spec is reverted. Pin the call, not the arithmetic.
    """
    monkeypatch.setattr(ads, "_realised_inr", lambda p, rate: Decimal(p.realized_pnl) * 2)
    _wire(monkeypatch,
          [_Pos("u1", "BTCUSD", "CRYPTO", "-1000.00")],
          [], [_U("u1", "AAA111", "One")])

    rows = await ads.script_totals_for_users(["u1"], None, None)
    tiles = await ads.client_totals_for_users(["u1"], None, None)

    assert Decimal(rows[0]["net_pnl"]) == Decimal("-2000.00")
    assert Decimal(rows[0]["net_pnl"]) == tiles["net_client_pnl"]


# ── the drill-down ───────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_clicking_a_script_shows_the_clients_behind_it(monkeypatch):
    _wire(monkeypatch,
          [_Pos("u1", "NIFTY26JANFUT", "FUTIDX", "12000.00"),
           _Pos("u2", "NIFTY26JANFUT", "FUTIDX", "-4500.00")],
          [_Trade("u1", "NIFTY26JANFUT", "FUTIDX", "120.00")],
          [_U("u1", "AAA111", "One"), _U("u2", "BBB222", "Two")])

    row = _by_symbol(await ads.script_totals_for_users(["u1", "u2"], None, None))["NIFTY26JANFUT"]

    assert row["users"] == 2
    assert [c["user_code"] for c in row["clients"]] == ["AAA111", "BBB222"]  # best first
    # The children must reconstruct the parent, or expanding a row contradicts it.
    assert sum(Decimal(c["net_pnl"]) for c in row["clients"]) == Decimal(row["net_pnl"])
    assert sum(Decimal(c["net_bkg"]) for c in row["clients"]) == Decimal(row["net_bkg"])


@pytest.mark.asyncio
async def test_a_client_who_only_paid_brokerage_still_appears(monkeypatch):
    """A scalp closed flat leaves brokerage and no P&L. Dropping that client
    would make the script's brokerage not add up from its own rows."""
    _wire(monkeypatch, [],
          [_Trade("u9", "GOLD26FEBFUT", "FUTCOM", "250.00")],
          [_U("u9", "ZZZ999", "Nine")])

    rows = await ads.script_totals_for_users(["u9"], None, None)

    assert rows[0]["symbol"] == "GOLD26FEBFUT"
    assert rows[0]["net_bkg"] == "250.00"
    assert [c["user_code"] for c in rows[0]["clients"]] == ["ZZZ999"]


@pytest.mark.asyncio
async def test_total_pnl_is_the_client_direction_not_the_house(monkeypatch):
    """The table sits under the per-user table, which reports what the CLIENT
    made after their own brokerage. Flipping the sign here would put two
    opposite conventions on one page."""
    _wire(monkeypatch,
          [_Pos("u1", "NIFTY26JANFUT", "FUTIDX", "1000.00")],
          [_Trade("u1", "NIFTY26JANFUT", "FUTIDX", "120.00")],
          [_U("u1", "AAA111", "One")])

    row = (await ads.script_totals_for_users(["u1"], None, None))[0]

    assert row["total_pnl"] == "880.00"        # client keeps 1000 - 120
    assert row["broker_view"] == "-880.00"     # house side of the same trade


@pytest.mark.asyncio
async def test_scripts_are_ranked_by_total(monkeypatch):
    _wire(monkeypatch,
          [_Pos("u1", "A", "FUTIDX", "100.00"),
           _Pos("u1", "B", "FUTIDX", "900.00"),
           _Pos("u1", "C", "FUTIDX", "-500.00")],
          [], [_U("u1", "AAA111", "One")])

    assert [r["symbol"] for r in
            await ads.script_totals_for_users(["u1"], None, None)] == ["B", "A", "C"]


@pytest.mark.asyncio
async def test_an_empty_pool_costs_no_query(monkeypatch):
    def _boom(cls, q):
        raise AssertionError("queried for an empty pool")

    monkeypatch.setattr(pos_mod.Position, "find", classmethod(_boom))
    monkeypatch.setattr(trade_mod.Trade, "find", classmethod(_boom))
    assert await ads.script_totals_for_users([], None, None) == []
