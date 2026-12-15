"""The feed leader must never hold a risk shard — including when it wins the
feed election AFTER taking the shard.

`_risk_shard_admit` used to short-circuit on `_local_risk_shards_held` BEFORE
checking `is_feed_leader()`, and `leader_elected` only consulted the gate
before `try_acquire`. Together that meant a plain HTTP worker could take
shard k, later win `leader:feed`, and keep the shard for the life of the
process — silently restoring the co-location the gate exists to prevent.
Observed on a production reload: the outgoing worker still held `leader:feed`
while the new workers grabbed all three shards, so the worker that inherited
the feed also kept shard 0.
"""

from __future__ import annotations

import asyncio

import pytest

from app.core import leader_lock
from app.main import _local_risk_shards_held, _risk_shard_admit, _risk_shard_release


@pytest.fixture(autouse=True)
def _clean_shard_state():
    _local_risk_shards_held.clear()
    yield
    _local_risk_shards_held.clear()


@pytest.fixture
def as_leader(monkeypatch):
    """Flip `is_feed_leader()` for this process."""
    from app.services import market_data_service

    def _set(value: bool) -> None:
        monkeypatch.setattr(market_data_service, "is_feed_leader", lambda: value)

    return _set


def test_non_leader_takes_a_shard(as_leader):
    as_leader(False)
    assert _risk_shard_admit(0) is True
    assert 0 in _local_risk_shards_held


def test_leader_is_refused_a_shard(as_leader):
    as_leader(True)
    assert _risk_shard_admit(0) is False
    assert _local_risk_shards_held == set()


def test_holder_that_becomes_leader_yields_the_shard(as_leader):
    """The regression. Take the shard as a plain worker, then win the feed."""
    as_leader(False)
    assert _risk_shard_admit(0) is True

    as_leader(True)
    assert _risk_shard_admit(0) is False, "leader kept a shard it already held"
    assert 0 not in _local_risk_shards_held, "local slot not freed for a sibling"


def test_holder_that_stays_a_plain_worker_keeps_the_shard(as_leader):
    """The other direction — a re-check must not drop a healthy shard."""
    as_leader(False)
    assert _risk_shard_admit(0) is True
    for _ in range(5):
        assert _risk_shard_admit(0) is True
    assert 0 in _local_risk_shards_held


def test_cap_still_holds_before_the_relax_window(as_leader):
    as_leader(False)
    assert _risk_shard_admit(0) is True
    assert _risk_shard_admit(1) is False  # one shard per worker
    _risk_shard_release(0)
    assert _risk_shard_admit(1) is True


class _FakeLock:
    """Minimal stand-in for LeaderLock: the lease never dies on its own."""

    key = "leader:risk:shard:0"
    ttl_sec = 3  # → renewer ticks every 1.0s (floored)

    def __init__(self) -> None:
        self.renews = 0

    async def renew(self) -> bool:
        self.renews += 1
        return True

    async def release(self) -> None:
        pass


@pytest.mark.asyncio
async def test_run_as_leader_yields_when_the_gate_closes():
    """Without this, the gate is an entry condition and the fix is unreachable:
    `_run_as_leader` would drive the factory forever on a healthy lease.
    """
    ticks = 0
    gate_open = True

    async def factory() -> None:
        nonlocal ticks, gate_open
        while True:
            ticks += 1
            if ticks == 1:
                gate_open = False  # we just won the feed election
            await asyncio.sleep(0.05)

    clean = await asyncio.wait_for(
        leader_lock._run_as_leader("risk:shard:0", factory, _FakeLock(), lambda: gate_open),
        timeout=5,
    )
    assert clean is False, "yielding the gate must read as lost leadership, not a clean exit"
    assert ticks > 0, "factory never ran"


@pytest.mark.asyncio
async def test_run_as_leader_keeps_running_while_the_gate_is_open():
    """Control: a healthy lease plus an open gate must NOT yield."""

    async def factory() -> None:
        while True:
            await asyncio.sleep(0.05)

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            leader_lock._run_as_leader("risk:shard:0", factory, _FakeLock(), lambda: True),
            timeout=2.5,
        )
