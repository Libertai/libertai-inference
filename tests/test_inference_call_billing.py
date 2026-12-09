"""Billing rules for register_inference_call by key type.

Per-user chat keys are now chargeable like api/cli keys. The shared anonymous service
key (config.LIBERTAI_CHAT_API_KEY) stays free forever so logged-out chat is never broken.
These call the real service (own AsyncSessionLocal bound to the test DB); each test uses
a unique address so committed rows don't collide.
"""

import pytest

from src.config import config
from src.interfaces.api_keys import ApiKeyType
from src.interfaces.credits import CreditTransactionProvider
from src.models.base import AsyncSessionLocal
from src.models.user import User
from src.services.api_key import ApiKeyService
from src.services.credit import CreditService
from src.services.entitlement import get_allowance_state
from src.services.users import get_or_create_user_by_email, get_or_create_user_by_wallet
from src.subscription_tiers import get_tier


async def _seed_user_with_credits(address: str, amount: float):
    async with AsyncSessionLocal() as db:
        user = await get_or_create_user_by_wallet(db, address)
        await db.commit()
        user_id = user.id
    await CreditService.add_credits_for_user(user_id, amount, CreditTransactionProvider.voucher)
    return user_id


FREE_5H = get_tier("free").window_5h_credits


async def _balance(user_id) -> float:
    async with AsyncSessionLocal() as db:
        user = await db.get(User, user_id)
        return await user.get_credit_balance()


async def test_per_user_chat_window_then_overflow_to_prepaid():
    """A per-user chat key is covered by the free tier window until it's
    exhausted, then overflow draws from prepaid. This proves the window logic actually engages
    (the key isn't silently free)."""
    address = "0xC4A7000000000000000000000000000000000013"
    user_id = await _seed_user_with_credits(address, 10.0)
    chat_key = await ApiKeyService.get_or_create_chat_api_key(user_id=user_id, user_address=address)

    # First call stays within the free 5h window: covered by tier.
    ok = await ApiKeyService.register_inference_call(
        key=chat_key.full_key, credits_used=FREE_5H * 0.8, model_name="test-model"
    )
    assert ok is not None
    assert await _balance(user_id) == pytest.approx(10.0)  # within free window — not charged

    # Second call pushes cumulative usage past the free window -> overflow draws from prepaid.
    ok = await ApiKeyService.register_inference_call(
        key=chat_key.full_key, credits_used=FREE_5H * 4, model_name="test-model"
    )
    assert ok is not None
    assert await _balance(user_id) < 10.0  # overflow charged to prepaid


async def test_call_within_tighter_window_then_split_charge():
    """Pin the split-charge math across two calls.
    Call 1 exactly fills the free 5h window -> fully tier-covered, no charge.
    Call 2 finds 5h remaining 0.0 -> entirely overflow -> charged in full against prepaid."""
    address = "0xA9100000000000000000000000000000000000021"
    user_id = await _seed_user_with_credits(address, 10.0)

    api_key = await ApiKeyService.create_api_key(user_id=user_id, name="split", user_address=address)

    await ApiKeyService.register_inference_call(key=api_key.full_key, credits_used=FREE_5H, model_name="test-model")
    assert await _balance(user_id) == pytest.approx(10.0)  # exactly fills the 5h window, nothing overflows

    await ApiKeyService.register_inference_call(key=api_key.full_key, credits_used=1.0, model_name="test-model")
    assert await _balance(user_id) == pytest.approx(9.0)  # 5h window full -> the whole call overflows to prepaid


async def test_shared_free_chat_key_never_deducts(monkeypatch):
    """The anonymous service key (config.LIBERTAI_CHAT_API_KEY) stays free even once the free
    window is exhausted (source != "tier"), where a normal key WOULD deduct. This makes the
    is_shared_free_key guard the thing under test: removing it would fail this test."""
    address = "0xC4A7000000000000000000000000000000000014"
    user_id = await _seed_user_with_credits(address, 10.0)

    # Exhaust the free window via a normal (non-shared) api key so the next call's source
    # is no longer "tier" — i.e. a per-user key in this state would now draw from prepaid.
    api_key = await ApiKeyService.create_api_key(user_id=user_id, name="primer", user_address=address)
    ok = await ApiKeyService.register_inference_call(
        key=api_key.full_key,
        credits_used=2.5,
        model_name="test-model",  # > free weekly cap 2.0
    )
    assert ok is not None
    balance_after_priming = await _balance(user_id)
    assert balance_after_priming < 10.0  # confirms a normal key deducts once past the window

    # Now route a call through the shared free key: it must NOT deduct despite source != "tier".
    chat_key = await ApiKeyService.get_or_create_chat_api_key(user_id=user_id, user_address=address)
    monkeypatch.setattr(config, "LIBERTAI_CHAT_API_KEY", chat_key.full_key)
    ok = await ApiKeyService.register_inference_call(key=chat_key.full_key, credits_used=5.0, model_name="test-model")
    assert ok is not None
    assert await _balance(user_id) == balance_after_priming  # shared free key is never charged


async def test_api_key_usage_beyond_free_window_charges_only_overflow():
    """A single call straddling the free window is charged ONLY for its overflow, not in full.
    A 3.0-credit call against an empty window is covered up to the tighter (5h) allowance and
    only the rest reaches prepaid. Falsifiable: the pre-fix behavior charged the full 3.0."""
    address = "0xA9100000000000000000000000000000000000011"
    user_id = await _seed_user_with_credits(address, 10.0)

    api_key = await ApiKeyService.create_api_key(user_id=user_id, name="std", user_address=address)

    ok = await ApiKeyService.register_inference_call(key=api_key.full_key, credits_used=3.0, model_name="test-model")

    assert ok is not None
    assert await _balance(user_id) == pytest.approx(10.0 - (3.0 - FREE_5H))


async def test_concurrent_first_calls_both_register():
    """Two concurrent registrations for a user with no entitlement windows yet must
    both succeed: window creation is an upsert, so neither dies on the (user_id, kind)
    unique constraint and loses its usage row."""
    import asyncio

    from sqlalchemy import func, select

    from src.models.inference_call import InferenceCall

    address = "0xA9100000000000000000000000000000000000041"
    user_id = await _seed_user_with_credits(address, 10.0)
    api_key = await ApiKeyService.create_api_key(user_id=user_id, name="first-race", user_address=address)

    results = await asyncio.gather(
        ApiKeyService.register_inference_call(key=api_key.full_key, credits_used=0.1, model_name="m"),
        ApiKeyService.register_inference_call(key=api_key.full_key, credits_used=0.1, model_name="m"),
    )
    assert all(r is not None for r in results)

    async with AsyncSessionLocal() as db:
        count = (
            await db.execute(
                select(func.count()).select_from(InferenceCall).where(InferenceCall.api_key_id == api_key.id)
            )
        ).scalar()
    assert count == 2  # both calls billed/logged, none rolled back


async def test_prepaid_overflow_does_not_drain_window_allowance():
    """The prepaid-paid portion of a call must not count against the windows.
    Call 1 exactly fills the free 5h window (tier-covered). Call 2 finds it full -> fully
    prepaid-paid -> weekly usage must stay at call 1's amount. Falsifiable: pre-fix, the
    window summed credits_used and the weekly total included call 2."""
    address = "0xA9100000000000000000000000000000000000031"
    user_id = await _seed_user_with_credits(address, 10.0)
    api_key = await ApiKeyService.create_api_key(user_id=user_id, name="window-split", user_address=address)

    await ApiKeyService.register_inference_call(key=api_key.full_key, credits_used=FREE_5H, model_name="m")
    await ApiKeyService.register_inference_call(key=api_key.full_key, credits_used=1.0, model_name="m")
    assert await _balance(user_id) == pytest.approx(9.0)  # only the second call hit prepaid

    async with AsyncSessionLocal() as db:
        state = await get_allowance_state(db, user_id)
    assert state.window_5h_used == pytest.approx(FREE_5H)
    # The prepaid-paid second call must not appear in the weekly window.
    assert state.weekly_used == pytest.approx(FREE_5H)


async def test_chat_key_whitelisted_at_gateway_with_zero_balance():
    """The gateway invariant that makes chat free: a chat key for a user with NO credits must still
    appear in the admin whitelist (free tier window covers them). A soft-deleted one must not."""
    # A user with zero usage is within their free window -> whitelisted.
    address = "0xC4A7000000000000000000000000000000000012"
    async with AsyncSessionLocal() as db:
        user = await get_or_create_user_by_wallet(db, address)
        await db.commit()
        user_id = user.id

    chat_key = await ApiKeyService.get_or_create_chat_api_key(user_id=user_id, user_address=address)

    whitelist = (await ApiKeyService.get_admin_all_api_keys()).valid
    assert chat_key.full_key in whitelist  # present: zero usage is within free tier window

    await ApiKeyService.delete_api_key(chat_key.id)
    whitelist_after = (await ApiKeyService.get_admin_all_api_keys()).valid
    assert chat_key.full_key not in whitelist_after  # soft-deleted keys drop off


async def test_chat_api_key_for_email_user():
    """Email/OAuth users have no wallet address — the chat key path (the whole point of this fix)
    must still mint a valid chat key for them."""
    async with AsyncSessionLocal() as db:
        user, _created = await get_or_create_user_by_email(db, "chat-free@example.com")
        await db.commit()
        user_id = user.id
        user_address = user.address  # None for email users

    chat_key = await ApiKeyService.get_or_create_chat_api_key(user_id=user_id, user_address=user_address)

    assert chat_key.type == ApiKeyType.chat
    assert isinstance(chat_key.full_key, str) and len(chat_key.full_key) > 0


async def test_blocked_chat_key_drops_from_whitelist():
    """A chat user who exhausted the free window AND has no prepaid is dropped."""
    address = "0xC4A7000000000000000000000000000000000015"
    async with AsyncSessionLocal() as db:
        user = await get_or_create_user_by_wallet(db, address)
        await db.commit()
        user_id = user.id
    chat_key = await ApiKeyService.get_or_create_chat_api_key(user_id=user_id, user_address=address)

    # Drain past the free weekly window (2.0) with zero prepaid -> blocked.
    await ApiKeyService.register_inference_call(key=chat_key.full_key, credits_used=2.5, model_name="m")
    whitelist = (await ApiKeyService.get_admin_all_api_keys()).valid
    assert chat_key.full_key not in whitelist


async def test_shared_free_chat_key_always_whitelisted(monkeypatch):
    address = "0xC4A7000000000000000000000000000000000016"
    async with AsyncSessionLocal() as db:
        user = await get_or_create_user_by_wallet(db, address)
        await db.commit()
        user_id = user.id
    chat_key = await ApiKeyService.get_or_create_chat_api_key(user_id=user_id, user_address=address)
    monkeypatch.setattr(config, "LIBERTAI_CHAT_API_KEY", chat_key.full_key)
    # Even with usage that would block a normal user:
    await ApiKeyService.register_inference_call(key=chat_key.full_key, credits_used=5.0, model_name="m")

    whitelist = (await ApiKeyService.get_admin_all_api_keys()).valid
    assert chat_key.full_key in whitelist


async def _make_payg(user_id) -> None:
    async with AsyncSessionLocal() as db:
        user = await db.get(User, user_id)
        user.default_tier = "payg"
        await db.commit()


async def test_payg_api_call_billed_fully_from_prepaid():
    address = "0xA9100000000000000000000000000000000000071"
    user_id = await _seed_user_with_credits(address, 10.0)
    await _make_payg(user_id)
    api_key = await ApiKeyService.create_api_key(user_id=user_id, name="payg", user_address=address)

    await ApiKeyService.register_inference_call(key=api_key.full_key, credits_used=0.5, model_name="m")

    assert await _balance(user_id) == pytest.approx(9.5)
    async with AsyncSessionLocal() as db:
        state = await get_allowance_state(db, user_id)
    assert state.window_5h_used == 0.0


async def test_payg_chat_key_call_billed_fully_from_prepaid():
    address = "0xA9100000000000000000000000000000000000072"
    user_id = await _seed_user_with_credits(address, 10.0)
    await _make_payg(user_id)
    chat_key = await ApiKeyService.get_or_create_chat_api_key(user_id=user_id, user_address=address)

    await ApiKeyService.register_inference_call(key=chat_key.full_key, credits_used=0.5, model_name="m")

    assert await _balance(user_id) == pytest.approx(9.5)


async def test_payg_key_with_no_credits_not_whitelisted():
    address = "0xA9100000000000000000000000000000000000073"
    async with AsyncSessionLocal() as db:
        user = await get_or_create_user_by_wallet(db, address)
        await db.commit()
        user_id = user.id
    await _make_payg(user_id)
    api_key = await ApiKeyService.create_api_key(user_id=user_id, name="payg", user_address=address)

    whitelist = (await ApiKeyService.get_admin_all_api_keys()).valid
    assert api_key.full_key not in whitelist
