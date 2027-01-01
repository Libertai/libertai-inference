"""Current plan labels on top-usage and active-user rows.

Uses its own 2020-03 window (distinct from the other stats suites' committed rows).
"""

from datetime import date, datetime

from sqlalchemy import select

from src.interfaces.api_keys import ApiKeyType
from src.models.api_key import ApiKey
from src.models.base import AsyncSessionLocal
from src.models.inference_call import InferenceCall
from src.models.liberclaw_user import LiberclawUser
from src.models.plan_subscription import PlanSubscription
from src.services.stats import StatsService
from src.services.users import get_or_create_user_by_wallet

START = date(2020, 3, 1)
END = date(2020, 3, 3)
DAY1 = datetime(2020, 3, 1, 12, 0, 0)

SUB_WALLET = "0xDA0300000000000000000000000000000000C001"
PAYG_WALLET = "0xDA0300000000000000000000000000000000C002"
FREE_WALLET = "0xDA0300000000000000000000000000000000C003"
ENDED_WALLET = "0xDA0300000000000000000000000000000000C004"
OVERRIDE_WALLET = "0xDA0300000000000000000000000000000000C005"
LC_TAG = "plan-stats-lc"
TAG = "plan-stats"


def _call(api_key_id, credits: float) -> InferenceCall:
    call = InferenceCall(api_key_id=api_key_id, credits_used=credits, model_name="test-model")
    call.used_at = DAY1
    return call


async def _seed() -> None:
    async with AsyncSessionLocal() as db:
        already = (await db.execute(select(ApiKey).where(ApiKey.name == f"{TAG}-sub"))).scalars().first()
        if already is not None:
            return

        wallets = {
            "sub": SUB_WALLET,
            "payg": PAYG_WALLET,
            "free": FREE_WALLET,
            "ended": ENDED_WALLET,
            "override": OVERRIDE_WALLET,
        }
        users = {name: await get_or_create_user_by_wallet(db, wallet) for name, wallet in wallets.items()}
        await db.flush()

        liberclaw_user = LiberclawUser(user_id=LC_TAG, user_type="telegram")
        db.add(liberclaw_user)
        await db.flush()

        keys = {
            name: ApiKey(key=ApiKey.generate_key(), name=f"{TAG}-{name}", user_id=user.id, type=ApiKeyType.api)
            for name, user in users.items()
        }
        lc_key = ApiKey(
            key=ApiKey.generate_key(),
            name=f"{TAG}-lc",
            liberclaw_user_id=liberclaw_user.id,
            type=ApiKeyType.liberclaw,
        )
        db.add_all([*keys.values(), lc_key])
        await db.flush()

        db.add_all(
            [
                PlanSubscription(user_id=users["sub"].id, tier="go", provider="revolut", status="active"),
                PlanSubscription(user_id=users["ended"].id, tier="max", provider="revolut", status="cancelled"),
                PlanSubscription(user_id=users["override"].id, tier="plus", provider="revolut", status="active"),
                _call(keys["sub"].id, 10.0),
                _call(keys["payg"].id, 8.0),
                _call(keys["free"].id, 6.0),
                _call(keys["ended"].id, 4.0),
                _call(keys["override"].id, 2.0),
                _call(lc_key.id, 9.0),
            ]
        )
        users["payg"].default_tier = "payg"
        users["override"].default_tier = "payg"
        await db.commit()


async def test_top_usage_reports_current_plan_by_user():
    await _seed()

    stats = await StatsService.get_top_usage(None, START, END, "user", 10)
    plans = {row.user_label: row.plan for row in stats.rows}
    assert plans[SUB_WALLET] == "go"
    assert plans[PAYG_WALLET] == "payg"
    assert plans[FREE_WALLET] == "free"
    assert plans[ENDED_WALLET] == "free"  # cancelled subscription is not active
    # An active subscription overrides the PAYG default tier.
    assert plans[OVERRIDE_WALLET] == "plus"
    assert plans[LC_TAG] == "liberclaw"


async def test_top_usage_reports_current_plan_by_api_key():
    await _seed()

    stats = await StatsService.get_top_usage(ApiKeyType.api, START, END, "api_key", 10)
    plans = {row.user_label: row.plan for row in stats.rows}
    assert plans[SUB_WALLET] == "go"
    assert plans[PAYG_WALLET] == "payg"
    assert plans[FREE_WALLET] == "free"

    all_keys = await StatsService.get_top_usage(None, START, END, "api_key", 10)
    assert {row.user_label: row.plan for row in all_keys.rows}[LC_TAG] == "liberclaw"


async def test_active_users_report_current_plan():
    await _seed()

    stats = await StatsService.get_active_users(START, END, limit=20, offset=0)
    assert stats.total == 5  # liberclaw identities are not account users
    plans = {row.user_label: row.plan for row in stats.users}
    assert plans[SUB_WALLET] == "go"
    assert plans[PAYG_WALLET] == "payg"
    assert plans[FREE_WALLET] == "free"
    assert plans[ENDED_WALLET] == "free"
    assert plans[OVERRIDE_WALLET] == "plus"
    assert LC_TAG not in plans
