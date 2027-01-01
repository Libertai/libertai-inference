from enum import Enum

from pydantic import BaseModel


class TokenStats(BaseModel):
    """Stats about token usage for the current month."""

    inference_calls: int
    total_tokens: int
    input_tokens: int
    output_tokens: int
    credits_used: float


class DashboardStats(BaseModel):
    """Dashboard statistics for a user."""

    address: str
    monthly_usage: dict[str, float]
    current_month: TokenStats


class UsageByEntity(BaseModel):
    """Usage statistics grouped by model or API key."""

    name: str
    calls: int
    total_tokens: int
    cost: float


class DailyTokens(BaseModel):
    """Input, output and cached tokens for a single day."""

    input_tokens: int
    output_tokens: int
    # Subset of input_tokens, not an addition to them.
    cached_tokens: int


class UsageStats(BaseModel):
    """Detailed usage statistics for a date range."""

    inference_calls: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    cost: float
    daily_usage: dict[str, DailyTokens]
    usage_by_model: list[UsageByEntity]
    usage_by_api_key: list[UsageByEntity]


class CreditsUsage(BaseModel):
    credits_used: float
    used_at: str
    model_name: str


class GlobalCreditsStats(BaseModel):
    """Credit usage statistics for a date range."""

    total_credits_used: float
    credits_usage: list[CreditsUsage]


class ModelApiUsage(BaseModel):
    model_name: str
    used_at: str
    call_count: int


class GlobalApiStats(BaseModel):
    """Api usage statistics for a date range."""

    total_calls: int
    api_usage: list[ModelApiUsage]


class Call(BaseModel):
    date: str
    nb_input_tokens: int
    nb_output_tokens: int
    nb_cached_tokens: int
    model_name: str


class GlobalTokensStats(BaseModel):
    total_input_tokens: int
    total_output_tokens: int
    total_cached_tokens: int
    calls: list[Call]


class ChatCallUsage(BaseModel):
    model_name: str
    used_at: str
    call_count: int


class GlobalChatCallsStats(BaseModel):
    """Chat API calls statistics for a date range."""

    total_calls: int
    chat_usage: list[ChatCallUsage]


class ChatTokenUsage(BaseModel):
    date: str
    nb_input_tokens: int
    nb_output_tokens: int
    nb_cached_tokens: int
    model_name: str


class GlobalChatTokensStats(BaseModel):
    """Chat token usage statistics for a date range."""

    total_input_tokens: int
    total_output_tokens: int
    total_cached_tokens: int
    token_usage: list[ChatTokenUsage]


class GlobalSummaryStats(BaseModel):
    """Global summary statistics across all key types."""

    total_requests: int
    total_input_tokens: int
    total_output_tokens: int


class DailyActiveUsers(BaseModel):
    """Number of distinct users active on a single day."""

    date: str
    active_users: int


class DailyTierActiveUsers(BaseModel):
    """Distinct users active on a single day within one subscription segment."""

    date: str
    tier: str
    active_users: int


class GlobalUsersStats(BaseModel):
    """Distinct-user (DAU) statistics for a date range.

    ``total_unique_users`` counts distinct users over the whole range (NOT the sum of
    the daily counts, since a user active on several days is counted once).
    """

    total_unique_users: int
    daily_active_users: list[DailyActiveUsers]
    daily_active_users_by_tier: list[DailyTierActiveUsers] = []


class UsersWindow(str, Enum):
    """Rolling window for active-user counts: DAU (day), WAU (week), MAU (month)."""

    day = "day"
    week = "week"
    month = "month"

    @property
    def days(self) -> int:
        return {"day": 1, "week": 7, "month": 30}[self.value]


class SegmentMessageUsage(BaseModel):
    """Chat messages on a single day for one subscription segment."""

    date: str
    segment: str  # "anonymous" | "free" | "go" | "plus" | "max"
    message_count: int


class GlobalSegmentMessagesStats(BaseModel):
    """Chat messages per subscription segment over a date range.

    Sourced from ``chat_requests`` (the full chat history, predating metering), so legacy and
    current messages share one continuous series. Segment is the sender's CURRENT tier — anon
    (shared key), free (no paid sub), or the paid tier (go/plus/max). Historical tier at send
    time isn't recorded, so a user's past messages are attributed to their tier today.
    """

    total_messages: int
    messages: list[SegmentMessageUsage]


class SegmentCallUsage(BaseModel):
    """Inference calls on a single day for one subscription segment."""

    date: str
    segment: str  # "free" | "go" | "plus" | "max"
    call_count: int


class GlobalSegmentCallsStats(BaseModel):
    """Inference calls per subscription segment over a date range (api/cli key types).

    Segment is the caller's CURRENT active paid tier (go/plus/max) or "free" — no anonymous
    bucket, since api/cli use per-user keys. Historical tier at call time isn't recorded, so a
    user's past calls are attributed to their tier today, mirroring the messages-by-segment caveat.
    """

    total_calls: int
    calls: list[SegmentCallUsage]


class CreditsConsumptionDay(BaseModel):
    """Credits consumed on a single day, split by what covered them."""

    date: str
    tier_credits: float  # covered by the subscription entitlement window
    prepaid_credits: float  # overflow drawn from the prepaid balance


class TierCreditsDay(BaseModel):
    """Entitlement-covered credits consumed on a single day by users who were on one tier that day."""

    date: str
    tier: str  # "free" | "go" | "plus" | "max"
    credits: float  # tier_credits_used: the portion the entitlement window covered


class GlobalCreditsConsumptionStats(BaseModel):
    """Credit consumption over a date range (api/cli/chat keys), tier-covered vs prepaid.

    ``daily_by_tier`` splits the tier-covered portion by the tier the user held THAT day
    (historical attribution via subscription event replay), including a ``free`` bucket for users
    with no paid subscription (free carries its own weekly entitlement). It totals
    ``tier_credits_used``, so it sums to ``total_tier_credits`` and excludes prepaid spend.
    """

    total_credits: float
    total_tier_credits: float
    total_prepaid_credits: float
    daily: list[CreditsConsumptionDay]
    daily_by_tier: list[TierCreditsDay]


class TierSubscribers(BaseModel):
    tier: str
    active_subscribers: int


class GlobalSubscriptionsStats(BaseModel):
    """Current snapshot of the user base by segment.

    Subscriptions cover all usage (chat/API/CLI), so this is a user-segmentation view, not a
    chat metric: paid subscribers per tier, registered free users (no active paid sub), and
    anonymous users (distinct IPs that have used logged-out chat).
    """

    subscribers_by_tier: list[TierSubscribers]
    total_paid_subscribers: int
    free_users: int
    anonymous_users: int


class GlobalUserBaseActivityStats(BaseModel):
    """Range-scoped user-base activity for the subscriptions cards.

    ``anonymous_active_users`` approximates logged-out chat IPs active in the range: only each
    IP's latest usage window survives (one row per IP, reset in place), so IPs whose last
    window predates the range are missed for historical ranges.
    """

    anonymous_active_users: int
    free_active_users: int


class TierSubscribersDay(BaseModel):
    """Active paid subscribers in one tier on a single day."""

    date: str
    tier: str  # "go" | "plus" | "max"
    active_subscribers: int


class GlobalSubscribersOverTimeStats(BaseModel):
    """Active paid subscribers per tier for each day in a date range.

    A subscription counts toward a day if it had started (``created_at``) on or before that day and
    had not yet ended — active/overdue subs run to today, cancelled/expired ones end on their last
    update. Tier is the subscription's CURRENT tier (historical tier changes aren't recorded),
    mirroring the messages-by-segment caveat.
    """

    daily: list[TierSubscribersDay]


class TierPrice(BaseModel):
    """A tier's price and the weekly credit allowance it grants."""

    tier: str
    monthly_price: float
    weekly_credits: float


class TierEconomicsDay(BaseModel):
    """One tier's subscriber count and plan-covered credit draw on a single day."""

    date: str
    tier: str  # "go" | "plus" | "max"
    active_subscribers: int
    credits: float  # tier_credits_used: the portion the entitlement window covered


class GlobalTierEconomicsStats(BaseModel):
    """Per-tier subscribers and plan-covered credit draw per day, for value-for-price analysis.

    ``credits`` is ``tier_credits_used`` — the value a subscriber pulled out of their PLAN.
    Prepaid overflow is excluded: the user paid for that separately, so charging it against the
    subscription would double-count it.

    Spans ALL providers (Revolut and the credits rail), unlike the Revolut-only MRR series: this
    measures value-for-price, and a credits-rail subscriber pays the same tier price.

    Ratios and cumulative sums are deliberately NOT computed here — the client derives them, so
    new chart lenses need no API change.
    """

    daily: list[TierEconomicsDay]
    tier_prices: list[TierPrice]


class SubscriptionStatusFilter(str, Enum):
    """Status filter for the latest-subscribers list. ``all`` includes every status;
    omitting the filter defaults to everything EXCEPT unpaid checkouts (``pending``,
    ``pending_upgrade``)."""

    all = "all"
    active = "active"
    pending = "pending"
    overdue = "overdue"
    cancelled = "cancelled"
    expired = "expired"
    pending_upgrade = "pending_upgrade"


class SubscriberWindowUsage(BaseModel):
    """Fill level of one entitlement window, in credits plus the derived share.

    ``limit`` of 0 means the tier grants no allowance for this window; ``percent`` is then 0.
    """

    used: float
    limit: float
    percent: float  # 0-100, clamped


class LatestSubscriber(BaseModel):
    """A single recent plan subscription with a human-friendly label for its user.

    ``user_label`` is ``display_name (contact)`` when the user set a name, else the bare
    ``contact`` (contact resolves email > wallet address > user id).

    The window fields measure the user's live entitlement consumption against the tier they
    are on *now* (their active subscription, else free), which is not the row's ``tier`` for
    an ended subscription. A user with no open window of a kind reads as 0 used.
    """

    user_label: str
    tier: str
    status: str
    provider: str
    is_trial: bool
    cancel_at_period_end: bool
    created_at: str  # ISO date-time
    current_period_end: str | None
    window_5h: SubscriberWindowUsage
    weekly: SubscriberWindowUsage


class GlobalLatestSubscribersStats(BaseModel):
    """Most recent plan subscriptions across all providers, newest first.

    ``total`` is the count of ALL rows matching the status filter (ignoring ``limit``),
    so callers can show "showing N of total".
    """

    subscribers: list[LatestSubscriber]
    total: int


class SubscriptionActivityType(str, Enum):
    """Human-facing subscription lifecycle events for the activity feed."""

    subscribed = "subscribed"
    renewed = "renewed"
    upgraded = "upgraded"
    downgraded = "downgraded"
    cancelled = "cancelled"
    churned = "churned"
    payment_failed = "payment_failed"


class SubscriptionActivityEvent(BaseModel):
    """One lifecycle event, mapped from the raw event log to a human-facing type.

    ``tier`` is the resulting tier; for upgrades/downgrades ``from_tier`` is the prior tier
    (render as "from_tier -> tier").
    """

    created_at: str  # ISO date-time
    type: SubscriptionActivityType
    user_label: str
    tier: str
    from_tier: str | None = None
    provider: str


class GlobalSubscriptionActivityStats(BaseModel):
    """Recent subscription lifecycle events across all providers, newest first.

    ``events`` is one offset/limit page of the mapped stream; ``total`` counts every mapped
    event matching the type filter, so clients can render page controls.
    """

    events: list[SubscriptionActivityEvent]
    total: int


class MrrByTier(BaseModel):
    tier: str
    mrr: float


class MrrDay(BaseModel):
    date: str
    mrr: float


class TopupDay(BaseModel):
    """Completed Revolut credit purchases on a single day."""

    date: str
    amount: float


class GlobalSubscriptionsRevenueStats(BaseModel):
    """MRR on both paid rails, nominal and currency-blind; trials excluded. Event-replayed history.

    The two rails are reported separately because they are denominated differently: ``current_mrr``
    and ``daily`` are Revolut card charges, ``credits_mrr`` and ``credits_daily`` are subscriptions
    billed by deducting prepaid credits. Summing them is the client's call.

    The credits series counts only subscribers whose credits were **bought** — see
    ``StatsService._paid_credits_subscriptions`` for the exclusions. Without them the figure is
    dominated by granted credits: at time of writing 5 of 21 live credits subscriptions were
    voucher-funded and carried 79% of the rail's nominal MRR.

    A subscription earns no MRR from the day a cycle fails to bill until the day a retry covers it;
    one that never recovers earns nothing for the rest of its life, though it still churns on its
    cancellation day rather than on the failure.

    ``topups_daily`` covers completed Revolut credit purchases, excluding ``upgrade_remainder``
    grants and pending checkouts. Its window is widened back to the first day of ``start_date``'s
    calendar month so the client can draw a correct month-to-date line for a mid-month range.

    ``x402_daily`` is what x402 payers were charged per day, over the same widened window.
    """

    current_mrr: float
    mrr_by_tier: list[MrrByTier]
    daily: list[MrrDay]
    credits_mrr: float
    credits_mrr_by_tier: list[MrrByTier]
    credits_daily: list[MrrDay]
    topups_daily: list[TopupDay]
    total_topups: float
    x402_daily: list[TopupDay]
    total_x402: float


class TopupRow(BaseModel):
    """One completed Revolut credit purchase.

    ``subscription``: the buyer's current sub tier (active/overdue), "past" when only ended
    subs exist, None when they never subscribed. ``used``: credits already consumed from
    this purchase (amount - amount_left).
    """

    created_at: str
    user_label: str
    amount: float
    used: float
    subscription: str | None


class GlobalTopupsStats(BaseModel):
    """One page of completed Revolut topups in a range; ``total`` counts all matching rows."""

    total: int
    topups: list[TopupRow]


class ChurnWeek(BaseModel):
    week_start: str  # Monday, YYYY-MM-DD
    new: int
    churned: int
    net: int


class GlobalSubscriptionsChurnStats(BaseModel):
    """Revolut, non-trial. new = first activations (upgrade replacements excluded);
    churned = real terminations (cancelled/expired/finished; upgrades excluded)."""

    weekly: list[ChurnWeek]
    total_new: int
    total_churned: int


class TopUsageRow(BaseModel):
    """One row of the top-users-by-usage table.

    ``plan`` is the consumer's current plan: active LibertAI subscription tier, else
    ``default_tier`` (``payg``) or ``free``; ``liberclaw`` for liberclaw identities.

    ``api_key_label`` identifies the key without exposing key material: a masked
    ``prefix…suffix`` window into the raw key. When grouping by user (one row per user)
    the key column is None.
    """

    rank: int
    user_label: str
    plan: str
    api_key_label: str | None
    credits_spent: float
    calls: int
    account_created_at: str | None
    api_key_created_at: str | None


class GlobalTopUsageStats(BaseModel):
    """Top usage consumers for a date range, ranked by credits spent.

    ``total`` counts rows after grouping (distinct users or keys), so the client can render
    an "N of M" footer.
    """

    rows: list[TopUsageRow]
    total: int


class ActiveUserRow(BaseModel):
    """One user with at least one call in the range, one row per page.

    ``first/last_active_at``: min/max over the user's calls in the range; None only
    if the aggregate somehow yielded no timestamp (never in practice — a GROUP BY
    over existing rows can't produce NULL min/max).
    """

    user_label: str
    plan: str
    credits_spent: float
    calls: int
    first_active_at: str | None
    last_active_at: str | None
    account_created_at: str | None


class GlobalActiveUsersStats(BaseModel):
    """Paginated list of account users active in a date range.

    Users are the union across inference (api/cli) and chat, deduplicated by
    account. Liberclaw identities (liberclaw_users, not account users) and
    anonymous x402 traffic have no account identity, so they are not listed.
    """

    users: list[ActiveUserRow]
    total: int
