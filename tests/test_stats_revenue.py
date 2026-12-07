import uuid
from datetime import date, datetime

import pytest
from sqlalchemy import delete, select

from src.interfaces.credits import CreditTransactionProvider, CreditTransactionStatus
from src.models.base import AsyncSessionLocal
from src.models.credit_transaction import CreditTransaction
from src.models.plan_subscription import PlanSubscription
from src.models.user import User
from src.services.auth_tokens import create_access_token
from src.services.stats import StatsService


class FakeSub:
    def __init__(self, tier: str):
        self.id = uuid.uuid4()
        self.user_id = uuid.uuid4()
        self.tier = tier


class FakeEvent:
    def __init__(self, event_type: str, created_at: datetime, metadata: dict | None = None):
        self.event_type = event_type
        self.created_at = created_at
        self.metadata_json = metadata


def _timeline(sub, events):
    return StatsService._replay_subscription_timelines([sub], {sub.id: events})[0]


def test_replay_basic_lifecycle():
    sub = FakeSub(tier="plus")
    t = _timeline(
        sub,
        [
            FakeEvent("created", datetime(2026, 1, 1), {"tier": "plus"}),
            FakeEvent("activated", datetime(2026, 1, 2)),
            FakeEvent("activated", datetime(2026, 2, 2)),  # renewal: window start = FIRST activated
            FakeEvent("cancelled", datetime(2026, 3, 10)),
        ],
    )
    assert t["activated_on"] == date(2026, 1, 2)
    assert t["ended_on"] == date(2026, 3, 10)
    assert t["tier_changes"] == [(date(2026, 1, 2), "plus")]


def test_replay_downgrade_changes_tier_at_event_time():
    sub = FakeSub(tier="go")  # current row tier is post-downgrade
    t = _timeline(
        sub,
        [
            FakeEvent("created", datetime(2026, 1, 1), {"tier": "plus"}),
            FakeEvent("activated", datetime(2026, 1, 1)),
            FakeEvent("downgraded", datetime(2026, 2, 1), {"from": "plus", "to": "go"}),
        ],
    )
    assert t["ended_on"] is None
    assert t["tier_changes"] == [(date(2026, 1, 1), "plus"), (date(2026, 2, 1), "go")]


def test_replay_upgrade_termination_and_never_activated():
    old = FakeSub(tier="go")
    t_old = _timeline(
        old,
        [
            FakeEvent("created", datetime(2026, 1, 1), {"tier": "go"}),
            FakeEvent("activated", datetime(2026, 1, 1)),
            FakeEvent("cancelled_for_upgrade", datetime(2026, 2, 1)),
        ],
    )
    assert t_old["ended_on"] == date(2026, 2, 1)

    abandoned = FakeSub(tier="max")
    t_ab = _timeline(abandoned, [FakeEvent("created", datetime(2026, 1, 5), {"tier": "max"})])
    assert t_ab["activated_on"] is None  # contributes 0 MRR


def test_mrr_from_timelines():
    # go = $8, plus = $20 (src/subscription_tiers.py)
    sub = FakeSub(tier="go")
    timelines = [
        {
            "user_id": sub.user_id,
            "activated_on": date(2026, 1, 1),
            "ended_on": date(2026, 1, 3),
            "tier_changes": [(date(2026, 1, 1), "plus")],
        }
    ]
    daily = StatsService._mrr_daily(timelines, date(2026, 1, 1), date(2026, 1, 4))
    assert [(d.date, d.mrr) for d in daily] == [
        ("2026-01-01", 20.0),
        ("2026-01-02", 20.0),
        ("2026-01-03", 0.0),  # ended_on is exclusive: terminated that day
        ("2026-01-04", 0.0),
    ]


def test_mrr_upgrade_pair_no_double_count():
    # same user: old "go" sub cancelled_for_upgrade on the upgrade day, new "max" sub activated that same day.
    user_id = uuid.uuid4()
    timelines = [
        {
            "user_id": user_id,
            "activated_on": date(2026, 1, 1),
            "ended_on": date(2026, 1, 10),
            "tier_changes": [(date(2026, 1, 1), "go")],
        },
        {
            "user_id": user_id,
            "activated_on": date(2026, 1, 10),
            "ended_on": None,
            "tier_changes": [(date(2026, 1, 10), "max")],
        },
    ]
    daily = StatsService._mrr_daily(timelines, date(2026, 1, 9), date(2026, 1, 11))
    assert [(d.date, d.mrr) for d in daily] == [
        ("2026-01-09", 8.0),
        ("2026-01-10", 100.0),  # old row's ended_on is exclusive: contributes 0 on the upgrade day
        ("2026-01-11", 100.0),
    ]


def test_mrr_downgrade_dollar_amounts():
    sub = FakeSub(tier="go")
    timelines = [
        {
            "user_id": sub.user_id,
            "activated_on": date(2026, 1, 1),
            "ended_on": None,
            "tier_changes": [(date(2026, 1, 1), "plus"), (date(2026, 2, 1), "go")],
        }
    ]
    daily = StatsService._mrr_daily(timelines, date(2026, 1, 31), date(2026, 2, 1))
    assert [(d.date, d.mrr) for d in daily] == [
        ("2026-01-31", 20.0),
        ("2026-02-01", 8.0),
    ]


def test_topups_window_starts_at_first_of_month():
    assert StatsService._topups_window_start(date(2026, 7, 5)) == date(2026, 7, 1)
    assert StatsService._topups_window_start(date(2026, 7, 1)) == date(2026, 7, 1)
    assert StatsService._topups_window_start(date(2026, 12, 31)) == date(2026, 12, 1)


async def _mk_staff_headers(db) -> dict:
    u = User(email=f"revenue-staff-{uuid.uuid4().hex}@example.com")
    u.is_libertai_staff = True
    db.add(u)
    await db.flush()
    return {"Authorization": f"Bearer {create_access_token(u.id)}"}


@pytest.mark.asyncio
async def test_topups_daily_widens_but_total_topups_stays_in_range(async_client):
    """topups_daily reaches back to the 1st of start_date's month (MTD line needs it); total_topups
    must only sum days inside [start_date, end_date]. A single query feeds both -- narrowing the
    fetch or widening the sum would silently break one of the two."""
    before_range = date(2099, 9, 5)  # same month, before start_date: in topups_daily, NOT in total
    in_range = date(2099, 9, 10)
    start_date, end_date = date(2099, 9, 8), date(2099, 9, 10)
    txn_ids: list[uuid.UUID] = []
    user_ids: list[uuid.UUID] = []
    async with AsyncSessionLocal() as db:
        user = User(email=f"revenue-{uuid.uuid4().hex}@example.com")
        db.add(user)
        await db.flush()
        user_ids.append(user.id)

        for day, amount in ((before_range, 15.0), (in_range, 25.0)):
            txn = CreditTransaction(
                user_id=user.id,
                amount=amount,
                amount_left=amount,
                provider=CreditTransactionProvider.revolut,
                status=CreditTransactionStatus.completed,
            )
            txn.created_at = datetime.combine(day, datetime.min.time().replace(hour=12))
            db.add(txn)
            await db.flush()
            txn_ids.append(txn.id)

        headers = await _mk_staff_headers(db)
        await db.commit()

    try:
        resp = await async_client.get(
            f"/stats/global/subscriptions/revenue?start_date={start_date}&end_date={end_date}", headers=headers
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        amounts_by_date = {d["date"]: d["amount"] for d in body["topups_daily"]}
        assert amounts_by_date.get(before_range.strftime("%Y-%m-%d")) == pytest.approx(15.0)
        assert amounts_by_date.get(in_range.strftime("%Y-%m-%d")) == pytest.approx(25.0)
        assert body["total_topups"] == pytest.approx(25.0)  # excludes the pre-range day
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(CreditTransaction).where(CreditTransaction.id.in_(txn_ids)))
            await db.execute(delete(User).where(User.id.in_(user_ids)))
            await db.commit()


@pytest.mark.asyncio
async def test_paid_credits_subscriptions_excludes_granted_and_staff():
    """The credits rail bills by deducting credits, so a granted balance yields MRR nobody paid.
    Vouchers dominate it in practice -- one voucher-funded ``max`` sub outweighs twelve real ``go``
    subscribers -- so a miss here is not a rounding error.

    Asserts on subscriber identity rather than a summed MRR: the totals move with whatever else
    the suite has left in the database, the membership of this set does not."""
    user_ids: list[uuid.UUID] = []

    async with AsyncSessionLocal() as db:
        paid = User(email=f"credits-paid-{uuid.uuid4().hex}@example.com")
        vouchered = User(email=f"credits-voucher-{uuid.uuid4().hex}@example.com")
        staff = User(email=f"credits-staff-{uuid.uuid4().hex}@example.com")
        staff.is_libertai_staff = True
        fiat = User(email=f"credits-fiat-{uuid.uuid4().hex}@example.com")
        db.add_all([paid, vouchered, staff, fiat])
        await db.flush()
        user_ids += [paid.id, vouchered.id, staff.id, fiat.id]

        for owner in (paid, vouchered, staff):
            db.add(PlanSubscription(user_id=owner.id, tier="plus", provider="credits", status="active"))
        # A voucher on a card subscriber must not touch the fiat rail: there the cash is the charge.
        db.add(PlanSubscription(user_id=fiat.id, tier="plus", provider="revolut", status="active"))

        # The staff account is voucher-free on purpose: it must be excluded on its own merits,
        # not because it happens to hold a grant.
        for owner, provider in (
            (paid, CreditTransactionProvider.thirdweb),
            (vouchered, CreditTransactionProvider.voucher),
            (fiat, CreditTransactionProvider.voucher),
        ):
            db.add(
                CreditTransaction(
                    user_id=owner.id,
                    amount=20.0,
                    amount_left=0.0,
                    provider=provider,
                    status=CreditTransactionStatus.completed,
                )
            )
        await db.commit()

    try:
        async with AsyncSessionLocal() as db:
            selected = {s.user_id for s in await StatsService._paid_credits_subscriptions(db)}
        assert paid.id in selected
        assert vouchered.id not in selected
        assert staff.id not in selected
        assert fiat.id not in selected  # revolut row: never on this rail regardless of its voucher
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(User).where(User.id.in_(user_ids)))
            await db.commit()


TOPUPS_START, TOPUPS_END = date(2020, 2, 1), date(2020, 2, 28)


async def _seed_topups():
    """Idempotent: unique external_reference per row, skip if already seeded."""
    async with AsyncSessionLocal() as db:
        existing = (
            await db.execute(
                select(CreditTransaction).where(CreditTransaction.external_reference == "revolut:test-table-1")
            )
        ).scalar_one_or_none()
        if existing:
            return

        user = User(email=f"revenue-topups-{uuid.uuid4().hex}@example.com")
        user_past = User(email=f"revenue-topups-past-{uuid.uuid4().hex}@example.com")
        user_never = User(email=f"revenue-topups-never-{uuid.uuid4().hex}@example.com")
        db.add_all([user, user_past, user_never])
        await db.flush()

        # user: live sub; user_past: only an ended sub; user_never: no sub row at all.
        db.add(PlanSubscription(user_id=user.id, tier="go", provider="revolut", status="active"))
        db.add(PlanSubscription(user_id=user_past.id, tier="plus", provider="revolut", status="cancelled"))

        rows = [
            # (user, amount, amount_left, provider, status, ref, day)
            (
                user,
                10.0,
                4.0,
                CreditTransactionProvider.revolut,
                CreditTransactionStatus.completed,
                "revolut:test-table-1",
                date(2020, 2, 1),
            ),
            (
                user,
                20.0,
                20.0,
                CreditTransactionProvider.revolut,
                CreditTransactionStatus.completed,
                "revolut:test-table-2",
                date(2020, 2, 2),
            ),
            (
                user,
                99.0,
                99.0,
                CreditTransactionProvider.revolut,
                CreditTransactionStatus.pending,
                "revolut:test-table-3",
                date(2020, 2, 3),
            ),
            (
                user,
                50.0,
                50.0,
                CreditTransactionProvider.revolut,
                CreditTransactionStatus.completed,
                "upgrade_remainder:test-x",
                date(2020, 2, 4),
            ),
            (
                user,
                30.0,
                30.0,
                CreditTransactionProvider.voucher,
                CreditTransactionStatus.completed,
                "voucher:test-table-5",
                date(2020, 2, 5),
            ),
            (
                user_past,
                5.0,
                0.0,
                CreditTransactionProvider.revolut,
                CreditTransactionStatus.completed,
                "revolut:test-table-6",
                date(2020, 2, 6),
            ),
            (
                user_never,
                1.0,
                1.0,
                CreditTransactionProvider.revolut,
                CreditTransactionStatus.completed,
                "revolut:test-table-7",
                date(2020, 2, 7),
            ),
        ]
        for owner, amount, amount_left, provider, status, ref, day in rows:
            txn = CreditTransaction(
                user_id=owner.id,
                amount=amount,
                amount_left=amount_left,
                provider=provider,
                status=status,
                external_reference=ref,
            )
            txn.created_at = datetime.combine(day, datetime.min.time().replace(hour=12))
            db.add(txn)
        await db.commit()


@pytest.mark.asyncio
async def test_revenue_topups_table():
    await _seed_topups()

    stats = await StatsService.get_global_revenue_topups(TOPUPS_START, TOPUPS_END)
    assert stats.total == 4
    # Newest first; excluded: pending, upgrade_remainder, non-revolut.
    assert [t.amount for t in stats.topups] == [1.0, 5.0, 20.0, 10.0]
    assert [t.used for t in stats.topups] == [0.0, 5.0, 0.0, 6.0]
    # Live sub -> tier, ended sub only -> "past", no sub row -> None.
    assert [t.subscription for t in stats.topups] == [None, "past", "go", "go"]
    assert all(t.user_label for t in stats.topups)

    page2 = await StatsService.get_global_revenue_topups(TOPUPS_START, TOPUPS_END, limit=1, offset=1)
    assert page2.total == 4
    assert [t.amount for t in page2.topups] == [5.0]


def test_replay_unresolved_payment_failure_marks_unpaid_from():
    sub = FakeSub(tier="plus")
    t = _timeline(
        sub,
        [
            FakeEvent("activated", datetime(2026, 1, 2)),
            FakeEvent("payment_failed", datetime(2026, 2, 2)),
            FakeEvent("cancelled", datetime(2026, 3, 4)),
        ],
    )
    assert t["unpaid_from"] == date(2026, 2, 2)
    assert t["ended_on"] == date(2026, 3, 4)


def test_replay_recovered_payment_failure_clears_unpaid_from():
    sub = FakeSub(tier="plus")
    t = _timeline(
        sub,
        [
            FakeEvent("activated", datetime(2026, 1, 2)),
            FakeEvent("payment_failed", datetime(2026, 2, 2)),
            FakeEvent("renewed", datetime(2026, 2, 5)),
        ],
    )
    assert t["unpaid_from"] is None


def test_replay_overdue_event_also_opens_the_unpaid_window():
    sub = FakeSub(tier="plus")
    t = _timeline(sub, [FakeEvent("activated", datetime(2026, 1, 2)), FakeEvent("overdue", datetime(2026, 2, 2))])
    assert t["unpaid_from"] == date(2026, 2, 2)


def test_replay_repeated_failures_keep_the_first_failure_day():
    sub = FakeSub(tier="plus")
    t = _timeline(
        sub,
        [
            FakeEvent("activated", datetime(2026, 1, 2)),
            FakeEvent("payment_failed", datetime(2026, 2, 2)),
            FakeEvent("payment_failed", datetime(2026, 2, 9)),
            FakeEvent("overdue", datetime(2026, 2, 16)),
        ],
    )
    assert t["unpaid_from"] == date(2026, 2, 2)


def test_mrr_stops_on_the_failure_day_not_the_cancel_day():
    """The tail between a failed payment and the provider's eventual cancel is worth nothing."""
    sub = FakeSub(tier="plus")
    timelines = [
        {
            "user_id": sub.user_id,
            "activated_on": date(2026, 1, 1),
            "ended_on": date(2026, 3, 4),
            "unpaid_from": date(2026, 2, 2),
            "tier_changes": [(date(2026, 1, 1), "plus")],
        }
    ]
    daily = StatsService._mrr_daily(timelines, date(2026, 2, 1), date(2026, 2, 3))
    assert [(d.date, d.mrr) for d in daily] == [
        ("2026-02-01", 20.0),
        ("2026-02-02", 0.0),  # failure day: unpaid from here on
        ("2026-02-03", 0.0),
    ]
    assert StatsService._mrr_by_tier_on(timelines, date(2026, 2, 3)) == {}


def test_mrr_ignores_a_failure_that_was_paid_off():
    """A recovered failure leaves no notch: the late payment covered those days."""
    sub = FakeSub(tier="plus")
    timelines = [
        {
            "user_id": sub.user_id,
            "activated_on": date(2026, 1, 1),
            "ended_on": None,
            "unpaid_from": None,
            "tier_changes": [(date(2026, 1, 1), "plus")],
        }
    ]
    daily = StatsService._mrr_daily(timelines, date(2026, 2, 1), date(2026, 2, 3))
    assert [d.mrr for d in daily] == [20.0, 20.0, 20.0]


def test_subscriber_counts_ignore_the_unpaid_window():
    """An unpaid sub still holds entitlement, so tier attribution keeps counting it."""
    sub = FakeSub(tier="plus")
    timelines = [
        {
            "user_id": sub.user_id,
            "activated_on": date(2026, 1, 1),
            "ended_on": None,
            "unpaid_from": date(2026, 2, 2),
            "tier_changes": [(date(2026, 1, 1), "plus")],
        }
    ]
    assert StatsService._tier_by_user_day(timelines, date(2026, 2, 3)) == {sub.user_id: "plus"}
    assert StatsService._subscribers_by_tier_day(timelines, date(2026, 2, 3), date(2026, 2, 3)) == {
        (date(2026, 2, 3), "plus"): 1
    }


@pytest.mark.asyncio
async def test_x402_daily_counts_only_x402_keys_widened_to_month_start(async_client):
    """x402_daily sums what x402 payers were charged (credits_used on x402-key calls), widened back to
    the 1st of start_date's month like topups_daily; total_x402 only sums days inside the range."""
    from src.interfaces.api_keys import ApiKeyType
    from src.models.api_key import ApiKey
    from src.models.inference_call import InferenceCall
    from src.services.api_key import ApiKeyService

    before_range = date(2099, 10, 5)
    in_range = date(2099, 10, 10)
    start_date, end_date = date(2099, 10, 8), date(2099, 10, 10)
    async with AsyncSessionLocal() as db:
        user = User(email=f"revenue-x402-{uuid.uuid4().hex}@example.com")
        db.add(user)
        headers = await _mk_staff_headers(db)
        await db.commit()
    x402_key = await ApiKeyService.create_api_key(user_id=user.id, name="x402", key_type=ApiKeyType.x402)
    api_key = await ApiKeyService.create_api_key(user_id=user.id, name="api", key_type=ApiKeyType.api)

    async with AsyncSessionLocal() as db:
        for key_id, day, credits in (
            (x402_key.id, before_range, 0.005),
            (x402_key.id, in_range, 0.005),
            (x402_key.id, in_range, 0.012),
            (api_key.id, in_range, 7.0),  # prepaid usage, not x402 revenue
        ):
            call = InferenceCall(api_key_id=key_id, credits_used=credits, model_name="m")
            call.used_at = datetime.combine(day, datetime.min.time().replace(hour=12))
            db.add(call)
        await db.commit()

    try:
        resp = await async_client.get(
            f"/stats/global/subscriptions/revenue?start_date={start_date}&end_date={end_date}", headers=headers
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        amounts_by_date = {d["date"]: d["amount"] for d in body["x402_daily"]}
        assert amounts_by_date.get(before_range.strftime("%Y-%m-%d")) == pytest.approx(0.005)
        assert amounts_by_date.get(in_range.strftime("%Y-%m-%d")) == pytest.approx(0.017)
        assert body["total_x402"] == pytest.approx(0.017)
    finally:
        async with AsyncSessionLocal() as db:
            await db.execute(delete(ApiKey).where(ApiKey.id.in_([x402_key.id, api_key.id])))
            await db.execute(delete(User).where(User.id == user.id))
            await db.commit()
