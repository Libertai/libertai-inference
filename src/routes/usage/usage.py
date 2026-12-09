from datetime import datetime, timedelta

from fastapi import Depends

from src.interfaces.usage import (
    KeyLimit,
    KeyUsage,
    PaygUsageResponse,
    PlanUsageResponse,
    SpendCap,
    SpendWindows,
    UsageResponse,
    UsageWindow,
)
from src.models.api_key import ApiKey as ApiKeyDB
from src.models.base import AsyncSessionLocal
from src.routes.usage import router
from src.services.auth import get_owned_api_key
from src.services.entitlement import (
    current_month_bounds,
    effective_prepaid,
    get_allowance_state,
    key_month_usage,
    spend_since,
    used_percent,
)
from src.subscription_tiers import PAYG_TIER


@router.get("", description="Allowance usage, or balance and spend for credits-only accounts, of the API key's owner")  # type: ignore
async def get_usage(api_key: ApiKeyDB = Depends(get_owned_api_key)) -> UsageResponse:
    now = datetime.now()
    user_id = api_key.user.id
    key_limit: KeyLimit | None = None
    async with AsyncSessionLocal() as db:
        state = await get_allowance_state(db, user_id, now=now)
        if state.tier == PAYG_TIER:
            first_day, _ = current_month_bounds(now)
            spend = await spend_since(
                db,
                user_id,
                {"last_24h": now - timedelta(hours=24), "last_7d": now - timedelta(days=7), "this_month": first_day},
            )
            if api_key.monthly_limit is not None:
                used = await key_month_usage(db, api_key.id, now)
                key_limit = KeyLimit(limit=api_key.monthly_limit, remaining=max(0.0, api_key.monthly_limit - used))

    balance = effective_prepaid(
        state.prepaid_balance, state.monthly_extra_credit_cap, state.extra_credits_used_this_month
    )
    if state.tier == PAYG_TIER:
        cap = state.monthly_extra_credit_cap
        return PaygUsageResponse(
            plan=PAYG_TIER,
            balance=balance,
            spend=SpendWindows(**spend),
            monthly_spend_cap=SpendCap(limit=cap, used=state.extra_credits_used_this_month)
            if cap is not None
            else None,
            key=KeyUsage(monthly_limit=key_limit),
        )
    return PlanUsageResponse(
        plan=state.tier,  # type: ignore[arg-type]
        window_5h=UsageWindow(
            used_percent=used_percent(state.window_5h_used, state.window_5h_limit),
            resets_at=state.window_5h_resets_at,
        ),
        weekly=UsageWindow(
            used_percent=used_percent(state.weekly_used, state.weekly_limit),
            resets_at=state.weekly_resets_at,
        ),
        current_period_end=state.current_period_end,
        extra_usage_credits=balance,
    )
