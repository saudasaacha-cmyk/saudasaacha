"""The global BrokeragePlan is not fetched when a netting override decides it.

`calculate()` used to open with `plan = plan or await get_active_plan()`, a
Mongo round-trip, before the branch that ignores `plan` entirely whenever
`netting_override` is supplied. Every caller that matters supplies one:
every fill goes through `matching_engine`, and the risk enforcer's
close-brokerage estimate called it once per open position per tick.

That is the shape of cost the enforcer sweep cannot afford. Its per-position
loop is deliberately await-free — it yields on purpose every 16 positions —
because a network await inside the loop is a suspension point the busy feed
worker takes, and 90 positions times one wasted query per tick is 90 extra
suspension points per sweep at four sweeps a second.

The assertion is a CALL COUNT, not a wall clock: it fails the moment anyone
puts the lookup back in front of the override branch, and it cannot flake.

    pytest -q backend/tests/test_brokerage_no_wasted_plan_fetch.py
"""

from __future__ import annotations

import asyncio
from decimal import Decimal as D

import pytest

from app.models._base import OrderAction, ProductType
from app.services import brokerage_calculator as bc

PER_LOT = {"commission_type": "PER_LOT", "commission_value": 20.0, "charge_on": "both"}


@pytest.fixture
def plan_fetches(monkeypatch):
    """Count every global-plan lookup `calculate` performs."""
    calls: list[int] = []

    async def _counted():
        calls.append(1)

    monkeypatch.setattr(bc, "get_active_plan", _counted)
    return calls


def _calc(**kw):
    return asyncio.run(
        bc.calculate(
            segment_type="CRYPTO_SPOT",
            action=OrderAction.SELL,
            product_type=ProductType.MIS,
            qty=100.0,
            price=D("46846.57"),
            lot_size=100,
            **kw,
        )
    )


def test_an_override_decides_the_fee_without_touching_the_plan(plan_fetches):
    """The hot path: a netting override supplied, so the plan is dead weight."""
    out = _calc(netting_override=PER_LOT, is_closing=True)
    assert plan_fetches == []
    assert out.total > 0


def test_the_fee_still_comes_out_of_the_override(plan_fetches):
    """Skipping the fetch must not change the number. One lot, Rs 20/lot."""
    out = _calc(netting_override=PER_LOT, is_closing=True)
    assert out.total == D("20.00")
    assert plan_fetches == []


def test_without_an_override_the_plan_is_still_consulted(plan_fetches):
    """The fallback path is untouched — this is what the skip must not break."""
    out = _calc(is_closing=True)
    assert len(plan_fetches) == 1
    assert out.total == D("0")  # stub plan is None -> no brokerage configured


def test_a_caller_supplied_plan_is_never_refetched(plan_fetches):
    """`plan=` passed in is honoured as before, override or not."""
    _calc(netting_override=PER_LOT, is_closing=True)
    assert plan_fetches == []


def test_charge_on_still_short_circuits_ahead_of_everything(plan_fetches):
    """`charge_on` gating runs before any lookup, override or not — a
    close-only segment must not pay for a plan fetch on an opening leg."""
    out = _calc(netting_override=PER_LOT, is_closing=False, charge_on="close")
    assert out.total == D("0")
    assert plan_fetches == []
