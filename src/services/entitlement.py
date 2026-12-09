"""Dual fixed-window entitlement: a 5-hour and a weekly allowance that reset on expiry.

Each window is **fixed**, not rolling: it opens when the user sends a message (via
``open_windows``), accumulates usage against the tier limit for a fixed duration,
then resets to empty all at once when it expires — the next message opens a fresh
window. (Contrast with a rolling window, where old usage gradually ages out.)

Every user gets the ``free`` tier's windows by default; an active paid subscription
grants larger ones. When a window is exhausted, usage falls through to prepaid
balance. A user is allowed while *either* path has room.

This is the single source of truth consumed by both the gateway chokepoint
(``api_key.get_admin_all_api_keys`` / ``register_inference_call``) and the
``/payments/subscription`` window display.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, select, true, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import ColumnElement
from sqlalchemy.sql import func as sql_func

from src.config import config
from src.interfaces.api_keys import ApiKeyType
from src.interfaces.credits import CreditTransactionStatus
from src.models.api_key import ApiKey as ApiKeyDB
from src.models.credit_transaction import CreditTransaction
from src.models.entitlement_window import EntitlementWindow
from src.models.inference_call import InferenceCall
from src.models.plan_subscription import PlanSubscription
from src.models.user import User
from src.subscription_tiers import DEFAULT_TIER, PRODUCT_LIBERTAI, TierConfig, get_tier

# Minimum prepaid balance required to cover an inference call once tier windows
# are exhausted (matches the legacy gateway threshold).
PREPAID_MIN = 0.02

# Window room at or below this counts as none left: float8 usage sums drift ~1e-12
# around their cap. Stays below the cheapest billable call (1e-5).
CREDIT_EPSILON = 1e-6

# Fixed window kinds and their durations.
WINDOW_5H = "5h"
WINDOW_WEEKLY = "weekly"
WINDOW_DURATIONS: dict[str, timedelta] = {
    WINDOW_5H: timedelta(hours=5),
    WINDOW_WEEKLY: timedelta(days=7),
}

# Key types whose usage accrues against a user's entitlement windows + prepaid balance.
# Excludes liberclaw and x402 (separate billing paths); the shared anonymous chat
# service key is excluded by value in register_inference_call, not by type here.
CHARGEABLE_KEY_TYPES = (ApiKeyType.api, ApiKeyType.cli, ApiKeyType.chat)


def current_month_bounds(now: datetime) -> tuple[datetime, datetime]:
    """[first day, first day of next month) — the boundary used by all monthly caps."""
    first_day = datetime(now.year, now.month, 1)
    next_month = datetime(now.year + (now.month // 12), ((now.month % 12) + 1), 1)
    return first_day, next_month


def effective_prepaid(prepaid: float, cap: float | None, month_overflow: float) -> float:
    """Prepaid balance usable this month given the user's extra-credit cap (None = uncapped)."""
    if cap is None:
        return prepaid
    return min(prepaid, max(0.0, cap - month_overflow))


@dataclass
class AllowanceState:
    allowed: bool
    tier: str
    window_5h_used: float
    window_5h_limit: float
    weekly_used: float
    weekly_limit: float
    prepaid_balance: float
    source: str  # "tier" | "prepaid" | "blocked"
    # When each active window resets (None if no active window of that kind).
    window_5h_resets_at: datetime | None
    weekly_resets_at: datetime | None
    # Monthly extra-credit cap (None = unlimited) and attempted overflow spend this calendar month.
    monthly_extra_credit_cap: float | None = None
    extra_credits_used_this_month: float = 0.0
    # End of the active subscription's paid cycle (None without one, or when the provider's
    # dates are unknown). It moves forward on renewal; it is a lapse date only for a
    # subscription set to cancel.
    current_period_end: datetime | None = None


def used_percent(used: float, limit: float) -> float:
    """Share of a window's allowance spent, 0-100. Overspend (prepaid-covered calls can
    push usage past the cap) clamps at 100; a non-positive limit has no share to report."""
    if limit <= 0:
        return 0.0
    return round(min(100.0, used / limit * 100), 2)


def remaining_allowance(limit: float, used: float) -> float:
    """Spendable room left in a window. Gate and billing split must both use this:
    room the gate honours but the split rounds to zero stops usage accruing, so the
    window never closes."""
    remaining = limit - used
    return remaining if remaining > CREDIT_EPSILON else 0.0


def compute_source(tier: TierConfig, usage_5h: float, usage_weekly: float, prepaid: float) -> str:
    """Decide which path covers the *next* call: tier window, prepaid, or none."""
    within_window = (
        remaining_allowance(tier.window_5h_credits, usage_5h) > 0.0
        and remaining_allowance(tier.weekly_credits, usage_weekly) > 0.0
    )
    if within_window:
        return "tier"
    if prepaid >= PREPAID_MIN:
        return "prepaid"
    return "blocked"


async def open_windows(db: AsyncSession, user_id: uuid.UUID, now: datetime | None = None) -> None:
    """Ensure both fixed windows are open for a user sending a message.

    Creates a window if none exists, or resets an expired one to start now. Active
    windows are left untouched. Flushes; the caller controls the commit.

    Creation is an upsert: two concurrent first-ever calls would otherwise both see
    "no row" (nothing to lock yet) and one would die on the unique constraint,
    rolling back its usage row. The subsequent FOR UPDATE select also serializes
    concurrent billing splits for the same user.
    """
    now = now or datetime.now()
    windows: list[EntitlementWindow] = []
    any_fresh = False
    for kind, duration in WINDOW_DURATIONS.items():
        await db.execute(
            pg_insert(EntitlementWindow)
            .values(id=uuid.uuid4(), user_id=user_id, kind=kind, started_at=now, expires_at=now + duration)
            .on_conflict_do_nothing(constraint="uq_entitlement_window_user_kind")
        )
        window = (
            await db.execute(
                select(EntitlementWindow)
                .where(EntitlementWindow.user_id == user_id, EntitlementWindow.kind == kind)
                .with_for_update()
            )
        ).scalar_one()
        if window.expires_at <= now:
            window.started_at = now
            window.expires_at = now + duration
            window.debt_credits = 0.0
        # else: still active (or just created) — leave it.
        any_fresh = any_fresh or window.started_at == now
        windows.append(window)
    if any_fresh:
        await _apply_window_debt(db, user_id, windows)
    await db.flush()


async def _apply_window_debt(db: AsyncSession, user_id: uuid.UUID, windows: list[EntitlementWindow]) -> None:
    """Move as much of the user's window debt as both windows have room for into them.

    The same amount lands in every window, like a tier-covered call. Debt beyond the room
    stays on the user for the next fresh window. Caller holds the windows' row locks.
    """
    debt = await db.scalar(select(User.window_debt_credits).where(User.id == user_id).with_for_update())
    if not debt or debt <= CREDIT_EPSILON:
        return
    active_tier, _ = await get_active_plan(db, user_id)
    tier = get_tier(active_tier)
    limits = {WINDOW_5H: tier.window_5h_credits, WINDOW_WEEKLY: tier.weekly_credits}
    moved = debt
    for window in windows:
        used = await _usage_since(db, user_id, window.started_at) + window.debt_credits
        moved = min(moved, remaining_allowance(limits[window.kind], used))
    if moved <= 0:
        return
    for window in windows:
        window.debt_credits += moved
    await db.execute(
        update(User).where(User.id == user_id).values(window_debt_credits=User.window_debt_credits - moved)
    )


async def reset_windows(db: AsyncSession, user_id: uuid.UUID | None) -> None:
    """Drop a user's windows so their next message opens fresh ones.

    Called when a plan starts or is upgraded: usage accrued before then (on the old tier,
    or on free while the subscription was lapsed) must not count against the new allowance.
    Not called on a renewal of an already-active plan. Flushes; the caller controls the commit.

    Debt in the active 5h window goes back to the user so the new windows absorb it. Weekly
    debt is not returned: it duplicates debt that earlier 5h windows already absorbed.
    """
    if user_id is None:
        return
    unabsorbed = await db.scalar(
        select(EntitlementWindow.debt_credits).where(
            EntitlementWindow.user_id == user_id,
            EntitlementWindow.kind == WINDOW_5H,
            EntitlementWindow.expires_at > datetime.now(),
        )
    )
    if unabsorbed:
        await db.execute(
            update(User).where(User.id == user_id).values(window_debt_credits=User.window_debt_credits + unabsorbed)
        )
    await db.execute(delete(EntitlementWindow).where(EntitlementWindow.user_id == user_id))
    await db.flush()


async def _active_window(db: AsyncSession, user_id: uuid.UUID, kind: str, now: datetime) -> EntitlementWindow | None:
    window = (
        await db.execute(
            select(EntitlementWindow).where(EntitlementWindow.user_id == user_id, EntitlementWindow.kind == kind)
        )
    ).scalar_one_or_none()
    return window if window and window.expires_at > now else None


async def get_active_plan(db: AsyncSession, user_id: uuid.UUID) -> tuple[str, datetime | None]:
    """Tier and cycle end of the user's active LibertAI subscription; without one, the user's
    ``default_tier`` (NULL => free) and no end.

    The end is nullable even on an active row: activation keeps the subscription when the
    provider's cycle dates can't be read.
    """
    row = (
        await db.execute(
            select(User.default_tier, PlanSubscription.tier, PlanSubscription.current_period_end)
            .outerjoin(PlanSubscription, _active_libertai_subscription_join())
            .where(User.id == user_id)
        )
    ).first()
    if row is None:
        return DEFAULT_TIER, None
    default_tier, sub_tier, period_end = row
    if sub_tier is not None:
        return sub_tier, period_end
    return default_tier or DEFAULT_TIER, None


def _active_libertai_subscription_join() -> ColumnElement[bool]:
    # Conditions live in the ON clause: in WHERE they would drop users without a subscription.
    return and_(
        PlanSubscription.user_id == User.id,
        PlanSubscription.status == "active",
        PlanSubscription.product == PRODUCT_LIBERTAI,
    )


async def _usage_since(db: AsyncSession, user_id: uuid.UUID, cutoff: datetime) -> float:
    """Tier-subsidized credits across a user's chargeable keys (api, cli, chat) since ``cutoff``.

    Sums ``tier_credits_used`` (not ``credits_used``): the portion of a call paid from
    prepaid balance must not drain the window allowance.
    """
    total = (
        await db.execute(
            select(sql_func.coalesce(sql_func.sum(InferenceCall.tier_credits_used), 0.0))
            .join(ApiKeyDB, InferenceCall.api_key_id == ApiKeyDB.id)
            .where(
                ApiKeyDB.user_id == user_id,
                ApiKeyDB.type.in_(CHARGEABLE_KEY_TYPES),
                InferenceCall.used_at >= cutoff,
            )
        )
    ).scalar()
    return float(total or 0.0)


async def _prepaid_balance(db: AsyncSession, user_id: uuid.UUID) -> float:
    total = (
        await db.execute(
            select(sql_func.coalesce(sql_func.sum(CreditTransaction.amount_left), 0.0)).where(
                CreditTransaction.user_id == user_id,
                CreditTransaction.is_active == True,
                CreditTransaction.status == CreditTransactionStatus.completed,
            )
        )
    ).scalar()
    return float(total or 0.0)


async def window_usage_by_users(
    db: AsyncSession, user_ids: set[uuid.UUID], kind: str, now: datetime
) -> dict[uuid.UUID, float]:
    """Batched tier-subsidized usage within each user's *active* window of ``kind``
    (avoids N+1 at the gateway). Sums ``tier_credits_used`` — prepaid-paid usage
    doesn't drain the allowance.

    Users with no active window are absent from the result (treated as 0 used).

    The sum runs per key in a LATERAL subquery so ``(api_key_id, used_at >= started_at)``
    is a range scan on ``ix_inference_calls_api_key_id_used_at``. As a flat join the
    ``used_at`` bound comes from a join column the planner can't push into the index, and
    it parallel-seq-scanned all of ``inference_calls`` on every usage report (2026-10-24).
    """
    if not user_ids:
        return {}
    window = (
        select(EntitlementWindow.user_id, EntitlementWindow.started_at, EntitlementWindow.debt_credits)
        .where(
            EntitlementWindow.user_id.in_(user_ids),
            EntitlementWindow.kind == kind,
            EntitlementWindow.expires_at > now,
        )
        .subquery()
    )
    key_usage = (
        select(sql_func.coalesce(sql_func.sum(InferenceCall.tier_credits_used), 0.0).label("used"))
        .where(
            InferenceCall.api_key_id == ApiKeyDB.id,
            InferenceCall.used_at >= window.c.started_at,
        )
        .lateral()
    )
    rows = (
        await db.execute(
            select(ApiKeyDB.user_id, sql_func.sum(key_usage.c.used), window.c.debt_credits)
            .select_from(window)
            .join(
                ApiKeyDB,
                and_(
                    ApiKeyDB.user_id == window.c.user_id,
                    ApiKeyDB.type.in_(CHARGEABLE_KEY_TYPES),
                ),
            )
            .join(key_usage, true())
            .group_by(ApiKeyDB.user_id, window.c.debt_credits)
        )
    ).all()
    return {row[0]: float(row[1]) + float(row[2]) for row in rows}


async def month_overflow_by_users(db: AsyncSession, user_ids: set[uuid.UUID], now: datetime) -> dict[uuid.UUID, float]:
    """Batched attempted-overflow spend (credits_used - tier_credits_used) per user this
    calendar month, across chargeable keys. Rows record full overflow even when the partial
    deduction captured less, so this is conservative. Absent users => 0.
    """
    if not user_ids:
        return {}
    first_day, next_month = current_month_bounds(now)
    conditions = [
        ApiKeyDB.user_id.in_(user_ids),
        ApiKeyDB.type.in_(CHARGEABLE_KEY_TYPES),
        InferenceCall.used_at >= first_day,
        InferenceCall.used_at < next_month,
    ]
    # The shared anonymous chat key is chargeable-typed but never user-billed.
    if config.LIBERTAI_CHAT_API_KEY:
        conditions.append(ApiKeyDB.key != config.LIBERTAI_CHAT_API_KEY)
    rows = (
        await db.execute(
            select(
                ApiKeyDB.user_id,
                sql_func.coalesce(sql_func.sum(InferenceCall.credits_used - InferenceCall.tier_credits_used), 0.0),
            )
            .join(InferenceCall, InferenceCall.api_key_id == ApiKeyDB.id)
            .where(*conditions)
            .group_by(ApiKeyDB.user_id)
        )
    ).all()
    return {row[0]: float(row[1]) for row in rows}


async def spend_since(db: AsyncSession, user_id: uuid.UUID, cutoffs: dict[str, datetime]) -> dict[str, float]:
    """Credits charged across a user's chargeable keys since each named cutoff, in one query."""
    # The lower bound lets the (api_key_id, used_at) index skip history older than every cutoff.
    conditions = [
        ApiKeyDB.user_id == user_id,
        ApiKeyDB.type.in_(CHARGEABLE_KEY_TYPES),
        InferenceCall.used_at >= min(cutoffs.values()),
    ]
    # The shared anonymous chat key is chargeable-typed but never user-billed.
    if config.LIBERTAI_CHAT_API_KEY:
        conditions.append(ApiKeyDB.key != config.LIBERTAI_CHAT_API_KEY)
    columns = [
        sql_func.coalesce(sql_func.sum(InferenceCall.credits_used).filter(InferenceCall.used_at >= cutoff), 0.0).label(
            name
        )
        for name, cutoff in cutoffs.items()
    ]
    row = (
        await db.execute(
            select(*columns)
            .select_from(InferenceCall)
            .join(ApiKeyDB, InferenceCall.api_key_id == ApiKeyDB.id)
            .where(*conditions)
        )
    ).one()
    return {name: float(row._mapping[name]) for name in cutoffs}


async def key_month_usage(db: AsyncSession, api_key_id: uuid.UUID, now: datetime) -> float:
    """Credits a key used this calendar month: the figure its ``monthly_limit`` is enforced against."""
    first_day, next_month = current_month_bounds(now)
    usage = await db.scalar(
        select(sql_func.coalesce(sql_func.sum(InferenceCall.credits_used), 0.0)).where(
            InferenceCall.api_key_id == api_key_id,
            InferenceCall.used_at >= first_day,
            InferenceCall.used_at < next_month,
        )
    )
    return float(usage or 0.0)


async def monthly_charge_room(
    db: AsyncSession, user_id: uuid.UUID, api_key: ApiKeyDB, tier_covered: float, now: datetime
) -> float | None:
    """Most overflow a call may still charge this month under the user's extra-credit cap
    and the key's ``monthly_limit`` (None = neither is set).

    Must run before the call's own usage row is added, or it counts against itself.
    """
    rooms: list[float] = []
    cap = await db.scalar(select(User.monthly_extra_credit_cap).where(User.id == user_id))
    if cap is not None:
        month_overflow = (await month_overflow_by_users(db, {user_id}, now)).get(user_id, 0.0)
        rooms.append(cap - month_overflow)
    if api_key.monthly_limit is not None:
        # The key limit counts all usage, so the tier-covered part of this call uses room too.
        rooms.append(api_key.monthly_limit - await key_month_usage(db, api_key.id, now) - tier_covered)
    return max(0.0, min(rooms)) if rooms else None


async def active_tiers_by_users(db: AsyncSession, user_ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    """Batched ``get_active_plan`` tier per user: active LibertAI subscription, else
    ``default_tier`` (NULL => free). Unknown user ids are absent."""
    if not user_ids:
        return {}
    rows = (
        await db.execute(
            select(User.id, User.default_tier, PlanSubscription.tier)
            .outerjoin(PlanSubscription, _active_libertai_subscription_join())
            .where(User.id.in_(user_ids))
        )
    ).all()
    return {user_id: sub_tier or default_tier or DEFAULT_TIER for user_id, default_tier, sub_tier in rows}


async def get_allowance_state(
    db: AsyncSession, user_id: uuid.UUID, now: datetime | None = None, include_cap: bool = True
) -> AllowanceState:
    """``include_cap=False`` skips the cap fetch + month-overflow aggregate for callers
    that only need the window fields (the per-call billing split) — the cap then reads
    as unlimited in the returned state."""
    now = now or datetime.now()
    active_tier, current_period_end = await get_active_plan(db, user_id)
    tier = get_tier(active_tier)

    window_5h = await _active_window(db, user_id, WINDOW_5H, now)
    window_weekly = await _active_window(db, user_id, WINDOW_WEEKLY, now)
    usage_5h = await _usage_since(db, user_id, window_5h.started_at) + window_5h.debt_credits if window_5h else 0.0
    usage_weekly = (
        await _usage_since(db, user_id, window_weekly.started_at) + window_weekly.debt_credits
        if window_weekly
        else 0.0
    )
    prepaid = await _prepaid_balance(db, user_id)

    cap: float | None = None
    month_overflow = 0.0
    if include_cap:
        user = await db.get(User, user_id)
        cap = user.monthly_extra_credit_cap if user else None
        # Skip the month aggregate for uncapped users: this runs on request paths.
        if cap is not None:
            month_overflow = (await month_overflow_by_users(db, {user_id}, now)).get(user_id, 0.0)

    source = compute_source(tier, usage_5h, usage_weekly, effective_prepaid(prepaid, cap, month_overflow))

    return AllowanceState(
        allowed=source != "blocked",
        tier=tier.name,
        window_5h_used=usage_5h,
        window_5h_limit=tier.window_5h_credits,
        weekly_used=usage_weekly,
        weekly_limit=tier.weekly_credits,
        prepaid_balance=prepaid,
        source=source,
        window_5h_resets_at=window_5h.expires_at if window_5h else None,
        weekly_resets_at=window_weekly.expires_at if window_weekly else None,
        monthly_extra_credit_cap=cap,
        extra_credits_used_this_month=month_overflow,
        current_period_end=current_period_end,
    )
