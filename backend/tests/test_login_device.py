"""Which device a user logged in from, end to end.

The platform stores the RAW User-Agent and classifies it in the admin bundle,
because `shortDevice()` there already knows this platform's branded Capacitor
token. A Python reimplementation would be the same rule in a second language
— the drift that `chart_level_service` records going wrong once already.

That split is only safe while the classifier stays in ONE place and actually
works, so both halves are pinned here: the storage in Python, and the
classification by running the real TypeScript through node (v22.6+ strips
types natively, so this needs no test runner and no new dependency).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import pytest_asyncio
from beanie import init_beanie
from motor.motor_asyncio import AsyncIOMotorClient

from app.core.config import settings
from app.models.user import User, UserRole, UserStatus

ADMIN_APP = Path(__file__).resolve().parents[2] / "frontend-admin"
DEVICE_TS = ADMIN_APP / "lib" / "device.ts"

IPHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605 Safari/604"
ANDROID = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537 Chrome/120 Mobile Safari/537"
WINDOWS = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537 Chrome/120 Safari/537"
IOS_APP = "RizingBull-Mobile/1.0 (iPhone; iOS 17) Capacitor"


# ── storage ──────────────────────────────────────────────────────────

@pytest_asyncio.fixture(scope="function")
async def db():
    client = AsyncIOMotorClient(settings.MONGODB_URL, tz_aware=True)
    test_db = client[f"{settings.MONGODB_DB_NAME}_test_login_device"]
    await init_beanie(database=test_db, document_models=[User])
    yield test_db
    await client.drop_database(test_db.name)
    client.close()


async def _user() -> User:
    u = User(
        user_code="DEV00001",
        email="dev00001@example.com",
        mobile="9666600001",
        full_name="Device User",
        password_hash="x",
        role=UserRole.CLIENT,
        status=UserStatus.ACTIVE,
    )
    await u.insert()
    return u


@pytest.mark.asyncio
async def test_login_stores_the_raw_user_agent(db):
    u = await _user()
    u.record_successful_login("1.2.3.4", IPHONE)
    await u.save()
    assert (await User.get(u.id)).last_login_user_agent == IPHONE, (
        "stored verbatim — the admin bundle, not the backend, decides what it means"
    )


@pytest.mark.asyncio
async def test_a_login_without_a_user_agent_keeps_the_last_known_device(db):
    """Blanking it would make a user look like they had never logged in."""
    u = await _user()
    u.record_successful_login("1.2.3.4", IPHONE)
    await u.save()

    u.record_successful_login("1.2.3.4", None)
    await u.save()
    assert (await User.get(u.id)).last_login_user_agent == IPHONE


@pytest.mark.asyncio
async def test_a_long_user_agent_is_truncated_not_rejected(db):
    u = await _user()
    u.record_successful_login("1.2.3.4", "X" * 5000)
    await u.save()
    stored = (await User.get(u.id)).last_login_user_agent
    assert stored is not None and len(stored) == 512


@pytest.mark.asyncio
async def test_a_user_who_never_logged_in_has_none(db):
    assert (await _user()).last_login_user_agent is None


# ── classification (the real TypeScript, via node) ──────────────────

def _classify(uas: list[str | None]) -> list[dict]:
    script = (
        'import { deviceKind, shortDevice } from "./lib/device.ts";\n'
        f"const uas = {json.dumps(uas)};\n"
        "console.log(JSON.stringify("
        "uas.map((u) => ({ kind: deviceKind(u), short: shortDevice(u) }))"
        "));\n"
    )
    node = shutil.which("node")
    assert node, "guarded by needs_node"
    # Inputs are json.dumps'd into the script and the code under test is this
    # repo's own file — nothing here comes from outside the test.
    proc = subprocess.run(  # noqa: S603
        [node, "--input-type=module", "-e", script],
        cwd=ADMIN_APP, capture_output=True, text=True, timeout=60, check=False,
    )
    assert proc.returncode == 0, f"node failed:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


needs_node = pytest.mark.skipif(
    shutil.which("node") is None or not DEVICE_TS.exists(),
    reason="needs node and the admin bundle checked out",
)


@needs_node
def test_iphone_and_android_are_told_apart():
    """The whole ask: an iPhone login must be distinguishable from an Android
    one in the Users list."""
    got = _classify([IPHONE, ANDROID, WINDOWS])
    assert [r["kind"] for r in got] == ["ios", "android", "desktop"]


@needs_node
def test_the_mobile_app_counts_as_its_platform_not_as_an_app():
    """An iPhone is an iPhone whether they opened the app or Safari — the
    icon answers "which phone", the tooltip keeps the detail."""
    got = _classify([IOS_APP])
    assert got[0]["kind"] == "ios"
    assert got[0]["short"] == "iOS app"


@needs_node
def test_no_user_agent_is_unknown_rather_than_desktop():
    """`null` must not collapse into "desktop", or every account that has not
    logged in since this field shipped shows a browser icon."""
    got = _classify([None, ""])
    assert [r["kind"] for r in got] == [None, None]
    assert [r["short"] for r in got] == ["—", "—"]


# ── one copy of the rule ────────────────────────────────────────────

@needs_node
def test_the_classifier_is_not_duplicated_in_the_admin_bundle():
    """The audit page used to own `shortDevice`. If a second definition grows
    back, the Users list and the Audit log can disagree about one UA — which
    is the drift this whole split exists to avoid.
    """
    hits = [
        p for p in (ADMIN_APP / "app").rglob("*.tsx")
        if "function shortDevice" in p.read_text()
    ]
    assert hits == [], f"shortDevice redefined outside lib/device.ts: {hits}"

    audit = (ADMIN_APP / "app" / "(admin)" / "audit" / "page.tsx").read_text()
    assert 'from "@/lib/device"' in audit, "the audit page must import the shared copy"
