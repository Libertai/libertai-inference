"""Public ``GET /usage``: API-key auth and the percentage-only allowance payload.

Runs against the committed DB with real ``datetime.now()``; each test cleans up its rows.
"""

import uuid
from datetime import datetime, timedelta
from typing import get_args

import pytest
from sqlalchemy import delete

from src.config import config
from src.interfaces.api_keys import ApiKeyType
from src.interfaces.credits import CreditTransactionProvider, CreditTransactionStatus
from src.interfaces.usage import PlanUsageResponse
from src.models.api_key import ApiKey as ApiKeyDB
from src.models.base import AsyncSessionLocal
from src.models.credit_transaction import CreditTransaction
from src.models.entitlement_window import EntitlementWindow
from src.models.inference_call import InferenceCall
from src.models.plan_subscription import PlanSubscription
from src.models.user import User
from src.services.auth_tokens import create_access_token
from src.services.entitlement import WINDOW_5H, WINDOW_WEEKLY, current_month_bounds
from src.subscription_tiers import SUBSCRIPTION_TIERS, get_tier


async def _setup(
    *,
    key_type: ApiKeyType = ApiKeyType.api,
    key_monthly_limit: float | None = None,
    is_active: bool = True,
    deleted: bool = False,
    expires_at: datetime | None = None,
    suspended: bool = False,
    cap: float | None = None,
    prepaid: float = 0.0,
    windows: bool = False,
    tier_usage: float = 0.0,
    overflow: float = 0.0,
    sub_tier: str | None = None,
    sub_status: str = "active",
    sub_period_end: datetime | None = None,
    default_tier: str | None = None,
    calls: tuple[tuple[float, timedelta], ...] = (),
) -> tuple[uuid.UUID, str]:
    """User + one API key, returning (user_id, raw key).

    ``windows`` opens both entitlement windows now; ``tier_usage`` seeds plan-covered
    usage inside them, ``overflow`` seeds prepaid-covered usage this month. ``sub_tier``
    adds a plan subscription.
    """
    now = datetime.now()
    async with AsyncSessionLocal() as db:
        user = User(email=f"usage-{uuid.uuid4().hex}@example.com")
        user.monthly_extra_credit_cap = cap
        user.default_tier = default_tier
        if suspended:
            user.suspended_at = now
        db.add(user)
        await db.flush()

        key = ApiKeyDB(
            key=ApiKeyDB.generate_key(),
            name=uuid.uuid4().hex,
            user_id=user.id,
            type=key_type,
            expires_at=expires_at,
            monthly_limit=key_monthly_limit,
        )
        key.is_active = is_active
        if deleted:
            key.deleted_at = now
        db.add(key)
        await db.flush()

        if windows:
            for kind in (WINDOW_5H, WINDOW_WEEKLY):
                db.add(
                    EntitlementWindow(
                        user_id=user.id,
                        kind=kind,
                        started_at=now - timedelta(hours=1),
                        expires_at=now + timedelta(hours=4),
                    )
                )
        if tier_usage:
            call = InferenceCall(
                api_key_id=key.id, credits_used=tier_usage, model_name="m", tier_credits_used=tier_usage
            )
            call.used_at = now - timedelta(minutes=30)
            db.add(call)
        if overflow:
            call = InferenceCall(api_key_id=key.id, credits_used=overflow, model_name="m", tier_credits_used=0.0)
            call.used_at = now - timedelta(minutes=20)
            db.add(call)
        for credits, age in calls:
            call = InferenceCall(api_key_id=key.id, credits_used=credits, model_name="m", tier_credits_used=0.0)
            call.used_at = now - age
            db.add(call)
        if sub_tier:
            db.add(
                PlanSubscription(
                    user_id=user.id,
                    tier=sub_tier,
                    provider="manual",
                    status=sub_status,
                    current_period_end=sub_period_end,
                )
            )
        if prepaid:
            db.add(
                CreditTransaction(
                    user_id=user.id,
                    amount=prepaid,
                    amount_left=prepaid,
                    provider=CreditTransactionProvider.revolut,
                    status=CreditTransactionStatus.completed,
                )
            )
        await db.commit()
        return user.id, key.key


async def _cleanup(user_id: uuid.UUID) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(delete(PlanSubscription).where(PlanSubscription.user_id == user_id))
        await db.execute(delete(EntitlementWindow).where(EntitlementWindow.user_id == user_id))
        await db.execute(delete(CreditTransaction).where(CreditTransaction.user_id == user_id))
        await db.execute(delete(ApiKeyDB).where(ApiKeyDB.user_id == user_id))
        await db.execute(delete(User).where(User.id == user_id))
        await db.commit()


def _bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def test_usage_requires_a_key(async_client):
    assert (await async_client.get("/usage")).status_code == 401


async def test_usage_rejects_unknown_key(async_client):
    resp = await async_client.get("/usage", headers=_bearer(ApiKeyDB.generate_key()))
    assert resp.status_code == 401


async def test_usage_rejects_session_token(async_client):
    """A console session JWT is not an API key — this surface is key-only."""
    user_id, _ = await _setup()
    try:
        resp = await async_client.get("/usage", headers=_bearer(create_access_token(user_id)))
        assert resp.status_code == 401
    finally:
        await _cleanup(user_id)


async def test_usage_accepts_api_key(async_client):
    user_id, key = await _setup()
    try:
        resp = await async_client.get("/usage", headers=_bearer(key))
        assert resp.status_code == 200
        assert resp.json()["plan"] == "free"
    finally:
        await _cleanup(user_id)


async def test_usage_accepts_cli_key(async_client):
    user_id, key = await _setup(key_type=ApiKeyType.cli, expires_at=datetime.now() + timedelta(days=30))
    try:
        assert (await async_client.get("/usage", headers=_bearer(key))).status_code == 200
    finally:
        await _cleanup(user_id)


async def test_usage_rejects_non_user_key_types(async_client):
    """chat / liberclaw / x402 / pool keys are service- or app-owned, not a user's own credentials."""
    for key_type in (ApiKeyType.chat, ApiKeyType.liberclaw, ApiKeyType.x402, ApiKeyType.pool):
        user_id, key = await _setup(key_type=key_type)
        try:
            resp = await async_client.get("/usage", headers=_bearer(key))
            assert resp.status_code == 401, key_type
        finally:
            await _cleanup(user_id)


async def test_usage_rejects_unusable_keys(async_client):
    """A key that can't run inference can't read usage either."""
    for kwargs in (
        {"is_active": False},
        {"deleted": True},
        {"expires_at": datetime.now() - timedelta(days=1)},
        {"suspended": True},
    ):
        user_id, key = await _setup(**kwargs)  # type: ignore[arg-type]
        try:
            resp = await async_client.get("/usage", headers=_bearer(key))
            assert resp.status_code == 401, kwargs
        finally:
            await _cleanup(user_id)


async def test_usage_reports_window_percentages(async_client):
    """Half the free tier's 5h allowance spent reads as 50%, and against the weekly limit too."""
    free = get_tier("free")
    spent = free.window_5h_credits / 2
    user_id, key = await _setup(windows=True, tier_usage=spent)
    try:
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert body["window_5h"]["used_percent"] == 50.0
        assert body["weekly"]["used_percent"] == round(spent / free.weekly_credits * 100, 2)
    finally:
        await _cleanup(user_id)


async def test_usage_percentage_clamped_at_100(async_client):
    """Overflow spend can push usage past the limit; the reported share stops at 100."""
    user_id, key = await _setup(windows=True, tier_usage=get_tier("free").weekly_credits * 3)
    try:
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert body["window_5h"]["used_percent"] == 100.0
        assert body["weekly"]["used_percent"] == 100.0
    finally:
        await _cleanup(user_id)


async def test_usage_without_open_window_reports_zero_and_no_reset(async_client):
    user_id, key = await _setup()
    try:
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert body["window_5h"] == {"used_percent": 0.0, "resets_at": None}
        assert body["weekly"] == {"used_percent": 0.0, "resets_at": None}
    finally:
        await _cleanup(user_id)


async def test_usage_resets_at_serialized_as_utc(async_client):
    """Naive UTC columns must serialize with an offset, or JS reads them as browser-local."""
    user_id, key = await _setup(windows=True)
    try:
        resets_at = (await async_client.get("/usage", headers=_bearer(key))).json()["window_5h"]["resets_at"]
        assert resets_at.endswith("+00:00")
        assert datetime.fromisoformat(resets_at).tzinfo is not None
    finally:
        await _cleanup(user_id)


async def test_usage_extra_credits_are_the_raw_balance_when_uncapped(async_client):
    user_id, key = await _setup(prepaid=25.0)
    try:
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert body["extra_usage_credits"] == 25.0
    finally:
        await _cleanup(user_id)


async def test_usage_extra_credits_respect_the_monthly_cap(async_client):
    """Balance is 50 but only 10/month may overflow, 4 of which is already spent."""
    user_id, key = await _setup(prepaid=50.0, cap=10.0, windows=True, overflow=4.0)
    try:
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert body["extra_usage_credits"] == 6.0
    finally:
        await _cleanup(user_id)


async def test_usage_never_exposes_raw_credit_amounts(async_client):
    """The point of the endpoint: shares the share, not the plan's credit allowances."""
    user_id, key = await _setup(windows=True, tier_usage=0.1)
    try:
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert set(body) == {"plan", "window_5h", "weekly", "current_period_end", "extra_usage_credits"}
        assert set(body["window_5h"]) == {"used_percent", "resets_at"}
    finally:
        await _cleanup(user_id)


async def test_usage_reports_no_period_end_without_a_subscription(async_client):
    user_id, key = await _setup()
    try:
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert body["plan"] == "free"
        assert body["current_period_end"] is None
    finally:
        await _cleanup(user_id)


async def test_usage_reports_period_end_of_the_active_subscription(async_client):
    period_end = datetime.now().replace(microsecond=0) + timedelta(days=12)
    user_id, key = await _setup(sub_tier="plus", sub_period_end=period_end)
    try:
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert body["plan"] == "plus"
        assert datetime.fromisoformat(body["current_period_end"]).replace(tzinfo=None) == period_end
    finally:
        await _cleanup(user_id)


async def test_usage_period_end_serialized_as_utc(async_client):
    """Same naive-UTC column trap as resets_at: without an offset JS reads it as browser-local."""
    user_id, key = await _setup(sub_tier="plus", sub_period_end=datetime.now() + timedelta(days=3))
    try:
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert body["current_period_end"].endswith("+00:00")
    finally:
        await _cleanup(user_id)


async def test_usage_period_end_is_null_when_the_provider_dates_are_unknown(async_client):
    """Activation keeps a subscription whose cycle dates could not be read from the provider."""
    user_id, key = await _setup(sub_tier="plus", sub_period_end=None)
    try:
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert body["plan"] == "plus"
        assert body["current_period_end"] is None
    finally:
        await _cleanup(user_id)


async def test_usage_ignores_a_non_active_subscription(async_client):
    """An unpaid or ended row grants no tier, so it contributes no period end either."""
    for status in ("pending", "cancelled", "expired"):
        user_id, key = await _setup(
            sub_tier="plus", sub_status=status, sub_period_end=datetime.now() + timedelta(days=5)
        )
        try:
            body = (await async_client.get("/usage", headers=_bearer(key))).json()
            assert body["plan"] == "free", status
            assert body["current_period_end"] is None, status
        finally:
            await _cleanup(user_id)


async def test_usage_payg_shape(async_client):
    user_id, key = await _setup(default_tier="payg", prepaid=7.0)
    try:
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert set(body) == {"plan", "balance", "spend", "monthly_spend_cap", "key"}
        assert body["key"] == {"monthly_limit": None}
        assert body["plan"] == "payg"
        assert body["balance"] == 7.0
        assert body["monthly_spend_cap"] is None
    finally:
        await _cleanup(user_id)


async def test_usage_payg_spend_buckets(async_client):
    ages = (timedelta(hours=1), timedelta(days=3), timedelta(days=8))
    user_id, key = await _setup(default_tier="payg", prepaid=50.0, calls=tuple(zip((1.0, 2.0, 4.0), ages)))
    try:
        spend = (await async_client.get("/usage", headers=_bearer(key))).json()["spend"]
        assert spend["last_24h"] == pytest.approx(1.0)
        assert spend["last_7d"] == pytest.approx(3.0)
        first_day, _ = current_month_bounds(datetime.now())
        in_month = sum(c for c, age in zip((1.0, 2.0, 4.0), ages) if datetime.now() - age >= first_day)
        assert spend["this_month"] == pytest.approx(in_month)
    finally:
        await _cleanup(user_id)


async def test_usage_payg_spend_scoped_to_owner(async_client, monkeypatch):
    user_id, key = await _setup(default_tier="payg", prepaid=50.0, calls=((1.0, timedelta(hours=1)),))
    other_id, _ = await _setup(calls=((5.0, timedelta(hours=1)),))
    shared_id, shared_key = await _setup(key_type=ApiKeyType.chat, calls=((9.0, timedelta(hours=1)),))
    monkeypatch.setattr(config, "LIBERTAI_CHAT_API_KEY", shared_key)
    try:
        spend = (await async_client.get("/usage", headers=_bearer(key))).json()["spend"]
        assert spend["last_24h"] == pytest.approx(1.0)
    finally:
        for uid in (user_id, other_id, shared_id):
            await _cleanup(uid)


async def test_usage_shared_chat_key_spend_not_counted_for_its_owner(async_client, monkeypatch):
    user_id, key = await _setup(default_tier="payg", prepaid=50.0, calls=((1.0, timedelta(hours=1)),))
    async with AsyncSessionLocal() as db:
        shared = ApiKeyDB(key=ApiKeyDB.generate_key(), name=uuid.uuid4().hex, user_id=user_id, type=ApiKeyType.chat)
        db.add(shared)
        await db.flush()
        call = InferenceCall(api_key_id=shared.id, credits_used=9.0, model_name="m", tier_credits_used=0.0)
        call.used_at = datetime.now() - timedelta(hours=1)
        db.add(call)
        await db.commit()
        shared_key = shared.key
    monkeypatch.setattr(config, "LIBERTAI_CHAT_API_KEY", shared_key)
    try:
        spend = (await async_client.get("/usage", headers=_bearer(key))).json()["spend"]
        assert spend["last_24h"] == pytest.approx(1.0)
    finally:
        await _cleanup(user_id)


async def test_usage_payg_with_cap(async_client):
    user_id, key = await _setup(default_tier="payg", prepaid=50.0, cap=10.0, calls=((4.0, timedelta(hours=1)),))
    try:
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert body["monthly_spend_cap"] == {"limit": 10.0, "used": pytest.approx(4.0)}
        assert body["balance"] == pytest.approx(6.0)
    finally:
        await _cleanup(user_id)


async def test_usage_payg_with_active_sub_reports_plan_shape(async_client):
    user_id, key = await _setup(
        default_tier="payg", sub_tier="plus", sub_period_end=datetime.now() + timedelta(days=5)
    )
    try:
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert body["plan"] == "plus"
        assert "current_period_end" in body
        assert "balance" not in body
    finally:
        await _cleanup(user_id)


async def test_usage_openapi_still_generates(async_client):
    resp = await async_client.get("/openapi.json")
    assert resp.status_code == 200


def test_plan_usage_response_covers_every_subscription_tier():
    assert set(get_args(PlanUsageResponse.model_fields["plan"].annotation)) == set(SUBSCRIPTION_TIERS)


async def test_usage_payg_key_monthly_limit_remaining(async_client):
    user_id, key = await _setup(
        default_tier="payg", prepaid=50.0, key_monthly_limit=10.0, calls=((4.0, timedelta(hours=1)),)
    )
    try:
        # Another key of the same owner does not consume this key's limit.
        async with AsyncSessionLocal() as db:
            other = ApiKeyDB(key=ApiKeyDB.generate_key(), name=uuid.uuid4().hex, user_id=user_id, type=ApiKeyType.api)
            db.add(other)
            await db.flush()
            db.add(InferenceCall(api_key_id=other.id, credits_used=3.0, model_name="m", tier_credits_used=0.0))
            await db.commit()
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert body["key"] == {"monthly_limit": {"limit": 10.0, "remaining": pytest.approx(6.0)}}
    finally:
        await _cleanup(user_id)


async def test_usage_payg_key_monthly_limit_remaining_floors_at_zero(async_client):
    user_id, key = await _setup(
        default_tier="payg", prepaid=50.0, key_monthly_limit=2.0, calls=((5.0, timedelta(hours=1)),)
    )
    try:
        body = (await async_client.get("/usage", headers=_bearer(key))).json()
        assert body["key"]["monthly_limit"] == {"limit": 2.0, "remaining": 0.0}
    finally:
        await _cleanup(user_id)
