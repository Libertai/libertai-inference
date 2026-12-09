"""Fixed-window entitlement: windows accrue then reset to 0 on expiry (not rolling)."""

import math
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.interfaces.api_keys import ApiKeyType
from src.interfaces.credits import CreditTransactionProvider, CreditTransactionStatus
from src.models.api_key import ApiKey as ApiKeyDB
from src.models.credit_transaction import CreditTransaction
from src.models.entitlement_window import EntitlementWindow
from src.models.inference_call import InferenceCall
from src.models.plan_subscription import PlanSubscription
from src.models.user import User
from src.services.entitlement import (
    WINDOW_5H,
    WINDOW_WEEKLY,
    active_tiers_by_users,
    compute_source,
    get_allowance_state,
    open_windows,
    remaining_allowance,
    window_usage_by_users,
)
from src.subscription_tiers import SUBSCRIPTION_TIERS, get_tier

NOW = datetime(2026, 6, 3, 12, 0, 0)
FREE = get_tier("free")


async def _user(db) -> User:
    u = User(email=f"{uuid.uuid4().hex}@example.com")
    db.add(u)
    await db.flush()
    return u


async def _api_key(db, user_id) -> ApiKeyDB:
    k = ApiKeyDB(key=ApiKeyDB.generate_key(), name=uuid.uuid4().hex, user_id=user_id, type=ApiKeyType.api)
    db.add(k)
    await db.flush()
    return k


async def _window(db, user_id, kind, started_at, expires_at):
    db.add(EntitlementWindow(user_id=user_id, kind=kind, started_at=started_at, expires_at=expires_at))
    await db.flush()


async def _use(db, api_key_id, credits, when: datetime):
    # Seeded usage simulates tier-covered calls, so the full amount counts against windows.
    call = InferenceCall(api_key_id=api_key_id, credits_used=credits, model_name="m", tier_credits_used=credits)
    call.used_at = when
    db.add(call)
    await db.flush()


async def _credit(db, user_id, amount):
    db.add(
        CreditTransaction(
            user_id=user_id,
            amount=amount,
            amount_left=amount,
            provider=CreditTransactionProvider.revolut,
            status=CreditTransactionStatus.completed,
        )
    )
    await db.flush()


async def _subscribe(db, user_id, tier):
    db.add(PlanSubscription(user_id=user_id, tier=tier, provider="revolut", status="active"))
    await db.flush()


@pytest.mark.asyncio
async def test_free_user_with_no_window_allowed(db):
    user = await _user(db)
    await _api_key(db, user.id)
    state = await get_allowance_state(db, user.id, now=NOW)
    assert state.allowed
    assert state.tier == "free"
    assert state.source == "tier"
    assert state.window_5h_used == 0.0


@pytest.mark.asyncio
async def test_window_snaps_to_zero_on_expiry_not_gradually(db):
    user = await _user(db)
    key = await _api_key(db, user.id)
    # Open a 5h window now and exhaust the free allowance.
    await _window(db, user.id, WINDOW_5H, started_at=NOW, expires_at=NOW + timedelta(hours=5))
    await _use(db, key.id, FREE.window_5h_credits, NOW + timedelta(minutes=1))

    # Still inside the window: full usage counts, user is blocked (no prepaid).
    mid = await get_allowance_state(db, user.id, now=NOW + timedelta(hours=4, minutes=59))
    assert mid.window_5h_used == FREE.window_5h_credits
    assert mid.source == "blocked"

    # One minute later the window has expired -> usage is 0 at once (not gradual), allowed again.
    after = await get_allowance_state(db, user.id, now=NOW + timedelta(hours=5, minutes=1))
    assert after.window_5h_used == 0.0
    assert after.source == "tier"


@pytest.mark.asyncio
async def test_weekly_window_independent_of_5h(db):
    user = await _user(db)
    key = await _api_key(db, user.id)
    # Active weekly window started 2 days ago with usage exceeding the weekly cap.
    over_weekly = FREE.weekly_credits * 1.25
    await _window(db, user.id, WINDOW_WEEKLY, started_at=NOW - timedelta(days=2), expires_at=NOW + timedelta(days=5))
    await _use(db, key.id, over_weekly, NOW - timedelta(days=1))
    # No 5h window -> 5h usage is 0.

    state = await get_allowance_state(db, user.id, now=NOW)
    assert state.weekly_used == pytest.approx(over_weekly)
    assert state.window_5h_used == 0.0
    assert state.source == "blocked"  # weekly exhausted, no prepaid


@pytest.mark.asyncio
async def test_paid_tier_gets_larger_window(db):
    user = await _user(db)
    key = await _api_key(db, user.id)
    await _subscribe(db, user.id, "plus")
    await _window(db, user.id, WINDOW_5H, started_at=NOW, expires_at=NOW + timedelta(hours=5))
    await _use(db, key.id, FREE.window_5h_credits, NOW + timedelta(minutes=1))  # exhausts free, fine for plus

    state = await get_allowance_state(db, user.id, now=NOW + timedelta(hours=1))
    assert state.tier == "plus"
    assert state.window_5h_limit == get_tier("plus").window_5h_credits
    assert state.source == "tier"


@pytest.mark.asyncio
async def test_prepaid_overflow_when_window_exhausted(db):
    user = await _user(db)
    key = await _api_key(db, user.id)
    await _window(db, user.id, WINDOW_5H, started_at=NOW, expires_at=NOW + timedelta(hours=5))
    await _use(db, key.id, FREE.window_5h_credits, NOW + timedelta(minutes=1))
    await _credit(db, user.id, 5.0)

    state = await get_allowance_state(db, user.id, now=NOW + timedelta(hours=1))
    assert state.allowed
    assert state.source == "prepaid"
    assert state.prepaid_balance == 5.0


@pytest.mark.asyncio
async def test_open_windows_creates_resets_and_preserves(db):
    user = await _user(db)

    # 1. Creates fresh windows when none exist.
    await open_windows(db, user.id, now=NOW)
    w5 = (
        await db.execute(
            select(EntitlementWindow).where(EntitlementWindow.user_id == user.id, EntitlementWindow.kind == WINDOW_5H)
        )
    ).scalar_one_or_none()
    assert w5 is not None

    # 2. An active window is left untouched (same start) on a later message.
    await open_windows(db, user.id, now=NOW + timedelta(hours=1))
    w5_active = (
        await db.execute(
            select(EntitlementWindow).where(EntitlementWindow.user_id == user.id, EntitlementWindow.kind == WINDOW_5H)
        )
    ).scalar_one()
    assert w5_active.started_at == NOW  # unchanged

    # 3. An expired window is reset to the new message time.
    await open_windows(db, user.id, now=NOW + timedelta(hours=6))
    w5_reset = (
        await db.execute(
            select(EntitlementWindow).where(EntitlementWindow.user_id == user.id, EntitlementWindow.kind == WINDOW_5H)
        )
    ).scalar_one()
    assert w5_reset.started_at == NOW + timedelta(hours=6)
    assert w5_reset.expires_at == NOW + timedelta(hours=11)


@pytest.mark.asyncio
async def test_chat_key_usage_counts_in_window(db):
    user = await _user(db)
    chat_key = ApiKeyDB(key=ApiKeyDB.generate_key(), name=uuid.uuid4().hex, user_id=user.id, type=ApiKeyType.chat)
    db.add(chat_key)
    await db.flush()

    await open_windows(db, user.id, now=NOW)
    await _use(db, chat_key.id, 1.5, NOW)

    result = await window_usage_by_users(db, {user.id}, WINDOW_WEEKLY, NOW)
    assert result.get(user.id) == pytest.approx(1.5)

    # Same widened filter must propagate through get_allowance_state.
    state = await get_allowance_state(db, user.id, now=NOW)
    assert state.weekly_used == pytest.approx(1.5)
    assert state.window_5h_used == pytest.approx(1.5)


def test_usage_one_ulp_below_cap_counts_as_exhausted():
    """A saturated window's float8 usage sum lands an ULP either side of its cap."""
    tier = get_tier("free")
    assert compute_source(tier, 0.0, math.nextafter(tier.weekly_credits, 0.0), 0.0) == "blocked"
    assert compute_source(tier, math.nextafter(tier.window_5h_credits, 0.0), 0.0, 0.0) == "blocked"


def test_real_remaining_room_still_grants_tier_coverage():
    tier = get_tier("free")
    # 0.0001 credits left is a spendable amount, not float noise.
    assert compute_source(tier, 0.0, tier.weekly_credits - 0.0001, 0.0) == "tier"


def test_remaining_allowance_snaps_float_noise_to_zero():
    assert remaining_allowance(2.0, math.nextafter(2.0, 0.0)) == 0.0
    assert remaining_allowance(2.0, 2.0) == 0.0
    assert remaining_allowance(2.0, 2.5) == 0.0
    assert remaining_allowance(2.0, 1.75) == pytest.approx(0.25)


@pytest.mark.asyncio
async def test_saturated_weekly_window_blocks_through_query_path(db):
    user = await _user(db)
    key = await _api_key(db, user.id)
    await _window(db, user.id, WINDOW_WEEKLY, started_at=NOW - timedelta(days=1), expires_at=NOW + timedelta(days=6))
    await _use(db, key.id, math.nextafter(FREE.weekly_credits, 0.0), NOW - timedelta(hours=1))

    state = await get_allowance_state(db, user.id, now=NOW)
    assert state.source == "blocked"


async def _payg(db, user: User) -> None:
    user.default_tier = "payg"
    await db.flush()


def test_payg_tier_has_zero_allowance():
    payg = get_tier("payg")
    assert payg.window_5h_credits == 0.0
    assert payg.weekly_credits == 0.0
    assert "payg" not in SUBSCRIPTION_TIERS


@pytest.mark.asyncio
async def test_payg_user_with_prepaid_uses_prepaid(db):
    user = await _user(db)
    await _payg(db, user)
    await _credit(db, user.id, 10.0)
    state = await get_allowance_state(db, user.id, now=NOW)
    assert state.tier == "payg"
    assert state.source == "prepaid"
    assert state.allowed is True


@pytest.mark.asyncio
async def test_payg_user_without_prepaid_blocked(db):
    user = await _user(db)
    await _payg(db, user)
    await _credit(db, user.id, 0.01)
    state = await get_allowance_state(db, user.id, now=NOW)
    assert state.source == "blocked"
    assert state.allowed is False


@pytest.mark.asyncio
async def test_payg_user_with_active_sub_keeps_sub_tier(db):
    user = await _user(db)
    await _payg(db, user)
    await _subscribe(db, user.id, "go")
    state = await get_allowance_state(db, user.id, now=NOW)
    assert state.tier == "go"


@pytest.mark.asyncio
async def test_active_tiers_by_users_resolves_default_tier(db):
    free_user = await _user(db)
    payg_user = await _user(db)
    await _payg(db, payg_user)
    go_user = await _user(db)
    await _subscribe(db, go_user.id, "go")
    tiers = await active_tiers_by_users(db, {free_user.id, payg_user.id, go_user.id})
    assert tiers == {free_user.id: "free", payg_user.id: "payg", go_user.id: "go"}


@pytest.mark.asyncio
async def test_default_tier_rejects_unknown_value(db):
    user = await _user(db)
    user.default_tier = "PAYG"
    with pytest.raises(IntegrityError):
        await db.flush()
