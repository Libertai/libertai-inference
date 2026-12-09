from datetime import datetime, timedelta

from fastapi import Depends

from src.interfaces.usage import (
    PaygUsageResponse,
    PlanUsageResponse,
    SpendCap,
    SpendWindows,
    UsageResponse,
    UsageWindow,
)
from src.models.base import AsyncSessionLocal
from src.models.user import User
from src.routes.usage import router
from src.services.auth import get_user_from_api_key
from src.services.entitlement import (
    current_month_bounds,
    effective_prepaid,
    get_allowance_state,
    spend_since,
    used_percent,
)
from src.subscription_tiers import PAYG_TIER


@router.get("", description="Allowance usage, or balance and spend for credits-only accounts, of the API key's owner")  # type: ignore
async def get_usage(user: User = Depends(get_user_from_api_key)) -> UsageResponse:
    now = datetime.now()
    async with AsyncSessionLocal() as db:
        state = await get_allowance_state(db, user.id, now=now)
        if state.tier == PAYG_TIER:
            first_day, _ = current_month_bounds(now)
            spend = await spend_since(
                db,
                user.id,
                {"last_24h": now - timedelta(hours=24), "last_7d": now - timedelta(days=7), "this_month": first_day},
            )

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
