"""The two spread toggles survive a real save and come back out of the cascade.

Model defaults and NETTING_FIELDS membership are asserted without a database
in `test_spread_hidden_and_limit_close.py`. What that cannot catch is a field
that merges correctly at every tier and is then dropped from the dict the
callers actually read — the dead `expiryNoNewTradeDays` failure, where the
setting existed on every layer, saved fine, and silently did nothing at ANY
tier because it never made it into the return.

So this writes a segment through the real service and reads it back through
the two resolvers the live code paths use: `get_effective_settings` (what the
matching engine reads) and `resolve_spread` (what the feed overlay reads).

    pytest -q backend/tests/test_spread_toggle_roundtrip.py
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from beanie import init_beanie
from motor.motor_asyncio import AsyncIOMotorClient

from app.core.config import settings
from app.models.netting import (
    NettingScriptOverride,
    NettingSegment,
    SuperAdminSegmentOverride,
    UserSegmentOverride,
)
from app.models.user import User

pytestmark = pytest.mark.asyncio

SEG = "CRYPTO"


@pytest_asyncio.fixture(scope="function")
async def db():
    client = AsyncIOMotorClient(settings.MONGODB_URL, tz_aware=True)
    name = f"{settings.MONGODB_DB_NAME}_test_spread_toggle"
    try:
        await client.admin.command("ping")
    except Exception:  # noqa: BLE001
        pytest.skip("no MongoDB reachable")
    await init_beanie(
        database=client[name],
        document_models=[
            NettingSegment,
            NettingScriptOverride,
            SuperAdminSegmentOverride,
            UserSegmentOverride,
            User,
        ],
    )
    try:
        yield client[name]
    finally:
        await client.drop_database(name)
        client.close()


async def _clear_spread_cache() -> None:
    """`resolve_spread` memoises per (segment, symbol) for 30 s. Without this
    one test's answer leaks into the next and the suite passes on stale data."""
    try:
        from app.core.redis_client import cache_delete_pattern

        await cache_delete_pattern("spread:*")
        await cache_delete_pattern("netting_eff:*")
    except Exception:  # noqa: BLE001 — no Redis in CI is fine, nothing cached
        pass


async def _seed(**spread_kwargs) -> NettingSegment:
    await _clear_spread_cache()
    seg = NettingSegment(name=SEG, displayName=SEG, **spread_kwargs)
    await seg.insert()
    return seg


def _user(tag: str) -> User:
    return User(
        user_code=f"SPT{tag.upper()}",
        email=f"{tag}@example.com",
        mobile=f"90000000{len(tag):02d}",
        password_hash="x",
        full_name=f"Spread {tag}",
    )


async def test_defaults_keep_todays_behaviour(db):
    """An untouched segment: spread visible in BID/ASK, parked orders free."""
    from app.services.netting_service import resolve_spread

    await _seed(spreadPips=10.0)
    cfg = await resolve_spread(SEG, None)
    assert cfg["spread_pips"] == 10.0
    assert cfg["spread_hidden"] is False


async def test_hidden_flag_reaches_the_feed_resolver(db):
    """`resolve_spread` is what `_apply_admin_spread` calls on every tick."""
    from app.services.netting_service import resolve_spread

    await _seed(spreadPips=10.0, spreadHiddenFromFeed=True)
    cfg = await resolve_spread(SEG, None)
    assert cfg["spread_hidden"] is True
    # The spread itself is untouched — it is still taken, just not shown.
    assert cfg["spread_pips"] == 10.0


async def test_a_script_override_can_flip_the_hidden_flag(db):
    """Per-script spreads already override per-segment ones; the display flag
    has to travel the same route or a script with its own spread would show
    it while the segment hides it."""
    from app.services.netting_service import resolve_spread

    seg = await _seed(spreadPips=10.0, spreadHiddenFromFeed=True)
    await NettingScriptOverride(
        segment_id=seg.id, segment_name=SEG, symbol="BTCUSD", spreadHiddenFromFeed=False
    ).insert()
    await _clear_spread_cache()

    assert (await resolve_spread(SEG, "BTCUSD"))["spread_hidden"] is False
    assert (await resolve_spread(SEG, "ETHUSD"))["spread_hidden"] is True


async def test_both_flags_reach_the_settings_dict_the_engine_reads(db):
    """`get_effective_settings` is the ONLY thing the matching engine sees. A
    flag absent from this dict is a flag that does nothing, however correctly
    it saved."""
    from app.services.netting_service import get_effective_settings

    await _seed(spreadPips=10.0, spreadHiddenFromFeed=True, spreadOnLimitClose=True)
    user = _user("rt")
    await user.insert()

    eff = await get_effective_settings(str(user.id), "CRYPTO", symbol="BTCUSD")
    s = eff["settings"]
    assert s["spread_pips"] == 10.0
    assert s["spread_hidden"] is True
    assert s["spread_on_limit_close"] is True


async def test_a_user_override_wins_over_the_segment(db):
    """The whole point of "jo broker ya admin ko dena hai usko on kar denge":
    the toggle has to be settable for one pool without moving the rest."""
    from app.services.netting_service import get_effective_settings

    await _seed(spreadPips=10.0, spreadOnLimitClose=False)
    on, off = _user("on"), _user("off")
    await on.insert()
    await off.insert()
    await UserSegmentOverride(
        user_id=on.id, segment_name=SEG, spreadOnLimitClose=True
    ).insert()
    await _clear_spread_cache()

    on_eff = await get_effective_settings(str(on.id), "CRYPTO", symbol="BTCUSD")
    off_eff = await get_effective_settings(str(off.id), "CRYPTO", symbol="BTCUSD")
    assert on_eff["settings"]["spread_on_limit_close"] is True
    assert off_eff["settings"]["spread_on_limit_close"] is False
