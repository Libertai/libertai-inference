import uuid
from datetime import date, datetime, timedelta, timezone
from typing import ClassVar

from fastapi import HTTPException, status
from sqlalchemy import Date, Integer, String, and_, case, cast, distinct, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import Label

from src.config import config
from src.interfaces.api_keys import ApiKeyType
from src.interfaces.credits import CreditTransactionProvider, CreditTransactionStatus
from src.interfaces.stats import (
    ActiveUserRow,
    Call,
    ChatCallUsage,
    ChatTokenUsage,
    ChurnWeek,
    CreditsConsumptionDay,
    CreditsUsage,
    DailyActiveUsers,
    DailyTierActiveUsers,
    DailyTokens,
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
    LatestSubscriber,
    ModelApiUsage,
    MrrByTier,
    MrrDay,
    SegmentCallUsage,
    SegmentMessageUsage,
    SubscriberWindowUsage,
    SubscriptionActivityEvent,
    SubscriptionActivityType,
    SubscriptionStatusFilter,
    TierCreditsDay,
    TierEconomicsDay,
    TierPrice,
    TierSubscribers,
    TierSubscribersDay,
    TokenStats,
    TopupDay,
    TopupRow,
    TopUsageRow,
    UsageByEntity,
    UsageStats,
    UsersWindow,
)
from src.models.anon_chat_usage import AnonChatUsage
from src.models.api_key import ApiKey
from src.models.base import AsyncSessionLocal
from src.models.chat_request import ChatRequest
from src.models.credit_transaction import CreditTransaction
from src.models.inference_call import InferenceCall
from src.models.liberclaw_user import LiberclawUser
from src.models.plan_subscription import UNPAID_CHECKOUT_STATUSES, PlanSubscription
from src.models.plan_subscription_event import PlanSubscriptionEvent
from src.models.user import User
from src.services.aleph import aleph_service
from src.services.entitlement import (
    WINDOW_5H,
    WINDOW_WEEKLY,
    active_tiers_by_users,
    used_percent,
    window_usage_by_users,
)
from src.services.payments.credit_subscription import CREDITS_PROVIDER
from src.subscription_tiers import DEFAULT_TIER, PAID_TIERS, PRODUCT_LIBERTAI, TierConfig, get_tier
from src.utils.logger import setup_logger

logger = setup_logger(__name__)


def _tier_price(tier: str, product: str = PRODUCT_LIBERTAI) -> float:
    """Price for a tier; unknown/legacy tier strings are skipped (0) instead of 500ing the endpoint."""
    try:
        return get_tier(tier, product=product).price_cents / 100
    except ValueError:
        logger.warning(f"Unknown subscription tier in MRR computation: {tier}")
        return 0.0


def _tier_or_free(tier: str) -> TierConfig:
    """Tier config for an allowance lookup; a legacy tier string falls back to free rather
    than 500ing the endpoint."""
    try:
        return get_tier(tier, product=PRODUCT_LIBERTAI)
    except ValueError:
        logger.warning(f"Unknown subscription tier in window usage: {tier}")
        return get_tier(DEFAULT_TIER, product=PRODUCT_LIBERTAI)


def _window_usage(used: float, limit: float) -> SubscriberWindowUsage:
    return SubscriberWindowUsage(used=round(used, 6), limit=limit, percent=used_percent(used, limit))


def _user_label(user: User) -> str:
    """Display label for a subscriber: ``display_name (contact)`` when a name is set, else the
    bare contact. ``contact`` resolves email > wallet address > user id."""
    contact = user.email or user.address or str(user.id)
    return f"{user.display_name} ({contact})" if user.display_name else contact


def _row_user_label(
    email: str | None, address: str | None = None, display_name: str | None = None, fallback: str = "unknown"
) -> str:
    """Display label for a stats row: same contact chain as ``_user_label``
    (email > wallet address > fallback) built from raw query columns."""
    contact = email or address or fallback
    return f"{display_name} ({contact})" if display_name else contact


def _liberclaw_key_live():
    """Predicate on ``ApiKey``: false only for a key whose liberclaw identity is suspended.

    A subquery rather than a join, so it composes with statements that already join
    ``LiberclawUser``.
    """
    return or_(
        ApiKey.liberclaw_user_id.is_(None),
        ApiKey.liberclaw_user_id.not_in(select(LiberclawUser.id).where(LiberclawUser.suspended_at.isnot(None))),
    )


def _live_keys(stmt):
    """Restrict a statement already joined to ``ApiKey`` to keys owned by a live account.

    A suspended account is not part of the user base, so its calls, messages, tokens and
    credits are excluded from every global statistic. The join is an OUTER join and the
    predicate admits ``user_id IS NULL`` because that column is nullable: liberclaw keys hang
    off ``liberclaw_user_id`` and legacy keys off nothing. An inner join, or a bare
    ``suspended_at IS NULL``, silently drops both from the totals. Liberclaw identities are
    filtered on their own ``liberclaw_users.suspended_at``.
    """
    return stmt.outerjoin(User, ApiKey.user_id == User.id).where(
        or_(ApiKey.user_id.is_(None), User.suspended_at.is_(None)), _liberclaw_key_live()
    )


# Usage surfaces merged by the "all" top-usage view. x402 is anonymous and pool is internal,
# so neither has ranked consumers.
_TOP_USAGE_ALL_TYPES = (ApiKeyType.api, ApiKeyType.cli, ApiKeyType.chat, ApiKeyType.liberclaw)


class StatsService:
    @staticmethod
    async def get_dashboard_stats(user_id: uuid.UUID, address: str) -> DashboardStats:
        """Usage summary for the keys owned by ``user_id``.

        ``address`` is echoed back on the response for the console and plays no part in the
        query: keys are keyed by user id, so email and OAuth accounts count too.
        """
        try:
            async with AsyncSessionLocal() as db:
                now = datetime.now()

                api_key_ids = (await db.execute(select(ApiKey.id).where(ApiKey.user_id == user_id))).scalars().all()
                if not api_key_ids:
                    return DashboardStats(
                        address=address,
                        monthly_usage={},
                        current_month=TokenStats(
                            inference_calls=0, total_tokens=0, input_tokens=0, output_tokens=0, credits_used=0.0
                        ),
                    )

                # 6 months ago boundary
                six_months_ago = datetime(now.year, now.month, 1) - timedelta(days=150)
                six_months_start = datetime(six_months_ago.year, six_months_ago.month, 1)

                # Single query: monthly credits + current month full stats
                monthly_rows = (
                    await db.execute(
                        select(
                            cast(func.extract("year", InferenceCall.used_at), Integer).label("yr"),
                            cast(func.extract("month", InferenceCall.used_at), Integer).label("mo"),
                            func.sum(InferenceCall.credits_used).label("credits"),
                            func.count(InferenceCall.id).label("calls"),
                            func.sum(InferenceCall.input_tokens).label("input_tokens"),
                            func.sum(InferenceCall.output_tokens).label("output_tokens"),
                        )
                        .where(
                            InferenceCall.api_key_id.in_(api_key_ids),
                            InferenceCall.used_at >= six_months_start,
                        )
                        .group_by("yr", "mo")
                        .order_by("yr", "mo")
                    )
                ).all()

                monthly_usage = {}
                current_calls = 0
                current_credits = 0.0
                current_input = 0
                current_output = 0

                for row in monthly_rows:
                    mo = row.mo
                    yr = row.yr
                    monthly_usage[f"{yr}-{mo:02d}"] = float(row.credits or 0)
                    if mo == now.month and yr == now.year:
                        current_calls = row.calls or 0
                        current_credits = float(row.credits or 0)
                        current_input = row.input_tokens or 0
                        current_output = row.output_tokens or 0

                return DashboardStats(
                    address=address,
                    monthly_usage=monthly_usage,
                    current_month=TokenStats(
                        inference_calls=current_calls,
                        input_tokens=current_input,
                        output_tokens=current_output,
                        total_tokens=current_input + current_output,
                        credits_used=current_credits,
                    ),
                )

        except Exception as e:
            logger.error(f"Error retrieving dashboard stats for {user_id}: {e!s}", exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Error retrieving dashboard statistics: {e!s}",
            )

    @staticmethod
    async def get_usage_stats(user_id: uuid.UUID, start_date: date, end_date: date) -> UsageStats:
        try:
            async with AsyncSessionLocal() as db:
                start_datetime = datetime.combine(start_date, datetime.min.time())
                end_datetime = datetime.combine(end_date, datetime.max.time())

                api_keys = (await db.execute(select(ApiKey.id, ApiKey.name).where(ApiKey.user_id == user_id))).all()
                if not api_keys:
                    return UsageStats(
                        inference_calls=0,
                        input_tokens=0,
                        output_tokens=0,
                        total_tokens=0,
                        cost=0.0,
                        daily_usage={},
                        usage_by_model=[],
                        usage_by_api_key=[],
                    )

                api_key_ids = [k.id for k in api_keys]
                api_key_lookup = {str(k.id): k.name for k in api_keys}

                base_filter = [
                    InferenceCall.api_key_id.in_(api_key_ids),
                    InferenceCall.used_at >= start_datetime,
                    InferenceCall.used_at <= end_datetime,
                ]

                # Daily usage — also derive totals from this
                daily_stats = (
                    await db.execute(
                        select(
                            cast(InferenceCall.used_at, Date).label("date"),
                            func.sum(InferenceCall.input_tokens).label("input_tokens"),
                            func.sum(InferenceCall.output_tokens).label("output_tokens"),
                            func.sum(InferenceCall.cached_tokens).label("cached_tokens"),
                        )
                        .where(*base_filter)
                        .group_by(cast(InferenceCall.used_at, Date))
                    )
                ).all()

                daily_data = {}
                total_input = 0
                total_output = 0
                for row in daily_stats:
                    inp = row.input_tokens or 0
                    out = row.output_tokens or 0
                    cached = row.cached_tokens or 0
                    total_input += inp
                    total_output += out
                    daily_data[row.date.strftime("%Y-%m-%d")] = {
                        "input_tokens": inp,
                        "output_tokens": out,
                        "cached_tokens": cached,
                    }

                empty_day = {"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0}
                daily_usage = {}
                current_date = start_date
                while current_date <= end_date:
                    day_str = current_date.strftime("%Y-%m-%d")
                    d = daily_data.get(day_str, empty_day)
                    daily_usage[day_str] = DailyTokens(
                        input_tokens=d["input_tokens"],
                        output_tokens=d["output_tokens"],
                        cached_tokens=d["cached_tokens"],
                    )
                    current_date += timedelta(days=1)

                # By model — also derive total calls + cost
                model_stats = (
                    await db.execute(
                        select(
                            InferenceCall.model_name.label("name"),
                            func.count(InferenceCall.id).label("calls"),
                            func.sum(InferenceCall.input_tokens + InferenceCall.output_tokens).label("total_tokens"),
                            func.sum(InferenceCall.credits_used).label("cost"),
                        )
                        .where(*base_filter)
                        .group_by(InferenceCall.model_name)
                    )
                ).all()

                total_calls = 0
                total_cost = 0.0
                usage_by_model = []
                for m in model_stats:
                    total_calls += m.calls or 0
                    total_cost += float(m.cost or 0)
                    usage_by_model.append(
                        UsageByEntity(
                            name=m.name,
                            calls=m.calls or 0,
                            total_tokens=m.total_tokens or 0,
                            cost=float(m.cost or 0),
                        )
                    )

                # By API key
                api_key_stats = (
                    await db.execute(
                        select(
                            InferenceCall.api_key_id.label("key_id"),
                            func.count(InferenceCall.id).label("calls"),
                            func.sum(InferenceCall.input_tokens + InferenceCall.output_tokens).label("total_tokens"),
                            func.sum(InferenceCall.credits_used).label("cost"),
                        )
                        .where(*base_filter)
                        .group_by(InferenceCall.api_key_id)
                    )
                ).all()

                usage_by_api_key = [
                    UsageByEntity(
                        name=api_key_lookup.get(str(k.key_id), "Unknown"),
                        calls=k.calls or 0,
                        total_tokens=k.total_tokens or 0,
                        cost=float(k.cost or 0),
                    )
                    for k in api_key_stats
                ]

                return UsageStats(
                    inference_calls=total_calls,
                    input_tokens=total_input,
                    output_tokens=total_output,
                    total_tokens=total_input + total_output,
                    cost=total_cost,
                    daily_usage=daily_usage,
                    usage_by_model=usage_by_model,
                    usage_by_api_key=usage_by_api_key,
                )

        except Exception as e:
            logger.error(f"Error retrieving usage stats for {user_id}: {e!s}", exc_info=True)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Error retrieving usage statistics: {e!s}",
            )

    @staticmethod
    async def _get_inference_credits_stats(
        key_type: ApiKeyType, start_date: date, end_date: date
    ) -> GlobalCreditsStats:
        async with AsyncSessionLocal() as db:
            start_datetime = datetime.combine(start_date, datetime.min.time())
            end_datetime = datetime.combine(end_date, datetime.max.time())

            model_stats = (
                await db.execute(
                    _live_keys(
                        select(
                            cast(InferenceCall.used_at, Date).label("date"),
                            InferenceCall.model_name.label("model_name"),
                            func.sum(InferenceCall.credits_used).label("credits"),
                        ).join(ApiKey, InferenceCall.api_key_id == ApiKey.id)
                    )
                    .where(
                        ApiKey.type == key_type,
                        InferenceCall.used_at >= start_datetime,
                        InferenceCall.used_at <= end_datetime,
                    )
                    .group_by(cast(InferenceCall.used_at, Date), InferenceCall.model_name)
                    .order_by(cast(InferenceCall.used_at, Date))
                )
            ).all()

            total = 0.0
            credits_usage = []
            for stat in model_stats:
                c = float(stat.credits or 0)
                total += c
                credits_usage.append(
                    CreditsUsage(
                        credits_used=c,
                        used_at=stat.date.strftime("%Y-%m-%d"),
                        model_name=stat.model_name,
                    )
                )

            return GlobalCreditsStats(total_credits_used=total, credits_usage=credits_usage)

    @staticmethod
    async def _get_inference_api_stats(key_type: ApiKeyType, start_date: date, end_date: date) -> GlobalApiStats:
        async with AsyncSessionLocal() as db:
            start_datetime = datetime.combine(start_date, datetime.min.time())
            end_datetime = datetime.combine(end_date, datetime.max.time())

            model_stats = (
                await db.execute(
                    _live_keys(
                        select(
                            cast(InferenceCall.used_at, Date).label("date"),
                            InferenceCall.model_name.label("name"),
                            func.count(InferenceCall.id).label("count"),
                        ).join(ApiKey, InferenceCall.api_key_id == ApiKey.id)
                    )
                    .where(
                        ApiKey.type == key_type,
                        InferenceCall.used_at >= start_datetime,
                        InferenceCall.used_at <= end_datetime,
                    )
                    .group_by(cast(InferenceCall.used_at, Date), InferenceCall.model_name)
                    .order_by(cast(InferenceCall.used_at, Date))
                )
            ).all()

            total = 0
            api_usage = []
            for stat in model_stats:
                count: int = stat[2]  # func.count result
                total += count
                api_usage.append(
                    ModelApiUsage(
                        model_name=stat[1],
                        used_at=stat[0].strftime("%Y-%m-%d"),
                        call_count=count,
                    )
                )

            return GlobalApiStats(total_calls=total, api_usage=api_usage)

    @staticmethod
    async def _get_inference_tokens_stats(key_type: ApiKeyType, start_date: date, end_date: date) -> GlobalTokensStats:
        async with AsyncSessionLocal() as db:
            start_datetime = datetime.combine(start_date, datetime.min.time())
            end_datetime = datetime.combine(end_date, datetime.max.time())

            inference_stats = (
                await db.execute(
                    _live_keys(
                        select(
                            cast(InferenceCall.used_at, Date).label("date"),
                            InferenceCall.model_name.label("model_name"),
                            func.sum(InferenceCall.input_tokens).label("input_tokens"),
                            func.sum(InferenceCall.output_tokens).label("output_tokens"),
                            func.sum(InferenceCall.cached_tokens).label("cached_tokens"),
                        ).join(ApiKey, InferenceCall.api_key_id == ApiKey.id)
                    )
                    .where(
                        ApiKey.type == key_type,
                        InferenceCall.used_at >= start_datetime,
                        InferenceCall.used_at <= end_datetime,
                    )
                    .group_by(cast(InferenceCall.used_at, Date), InferenceCall.model_name)
                    .order_by(cast(InferenceCall.used_at, Date))
                )
            ).all()

            total_input = 0
            total_output = 0
            total_cached = 0
            calls = []
            for stat in inference_stats:
                inp = stat.input_tokens or 0
                out = stat.output_tokens or 0
                cached = stat.cached_tokens or 0
                total_input += inp
                total_output += out
                total_cached += cached
                calls.append(
                    Call(
                        date=stat.date.strftime("%Y-%m-%d"),
                        nb_input_tokens=inp,
                        nb_output_tokens=out,
                        nb_cached_tokens=cached,
                        model_name=stat.model_name,
                    )
                )

            return GlobalTokensStats(
                total_input_tokens=total_input,
                total_output_tokens=total_output,
                total_cached_tokens=total_cached,
                calls=calls,
            )

    @staticmethod
    def _rolling_users_stats(
        rows: list[tuple[date, str]],
        start_date: date,
        end_date: date,
        window_days: int,
        segment_by_ident: dict[str, str] | None = None,
    ) -> GlobalUsersStats:
        """Rolling distinct-user counts from (day, identity) activity rows.

        For each day in [start_date, end_date], counts identities active in the trailing
        ``window_days`` days (inclusive). ``rows`` may (and for window > 1 must) include
        activity from before start_date. Days with a 0 count are omitted (sparse, matching
        the plain-DAU output). total_unique_users only counts activity inside the range.

        ``segment_by_ident`` maps identity -> subscription segment; when given, per-day
        per-segment counts are emitted too (identities absent from the map count as
        "free"). Segments partition identities, so per-segment counts sum to the
        combined count for every window.
        """
        by_day: dict[date, set[str]] = {}
        for day, ident in rows:
            by_day.setdefault(day, set()).add(ident)

        overall_in_range: set[str] = set()
        for day, idents in by_day.items():
            if start_date <= day <= end_date:
                overall_in_range |= idents

        daily: list[DailyActiveUsers] = []
        by_tier: list[DailyTierActiveUsers] = []
        current = start_date
        while current <= end_date:
            window_start = current - timedelta(days=window_days - 1)
            active: set[str] = set()
            for day, idents in by_day.items():
                if window_start <= day <= current:
                    active |= idents
            if active:
                day_str = current.strftime("%Y-%m-%d")
                daily.append(DailyActiveUsers(date=day_str, active_users=len(active)))
                if segment_by_ident is not None:
                    seg_counts: dict[str, int] = {}
                    for ident in active:
                        seg = segment_by_ident.get(ident, "free")
                        seg_counts[seg] = seg_counts.get(seg, 0) + 1
                    for seg in sorted(seg_counts):
                        by_tier.append(DailyTierActiveUsers(date=day_str, tier=seg, active_users=seg_counts[seg]))
            current += timedelta(days=1)

        return GlobalUsersStats(
            total_unique_users=len(overall_in_range),
            daily_active_users=daily,
            daily_active_users_by_tier=by_tier,
        )

    @staticmethod
    async def _get_inference_users_stats(
        key_type: ApiKeyType, start_date: date, end_date: date, window: UsersWindow = UsersWindow.day
    ) -> GlobalUsersStats:
        """Daily active users + range-wide unique users for an inference key type.

        Identity is the owning user: ``api_keys.user_id`` for api/cli, ``api_keys.liberclaw_user_id``
        for liberclaw. NULL identities (legacy keys) are excluded. x402 has no identity at all, so
        it returns empty rather than relying on its NULL ``user_id`` to coincidentally count nothing.
        For api/cli, each identity also carries the owner's current subscription segment (active
        tier, else "free"), powering ``daily_active_users_by_tier``; liberclaw identities can't hold
        subscriptions so their by-tier list stays empty.
        """
        if key_type == ApiKeyType.x402:
            return GlobalUsersStats(total_unique_users=0, daily_active_users=[])

        async with AsyncSessionLocal() as db:
            fetch_start = start_date - timedelta(days=window.days - 1)
            start_datetime = datetime.combine(fetch_start, datetime.min.time())
            end_datetime = datetime.combine(end_date, datetime.max.time())

            identity = ApiKey.liberclaw_user_id if key_type == ApiKeyType.liberclaw else ApiKey.user_id
            if key_type in (ApiKeyType.api, ApiKeyType.cli):
                segment = case(
                    (PlanSubscription.tier.isnot(None), PlanSubscription.tier),
                    else_=literal("free"),
                ).label("segment")
                raw = (
                    await db.execute(
                        _live_keys(
                            select(
                                cast(InferenceCall.used_at, Date).label("date"),
                                identity.label("ident"),
                                segment,
                            )
                            .select_from(InferenceCall)
                            .join(ApiKey, InferenceCall.api_key_id == ApiKey.id)
                            # At most one active subscription per user (unique constraint), so
                            # this left join adds at most one paid-tier row per call.
                            .outerjoin(
                                PlanSubscription,
                                and_(
                                    PlanSubscription.user_id == ApiKey.user_id,
                                    PlanSubscription.status == "active",
                                ),
                            )
                        )
                        .where(
                            ApiKey.type == key_type,
                            identity.isnot(None),
                            InferenceCall.used_at >= start_datetime,
                            InferenceCall.used_at <= end_datetime,
                        )
                        .distinct()
                    )
                ).all()
                rows = [(r.date, str(r.ident)) for r in raw]
                segment_by_ident = {str(r.ident): r.segment for r in raw}
                return StatsService._rolling_users_stats(rows, start_date, end_date, window.days, segment_by_ident)

            raw = (
                await db.execute(
                    _live_keys(
                        select(
                            cast(InferenceCall.used_at, Date).label("date"),
                            identity.label("ident"),
                        )
                        .select_from(InferenceCall)
                        .join(ApiKey, InferenceCall.api_key_id == ApiKey.id)
                    )
                    .where(
                        ApiKey.type == key_type,
                        identity.isnot(None),
                        InferenceCall.used_at >= start_datetime,
                        InferenceCall.used_at <= end_datetime,
                    )
                    .distinct()
                )
            ).all()
            rows = [(r.date, str(r.ident)) for r in raw]
            return StatsService._rolling_users_stats(rows, start_date, end_date, window.days)

    @staticmethod
    async def get_global_chat_users_stats(
        start_date: date, end_date: date, window: UsersWindow = UsersWindow.day
    ) -> GlobalUsersStats:
        """Daily active users + range-wide unique users for chat (separate chat_requests table).

        Identities carry the owner's current subscription segment (active tier, else "free")
        for ``daily_active_users_by_tier``.
        """
        try:
            async with AsyncSessionLocal() as db:
                fetch_start = start_date - timedelta(days=window.days - 1)
                start_datetime = datetime.combine(fetch_start, datetime.min.time())
                end_datetime = datetime.combine(end_date, datetime.max.time())

                segment = case(
                    (PlanSubscription.tier.isnot(None), PlanSubscription.tier),
                    else_=literal("free"),
                ).label("segment")

                raw = (
                    await db.execute(
                        _live_keys(
                            select(
                                cast(ChatRequest.created_at, Date).label("date"),
                                ApiKey.user_id.label("ident"),
                                segment,
                            )
                            .select_from(ChatRequest)
                            .join(ApiKey, ChatRequest.api_key_id == ApiKey.id)
                            .outerjoin(
                                PlanSubscription,
                                and_(
                                    PlanSubscription.user_id == ApiKey.user_id,
                                    PlanSubscription.status == "active",
                                ),
                            )
                        )
                        .where(
                            ApiKey.user_id.isnot(None),
                            ChatRequest.created_at >= start_datetime,
                            ChatRequest.created_at <= end_datetime,
                        )
                        .distinct()
                    )
                ).all()
                rows = [(r.date, str(r.ident)) for r in raw]
                segment_by_ident = {str(r.ident): r.segment for r in raw}
                return StatsService._rolling_users_stats(rows, start_date, end_date, window.days, segment_by_ident)
        except Exception as e:
            logger.error(f"Error retrieving chat users stats: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def get_global_users_stats(
        start_date: date, end_date: date, window: UsersWindow = UsersWindow.day
    ) -> GlobalUsersStats:
        """Aggregate distinct users across api / cli / chat / liberclaw, deduplicated.

        api/cli/chat share ``users.id`` (namespaced ``u:``); liberclaw lives in its own
        identity space (``liberclaw_users.id``, namespaced ``l:``). A user active across
        several of api/cli/chat is therefore counted once. x402 keys have no identity and
        are excluded. Aggregation runs in Python over distinct (day, identity) rows — fine
        at DAU scale; revisit if the active-user volume grows large.

        Each identity also gets a subscription segment (current active tier, else "free";
        liberclaw identities are their own "liberclaw" segment) powering daily_active_users_by_tier.
        """
        try:
            async with AsyncSessionLocal() as db:
                fetch_start = start_date - timedelta(days=window.days - 1)
                start_datetime = datetime.combine(fetch_start, datetime.min.time())
                end_datetime = datetime.combine(end_date, datetime.max.time())

                segment = case(
                    (PlanSubscription.tier.isnot(None), PlanSubscription.tier),
                    else_=literal("free"),
                ).label("segment")

                inference_rows = (
                    await db.execute(
                        _live_keys(
                            select(
                                cast(InferenceCall.used_at, Date).label("date"),
                                ApiKey.type.label("type"),
                                ApiKey.user_id.label("user_id"),
                                ApiKey.liberclaw_user_id.label("liberclaw_user_id"),
                                segment,
                            )
                            .select_from(InferenceCall)
                            .join(ApiKey, InferenceCall.api_key_id == ApiKey.id)
                            # At most one active subscription per user (unique constraint), so
                            # this left join adds at most one paid-tier row per call.
                            .outerjoin(
                                PlanSubscription,
                                and_(
                                    PlanSubscription.user_id == ApiKey.user_id,
                                    PlanSubscription.status == "active",
                                ),
                            )
                        )
                        .where(
                            ApiKey.type.in_([ApiKeyType.api, ApiKeyType.cli, ApiKeyType.liberclaw]),
                            InferenceCall.used_at >= start_datetime,
                            InferenceCall.used_at <= end_datetime,
                        )
                        .distinct()
                    )
                ).all()

                chat_rows = (
                    await db.execute(
                        _live_keys(
                            select(
                                cast(ChatRequest.created_at, Date).label("date"),
                                ApiKey.user_id.label("user_id"),
                                segment,
                            )
                            .select_from(ChatRequest)
                            .join(ApiKey, ChatRequest.api_key_id == ApiKey.id)
                            .outerjoin(
                                PlanSubscription,
                                and_(
                                    PlanSubscription.user_id == ApiKey.user_id,
                                    PlanSubscription.status == "active",
                                ),
                            )
                        )
                        .where(
                            ApiKey.user_id.isnot(None),
                            ChatRequest.created_at >= start_datetime,
                            ChatRequest.created_at <= end_datetime,
                        )
                        .distinct()
                    )
                ).all()

                rows: list[tuple[date, str]] = []
                # Liberclaw identities can't hold a subscription; they get their own segment
                # rather than polluting "free".
                segment_by_ident: dict[str, str] = {}
                for r in inference_rows:
                    if r.type == ApiKeyType.liberclaw:
                        if r.liberclaw_user_id:
                            ident = f"l:{r.liberclaw_user_id}"
                            rows.append((r.date, ident))
                            segment_by_ident[ident] = "liberclaw"
                    elif r.user_id:
                        ident = f"u:{r.user_id}"
                        rows.append((r.date, ident))
                        segment_by_ident[ident] = r.segment
                for cr in chat_rows:
                    if cr.user_id:
                        ident = f"u:{cr.user_id}"
                        rows.append((cr.date, ident))
                        segment_by_ident[ident] = cr.segment
                return StatsService._rolling_users_stats(rows, start_date, end_date, window.days, segment_by_ident)
        except Exception as e:
            logger.error(f"Error retrieving aggregate users stats: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def get_global_chat_calls_stats(start_date: date, end_date: date) -> GlobalChatCallsStats:
        try:
            async with AsyncSessionLocal() as db:
                start_datetime = datetime.combine(start_date, datetime.min.time())
                end_datetime = datetime.combine(end_date, datetime.max.time())

                chat_stats = (
                    await db.execute(
                        _live_keys(
                            select(
                                cast(ChatRequest.created_at, Date).label("date"),
                                ChatRequest.model_name.label("name"),
                                func.count(ChatRequest.id).label("count"),
                            )
                            .select_from(ChatRequest)
                            .join(ApiKey, ChatRequest.api_key_id == ApiKey.id)
                        )
                        .where(ChatRequest.created_at >= start_datetime, ChatRequest.created_at <= end_datetime)
                        .group_by(cast(ChatRequest.created_at, Date), ChatRequest.model_name)
                        .order_by(cast(ChatRequest.created_at, Date))
                    )
                ).all()

                total = 0
                chat_usage = []
                for stat in chat_stats:
                    count: int = stat[2]  # func.count result
                    total += count
                    chat_usage.append(
                        ChatCallUsage(
                            model_name=stat[1],
                            used_at=stat[0].strftime("%Y-%m-%d"),
                            call_count=count,
                        )
                    )

                return GlobalChatCallsStats(total_calls=total, chat_usage=chat_usage)
        except Exception as e:
            logger.error(f"Error retrieving chat calls stats: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def get_global_chat_tokens_stats(start_date: date, end_date: date) -> GlobalChatTokensStats:
        try:
            async with AsyncSessionLocal() as db:
                start_datetime = datetime.combine(start_date, datetime.min.time())
                end_datetime = datetime.combine(end_date, datetime.max.time())

                chat_stats = (
                    await db.execute(
                        _live_keys(
                            select(
                                cast(ChatRequest.created_at, Date).label("date"),
                                ChatRequest.model_name.label("model_name"),
                                func.sum(ChatRequest.input_tokens).label("input_tokens"),
                                func.sum(ChatRequest.output_tokens).label("output_tokens"),
                                func.sum(ChatRequest.cached_tokens).label("cached_tokens"),
                            )
                            .select_from(ChatRequest)
                            .join(ApiKey, ChatRequest.api_key_id == ApiKey.id)
                        )
                        .where(ChatRequest.created_at >= start_datetime, ChatRequest.created_at <= end_datetime)
                        .group_by(cast(ChatRequest.created_at, Date), ChatRequest.model_name)
                        .order_by(cast(ChatRequest.created_at, Date))
                    )
                ).all()

                total_input = 0
                total_output = 0
                total_cached = 0
                token_usage = []
                for stat in chat_stats:
                    inp = stat.input_tokens or 0
                    out = stat.output_tokens or 0
                    cached = stat.cached_tokens or 0
                    total_input += inp
                    total_output += out
                    total_cached += cached
                    token_usage.append(
                        ChatTokenUsage(
                            date=stat.date.strftime("%Y-%m-%d"),
                            nb_input_tokens=inp,
                            nb_output_tokens=out,
                            nb_cached_tokens=cached,
                            model_name=stat.model_name,
                        )
                    )

                return GlobalChatTokensStats(
                    total_input_tokens=total_input,
                    total_output_tokens=total_output,
                    total_cached_tokens=total_cached,
                    token_usage=token_usage,
                )
        except Exception as e:
            logger.error(f"Error retrieving chat token stats: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def get_global_summary_stats(start_date: date, end_date: date) -> GlobalSummaryStats:
        try:
            async with AsyncSessionLocal() as db:
                start_datetime = datetime.combine(start_date, datetime.min.time())
                end_datetime = datetime.combine(end_date, datetime.max.time())

                inference = (
                    await db.execute(
                        _live_keys(
                            select(
                                func.count(InferenceCall.id).label("cnt"),
                                func.coalesce(func.sum(InferenceCall.input_tokens), 0).label("inp"),
                                func.coalesce(func.sum(InferenceCall.output_tokens), 0).label("out"),
                            )
                            .select_from(InferenceCall)
                            .join(ApiKey, InferenceCall.api_key_id == ApiKey.id)
                        ).where(InferenceCall.used_at >= start_datetime, InferenceCall.used_at <= end_datetime)
                    )
                ).first()

                chat = (
                    await db.execute(
                        _live_keys(
                            select(
                                func.count(ChatRequest.id).label("cnt"),
                                func.coalesce(func.sum(ChatRequest.input_tokens), 0).label("inp"),
                                func.coalesce(func.sum(ChatRequest.output_tokens), 0).label("out"),
                            )
                            .select_from(ChatRequest)
                            .join(ApiKey, ChatRequest.api_key_id == ApiKey.id)
                        ).where(ChatRequest.created_at >= start_datetime, ChatRequest.created_at <= end_datetime)
                    )
                ).first()

                i_cnt, i_inp, i_out = (inference[0], inference[1], inference[2]) if inference else (0, 0, 0)
                c_cnt, c_inp, c_out = (chat[0], chat[1], chat[2]) if chat else (0, 0, 0)

                return GlobalSummaryStats(
                    total_requests=i_cnt + c_cnt,
                    total_input_tokens=i_inp + c_inp,
                    total_output_tokens=i_out + c_out,
                )
        except Exception as e:
            logger.error(f"Error retrieving global summary stats: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def get_global_messages_by_segment(start_date: date, end_date: date) -> GlobalSegmentMessagesStats:
        """Chat messages per subscription segment over time, from chat_requests (full history).

        Segment per message: the shared anonymous key -> "anonymous"; a user with an active paid
        subscription -> that tier (go/plus/max); otherwise "free". Tier history per message isn't
        stored, so messages are attributed to the sender's CURRENT tier.
        """
        try:
            async with AsyncSessionLocal() as db:
                start_datetime = datetime.combine(start_date, datetime.min.time())
                end_datetime = datetime.combine(end_date, datetime.max.time())

                segment = case(
                    (ApiKey.key == config.LIBERTAI_CHAT_API_KEY, literal("anonymous")),
                    (PlanSubscription.tier.isnot(None), PlanSubscription.tier),
                    else_=literal("free"),
                ).label("segment")

                rows = (
                    await db.execute(
                        _live_keys(
                            select(
                                cast(ChatRequest.created_at, Date).label("date"),
                                segment,
                                func.count(ChatRequest.id).label("cnt"),
                            )
                            .select_from(ChatRequest)
                            .join(ApiKey, ChatRequest.api_key_id == ApiKey.id)
                            # At most one active subscription per user (unique constraint), so
                            # this left join adds at most one paid-tier row per message.
                            .outerjoin(
                                PlanSubscription,
                                and_(
                                    PlanSubscription.user_id == ApiKey.user_id,
                                    PlanSubscription.status == "active",
                                ),
                            )
                        )
                        .where(ChatRequest.created_at >= start_datetime, ChatRequest.created_at <= end_datetime)
                        .group_by(cast(ChatRequest.created_at, Date), segment)
                        .order_by(cast(ChatRequest.created_at, Date))
                    )
                ).all()

                total = 0
                messages = []
                for r in rows:
                    count = int(r.cnt or 0)
                    total += count
                    messages.append(
                        SegmentMessageUsage(date=r.date.strftime("%Y-%m-%d"), segment=r.segment, message_count=count)
                    )
                return GlobalSegmentMessagesStats(total_messages=total, messages=messages)
        except Exception as e:
            logger.error(f"Error retrieving messages-by-segment stats: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def get_global_calls_by_segment(
        key_type: ApiKeyType, start_date: date, end_date: date
    ) -> GlobalSegmentCallsStats:
        """Inference calls per subscription segment over time, from inference_calls.

        Segment: a caller with an active paid subscription -> that tier (go/plus/max); otherwise
        "free". No anonymous bucket (api/cli keys are per-user). Only api/cli are meaningfully
        segmentable — liberclaw uses liberclaw_user_id (not user_id) and x402 has no identity, so
        both would bucket everything as "free"; return empty for anything but api/cli.
        """
        if key_type not in (ApiKeyType.api, ApiKeyType.cli):
            return GlobalSegmentCallsStats(total_calls=0, calls=[])
        try:
            async with AsyncSessionLocal() as db:
                start_datetime = datetime.combine(start_date, datetime.min.time())
                end_datetime = datetime.combine(end_date, datetime.max.time())

                segment = case(
                    (PlanSubscription.tier.isnot(None), PlanSubscription.tier),
                    else_=literal("free"),
                ).label("segment")

                rows = (
                    await db.execute(
                        _live_keys(
                            select(
                                cast(InferenceCall.used_at, Date).label("date"),
                                segment,
                                func.count(InferenceCall.id).label("cnt"),
                            )
                            .select_from(InferenceCall)
                            .join(ApiKey, InferenceCall.api_key_id == ApiKey.id)
                            # At most one active subscription per user (unique constraint), so
                            # this left join adds at most one paid-tier row per call.
                            .outerjoin(
                                PlanSubscription,
                                and_(
                                    PlanSubscription.user_id == ApiKey.user_id,
                                    PlanSubscription.status == "active",
                                ),
                            )
                        )
                        .where(
                            ApiKey.type == key_type,
                            InferenceCall.used_at >= start_datetime,
                            InferenceCall.used_at <= end_datetime,
                        )
                        .group_by(cast(InferenceCall.used_at, Date), segment)
                        .order_by(cast(InferenceCall.used_at, Date))
                    )
                ).all()

                total = 0
                calls = []
                for r in rows:
                    count = int(r.cnt or 0)
                    total += count
                    calls.append(
                        SegmentCallUsage(date=r.date.strftime("%Y-%m-%d"), segment=r.segment, call_count=count)
                    )
                return GlobalSegmentCallsStats(total_calls=total, calls=calls)
        except Exception as e:
            logger.error(f"Error retrieving calls-by-segment stats: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def get_global_credits_consumption(start_date: date, end_date: date) -> GlobalCreditsConsumptionStats:
        """Credits consumed per day across api/cli/chat keys, split into the tier-covered portion
        (entitlement window) and the prepaid overflow (credits_used - tier_credits_used).

        Totals are rolled up from ``_credits_by_user_day`` (already grouped per user-day) instead
        of a second per-day scan over inference_calls — same table, same join, same filters.

        ``daily_by_tier`` counts only the tier-covered portion, so it sums to
        ``total_tier_credits``, not to ``total_credits``.
        """
        try:
            async with AsyncSessionLocal() as db:
                timelines = await StatsService._all_subscription_timelines(db)
                user_day = await StatsService._credits_by_user_day(db, start_date, end_date)

                daily_totals: dict[date, list[float]] = {}
                for d, _uid, credits, tier_credits in user_day:
                    acc = daily_totals.setdefault(d, [0.0, 0.0])
                    acc[0] += tier_credits
                    acc[1] += credits - tier_credits

                total_tier = 0.0
                total_prepaid = 0.0
                daily = []
                for d, (tier_sum, prepaid_sum) in sorted(daily_totals.items()):
                    tier = round(tier_sum, 6)
                    prepaid = round(prepaid_sum, 6)
                    total_tier += tier
                    total_prepaid += prepaid
                    daily.append(
                        CreditsConsumptionDay(date=d.strftime("%Y-%m-%d"), tier_credits=tier, prepaid_credits=prepaid)
                    )

                by_tier = StatsService._aggregate_credits_by_tier(
                    [(d, uid, tier_credits) for d, uid, _credits, tier_credits in user_day],
                    timelines,
                    start_date,
                    end_date,
                )
                daily_by_tier = [
                    TierCreditsDay(date=d.strftime("%Y-%m-%d"), tier=tier, credits=round(credits, 6))
                    for (d, tier), credits in sorted(by_tier.items())
                ]

                return GlobalCreditsConsumptionStats(
                    total_credits=round(total_tier + total_prepaid, 6),
                    total_tier_credits=round(total_tier, 6),
                    total_prepaid_credits=round(total_prepaid, 6),
                    daily=daily,
                    daily_by_tier=daily_by_tier,
                )
        except Exception as e:
            logger.error(f"Error retrieving credits-consumption stats: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def get_global_subscriptions_stats() -> GlobalSubscriptionsStats:
        """Current snapshot of the user base by segment: paid subscribers per tier, registered
        free users (no active paid sub), and anonymous users (distinct logged-out chat IPs)."""
        try:
            async with AsyncSessionLocal() as db:
                # Suspended accounts are excluded from both terms, so the free count (a
                # subtraction) stays consistent rather than absorbing the difference.
                rows = (
                    await db.execute(
                        select(
                            PlanSubscription.tier.label("tier"),
                            func.count(distinct(PlanSubscription.user_id)).label("cnt"),
                        )
                        .join(User, PlanSubscription.user_id == User.id)
                        .where(PlanSubscription.status == "active", User.suspended_at.is_(None))
                        .group_by(PlanSubscription.tier)
                        .order_by(PlanSubscription.tier)
                    )
                ).all()
                by_tier = [TierSubscribers(tier=r.tier, active_subscribers=int(r.cnt or 0)) for r in rows]
                total_paid = sum(t.active_subscribers for t in by_tier)

                total_users = (
                    await db.execute(select(func.count(User.id)).where(User.suspended_at.is_(None)))
                ).scalar() or 0
                # Registered users without an active paid subscription.
                free_users = max(0, int(total_users) - total_paid)

                # One row per IP that has ever used logged-out chat.
                anonymous_users = (await db.execute(select(func.count(AnonChatUsage.id)))).scalar() or 0

                return GlobalSubscriptionsStats(
                    subscribers_by_tier=by_tier,
                    total_paid_subscribers=total_paid,
                    free_users=free_users,
                    anonymous_users=int(anonymous_users),
                )
        except Exception as e:
            logger.error(f"Error retrieving subscriptions stats: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def get_global_user_base_activity(start_date: date, end_date: date) -> GlobalUserBaseActivityStats:
        """Anonymous + free activity within a range, for the subscriptions user-base cards.

        Anonymous: AnonChatUsage rows whose current window started in the range — approximates
        IPs active in the range (only each IP's latest window is stored). Free: distinct account
        users active on api/cli/chat in the range with no active paid subscription (current
        attribution, matching the segment charts).
        """
        try:
            async with AsyncSessionLocal() as db:
                start_datetime = datetime.combine(start_date, datetime.min.time())
                end_datetime = datetime.combine(end_date, datetime.max.time())

                anonymous = (
                    await db.execute(
                        select(func.count(AnonChatUsage.id)).where(
                            AnonChatUsage.window_started_at >= start_datetime,
                            AnonChatUsage.window_started_at <= end_datetime,
                        )
                    )
                ).scalar() or 0

                # No active subscription row -> free. The active-subscription left join matches at
                # most one row per user (partial unique constraint).
                no_active_sub = and_(
                    PlanSubscription.user_id == ApiKey.user_id,
                    PlanSubscription.status == "active",
                )

                free_idents: set[str] = set()
                inference_free = (
                    await db.execute(
                        _live_keys(
                            select(ApiKey.user_id)
                            .select_from(InferenceCall)
                            .join(ApiKey, InferenceCall.api_key_id == ApiKey.id)
                            .outerjoin(PlanSubscription, no_active_sub)
                        )
                        .where(
                            ApiKey.type.in_([ApiKeyType.api, ApiKeyType.cli]),
                            ApiKey.user_id.isnot(None),
                            PlanSubscription.id.is_(None),
                            InferenceCall.used_at >= start_datetime,
                            InferenceCall.used_at <= end_datetime,
                        )
                        .distinct()
                    )
                ).all()
                chat_free = (
                    await db.execute(
                        _live_keys(
                            select(ApiKey.user_id)
                            .select_from(ChatRequest)
                            .join(ApiKey, ChatRequest.api_key_id == ApiKey.id)
                            .outerjoin(PlanSubscription, no_active_sub)
                        )
                        .where(
                            ApiKey.user_id.isnot(None),
                            PlanSubscription.id.is_(None),
                            ChatRequest.created_at >= start_datetime,
                            ChatRequest.created_at <= end_datetime,
                        )
                        .distinct()
                    )
                ).all()
                for r in inference_free:
                    free_idents.add(str(r.user_id))
                for r in chat_free:
                    free_idents.add(str(r.user_id))

                return GlobalUserBaseActivityStats(
                    anonymous_active_users=int(anonymous),
                    free_active_users=len(free_idents),
                )
        except Exception as e:
            logger.error(f"Error retrieving user-base activity stats: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def get_global_subscribers_over_time(start_date: date, end_date: date) -> GlobalSubscribersOverTimeStats:
        """Distinct paid subscribers per tier for each day in the range.

        Event-replayed (same timelines as MRR/tier economics): a subscription spans its first
        ``activated`` event until its first terminal event, so a renewal advancing
        ``current_period_start`` neither erases history nor shows up as a new subscriber.
        Trials and never-activated rows (abandoned checkouts) are excluded; a user with several
        same-tier spans on one day counts once. Tier follows the event log (downgrades tracked).
        Days with no subscribers for a tier are omitted (sparse).
        """
        try:
            async with AsyncSessionLocal() as db:
                timelines = await StatsService._all_subscription_timelines(db)
            counts = StatsService._subscribers_by_tier_day(timelines, start_date, end_date)
            daily = [
                TierSubscribersDay(date=day.strftime("%Y-%m-%d"), tier=tier, active_subscribers=n)
                for (day, tier), n in sorted(counts.items())
            ]
            return GlobalSubscribersOverTimeStats(daily=daily)
        except Exception as e:
            logger.error(f"Error retrieving subscribers-over-time stats: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def get_global_tier_economics(start_date: date, end_date: date) -> GlobalTierEconomicsStats:
        """Per-tier subscribers and plan-covered credits per day, plus the tier price list."""
        try:
            async with AsyncSessionLocal() as db:
                timelines = await StatsService._all_subscription_timelines(db)
                user_day = await StatsService._credits_by_user_day(db, start_date, end_date)

                credits_by_tier = StatsService._aggregate_credits_by_tier(
                    [(d, uid, tier_credits) for d, uid, _credits, tier_credits in user_day],
                    timelines,
                    start_date,
                    end_date,
                )
                subs_by_tier = StatsService._subscribers_by_tier_day(timelines, start_date, end_date)

                daily: list[TierEconomicsDay] = []
                day = start_date
                while day <= end_date:
                    for tier in sorted(PAID_TIERS):
                        subscribers = subs_by_tier.get((day, tier), 0)
                        credits = credits_by_tier.get((day, tier), 0.0)
                        if subscribers == 0 and credits == 0.0:
                            continue
                        daily.append(
                            TierEconomicsDay(
                                date=day.strftime("%Y-%m-%d"),
                                tier=tier,
                                active_subscribers=subscribers,
                                credits=round(credits, 6),
                            )
                        )
                    day += timedelta(days=1)

                return GlobalTierEconomicsStats(
                    daily=daily,
                    tier_prices=[
                        TierPrice(
                            tier=t,
                            monthly_price=_tier_price(t, product=PRODUCT_LIBERTAI),
                            weekly_credits=get_tier(t, product=PRODUCT_LIBERTAI).weekly_credits,
                        )
                        for t in sorted(PAID_TIERS, key=_tier_price)
                    ],
                )
        except Exception as e:
            logger.error(f"Error retrieving tier economics: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def get_latest_subscribers(
        limit: int | None = 20, statuses: list[SubscriptionStatusFilter] | None = None
    ) -> GlobalLatestSubscribersStats:
        """Most recent plan subscriptions (all providers), newest first, with a display label per user.

        ``statuses=None``/empty excludes unpaid-checkout rows (``pending``, ``pending_upgrade``); an
        ``all`` entry returns everything; otherwise filters to exactly the given statuses. ``limit=None``
        returns every match; ``total`` always counts every match, ignoring ``limit``.
        """
        try:
            async with AsyncSessionLocal() as db:
                if not statuses:
                    condition = PlanSubscription.status.notin_(UNPAID_CHECKOUT_STATUSES)
                elif SubscriptionStatusFilter.all in statuses:
                    condition = None
                else:
                    condition = PlanSubscription.status.in_([s.value for s in statuses])

                count_stmt = (
                    select(func.count())
                    .select_from(PlanSubscription)
                    .where(PlanSubscription.product == PRODUCT_LIBERTAI)
                )
                if condition is not None:
                    count_stmt = count_stmt.where(condition)
                total = (await db.execute(count_stmt)).scalar_one()

                stmt = (
                    select(PlanSubscription, User)
                    .join(User, PlanSubscription.user_id == User.id)
                    .where(PlanSubscription.product == PRODUCT_LIBERTAI)
                    .order_by(PlanSubscription.created_at.desc())
                )
                if condition is not None:
                    stmt = stmt.where(condition)
                if limit is not None:
                    stmt = stmt.limit(limit)
                rows = (await db.execute(stmt)).all()

                now = datetime.now()
                user_ids = {user.id for _, user in rows}
                usage_5h = await window_usage_by_users(db, user_ids, WINDOW_5H, now)
                usage_weekly = await window_usage_by_users(db, user_ids, WINDOW_WEEKLY, now)
                live_tiers = await StatsService._active_libertai_tiers(db, user_ids)

                subscribers = []
                for sub, user in rows:
                    label = _user_label(user)
                    tier_config = _tier_or_free(live_tiers.get(user.id, DEFAULT_TIER))
                    subscribers.append(
                        LatestSubscriber(
                            user_label=label,
                            tier=sub.tier,
                            status=sub.status,
                            provider=sub.provider,
                            is_trial=sub.is_trial,
                            cancel_at_period_end=sub.cancel_at_period_end,
                            created_at=sub.created_at.isoformat(),
                            current_period_end=sub.current_period_end.isoformat() if sub.current_period_end else None,
                            window_5h=_window_usage(usage_5h.get(user.id, 0.0), tier_config.window_5h_credits),
                            weekly=_window_usage(usage_weekly.get(user.id, 0.0), tier_config.weekly_credits),
                        )
                    )
                return GlobalLatestSubscribersStats(subscribers=subscribers, total=total)
        except Exception as e:
            logger.error(f"Error retrieving latest subscribers: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def _active_libertai_tiers(db: AsyncSession, user_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
        """Active LTAI tier per user (absent => free). Scoped to ``PRODUCT_LIBERTAI`` so a
        LiberClaw subscription doesn't stand in for the inference allowances."""
        if not user_ids:
            return {}
        rows = (
            await db.execute(
                select(PlanSubscription.user_id, PlanSubscription.tier).where(
                    PlanSubscription.user_id.in_(user_ids),
                    PlanSubscription.product == PRODUCT_LIBERTAI,
                    PlanSubscription.status == "active",
                )
            )
        ).all()
        return {row[0]: row[1] for row in rows}

    # Raw event_type -> human-facing activity type. Only completed, meaningful transitions are
    # shown; intents (created/initiated/*_requested), bookkeeping (cancelled_for_upgrade,
    # upgrade_remainder_credited, provider_cancel_confirmed), reverts, abandoned checkouts
    # (expired_abandoned_checkout),
    # declined cards on a checkout the user then retries (checkout_declined) and the redundant
    # ``overdue`` (``payment_failed`` covers the same incident) are all dropped. ``payment_failed``
    # therefore means a *live* sub failed to bill, never a fumbled card at signup.
    # ``activated`` is a subscription's first successful charge; every later billing cycle logs
    # ``renewed``, so the two map to distinct feed types. ``upgraded`` (logged on the new sub at
    # completion, metadata from/to) supersedes that sub's ``activated`` so an upgrade reads as a
    # single "from -> to" row. ``expired_insufficient_credits`` (credits-provider renewal that
    # couldn't be covered) is also a churn, distinct from ``expired_abandoned_checkout`` (a
    # never-activated checkout, dropped entirely rather than mapped).
    _ACTIVITY_TYPE_MAP: ClassVar[dict[str, SubscriptionActivityType]] = {
        "activated": SubscriptionActivityType.subscribed,
        "renewed": SubscriptionActivityType.renewed,
        "upgraded": SubscriptionActivityType.upgraded,
        "downgraded": SubscriptionActivityType.downgraded,
        "cancelled": SubscriptionActivityType.cancelled,
        "expired": SubscriptionActivityType.churned,
        "finished": SubscriptionActivityType.churned,
        "expired_insufficient_credits": SubscriptionActivityType.churned,
        "payment_failed": SubscriptionActivityType.payment_failed,
    }
    _ACTIVITY_TRANSITION_TYPES = (SubscriptionActivityType.upgraded, SubscriptionActivityType.downgraded)

    @staticmethod
    async def get_subscription_activity(
        limit: int = 20, types: list[SubscriptionActivityType] | None = None, offset: int = 0
    ) -> GlobalSubscriptionActivityStats:
        """Recent subscription lifecycle events, newest first, mapped to human-facing types.

        Filtering, ordering, ``offset``/``limit`` and ``total`` all run in SQL. An upgrade
        completion logs an ``upgraded`` event (metadata from/to) on the new sub; that sub's
        ``activated`` is suppressed so the pair reads as one row. ``types=None``/empty returns
        every mapped type.
        """
        try:
            async with AsyncSessionLocal() as db:
                wanted = set(types) if types else set(SubscriptionActivityType)
                raw_types = [raw for raw, mapped in StatsService._ACTIVITY_TYPE_MAP.items() if mapped in wanted]

                paired_upgrade = aliased(PlanSubscriptionEvent)
                is_upgrade_activation = and_(
                    PlanSubscriptionEvent.event_type == "activated",
                    select(paired_upgrade.id)
                    .where(
                        paired_upgrade.subscription_id == PlanSubscriptionEvent.subscription_id,
                        paired_upgrade.event_type == "upgraded",
                    )
                    .exists(),
                )
                condition = and_(
                    PlanSubscriptionEvent.event_type.in_(raw_types),
                    ~is_upgrade_activation,
                    PlanSubscription.product == PRODUCT_LIBERTAI,
                )

                total = (
                    await db.execute(
                        select(func.count())
                        .select_from(PlanSubscriptionEvent)
                        .join(PlanSubscription, PlanSubscriptionEvent.subscription_id == PlanSubscription.id)
                        .where(condition)
                    )
                ).scalar_one()

                rows = (
                    await db.execute(
                        select(PlanSubscriptionEvent, PlanSubscription, User)
                        .join(PlanSubscription, PlanSubscriptionEvent.subscription_id == PlanSubscription.id)
                        .join(User, PlanSubscription.user_id == User.id)
                        .where(condition)
                        .order_by(PlanSubscriptionEvent.created_at.desc(), PlanSubscriptionEvent.id.desc())
                        .offset(offset)
                        .limit(limit)
                    )
                ).all()

                events: list[SubscriptionActivityEvent] = []
                for event, sub, user in rows:
                    activity_type = StatsService._ACTIVITY_TYPE_MAP[event.event_type]
                    meta = event.metadata_json or {}
                    if activity_type in StatsService._ACTIVITY_TRANSITION_TYPES:
                        from_tier = meta.get("from")
                        tier = meta.get("to") or sub.tier
                    else:
                        from_tier = None
                        tier = sub.tier
                    events.append(
                        SubscriptionActivityEvent(
                            created_at=event.created_at.isoformat(),
                            type=activity_type,
                            user_label=_user_label(user),
                            tier=tier,
                            from_tier=from_tier,
                            provider=sub.provider,
                        )
                    )
                return GlobalSubscriptionActivityStats(events=events, total=total)
        except Exception as e:
            logger.error(f"Error retrieving subscription activity: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    # Events that end a subscription's paying life. ``cancelled_for_upgrade`` ends the old row of
    # an upgrade pair (the replacement row has its own ``activated``), avoiding double-counting.
    # ``expired_insufficient_credits`` is a credits-provider renewal that couldn't be covered —
    # also terminal. ``expired_abandoned_checkout`` (never-activated checkout) stays excluded: it
    # has no activation to end. ``expired_superseded``, ``expired_never_paid`` and
    # ``expired_abandoned_upgrade`` are LiberClaw-migrated vocabulary: this codebase never emits
    # them itself, only replays them from migrated LC event history.
    _TERMINAL_EVENTS = (
        "cancelled",
        "expired",
        "finished",
        "cancelled_for_upgrade",
        "expired_insufficient_credits",
        "expired_superseded",
        "expired_never_paid",
        "expired_abandoned_upgrade",
    )
    # Events that leave a cycle unbilled. ``payment_failed`` (card declined on a live sub) and
    # ``overdue`` (provider-side notice) are two reports of the same incident, so either opens the
    # window and the first one wins.
    _UNPAID_EVENTS = ("payment_failed", "overdue")
    # Terminal events that count as churn (excludes cancelled_for_upgrade, an upgrade replacement).
    _CHURN_TERMINAL_EVENTS = tuple(e for e in _TERMINAL_EVENTS if e != "cancelled_for_upgrade")

    @staticmethod
    def _replay_subscription_timelines(subs, events_by_sub) -> list[dict]:
        """Rebuild each sub's activation window and tier timeline from its event log.

        - activated_on: day of the first ``activated`` event, None if never activated.
        - ended_on: day of the first terminal event (exclusive — no MRR that day), None if live.
        - unpaid_from: day of the failure that opened the sub's current unpaid window, None when
          nothing is outstanding. A later ``renewed``/``activated`` closes the window: the late
          payment covers the days it spanned, so they are worth full MRR after all.
        - tier_changes: [(activation_day, initial_tier)] + one entry per ``downgraded`` event.
          Initial tier from the ``created`` event metadata, falling back to the row's current tier
          (covers rows predating event logging).
        """
        timelines: list[dict] = []
        for sub in subs:
            events = sorted(events_by_sub.get(sub.id, []), key=lambda e: e.created_at)
            activated_on: date | None = None
            ended_on: date | None = None
            terminal_event: str | None = None
            unpaid_from: date | None = None
            initial_tier: str | None = None
            downgrades: list[tuple[date, str]] = []
            for e in events:
                day = e.created_at.date()
                if e.event_type == "created" and e.metadata_json and e.metadata_json.get("tier"):
                    initial_tier = e.metadata_json["tier"]
                elif e.event_type in ("activated", "renewed"):
                    if activated_on is None and e.event_type == "activated":
                        activated_on = day
                    unpaid_from = None
                elif e.event_type == "downgraded" and e.metadata_json and e.metadata_json.get("to"):
                    downgrades.append((day, e.metadata_json["to"]))
                elif e.event_type == "downgraded":
                    logger.warning(
                        f"downgraded event {e.id} (subscription {sub.id}) missing tier metadata; MRR keeps prior tier"
                    )
                elif e.event_type in StatsService._UNPAID_EVENTS and unpaid_from is None:
                    unpaid_from = day
                elif e.event_type in StatsService._TERMINAL_EVENTS and ended_on is None:
                    ended_on = day
                    terminal_event = e.event_type
            tier_changes: list[tuple[date, str]] = []
            if activated_on is not None:
                tier_changes = [(activated_on, initial_tier or sub.tier)] + downgrades
            timelines.append(
                {
                    "user_id": sub.user_id,
                    "activated_on": activated_on,
                    "ended_on": ended_on,
                    "unpaid_from": unpaid_from,
                    "terminal_event": terminal_event,
                    "tier_changes": tier_changes,
                }
            )
        return timelines

    @staticmethod
    def _tier_at(timeline: dict, day: date) -> str | None:
        """The sub's tier on ``day``, or None if not active that day."""
        if timeline["activated_on"] is None or day < timeline["activated_on"]:
            return None
        if timeline["ended_on"] is not None and day >= timeline["ended_on"]:
            return None
        tier = None
        for change_day, change_tier in timeline["tier_changes"]:
            if change_day <= day:
                tier = change_tier
        return tier

    @staticmethod
    def _tier_by_user_day(timelines: list[dict], day: date) -> dict[uuid.UUID, str]:
        """user_id -> paid tier on ``day``. Users with no active sub that day are absent."""
        by_user: dict[uuid.UUID, str] = {}
        for t in timelines:
            tier = StatsService._tier_at(t, day)
            if tier:
                by_user[t["user_id"]] = tier
        return by_user

    @staticmethod
    def _aggregate_credits_by_tier(
        user_day_credits: list[tuple[date, uuid.UUID | None, float]],
        timelines: list[dict],
        start_date: date,
        end_date: date,
    ) -> dict[tuple[date, str], float]:
        """(day, tier) -> credits, attributed to the tier the user held THAT day.

        Users with no paid subscription on a day, and ownerless keys (no subscription by
        definition), bucket into "free".
        """
        tier_by_day: dict[date, dict[uuid.UUID, str]] = {}
        day = start_date
        while day <= end_date:
            tier_by_day[day] = StatsService._tier_by_user_day(timelines, day)
            day += timedelta(days=1)

        totals: dict[tuple[date, str], float] = {}
        for used_on, user_id, credits in user_day_credits:
            if used_on not in tier_by_day:
                continue
            tier = tier_by_day[used_on].get(user_id, "free") if user_id is not None else "free"
            key = (used_on, tier)
            totals[key] = totals.get(key, 0.0) + float(credits)
        return totals

    @staticmethod
    def _subscribers_by_tier_day(
        timelines: list[dict], start_date: date, end_date: date
    ) -> dict[tuple[date, str], int]:
        """(day, tier) -> distinct paid subscribers. Tiers with nobody that day are absent."""
        counts: dict[tuple[date, str], int] = {}
        day = start_date
        while day <= end_date:
            per_tier: dict[str, set[uuid.UUID]] = {}
            for t in timelines:
                tier = StatsService._tier_at(t, day)
                if tier:
                    per_tier.setdefault(tier, set()).add(t["user_id"])
            for tier, users in per_tier.items():
                counts[(day, tier)] = len(users)
            day += timedelta(days=1)
        return counts

    @staticmethod
    async def _credits_by_user_day(
        db, start_date: date, end_date: date
    ) -> list[tuple[date, uuid.UUID | None, float, float]]:
        """(day, user_id, credits_used, tier_credits_used) for chargeable keys.

        ``user_id`` is None for ownerless keys — callers bucket those into "free" (they have no
        subscription by definition). Aggregated in SQL so the caller maps a few hundred
        user-days to tiers, not ~1M rows.
        """
        start_datetime = datetime.combine(start_date, datetime.min.time())
        end_datetime = datetime.combine(end_date, datetime.max.time())
        chargeable = (ApiKeyType.api, ApiKeyType.chat, ApiKeyType.cli)

        rows = (
            await db.execute(
                _live_keys(
                    select(
                        cast(InferenceCall.used_at, Date).label("date"),
                        ApiKey.user_id.label("user_id"),
                        func.coalesce(func.sum(InferenceCall.credits_used), 0.0).label("credits"),
                        func.coalesce(func.sum(InferenceCall.tier_credits_used), 0.0).label("tier_credits"),
                    )
                    .select_from(InferenceCall)
                    .join(ApiKey, InferenceCall.api_key_id == ApiKey.id)
                )
                .where(
                    InferenceCall.used_at >= start_datetime,
                    InferenceCall.used_at <= end_datetime,
                    ApiKey.type.in_(chargeable),
                )
                .group_by(cast(InferenceCall.used_at, Date), ApiKey.user_id)
            )
        ).all()
        return [(r.date, r.user_id, float(r.credits or 0.0), float(r.tier_credits or 0.0)) for r in rows]

    @staticmethod
    async def _timelines_for(db, subs) -> list[dict]:
        """Load the event logs of ``subs`` and replay them into timelines."""
        sub_ids = [s.id for s in subs]
        events = (
            (await db.execute(select(PlanSubscriptionEvent).where(PlanSubscriptionEvent.subscription_id.in_(sub_ids))))
            .scalars()
            .all()
            if sub_ids
            else []
        )
        events_by_sub: dict = {}
        for e in events:
            events_by_sub.setdefault(e.subscription_id, []).append(e)
        return StatsService._replay_subscription_timelines(subs, events_by_sub)

    @staticmethod
    async def _all_subscription_timelines(db, product: str = PRODUCT_LIBERTAI) -> list[dict]:
        """Replayed timelines for every subscription of ``product``, ALL providers (trials excluded).

        Tier attribution spans both rails, unlike either MRR series: a credits-rail subscriber
        still holds a tier and burns credits against it, whoever funded them.
        """
        subs = (
            (
                await db.execute(
                    select(PlanSubscription).where(
                        PlanSubscription.is_trial.is_(False), PlanSubscription.product == product
                    )
                )
            )
            .scalars()
            .all()
        )
        return await StatsService._timelines_for(db, subs)

    @staticmethod
    async def _paid_credits_subscriptions(db):
        """Credits-rail subscriptions whose credits were bought rather than granted.

        Both exclusions are properties of the subscriber, not of the subscription:

        - **Ever granted a voucher.** Credits are fungible and ``use_credits`` drains them
          ``expired_at`` first, so while a grant lasts it is what pays the subscription. Nothing
          records which transaction funded a given charge — ``use_credits`` mutates ``amount_left``
          without writing a ledger row — so the account is the finest grain available. Deliberately
          blunt in one direction: a paying customer handed a goodwill voucher leaves MRR for good.
        - **Staff.** Excluded outright. Leaving it to the voucher rule would only catch a staff
          account for as long as it happened to hold a grant.

        No positive "did they pay" test is needed on this rail: a credits subscription only
        activates once credits are deducted, so voucher-free implies purchased.
        """
        granted = (
            select(CreditTransaction.id)
            .where(
                CreditTransaction.user_id == PlanSubscription.user_id,
                CreditTransaction.provider == CreditTransactionProvider.voucher,
            )
            .exists()
        )
        return (
            (
                await db.execute(
                    select(PlanSubscription)
                    .join(User, User.id == PlanSubscription.user_id)
                    .where(
                        PlanSubscription.provider == CREDITS_PROVIDER,
                        PlanSubscription.is_trial.is_(False),
                        User.is_libertai_staff.is_(False),
                        ~granted,
                    )
                )
            )
            .scalars()
            .all()
        )

    @staticmethod
    async def _revolut_topups_by_day(db, start_date: date, end_date: date) -> list[tuple[date, float]]:
        """Completed Revolut credit purchases per day.

        ``upgrade_remainder:*`` rows are excluded: they are leftover subscription value refunded
        as credits on a tier upgrade, never a card payment. ``pending`` rows are excluded too —
        abandoned or stuck checkouts, money that was never collected.
        """
        start_datetime = datetime.combine(start_date, datetime.min.time())
        end_datetime = datetime.combine(end_date, datetime.max.time())

        rows = (
            await db.execute(
                select(
                    cast(CreditTransaction.created_at, Date).label("date"),
                    func.coalesce(func.sum(CreditTransaction.amount), 0.0).label("amount"),
                )
                .where(
                    CreditTransaction.provider == CreditTransactionProvider.revolut,
                    CreditTransaction.status == CreditTransactionStatus.completed,
                    CreditTransaction.created_at >= start_datetime,
                    CreditTransaction.created_at <= end_datetime,
                    func.coalesce(CreditTransaction.external_reference, "").not_like("upgrade_remainder:%"),
                )
                .group_by(cast(CreditTransaction.created_at, Date))
                .order_by(cast(CreditTransaction.created_at, Date))
            )
        ).all()
        return [(r.date, round(float(r.amount or 0.0), 2)) for r in rows]

    @staticmethod
    async def _x402_revenue_by_day(db, start_date: date, end_date: date) -> list[tuple[date, float]]:
        """USD charged to x402 payers per day: an x402 call's credits_used is its settled amount, or
        its token cost when settlement failed."""
        start_datetime = datetime.combine(start_date, datetime.min.time())
        end_datetime = datetime.combine(end_date, datetime.max.time())

        rows = (
            await db.execute(
                select(
                    cast(InferenceCall.used_at, Date).label("date"),
                    func.coalesce(func.sum(InferenceCall.credits_used), 0.0).label("amount"),
                )
                .join(ApiKey, ApiKey.id == InferenceCall.api_key_id)
                .where(
                    ApiKey.type == ApiKeyType.x402,
                    InferenceCall.used_at >= start_datetime,
                    InferenceCall.used_at <= end_datetime,
                )
                .group_by(cast(InferenceCall.used_at, Date))
                .order_by(cast(InferenceCall.used_at, Date))
            )
        ).all()
        return [(r.date, round(float(r.amount or 0.0), 6)) for r in rows]

    @staticmethod
    def _topups_window_start(start_date: date) -> date:
        """First day of ``start_date``'s calendar month.

        A month-to-date topups line for a range starting 5 July must still include 1-4 July,
        so the topups query reaches back further than the requested range.
        """
        return start_date.replace(day=1)

    @staticmethod
    def _billed_tier_at(timeline: dict, day: date) -> str | None:
        """The sub's tier on ``day`` for revenue purposes, or None if it earns nothing that day.

        Narrower than ``_tier_at``, which answers what the user is entitled to: an unpaid sub keeps
        its entitlement (see ``ACTIVE_STATUSES``) while earning nothing, so only MRR reads this.
        """
        unpaid_from = timeline.get("unpaid_from")
        if unpaid_from is not None and day >= unpaid_from:
            return None
        return StatsService._tier_at(timeline, day)

    @staticmethod
    def _mrr_daily(timelines: list[dict], start_date: date, end_date: date) -> list[MrrDay]:
        daily: list[MrrDay] = []
        day = start_date
        while day <= end_date:
            total = 0.0
            for t in timelines:
                tier = StatsService._billed_tier_at(t, day)
                if tier:
                    total += _tier_price(tier, product=PRODUCT_LIBERTAI)
            daily.append(MrrDay(date=day.strftime("%Y-%m-%d"), mrr=round(total, 2)))
            day += timedelta(days=1)
        return daily

    @staticmethod
    def _mrr_by_tier_on(timelines: list[dict], day: date) -> dict[str, float]:
        by_tier: dict[str, float] = {}
        for t in timelines:
            tier = StatsService._billed_tier_at(t, day)
            if tier:
                by_tier[tier] = by_tier.get(tier, 0.0) + _tier_price(tier, product=PRODUCT_LIBERTAI)
        return by_tier

    @staticmethod
    async def get_global_subscriptions_revenue(start_date: date, end_date: date) -> GlobalSubscriptionsRevenueStats:
        """MRR per rail (nominal, currency-blind, trials excluded), event-replayed over the range.

        Both rails count a subscription until it actually ends, so one that is cancelled but still
        inside its paid period stays in MRR and shows up as churn when it lapses. That is the
        standard convention and it matters more here than on a card rail: most credits subscribers
        so far buy a single month and switch off renewal within seconds of activating, so the
        credits series leads its own forward run-rate by a wide margin.

        A cycle that failed to bill is the exception: it earns nothing from the failure day on, even
        though the sub stays entitled and live until the provider cancels it (~30 days of retries on
        Revolut). Churn is still dated at that cancellation — MRR and churn part ways here on
        purpose. A retry that eventually succeeds closes the window and restores those days, so a
        past series can move up when a late payment lands.
        """
        try:
            async with AsyncSessionLocal() as db:
                revolut_subs = (
                    (
                        await db.execute(
                            select(PlanSubscription).where(
                                PlanSubscription.provider == "revolut",
                                PlanSubscription.is_trial.is_(False),
                                PlanSubscription.product == PRODUCT_LIBERTAI,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                timelines = await StatsService._timelines_for(db, revolut_subs)
                daily = StatsService._mrr_daily(timelines, start_date, end_date)

                credits_timelines = await StatsService._timelines_for(
                    db, await StatsService._paid_credits_subscriptions(db)
                )
                credits_daily = StatsService._mrr_daily(credits_timelines, start_date, end_date)

                topup_rows = await StatsService._revolut_topups_by_day(
                    db, StatsService._topups_window_start(start_date), end_date
                )
                topups_daily = [TopupDay(date=d.strftime("%Y-%m-%d"), amount=amount) for d, amount in topup_rows]
                total_topups = round(sum(amount for d, amount in topup_rows if start_date <= d <= end_date), 2)

                x402_rows = await StatsService._x402_revenue_by_day(
                    db, StatsService._topups_window_start(start_date), end_date
                )
                x402_daily = [TopupDay(date=d.strftime("%Y-%m-%d"), amount=amount) for d, amount in x402_rows]
                total_x402 = round(sum(amount for d, amount in x402_rows if start_date <= d <= end_date), 6)

                today = datetime.now(timezone.utc).date()
                by_tier = StatsService._mrr_by_tier_on(timelines, today)
                credits_by_tier = StatsService._mrr_by_tier_on(credits_timelines, today)
                return GlobalSubscriptionsRevenueStats(
                    current_mrr=round(sum(by_tier.values()), 2),
                    mrr_by_tier=[MrrByTier(tier=k, mrr=round(v, 2)) for k, v in sorted(by_tier.items())],
                    daily=daily,
                    credits_mrr=round(sum(credits_by_tier.values()), 2),
                    credits_mrr_by_tier=[
                        MrrByTier(tier=k, mrr=round(v, 2)) for k, v in sorted(credits_by_tier.items())
                    ],
                    credits_daily=credits_daily,
                    topups_daily=topups_daily,
                    total_topups=total_topups,
                    x402_daily=x402_daily,
                    total_x402=total_x402,
                )
        except Exception as e:
            logger.error(f"Error retrieving subscriptions revenue: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def get_global_revenue_topups(
        start_date: date, end_date: date, limit: int = 20, offset: int = 0
    ) -> GlobalTopupsStats:
        """Completed Revolut credit purchases in the range, newest first, paginated.

        Same filters as the topups revenue line: ``pending`` rows (money never collected) and
        ``upgrade_remainder:*`` rows (subscription value refunded as credits on upgrade, not a
        card payment) are excluded, so the table reconciles with the chart.
        """
        try:
            async with AsyncSessionLocal() as db:
                start_datetime = datetime.combine(start_date, datetime.min.time())
                end_datetime = datetime.combine(end_date, datetime.max.time())
                conditions = (
                    CreditTransaction.provider == CreditTransactionProvider.revolut,
                    CreditTransaction.status == CreditTransactionStatus.completed,
                    CreditTransaction.created_at >= start_datetime,
                    CreditTransaction.created_at <= end_datetime,
                    func.coalesce(CreditTransaction.external_reference, "").not_like("upgrade_remainder:%"),
                )
                total = (await db.execute(select(func.count(CreditTransaction.id)).where(*conditions))).scalar() or 0
                rows = (
                    await db.execute(
                        select(CreditTransaction, User)
                        .join(User, CreditTransaction.user_id == User.id)
                        .where(*conditions)
                        .order_by(CreditTransaction.created_at.desc())
                        .limit(limit)
                        .offset(offset)
                    )
                ).all()
                # Buyer's subscription state: a live sub (active/overdue) wins over ended ones.
                subs_by_user: dict = {}
                user_ids = {tx.user_id for tx, _user in rows}
                if user_ids:
                    sub_rows = (
                        (
                            await db.execute(
                                select(PlanSubscription).where(
                                    PlanSubscription.user_id.in_(user_ids),
                                    PlanSubscription.status.notin_(UNPAID_CHECKOUT_STATUSES),
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    for sub in sub_rows:
                        if sub.status in ("active", "overdue"):
                            subs_by_user[sub.user_id] = sub.tier
                        else:
                            subs_by_user.setdefault(sub.user_id, "past")

                topups = [
                    TopupRow(
                        created_at=tx.created_at.isoformat(),
                        user_label=_user_label(user),
                        amount=round(float(tx.amount), 2),
                        used=round(float(tx.amount - tx.amount_left), 2),
                        subscription=subs_by_user.get(tx.user_id),
                    )
                    for tx, user in rows
                ]
                return GlobalTopupsStats(total=int(total), topups=topups)
        except Exception as e:
            logger.error(f"Error retrieving revenue topups: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    def _churn_from_timelines(
        timelines: list[dict], start_date: date, end_date: date
    ) -> GlobalSubscriptionsChurnStats:
        """Weekly new vs churned subs. Weeks start Monday and are clipped to the requested range.

        Each sub terminated with ``cancelled_for_upgrade`` cancels out ONE activation by the same
        user in the same ISO week (the replacement sub), so a user who subscribes and upgrades in
        one week is still +1 new. This match is by ISO week, so an upgrade pair straddling a week
        boundary (old sub ends Sunday, new activates Monday) counts as +1 new / 0 churned instead
        of being netted out — inherent to week bucketing, rare.
        """

        def week_of(day: date) -> date:
            return day - timedelta(days=day.weekday())

        replacements: dict[tuple[uuid.UUID, date], int] = {}
        for t in timelines:
            if t["terminal_event"] == "cancelled_for_upgrade" and t["ended_on"]:
                key = (t["user_id"], week_of(t["ended_on"]))
                replacements[key] = replacements.get(key, 0) + 1

        weeks: dict[date, dict[str, int]] = {}
        w = week_of(start_date)
        while w <= end_date:
            weeks[w] = {"new": 0, "churned": 0}
            w += timedelta(days=7)

        total_new = 0
        total_churned = 0
        for t in timelines:
            a = t["activated_on"]
            if a and start_date <= a <= end_date:
                key = (t["user_id"], week_of(a))
                if replacements.get(key):
                    replacements[key] -= 1
                else:
                    weeks[week_of(a)]["new"] += 1
                    total_new += 1
            e = t["ended_on"]
            if e and start_date <= e <= end_date and t["terminal_event"] in StatsService._CHURN_TERMINAL_EVENTS:
                weeks[week_of(e)]["churned"] += 1
                total_churned += 1

        weekly = [
            ChurnWeek(
                week_start=w.strftime("%Y-%m-%d"), new=c["new"], churned=c["churned"], net=c["new"] - c["churned"]
            )
            for w, c in sorted(weeks.items())
        ]
        return GlobalSubscriptionsChurnStats(weekly=weekly, total_new=total_new, total_churned=total_churned)

    @staticmethod
    async def get_global_subscriptions_churn(start_date: date, end_date: date) -> GlobalSubscriptionsChurnStats:
        """Revolut new-vs-churned subscribers per week (event-based; trials excluded)."""
        try:
            async with AsyncSessionLocal() as db:
                subs = (
                    (
                        await db.execute(
                            select(PlanSubscription).where(
                                PlanSubscription.provider == "revolut",
                                PlanSubscription.is_trial.is_(False),
                                PlanSubscription.product == PRODUCT_LIBERTAI,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                sub_ids = [s.id for s in subs]
                events = (
                    (
                        await db.execute(
                            select(PlanSubscriptionEvent).where(PlanSubscriptionEvent.subscription_id.in_(sub_ids))
                        )
                    )
                    .scalars()
                    .all()
                    if sub_ids
                    else []
                )
                events_by_sub: dict = {}
                for e in events:
                    events_by_sub.setdefault(e.subscription_id, []).append(e)
                timelines = StatsService._replay_subscription_timelines(subs, events_by_sub)
                return StatsService._churn_from_timelines(timelines, start_date, end_date)
        except Exception as e:
            logger.error(f"Error retrieving subscriptions churn: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def _chat_credits_by(db: AsyncSession, group_col, conditions: list) -> dict[str, float]:
        """Chat spend per group (keys stringified), priced from the model price list.

        ``chat_requests`` store tokens, not credits, so their value only exists in the
        price list. Every pricing formula is linear in the token counts, so pricing one
        summed row per (group, model) equals pricing each request. A model the list no
        longer carries contributes 0 rather than failing the whole leaderboard.
        """
        rows = (
            await db.execute(
                select(
                    group_col.label("grp"),
                    ChatRequest.model_name.label("model_name"),
                    func.sum(ChatRequest.input_tokens).label("input_tokens"),
                    func.sum(ChatRequest.output_tokens).label("output_tokens"),
                    func.sum(ChatRequest.cached_tokens).label("cached_tokens"),
                    func.sum(ChatRequest.image_count).label("image_count"),
                )
                .select_from(ChatRequest)
                .join(ApiKey, ChatRequest.api_key_id == ApiKey.id)
                .where(*conditions)
                .group_by(group_col, ChatRequest.model_name)
            )
        ).all()

        credits: dict[str, float] = {}
        for r in rows:
            try:
                price = await aleph_service.calculate_price(
                    r.model_name,
                    input_tokens=int(r.input_tokens or 0),
                    output_tokens=int(r.output_tokens or 0),
                    cached_tokens=int(r.cached_tokens or 0),
                    image_count=int(r.image_count or 0),
                )
            except Exception as e:
                logger.warning(f"Chat usage of model {r.model_name} counted as 0 credits: {e!s}")
                continue
            credits[str(r.grp)] = credits.get(str(r.grp), 0.0) + price
        return credits

    @staticmethod
    async def get_top_usage(
        key_type: ApiKeyType | None, start_date: date, end_date: date, group_by: str, limit: int
    ) -> GlobalTopUsageStats:
        """Top usage consumers for one usage type, or all of them when ``key_type`` is None.

        With ``key_type=None`` the api, cli, chat and liberclaw leaderboards are merged by
        identity before ranking, so spend and calls across surfaces add up per user (or per
        key when ``group_by="api_key"``); x402 (anonymous) and pool (internal) are excluded.
        For a single type the identity is the owning account user for api/cli/chat (one row
        per user) or the liberclaw identity for liberclaw keys; ``group_by="api_key"``
        switches grouping to one row per key, so a user with several keys appears once per
        key (duplicate emails). Keys with no identity (legacy) are excluded; x402 is
        anonymous and returns empty. Chat spend is priced from the tokens (see
        ``_chat_credits_by``), so chat rows are ranked in Python instead of by the database.
        """
        if key_type is None:
            return await StatsService._get_all_top_usage(start_date, end_date, group_by, limit)
        total, ranked = await StatsService._top_usage_for_type(key_type, start_date, end_date, group_by, limit)
        return GlobalTopUsageStats(rows=[row for _, row in ranked], total=total)

    @staticmethod
    async def _get_all_top_usage(start_date: date, end_date: date, group_by: str, limit: int) -> GlobalTopUsageStats:
        """Merge every usage surface's leaderboard by identity, then re-rank by credits spent.

        Each surface is fetched without a limit because a consumer outside a surface's own
        top-N can still belong in the merged leaderboard. The cost is materializing every
        active identity (and the full chat pricing pass) per surface for the window.
        """
        try:
            merged: dict[str, TopUsageRow] = {}
            for key_type in _TOP_USAGE_ALL_TYPES:
                _, ranked = await StatsService._top_usage_for_type(key_type, start_date, end_date, group_by, None)
                for identity, row in ranked:
                    existing = merged.get(identity)
                    if existing is None:
                        merged[identity] = row
                        continue
                    merged[identity] = TopUsageRow(
                        rank=0,
                        user_label=existing.user_label,
                        plan=existing.plan,
                        api_key_label=existing.api_key_label,
                        credits_spent=round(existing.credits_spent + row.credits_spent, 2),
                        calls=existing.calls + row.calls,
                        account_created_at=existing.account_created_at,
                        api_key_created_at=existing.api_key_created_at,
                    )
            ordered = sorted(merged.items(), key=lambda item: (-item[1].credits_spent, -item[1].calls, item[0]))
            rows = [row.model_copy(update={"rank": i + 1}) for i, (_, row) in enumerate(ordered[:limit])]
            return GlobalTopUsageStats(rows=rows, total=len(merged))
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Error retrieving top usage: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def _top_usage_for_type(
        key_type: ApiKeyType, start_date: date, end_date: date, group_by: str, limit: int | None
    ) -> tuple[int, list[tuple[str, TopUsageRow]]]:
        """One usage type's leaderboard with each row's identity key (``user:``/``liberclaw:``/``key:``)."""
        if key_type == ApiKeyType.x402:
            return 0, []
        if key_type == ApiKeyType.pool:
            # Internal pool keys: not a usage surface, nothing to rank.
            return 0, []

        try:
            async with AsyncSessionLocal() as db:
                start_datetime = datetime.combine(start_date, datetime.min.time())
                end_datetime = datetime.combine(end_date, datetime.max.time())
                is_chat = key_type == ApiKeyType.chat
                is_lib = key_type == ApiKeyType.liberclaw
                call_table = ChatRequest if is_chat else InferenceCall
                time_col = ChatRequest.created_at if is_chat else InferenceCall.used_at
                # Chat spend is priced from the tokens after the query; the database can
                # only rank the other types.
                credits_expr = literal(0.0) if is_chat else func.sum(InferenceCall.credits_used)
                conditions = [
                    ApiKey.type == key_type,
                    time_col >= start_datetime,
                    time_col <= end_datetime,
                ]
                if is_lib:
                    conditions.extend([ApiKey.liberclaw_user_id.isnot(None), _liberclaw_key_live()])
                else:
                    conditions.append(ApiKey.user_id.isnot(None))

                calls_expr = func.count(call_table.id)

                if group_by == "api_key":
                    # One row per key: a user with several keys shows up once per key.
                    # Suspension rule (same as the by-user branch and _live_keys): the
                    # predicate must live in WHERE, not in the ON clause of the outer
                    # join — there it only NULLs the User columns while keeping the
                    # key's row (labeled "unknown") with its full usage.
                    rows_stmt = (
                        select(
                            ApiKey.id.label("api_key_id"),
                            ApiKey.key.label("api_key"),
                            ApiKey.created_at.label("api_key_created_at"),
                            User.email.label("email"),
                            User.address.label("address"),
                            User.display_name.label("display_name"),
                            cast(User.id, String).label("user_id"),
                            User.created_at.label("user_created_at"),
                            User.default_tier.label("default_tier"),
                            func.max(PlanSubscription.tier).label("sub_tier"),
                            LiberclawUser.user_id.label("lib_user_id"),
                            LiberclawUser.created_at.label("lib_created_at"),
                            credits_expr.label("credits"),
                            calls_expr.label("calls"),
                        )
                        .select_from(call_table)
                        .join(ApiKey, call_table.api_key_id == ApiKey.id)
                        .outerjoin(User, ApiKey.user_id == User.id)
                        .outerjoin(LiberclawUser, ApiKey.liberclaw_user_id == LiberclawUser.id)
                        .outerjoin(
                            PlanSubscription,
                            and_(
                                PlanSubscription.user_id == ApiKey.user_id,
                                PlanSubscription.status == "active",
                                PlanSubscription.product == PRODUCT_LIBERTAI,
                            ),
                        )
                        .where(*conditions, or_(ApiKey.user_id.is_(None), User.suspended_at.is_(None)))
                        .group_by(
                            ApiKey.id,
                            ApiKey.key,
                            ApiKey.created_at,
                            User.email,
                            User.display_name,
                            User.created_at,
                            User.address,
                            User.id,
                            User.default_tier,
                            LiberclawUser.user_id,
                            LiberclawUser.created_at,
                        )
                        .order_by(credits_expr.desc(), calls_expr.desc(), ApiKey.id)
                    )
                    if not is_chat and limit is not None:
                        rows_stmt = rows_stmt.limit(limit)
                    raw_rows = (await db.execute(rows_stmt)).all()
                    chat_credits = await StatsService._chat_credits_by(db, ApiKey.key, conditions) if is_chat else {}
                    if is_chat:
                        raw_rows = sorted(
                            raw_rows,
                            key=lambda r: (-chat_credits.get(r.api_key, 0.0), -int(r.calls or 0), str(r.api_key)),
                        )[:limit]
                    total = (
                        await db.execute(
                            select(func.count(func.distinct(ApiKey.id)))
                            .select_from(call_table)
                            .join(ApiKey, call_table.api_key_id == ApiKey.id)
                            # Same suspension rule as the rows query above, so the footer's
                            # "N of M" agrees with the leaderboard.
                            .outerjoin(User, ApiKey.user_id == User.id)
                            .where(*conditions, or_(ApiKey.user_id.is_(None), User.suspended_at.is_(None)))
                        )
                    ).scalar() or 0
                    rows = [
                        (
                            f"key:{r.api_key_id}",
                            TopUsageRow(
                                rank=i + 1,
                                # user_id / lib_user_id as final fallback mirrors _user_label's
                                # str(user.id): a user with no contact info still gets a label
                                # instead of user_label=None → pydantic 500.
                                user_label=_row_user_label(
                                    email=r.email,
                                    address=r.address,
                                    display_name=r.display_name,
                                    fallback=r.user_id or r.lib_user_id,
                                ),
                                plan="liberclaw" if is_lib else (r.sub_tier or r.default_tier or DEFAULT_TIER),
                                api_key_label=ApiKey.mask_key_string(r.api_key),
                                credits_spent=round(
                                    chat_credits.get(r.api_key, 0.0) if is_chat else float(r.credits or 0), 2
                                ),
                                calls=int(r.calls or 0),
                                account_created_at=(r.user_created_at or r.lib_created_at).isoformat()
                                if (r.user_created_at or r.lib_created_at)
                                else None,
                                api_key_created_at=r.api_key_created_at.isoformat() if r.api_key_created_at else None,
                            ),
                        )
                        for i, r in enumerate(raw_rows)
                    ]
                    return int(total), rows

                # One row per user (or liberclaw identity): keys of one user are merged.
                # Grouping by identity id (liberclaw_users.id / users.id) is exact; grouping
                # by label columns would merge distinct users that share NULL email.
                ident_cols: list[Label] = []
                if is_lib:
                    ident_cols = [
                        cast(LiberclawUser.id, String).label("liberclaw_id"),
                        cast(LiberclawUser.user_id, String).label("user_id_label"),
                        literal(None, String).label("display_name"),
                        LiberclawUser.created_at.label("user_created_at"),
                        credits_expr.label("credits"),
                        calls_expr.label("calls"),
                    ]
                    ident_from = (
                        select(func.count(func.distinct(ApiKey.liberclaw_user_id)))
                        .select_from(call_table)
                        .join(ApiKey, call_table.api_key_id == ApiKey.id)
                        .join(LiberclawUser, ApiKey.liberclaw_user_id == LiberclawUser.id)
                        .where(*conditions)
                    )
                else:
                    ident_cols = [
                        cast(User.email, String).label("email"),
                        cast(User.address, String).label("address"),
                        cast(User.display_name, String).label("display_name"),
                        cast(User.id, String).label("user_id"),
                        User.created_at.label("user_created_at"),
                        User.default_tier.label("default_tier"),
                        func.max(PlanSubscription.tier).label("sub_tier"),
                        credits_expr.label("credits"),
                        calls_expr.label("calls"),
                    ]
                    ident_from = (
                        select(func.count(func.distinct(ApiKey.user_id)))
                        .select_from(call_table)
                        .join(ApiKey, call_table.api_key_id == ApiKey.id)
                        # A suspended account is not part of the user base.
                        .join(User, and_(ApiKey.user_id == User.id, User.suspended_at.is_(None)))
                        .where(*conditions)
                    )
                ident_stmt = (
                    select(*ident_cols)
                    .select_from(call_table)
                    .join(ApiKey, call_table.api_key_id == ApiKey.id)
                    .where(*conditions)
                )
                if is_lib:
                    ident_stmt = ident_stmt.join(LiberclawUser, ApiKey.liberclaw_user_id == LiberclawUser.id).group_by(
                        LiberclawUser.id
                    )
                else:
                    ident_stmt = (
                        ident_stmt.join(User, and_(ApiKey.user_id == User.id, User.suspended_at.is_(None)))
                        .outerjoin(
                            PlanSubscription,
                            and_(
                                PlanSubscription.user_id == User.id,
                                PlanSubscription.status == "active",
                                PlanSubscription.product == PRODUCT_LIBERTAI,
                            ),
                        )
                        .group_by(User.id)
                    )
                # Identity-id tie-breaker (mirrors get_active_users): rows tied on both
                # credits and calls must not reshuffle between requests.
                ident_order = (LiberclawUser.id if is_lib else User.id).desc()
                ident_stmt = ident_stmt.order_by(credits_expr.desc(), calls_expr.desc(), ident_order)
                if not is_chat and limit is not None:
                    ident_stmt = ident_stmt.limit(limit)
                ident_rows = (await db.execute(ident_stmt)).all()
                chat_credits = await StatsService._chat_credits_by(db, ApiKey.user_id, conditions) if is_chat else {}
                if is_chat:
                    ident_rows = sorted(
                        ident_rows,
                        key=lambda r: (-chat_credits.get(str(r.user_id), 0.0), -int(r.calls or 0), str(r.user_id)),
                    )[:limit]
                total = (await db.execute(ident_from)).scalar() or 0
                rows = []
                for i, r in enumerate(ident_rows):
                    # Same contact chain as _user_label: email > wallet address > liberclaw id.
                    if is_lib:
                        label = _row_user_label(email=r.user_id_label, display_name=r.display_name)
                    else:
                        # Same contact chain and fallback as the by-key branch above and
                        # _user_label: email > address > user id, not a bare "unknown".
                        label = _row_user_label(
                            email=r.email, address=r.address, display_name=r.display_name, fallback=r.user_id
                        )
                    identity = f"liberclaw:{r.liberclaw_id}" if is_lib else f"user:{r.user_id}"
                    rows.append(
                        (
                            identity,
                            TopUsageRow(
                                rank=i + 1,
                                user_label=label,
                                plan="liberclaw" if is_lib else (r.sub_tier or r.default_tier or DEFAULT_TIER),
                                api_key_label=None,
                                credits_spent=round(
                                    chat_credits.get(str(r.user_id), 0.0) if is_chat else float(r.credits or 0), 2
                                ),
                                calls=int(r.calls or 0),
                                account_created_at=r.user_created_at.isoformat() if r.user_created_at else None,
                                api_key_created_at=None,
                            ),
                        )
                    )
                return int(total), rows
        except Exception as e:
            logger.error(f"Error retrieving top usage: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")

    @staticmethod
    async def get_active_users(
        start_date: date, end_date: date, limit: int = 20, offset: int = 0
    ) -> GlobalActiveUsersStats:
        """Account users with at least one inference call (api/cli) or chat request in the range.

        Liberclaw identities (liberclaw_users, not account users) and x402 (anonymous) have
        no account identity, so they are not listed. The two usage sources are aggregated
        separately (per-user SUM/COUNT/MIN/MAX) and merged in Python — bounded by the
        number of distinct active users — then ranked by credits spent, calls as
        tie-breaker. Chat spend is priced from the tokens (see ``_chat_credits_by``).
        ``plan`` is the user's current plan (active subscription tier, else default_tier or free).
        """
        try:
            async with AsyncSessionLocal() as db:
                start_datetime = datetime.combine(start_date, datetime.min.time())
                end_datetime = datetime.combine(end_date, datetime.max.time())

                inference_rows = (
                    await db.execute(
                        select(
                            ApiKey.user_id.label("user_id"),
                            func.count(InferenceCall.id).label("calls"),
                            func.sum(InferenceCall.credits_used).label("credits"),
                            func.min(InferenceCall.used_at).label("first_active"),
                            func.max(InferenceCall.used_at).label("last_active"),
                        )
                        .select_from(InferenceCall)
                        .join(ApiKey, InferenceCall.api_key_id == ApiKey.id)
                        .join(User, and_(ApiKey.user_id == User.id, User.suspended_at.is_(None)))
                        .where(
                            ApiKey.type.in_((ApiKeyType.api, ApiKeyType.cli)),
                            InferenceCall.used_at >= start_datetime,
                            InferenceCall.used_at <= end_datetime,
                        )
                        .group_by(ApiKey.user_id)
                    )
                ).all()

                chat_rows = (
                    await db.execute(
                        select(
                            ApiKey.user_id.label("user_id"),
                            func.count(ChatRequest.id).label("calls"),
                            # Priced below from the tokens, which is where chat spend lives.
                            literal(0.0).label("credits"),
                            func.min(ChatRequest.created_at).label("first_active"),
                            func.max(ChatRequest.created_at).label("last_active"),
                        )
                        .select_from(ChatRequest)
                        .join(ApiKey, ChatRequest.api_key_id == ApiKey.id)
                        .join(User, and_(ApiKey.user_id == User.id, User.suspended_at.is_(None)))
                        .where(
                            ApiKey.type == ApiKeyType.chat,
                            ChatRequest.created_at >= start_datetime,
                            ChatRequest.created_at <= end_datetime,
                        )
                        .group_by(ApiKey.user_id)
                    )
                ).all()

                chat_credits = await StatsService._chat_credits_by(
                    db,
                    ApiKey.user_id,
                    [
                        ApiKey.type == ApiKeyType.chat,
                        ChatRequest.created_at >= start_datetime,
                        ChatRequest.created_at <= end_datetime,
                    ],
                )

                merged: dict = {}
                for r in [*inference_rows, *chat_rows]:
                    acc = merged.setdefault(
                        r.user_id,
                        {"calls": 0, "credits": 0.0, "first_active": r.first_active, "last_active": r.last_active},
                    )
                    acc["calls"] += int(r.calls or 0)
                    acc["credits"] += float(r.credits or 0)
                    if r.first_active and r.first_active < acc["first_active"]:
                        acc["first_active"] = r.first_active
                    if r.last_active and r.last_active > acc["last_active"]:
                        acc["last_active"] = r.last_active
                for user_id, acc in merged.items():
                    acc["credits"] += chat_credits.get(str(user_id), 0.0)

                # user_id as final tie-breaker: Postgres gives no stable order for rows tied
                # on (credits, calls), and the two source queries may group differently —
                # without it a tied user could appear on two pages or be skipped between fetches.
                ranked = sorted(merged.items(), key=lambda kv: (-kv[1]["credits"], -kv[1]["calls"], kv[0]))
                total = len(ranked)
                page = ranked[offset : offset + limit]

                users: list[ActiveUserRow] = []
                if page:
                    page_users = (
                        (await db.execute(select(User).where(User.id.in_([user_id for user_id, _ in page]))))
                        .scalars()
                        .all()
                    )
                    users_by_id = {u.id: u for u in page_users}
                    plans = await active_tiers_by_users(db, set(users_by_id))
                    for user_id, agg in page:
                        user = users_by_id.get(user_id)
                        users.append(
                            ActiveUserRow(
                                user_label=_user_label(user) if user else str(user_id),
                                plan=plans.get(user_id, DEFAULT_TIER),
                                credits_spent=round(agg["credits"], 2),
                                calls=agg["calls"],
                                first_active_at=agg["first_active"].isoformat() if agg["first_active"] else None,
                                last_active_at=agg["last_active"].isoformat() if agg["last_active"] else None,
                                account_created_at=user.created_at.isoformat() if user else None,
                            )
                        )
                return GlobalActiveUsersStats(users=users, total=total)
        except Exception as e:
            logger.error(f"Error retrieving active users: {e!s}", exc_info=True)
            raise HTTPException(status_code=500, detail="Internal server error")
