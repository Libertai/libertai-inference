from datetime import date
from typing import Literal

from fastapi import Depends, HTTPException, Query

from src.interfaces.api_keys import ApiKeyType, InferenceKeyType
from src.interfaces.stats import (
    DashboardStats,
    GlobalActiveUsersStats,
    GlobalApiStats,
    GlobalChatCallsStats,
    GlobalChatTokensStats,
    GlobalCreditsConsumptionStats,
    GlobalCreditsStats,
    GlobalLatestSubscribersStats,
    GlobalSegmentCallsStats,
    GlobalSegmentMessagesStats,
    GlobalSubscribersOverTimeStats,
    GlobalSubscriptionActivityStats,
    GlobalSubscriptionsChurnStats,
    GlobalSubscriptionsRevenueStats,
    GlobalSubscriptionsStats,
    GlobalSummaryStats,
    GlobalTierEconomicsStats,
    GlobalTokensStats,
    GlobalTopupsStats,
    GlobalTopUsageStats,
    GlobalUserBaseActivityStats,
    GlobalUsersStats,
    SubscriptionActivityType,
    SubscriptionStatusFilter,
    UsageStats,
    UsersWindow,
)
from src.models.user import User
from src.routes.stats import router
from src.services.auth import get_current_user, require_staff
from src.services.stats import StatsService
from src.utils.logger import setup_logger

logger = setup_logger(__name__)


@router.get("/dashboard", response_model=DashboardStats)  # type: ignore
async def get_dashboard_stats(user: User = Depends(get_current_user)) -> DashboardStats:
    try:
        return await StatsService.get_dashboard_stats(user.id, user.address or "")
    except Exception as e:
        logger.error(f"Error in dashboard stats route for user {user.id}: {e!s}", exc_info=True)
        raise


@router.get("/usage", response_model=UsageStats)  # type: ignore
async def get_usage_stats(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
    user: User = Depends(get_current_user),
) -> UsageStats:
    try:
        return await StatsService.get_usage_stats(user.id, start_date, end_date)
    except Exception as e:
        logger.error(f"Error in usage stats route for user {user.id}: {e!s}", exc_info=True)
        raise


# --- Chat stats: separate table (chat_requests), no key-type filter, no credits ---
# Registered before the generic /global/{key_type}/... routes below.


@router.get("/global/chat/calls", response_model=GlobalChatCallsStats, dependencies=[Depends(require_staff)])  # type: ignore
async def get_chat_calls_stats(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
) -> GlobalChatCallsStats:
    try:
        return await StatsService.get_global_chat_calls_stats(start_date, end_date)
    except Exception as e:
        logger.error(f"Error in chat calls stats route: {e!s}", exc_info=True)
        raise


@router.get("/global/chat/tokens", response_model=GlobalChatTokensStats, dependencies=[Depends(require_staff)])  # type: ignore
async def get_chat_tokens_stats(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
) -> GlobalChatTokensStats:
    try:
        return await StatsService.get_global_chat_tokens_stats(start_date, end_date)
    except Exception as e:
        logger.error(f"Error in chat tokens stats route: {e!s}", exc_info=True)
        raise


@router.get("/global/chat/users", response_model=GlobalUsersStats, dependencies=[Depends(require_staff)])  # type: ignore
async def get_chat_users_stats(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
    window: UsersWindow = Query(UsersWindow.day, description="Rolling window: day (DAU), week (WAU), month (MAU)"),
) -> GlobalUsersStats:
    try:
        return await StatsService.get_global_chat_users_stats(start_date, end_date, window)
    except Exception as e:
        logger.error(f"Error in chat users stats route: {e!s}", exc_info=True)
        raise


@router.get(  # type: ignore
    "/global/subscriptions/latest",
    response_model=GlobalLatestSubscribersStats,
    dependencies=[Depends(require_staff)],
)
async def get_latest_subscribers(
    limit: int | None = Query(None, ge=1, description="Max rows to return; omit for all matching"),
    status: str | None = Query(
        None, description="Comma-separated subscription statuses; omitted = all except unpaid checkouts"
    ),
) -> GlobalLatestSubscribersStats:
    statuses: list[SubscriptionStatusFilter] | None = None
    if status:
        try:
            statuses = [SubscriptionStatusFilter(s) for s in status.split(",") if s]
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid status filter: {status}")
    try:
        return await StatsService.get_latest_subscribers(limit, statuses)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in latest subscribers route: {e!s}", exc_info=True)
        raise


@router.get(  # type: ignore
    "/global/subscriptions/activity",
    response_model=GlobalSubscriptionActivityStats,
    dependencies=[Depends(require_staff)],
)
async def get_subscription_activity(
    limit: int = Query(20, ge=1, le=200, description="Number of recent activity events to return"),
    types: str | None = Query(None, description="Comma-separated activity types; omitted = all"),
    offset: int = Query(0, ge=0, description="Number of matching events to skip (pagination)"),
) -> GlobalSubscriptionActivityStats:
    activity_types: list[SubscriptionActivityType] | None = None
    if types:
        try:
            activity_types = [SubscriptionActivityType(t) for t in types.split(",") if t]
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid activity type: {types}")
    try:
        return await StatsService.get_subscription_activity(limit, activity_types, offset)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in subscription activity route: {e!s}", exc_info=True)
        raise


@router.get(  # type: ignore
    "/global/subscriptions/revenue",
    response_model=GlobalSubscriptionsRevenueStats,
    dependencies=[Depends(require_staff)],
)
async def get_subscriptions_revenue(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
) -> GlobalSubscriptionsRevenueStats:
    try:
        return await StatsService.get_global_subscriptions_revenue(start_date, end_date)
    except Exception as e:
        logger.error(f"Error in subscriptions revenue route: {e!s}", exc_info=True)
        raise


@router.get(  # type: ignore
    "/global/revenue/topups", response_model=GlobalTopupsStats, dependencies=[Depends(require_staff)]
)
async def get_revenue_topups(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
    limit: int = Query(20, ge=1, le=200, description="Rows per page"),
    offset: int = Query(0, ge=0, description="Rows to skip (pagination)"),
) -> GlobalTopupsStats:
    try:
        return await StatsService.get_global_revenue_topups(start_date, end_date, limit, offset)
    except Exception as e:
        logger.error(f"Error in revenue topups route: {e!s}", exc_info=True)
        raise


@router.get(  # type: ignore
    "/global/subscriptions/churn",
    response_model=GlobalSubscriptionsChurnStats,
    dependencies=[Depends(require_staff)],
)
async def get_subscriptions_churn(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
) -> GlobalSubscriptionsChurnStats:
    try:
        return await StatsService.get_global_subscriptions_churn(start_date, end_date)
    except Exception as e:
        logger.error(f"Error in subscriptions churn route: {e!s}", exc_info=True)
        raise


@router.get(  # type: ignore
    "/global/top-users",
    response_model=GlobalTopUsageStats,
    dependencies=[Depends(require_staff)],
)
async def get_top_usage(
    type: ApiKeyType | None = Query(
        None, description="Usage type to rank: api, cli, chat or liberclaw; omitted = all"
    ),
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
    group_by: Literal["user", "api_key"] = Query(
        "user", description="Group rows by user (default) or api_key (one row per key)"
    ),
    limit: int = Query(10, ge=1, le=50, description="Max rows to return"),
) -> GlobalTopUsageStats:
    try:
        return await StatsService.get_top_usage(type, start_date, end_date, group_by, limit)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in top usage route: {e!s}", exc_info=True)
        raise


@router.get(  # type: ignore
    "/global/users/active",
    response_model=GlobalActiveUsersStats,
    dependencies=[Depends(require_staff)],
)
async def get_active_users(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
    limit: int = Query(20, ge=1, le=100, description="Rows per page"),
    offset: int = Query(0, ge=0, description="Rows to skip (pagination)"),
) -> GlobalActiveUsersStats:
    try:
        return await StatsService.get_active_users(start_date, end_date, limit, offset)
    except Exception as e:
        logger.error(f"Error in active users route: {e!s}", exc_info=True)
        raise


# --- Generic inference stats: one set of routes for api / liberclaw / x402 / cli ---


@router.get("/global/{key_type}/calls", response_model=GlobalApiStats, dependencies=[Depends(require_staff)])  # type: ignore
async def get_inference_calls_stats(
    key_type: InferenceKeyType,
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
) -> GlobalApiStats:
    try:
        return await StatsService._get_inference_api_stats(ApiKeyType(key_type.value), start_date, end_date)
    except Exception as e:
        logger.error(f"Error in {key_type.value} calls stats route: {e!s}", exc_info=True)
        raise


@router.get("/global/{key_type}/tokens", response_model=GlobalTokensStats, dependencies=[Depends(require_staff)])  # type: ignore
async def get_inference_tokens_stats(
    key_type: InferenceKeyType,
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
) -> GlobalTokensStats:
    try:
        return await StatsService._get_inference_tokens_stats(ApiKeyType(key_type.value), start_date, end_date)
    except Exception as e:
        logger.error(f"Error in {key_type.value} tokens stats route: {e!s}", exc_info=True)
        raise


@router.get("/global/{key_type}/credits", response_model=GlobalCreditsStats, dependencies=[Depends(require_staff)])  # type: ignore
async def get_inference_credits_stats(
    key_type: InferenceKeyType,
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
) -> GlobalCreditsStats:
    try:
        return await StatsService._get_inference_credits_stats(ApiKeyType(key_type.value), start_date, end_date)
    except Exception as e:
        logger.error(f"Error in {key_type.value} credits stats route: {e!s}", exc_info=True)
        raise


@router.get("/global/{key_type}/users", response_model=GlobalUsersStats, dependencies=[Depends(require_staff)])  # type: ignore
async def get_inference_users_stats(
    key_type: InferenceKeyType,
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
    window: UsersWindow = Query(UsersWindow.day, description="Rolling window: day (DAU), week (WAU), month (MAU)"),
) -> GlobalUsersStats:
    try:
        return await StatsService._get_inference_users_stats(ApiKeyType(key_type.value), start_date, end_date, window)
    except Exception as e:
        logger.error(f"Error in {key_type.value} users stats route: {e!s}", exc_info=True)
        raise


@router.get("/global/users", response_model=GlobalUsersStats, dependencies=[Depends(require_staff)])  # type: ignore
async def get_aggregate_users_stats(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
    window: UsersWindow = Query(UsersWindow.day, description="Rolling window: day (DAU), week (WAU), month (MAU)"),
) -> GlobalUsersStats:
    try:
        return await StatsService.get_global_users_stats(start_date, end_date, window)
    except Exception as e:
        logger.error(f"Error in aggregate users stats route: {e!s}", exc_info=True)
        raise


@router.get("/global/summary", response_model=GlobalSummaryStats, dependencies=[Depends(require_staff)])  # type: ignore
async def get_global_summary(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
) -> GlobalSummaryStats:
    try:
        return await StatsService.get_global_summary_stats(start_date, end_date)
    except Exception as e:
        logger.error(f"Error in global summary stats route: {e!s}", exc_info=True)
        raise


@router.get(  # type: ignore
    "/global/messages-by-segment", response_model=GlobalSegmentMessagesStats, dependencies=[Depends(require_staff)]
)
async def get_messages_by_segment(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
) -> GlobalSegmentMessagesStats:
    try:
        return await StatsService.get_global_messages_by_segment(start_date, end_date)
    except Exception as e:
        logger.error(f"Error in messages-by-segment stats route: {e!s}", exc_info=True)
        raise


@router.get(  # type: ignore
    "/global/{key_type}/calls-by-segment",
    response_model=GlobalSegmentCallsStats,
    dependencies=[Depends(require_staff)],
)
async def get_calls_by_segment(
    key_type: InferenceKeyType,
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
) -> GlobalSegmentCallsStats:
    try:
        return await StatsService.get_global_calls_by_segment(ApiKeyType(key_type.value), start_date, end_date)
    except Exception as e:
        logger.error(f"Error in {key_type.value} calls-by-segment stats route: {e!s}", exc_info=True)
        raise


@router.get(  # type: ignore
    "/global/credits-consumption",
    response_model=GlobalCreditsConsumptionStats,
    dependencies=[Depends(require_staff)],
)
async def get_credits_consumption(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
) -> GlobalCreditsConsumptionStats:
    try:
        return await StatsService.get_global_credits_consumption(start_date, end_date)
    except Exception as e:
        logger.error(f"Error in credits-consumption stats route: {e!s}", exc_info=True)
        raise


@router.get(  # type: ignore
    "/global/subscriptions", response_model=GlobalSubscriptionsStats, dependencies=[Depends(require_staff)]
)
async def get_subscriptions_stats() -> GlobalSubscriptionsStats:
    try:
        return await StatsService.get_global_subscriptions_stats()
    except Exception as e:
        logger.error(f"Error in subscriptions stats route: {e!s}", exc_info=True)
        raise


@router.get(  # type: ignore
    "/global/user-base-activity", response_model=GlobalUserBaseActivityStats, dependencies=[Depends(require_staff)]
)
async def get_user_base_activity(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
) -> GlobalUserBaseActivityStats:
    try:
        return await StatsService.get_global_user_base_activity(start_date, end_date)
    except Exception as e:
        logger.error(f"Error in user-base-activity stats route: {e!s}", exc_info=True)
        raise


@router.get(  # type: ignore
    "/global/subscribers-over-time",
    response_model=GlobalSubscribersOverTimeStats,
    dependencies=[Depends(require_staff)],
)
async def get_subscribers_over_time(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
) -> GlobalSubscribersOverTimeStats:
    try:
        return await StatsService.get_global_subscribers_over_time(start_date, end_date)
    except Exception as e:
        logger.error(f"Error in subscribers-over-time stats route: {e!s}", exc_info=True)
        raise


@router.get(  # type: ignore
    "/global/subscriptions/tier-economics",
    response_model=GlobalTierEconomicsStats,
    dependencies=[Depends(require_staff)],
)
async def get_tier_economics(
    start_date: date = Query(..., description="Start date in format YYYY-MM-DD"),
    end_date: date = Query(..., description="End date in format YYYY-MM-DD"),
) -> GlobalTierEconomicsStats:
    try:
        return await StatsService.get_global_tier_economics(start_date, end_date)
    except Exception as e:
        logger.error(f"Error in tier-economics stats route: {e!s}", exc_info=True)
        raise
