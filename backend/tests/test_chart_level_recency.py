"""Whose chart lines win: the newest upload, not the nearest owner.

The old resolver was closest-wins, so an admin who had ever uploaded was
permanently immune to the super admin — "super admin se change kar raha hu
tab vo sirf super admin ke user ke liye ho raha hai", again, one tier down.
The rule now is recency, with proximity only as a tie-break.

Two things make this easy to get silently wrong, so both are pinned here:
  * `updated_at` is NOT auto-managed (see TimestampMixin). If the upsert stops
    stamping it, every test that orders by time still passes on INSERT order
    while real uploads freeze — so the stamp itself is asserted.
  * `_change_reaches` has to ask the same question as `resolve_for_user`. When
    they drifted apart before, a super admin's upload reported "reached
    nobody" while charts did change.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from beanie import PydanticObjectId, init_beanie
from bson import Decimal128
from motor.motor_asyncio import AsyncIOMotorClient

from app.core.config import settings
from app.models._base import InstrumentType
from app.models.chart_level import ChartLevel, ChartLevelEntry, ChartLevelVisibility
from app.models.instrument import Instrument
from app.models.user import User, UserRole, UserStatus
from app.services import chart_level_service as cls
from app.utils.time_utils import now_utc

T = "MCX_GOLD_TEST"
NOW = now_utc()
ADMIN = PydanticObjectId()
BROKER = PydanticObjectId()


@pytest_asyncio.fixture(scope="function")
async def db():
    client = AsyncIOMotorClient(settings.MONGODB_URL, tz_aware=True)
    test_db = client[f"{settings.MONGODB_DB_NAME}_test_chart_recency"]
    await init_beanie(
        database=test_db,
        document_models=[User, ChartLevel, ChartLevelVisibility, Instrument],
    )
    yield test_db
    await client.drop_database(test_db.name)
    client.close()


async def _row(*, admin_id, broker_id, price: str, age_sec: int, token: str = T) -> ChartLevel:
    """A row owned by one tier, stamped `age_sec` seconds before NOW.

    `updated_at` is set explicitly rather than by sleeping: Mongo stores
    milliseconds, and the resolver's whole job is to compare these.
    """
    doc = ChartLevel(
        owner_admin_id=admin_id,
        owner_broker_id=broker_id,
        token=token,
        symbol="GOLD",
        segment="MCX",
        levels=[ChartLevelEntry(price=Decimal128(price))],
    )
    await doc.insert()
    doc.updated_at = NOW - timedelta(seconds=age_sec)
    await doc.save()
    return doc


async def _instrument() -> Instrument:
    inst = Instrument(
        token=T,
        symbol="GOLD26DECFUT",
        trading_symbol="GOLD26DECFUT",
        name="GOLD",
        exchange="MCX",
        segment="MCX",
        instrument_type=InstrumentType.FUT,
        lot_size=1,
        tick_size=Decimal128("1"),
    )
    await inst.insert()
    return inst


async def _user() -> User:
    u = User(
        user_code="CHRT0001",
        email="chrt0001@example.com",
        mobile="9777700001",
        full_name="Chart User",
        password_hash="x",
        role=UserRole.CLIENT,
        status=UserStatus.ACTIVE,
        assigned_admin_id=ADMIN,
    )
    await u.insert()
    return u


def _price(res: dict) -> float | None:
    """The one price on the winning row, as a number.

    `to_dict` formats by the instrument's tick, so the same row reads "100" or
    "100.0" depending on whether an Instrument exists in the test — compare
    numerically and the tick formatting stays out of it.
    """
    lv = res.get("levels") or []
    return float(lv[0]["price"]) if lv else None


# ── resolution ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_platform_row_reaches_a_user_whose_admin_set_nothing(db):
    """The baseline that already worked: inherit from above."""
    await _row(admin_id=None, broker_id=None, price="100", age_sec=60)
    assert _price(await cls.resolve_for_user(await _user(), T)) == 100


@pytest.mark.asyncio
async def test_admins_newer_row_beats_the_platform(db):
    """Proximity and recency agree here — this must not regress."""
    await _row(admin_id=None, broker_id=None, price="100", age_sec=60)
    await _row(admin_id=ADMIN, broker_id=None, price="200", age_sec=10)
    assert _price(await cls.resolve_for_user(await _user(), T)) == 200


@pytest.mark.asyncio
async def test_super_admins_newer_upload_overrides_an_admin_who_already_set_one(db):
    """The whole point. Closest-wins returned the admin's row here, forever."""
    await _row(admin_id=ADMIN, broker_id=None, price="200", age_sec=60)
    await _row(admin_id=None, broker_id=None, price="999", age_sec=5)
    assert _price(await cls.resolve_for_user(await _user(), T)) == 999


@pytest.mark.asyncio
async def test_admin_takes_it_back_by_uploading_again(db):
    """...and the override lasts only until that tier acts."""
    await _row(admin_id=None, broker_id=None, price="999", age_sec=30)
    await _row(admin_id=ADMIN, broker_id=None, price="250", age_sec=2)
    assert _price(await cls.resolve_for_user(await _user(), T)) == 250


@pytest.mark.asyncio
async def test_same_instant_falls_back_to_closest_wins(db):
    """Ties keep the old behaviour, so a seeded pair can't flip at random."""
    await _row(admin_id=None, broker_id=None, price="100", age_sec=42)
    await _row(admin_id=ADMIN, broker_id=None, price="200", age_sec=42)
    assert _price(await cls.resolve_for_user(await _user(), T)) == 200


@pytest.mark.asyncio
async def test_broker_row_beats_its_admin_when_newer(db):
    u = await _user()
    u.assigned_broker_id = BROKER
    await u.save()
    await _row(admin_id=ADMIN, broker_id=None, price="200", age_sec=60)
    await _row(admin_id=None, broker_id=BROKER, price="300", age_sec=10)
    assert _price(await cls.resolve_for_user(u, T)) == 300


@pytest.mark.asyncio
async def test_an_owners_exact_token_still_beats_its_own_root_row(db):
    """The WITHIN-owner rule is untouched; only ACROSS-owner ordering moved.

    The root row is deliberately the NEWER of the two — if the across-owner
    rule had leaked inside one owner, it would win and this would read 500.
    """
    inst = await _instrument()
    root = cls.root_token_for(inst)
    assert root, "fixture needs a root token for this to mean anything"
    await _row(admin_id=ADMIN, broker_id=None, price="400", age_sec=60)
    await _row(admin_id=ADMIN, broker_id=None, price="500", age_sec=1, token=root)
    assert _price(await cls.resolve_for_user(await _user(), T)) == 400


@pytest.mark.asyncio
async def test_no_rows_anywhere_draws_nothing(db):
    assert await cls.resolve_for_user(await _user(), T) == {"levels": [], "trend": None}


# ── the upsert actually stamps the field the resolver sorts by ───────

@pytest.mark.asyncio
async def test_upsert_bumps_updated_at(db):
    """`save()` does not touch it, so the upsert has to — or every row ties."""
    inst = await _instrument()
    admin = await _user()
    f = {"owner_admin_id": ADMIN, "owner_broker_id": None}

    await cls._upsert(admin, inst, [ChartLevelEntry(price=Decimal128("100"))], f)
    before = (await ChartLevel.find_one(ChartLevel.token == T)).updated_at

    await cls._upsert(admin, inst, [ChartLevelEntry(price=Decimal128("200"))], f)
    after = (await ChartLevel.find_one(ChartLevel.token == T)).updated_at
    assert after > before, "a re-upload must move updated_at or it can never win"


# ── the fan-out asks the same question (pure, no DB) ────────────────

def _key(a, b):
    return (str(a) if a else None, str(b) if b else None)


CHAIN = [
    {"owner_admin_id": None, "owner_broker_id": BROKER},
    {"owner_admin_id": ADMIN, "owner_broker_id": None},
    {"owner_admin_id": None, "owner_broker_id": None},
]
PLATFORM = _key(None, None)
ADMIN_KEY = _key(ADMIN, None)
BROKER_KEY = _key(None, BROKER)


def test_a_nearer_tier_on_an_older_row_no_longer_shadows():
    """Presence-only said "reached nobody" while the chart did change."""
    holders = {
        (ADMIN_KEY, T): NOW - timedelta(seconds=60),
        (PLATFORM, T): NOW,
    }
    assert cls._change_reaches(CHAIN, PLATFORM, {T}, holders, {}) is True


def test_a_nearer_tier_on_a_newer_row_still_shadows():
    holders = {
        (ADMIN_KEY, T): NOW,
        (PLATFORM, T): NOW - timedelta(seconds=60),
    }
    assert cls._change_reaches(CHAIN, PLATFORM, {T}, holders, {}) is False


def test_clearing_your_last_row_still_reaches_its_readers():
    """No timestamp to compare, so presence decides — the old rule."""
    holders = {(BROKER_KEY, T): NOW}
    assert cls._change_reaches(CHAIN, ADMIN_KEY, {T}, holders, {}) is False
    assert cls._change_reaches(CHAIN, BROKER_KEY, {T}, holders, {}) is True


def test_an_actor_outside_this_users_chain_never_reaches_them():
    other = _key(PydanticObjectId(), None)
    assert cls._change_reaches(CHAIN, other, {T}, {(other, T): NOW}, {}) is False


# ── the timestamps the fan-out compares come from the right field ───

@pytest.mark.asyncio
async def test_holders_of_reports_updated_at_not_created_at(db):
    """The dict `_change_reaches` reads is only as good as this query.

    `_row` inserts now and then backdates `updated_at`, so the two fields
    differ by design — a `$min: $created_at` here looks identical in shape and
    would silently send the fan-out to the wrong people.
    """
    platform = await _row(admin_id=None, broker_id=None, price="100", age_sec=60)
    admin_row = await _row(admin_id=ADMIN, broker_id=None, price="200", age_sec=5)

    holders = await cls._holders_of({T})
    assert set(holders) == {(PLATFORM, T), (ADMIN_KEY, T)}
    assert holders[(PLATFORM, T)] == platform.updated_at
    assert holders[(ADMIN_KEY, T)] == admin_row.updated_at
    assert holders[(ADMIN_KEY, T)] > holders[(PLATFORM, T)], (
        "ordering is the only thing shadowing uses — it must survive the trip "
        "through Mongo, not just hold in Python"
    )


@pytest.mark.asyncio
async def test_holders_of_is_empty_for_untouched_instruments(db):
    await _row(admin_id=None, broker_id=None, price="100", age_sec=1)
    assert await cls._holders_of({"SOME_OTHER_TOKEN"}) == {}
    assert await cls._holders_of(set()) == {}
