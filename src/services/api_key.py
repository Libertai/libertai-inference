import uuid
from datetime import datetime, timedelta
from typing import NamedTuple

from sqlalchemy import or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func as sql_func

from src.config import config
from src.interfaces.api_keys import (
    ApiKey,
    ApiKeyType,
    CliApiKey,
    FullApiKey,
    InvalidKeyInfo,
    invalid_key_info,
)
from src.liberclaw_tiers import get_tier_config
from src.models.api_key import ApiKey as ApiKeyDB
from src.models.base import AsyncSessionLocal
from src.models.inference_call import InferenceCall
from src.models.user import User
from src.services.api_key_pool import ApiKeyPoolService
from src.services.credit import CreditService
from src.services.entitlement import (
    get_allowance_state,
    monthly_charge_room,
    open_windows,
    remaining_allowance,
)
from src.services.key_gate import (
    GATEABLE_KEYS,
    KeyStatus,
    fetch_key_aggregates,
    static_key_status,
    usage_key_status,
)
from src.utils.logger import setup_logger

logger = setup_logger(__name__)

# CLI API keys expire and must be re-minted via `libertai login`.
CLI_KEY_TTL_DAYS = 90


class AdminApiKeys(NamedTuple):
    valid: list[str]
    invalid: dict[str, InvalidKeyInfo]
    # key -> active tier name ("free", "go", "plus", "max" for user-owned keys;
    # the liberclaw tier for liberclaw keys). Internal/shared keys are absent.
    # (noqa: shared {} default is safe on a NamedTuple — never mutated at runtime)
    tiers: dict[str, str] = {}  # noqa: RUF012


class ApiKeyService:
    @staticmethod
    async def create_api_key(
        user_id: uuid.UUID,
        name: str,
        monthly_limit: float | None = None,
        key_type: ApiKeyType = ApiKeyType.api,
        user_address: str | None = None,
    ) -> FullApiKey:
        """
        Create a new API key for a user.

        Args:
            user_id: Owner user id
            name: Name for the API key
            monthly_limit: Optional monthly usage limit in credits
            key_type: Category/type of the API key
            user_address: Optional legacy wallet address to record on the key

        Returns:
            Newly created ApiKey object with all properties eagerly loaded
            This is the only time the FULL key is returned
        """
        logger.debug(f"Creating API key '{name}' for user {user_id}")

        try:
            async with AsyncSessionLocal() as db:
                # Names are not unique — a user may have several keys sharing a name.

                # Prefer a pre-warmed pool key (already propagated to instances);
                # fall back to cold generation when none is ready.
                claimed = await ApiKeyPoolService.claim_warm_key(
                    db,
                    target_type=key_type,
                    user_id=user_id,
                    name=name,
                    monthly_limit=monthly_limit,
                    user_address=user_address,
                )
                if claimed is not None:
                    api_key = claimed
                else:
                    api_key = ApiKeyDB(
                        key=ApiKeyDB.generate_key(),
                        name=name,
                        user_id=user_id,
                        user_address=user_address,
                        monthly_limit=monthly_limit,
                        type=key_type,
                    )
                    db.add(api_key)
                key = api_key.key
                await db.commit()

                if claimed is not None:
                    ApiKeyPoolService.schedule_refill()

                # Create a clean detached copy of the object with all required attributes
                # For newly created keys, we DO want to return the full key

                return FullApiKey(
                    id=api_key.id,
                    key=api_key.masked_key,
                    full_key=key,
                    name=name,
                    user_address=api_key.user_address,
                    created_at=api_key.created_at,
                    is_active=api_key.is_active,
                    monthly_limit=api_key.monthly_limit,
                    type=api_key.type,
                )

        except Exception as e:
            logger.error(f"Error creating API key for user {user_id}: {e!s}", exc_info=True)
            raise

    @staticmethod
    async def rotate_or_create_cli_api_key(
        user_id: uuid.UUID,
        host: str | None = None,
        user_address: str | None = None,
    ) -> FullApiKey:
        """Mint — or rotate in place — the CLI API key for a user/device.

        Upserted on (user_id, name) so the row, and its related inference_calls (usage
        history), survives re-login: only the secret and the expiry are regenerated. Used
        as the final step of the CLI browser-SSO login flow.
        """
        name = f"libertai-cli@{host}" if host else "libertai-cli"
        expires_at = datetime.now() + timedelta(days=CLI_KEY_TTL_DAYS)

        try:
            async with AsyncSessionLocal() as db:
                # Adopt a warm string if one is ready. It is consumed on both branches — the
                # insert uses it directly, and DO UPDATE sets key to the same value — so the
                # refill is scheduled exactly when a pooled string was actually taken.
                warm = await ApiKeyPoolService.claim_warm_string(db)
                claimed = warm is not None
                new_key = warm if warm is not None else ApiKeyDB.generate_key()

                stmt = (
                    pg_insert(ApiKeyDB)
                    .values(
                        key=new_key,
                        name=name,
                        user_id=user_id,
                        user_address=user_address,
                        type=ApiKeyType.cli,
                        expires_at=expires_at,
                    )
                    .on_conflict_do_update(
                        index_elements=[ApiKeyDB.user_id, ApiKeyDB.name],
                        # Must be a literal. The ORM form (ApiKeyDB.type == ApiKeyType.cli)
                        # renders as a bind parameter, and Postgres can only prove a partial
                        # index implication against Const nodes: it works on a custom plan and
                        # then raises InvalidColumnReference once the plan cache goes generic.
                        index_where=text("type = 'cli' AND deleted_at IS NULL"),
                        set_={"key": new_key, "expires_at": expires_at, "is_active": True},
                    )
                )
                api_key = (await db.execute(select(ApiKeyDB).from_statement(stmt.returning(ApiKeyDB)))).scalars().one()
                key = api_key.key
                await db.commit()

                if claimed:
                    ApiKeyPoolService.schedule_refill()

                return FullApiKey(
                    id=api_key.id,
                    key=api_key.masked_key,
                    full_key=key,
                    name=api_key.name,
                    user_address=api_key.user_address,
                    created_at=api_key.created_at,
                    is_active=api_key.is_active,
                    monthly_limit=api_key.monthly_limit,
                    type=api_key.type,
                    expires_at=api_key.expires_at,
                )

        except Exception as e:
            logger.error(f"Error rotating CLI API key for user {user_id}: {e!s}", exc_info=True)
            raise

    @staticmethod
    async def get_cli_api_keys(user_id: uuid.UUID) -> list[CliApiKey]:
        """List a user's currently valid CLI API keys (masked), so devices can be reviewed
        and disconnected separately from standard api keys. Expired and disabled keys are
        unusable and are omitted."""
        now = datetime.now()
        # Correlated max() over the (api_key_id, used_at) index — an index-only backward
        # scan per key. A GROUP BY join would aggregate the whole inference_calls table.
        last_used_at = (
            select(sql_func.max(InferenceCall.used_at))
            .where(InferenceCall.api_key_id == ApiKeyDB.id)
            .correlate(ApiKeyDB)
            .scalar_subquery()
        )
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(
                    select(ApiKeyDB, last_used_at.label("last_used_at")).where(
                        ApiKeyDB.user_id == user_id,
                        ApiKeyDB.type == ApiKeyType.cli,
                        ApiKeyDB.deleted_at.is_(None),
                        ApiKeyDB.is_active.is_(True),
                        or_(ApiKeyDB.expires_at.is_(None), ApiKeyDB.expires_at > now),
                    )
                )
            ).all()
            return [
                CliApiKey(
                    id=key.id,
                    key=key.masked_key,
                    name=key.name,
                    user_id=key.user_id,
                    user_address=key.user_address,
                    created_at=key.created_at,
                    is_active=key.is_active,
                    monthly_limit=key.monthly_limit,
                    type=key.type,
                    expires_at=key.expires_at,
                    last_used_at=last_used,
                )
                for key, last_used in rows
            ]

    @staticmethod
    async def get_or_create_chat_api_key(user_id: uuid.UUID, user_address: str | None = None) -> FullApiKey:
        """
        Get the chat API key for a user, or create one if it doesn't exist.

        Args:
            user_id: Owner user id
            user_address: Optional legacy wallet address to record on a newly created key

        Returns:
            FullApiKey object with the chat API key (full key returned only on creation)
        """
        logger.debug(f"Getting or creating chat API key for user {user_id}")

        try:
            async with AsyncSessionLocal() as db:
                # Check if chat API key already exists
                existing_key = (
                    (
                        await db.execute(
                            select(ApiKeyDB).where(ApiKeyDB.user_id == user_id, ApiKeyDB.type == ApiKeyType.chat)
                        )
                    )
                    .scalars()
                    .first()
                )

                if existing_key:
                    # Return existing key (masked)
                    return FullApiKey(
                        id=existing_key.id,
                        key=existing_key.masked_key,
                        full_key=existing_key.key,  # Return full key
                        name=existing_key.name,
                        user_address=existing_key.user_address,
                        created_at=existing_key.created_at,
                        is_active=existing_key.is_active,
                        monthly_limit=existing_key.monthly_limit,
                        type=existing_key.type,
                    )

                # Create new chat API key — prefer a pre-warmed pool key.
                claimed = await ApiKeyPoolService.claim_warm_key(
                    db,
                    target_type=ApiKeyType.chat,
                    user_id=user_id,
                    name="Chat API Key",
                    monthly_limit=None,
                    user_address=user_address,
                )
                if claimed is not None:
                    api_key = claimed
                else:
                    api_key = ApiKeyDB(
                        key=ApiKeyDB.generate_key(),
                        name="Chat API Key",
                        user_id=user_id,
                        user_address=user_address,
                        monthly_limit=None,
                        type=ApiKeyType.chat,
                    )
                    db.add(api_key)
                key = api_key.key
                await db.commit()

                if claimed is not None:
                    ApiKeyPoolService.schedule_refill()

                return FullApiKey(
                    id=api_key.id,
                    key=api_key.masked_key,
                    full_key=key,
                    name=api_key.name,
                    user_address=api_key.user_address,
                    created_at=api_key.created_at,
                    is_active=api_key.is_active,
                    monthly_limit=api_key.monthly_limit,
                    type=api_key.type,
                )

        except Exception as e:
            logger.error(f"Error getting or creating chat API key for user {user_id}: {e!s}", exc_info=True)
            raise

    @staticmethod
    async def get_api_keys(user_id: uuid.UUID) -> list[FullApiKey]:
        """
        Get all API keys for a user with usage statistics.

        Args:
            user_id: Owner user id

        Returns:
            List of ApiKey objects with all properties eagerly loaded
            Keys are masked for security
        """
        logger.debug(f"Getting API keys for user {user_id}")

        try:
            async with AsyncSessionLocal() as db:
                # Get all API keys for the user
                api_keys = (
                    (
                        await db.execute(
                            select(ApiKeyDB).where(
                                ApiKeyDB.user_id == user_id,
                                ApiKeyDB.type == ApiKeyType.api,
                                ApiKeyDB.deleted_at.is_(None),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )

                # Create fully detached copies
                result = []
                for key in api_keys:
                    # Create a detached copy with all needed attributes
                    detached_key = FullApiKey(
                        key=key.masked_key,  # Masked key for display
                        full_key=key.key,
                        name=key.name,
                        user_address=key.user_address,
                        monthly_limit=key.monthly_limit,
                        id=key.id,
                        created_at=key.created_at,
                        is_active=key.is_active,
                        type=key.type,
                        expires_at=key.expires_at,
                    )
                    result.append(detached_key)

                return result

        except Exception as e:
            logger.error(f"Error getting API keys for user {user_id}: {e!s}", exc_info=True)
            raise

    @staticmethod
    async def get_api_key_by_id(key_id: uuid.UUID) -> ApiKey | None:
        """
        Get a specific API key by ID.

        Args:
            key_id: API key UUID

        Returns:
            ApiKey object if found, None otherwise
            Key is masked for security
        """
        logger.debug(f"Getting API key with ID {key_id}")

        try:
            async with AsyncSessionLocal() as db:
                api_key = (await db.execute(select(ApiKeyDB).where(ApiKeyDB.id == key_id))).scalars().first()

                if not api_key:
                    return None

                return ApiKey(
                    key=api_key.masked_key,  # Masked key for display
                    name=api_key.name,
                    user_id=api_key.user_id,
                    user_address=api_key.user_address,
                    monthly_limit=api_key.monthly_limit,
                    id=api_key.id,
                    created_at=api_key.created_at,
                    is_active=api_key.is_active,
                    type=api_key.type,
                )

        except Exception as e:
            logger.error(f"Error getting API key with ID {key_id}: {e!s}", exc_info=True)
            raise

    @staticmethod
    async def update_api_key(key_id: uuid.UUID, updates: dict) -> ApiKey | None:
        """
        Partial update of an API key: only the keys present in ``updates`` are assigned, so an
        explicit ``monthly_limit=None`` clears the limit while an absent one leaves it untouched.

        Args:
            key_id: API key UUID
            updates: subset of {"name", "is_active", "monthly_limit"} to assign

        Returns:
            Updated ApiKey object if found, None otherwise
            Key is masked for security
        """
        logger.debug(f"Updating API key {key_id}")

        try:
            async with AsyncSessionLocal() as db:
                api_key = (await db.execute(select(ApiKeyDB).where(ApiKeyDB.id == key_id))).scalars().first()

                if not api_key:
                    logger.warning(f"API key {key_id} not found for update")
                    return None

                # Names are not unique per user.
                for field in ("name", "is_active", "monthly_limit"):
                    if field in updates:
                        setattr(api_key, field, updates[field])

                await db.commit()

                return ApiKey(
                    key=api_key.masked_key,  # Masked key for display
                    name=api_key.name,
                    user_id=api_key.user_id,
                    user_address=api_key.user_address,
                    monthly_limit=api_key.monthly_limit,
                    id=api_key.id,
                    created_at=api_key.created_at,
                    is_active=api_key.is_active,
                    type=api_key.type,
                )

        except Exception as e:
            logger.error(f"Error updating API key {key_id}: {e!s}", exc_info=True)
            raise

    @staticmethod
    async def delete_api_key(key_id: uuid.UUID) -> bool:
        """
        Soft-delete an API key: mark it deleted + inactive instead of removing the row,
        so the related inference_calls (usage history) are preserved. A deleted key is
        hidden from the user and excluded from the inference gateway.

        Args:
            key_id: API key UUID

        Returns:
            Boolean indicating if the operation was successful
        """
        logger.debug(f"Soft-deleting API key {key_id}")

        try:
            async with AsyncSessionLocal() as db:
                api_key = (await db.execute(select(ApiKeyDB).where(ApiKeyDB.id == key_id))).scalars().first()

                if not api_key:
                    logger.warning(f"API key {key_id} not found for deletion")
                    return False

                if api_key.deleted_at is None:
                    api_key.deleted_at = datetime.now()
                    api_key.is_active = False
                    await db.commit()
                return True

        except Exception as e:
            logger.error(f"Error deleting API key {key_id}: {e!s}", exc_info=True)
            raise

    @staticmethod
    async def get_admin_all_api_keys() -> AdminApiKeys:
        """All gateable API keys, split into a usable whitelist and an invalid map
        (key -> reason + message) for the gateway to surface.

        Two passes so the usage aggregates are fetched once, in bulk, for the keys that
        actually reach the limit checks.
        """

        try:
            async with AsyncSessionLocal() as db:
                api_keys = (await db.execute(GATEABLE_KEYS)).scalars().all()

                valid: list[str] = []
                invalid: dict[str, InvalidKeyInfo] = {}
                tiers: dict[str, str] = {}
                now = datetime.now()
                # The invalid map is re-distributed every refresh: drop keys expired long
                # enough that nobody is still asking about them. (Disabled keys are kept —
                # rare manual action, no deactivation timestamp to prune on.)
                expired_keep_cutoff = now - timedelta(days=30)

                candidates: list[ApiKeyDB] = []
                for key in api_keys:
                    decision = static_key_status(key, now, expired_keep_cutoff=expired_keep_cutoff)
                    if decision.status is KeyStatus.needs_usage:
                        candidates.append(key)
                    elif decision.status is KeyStatus.usable:
                        valid.append(key.key)
                    elif decision.reason is not None:
                        invalid[key.key] = invalid_key_info(decision.reason)

                aggregates = await fetch_key_aggregates(db, candidates, now)
                for key in candidates:
                    key_aggregates = aggregates[key.id]
                    if key_aggregates.tier_name is not None:
                        tiers[key.key] = key_aggregates.tier_name
                    decision = usage_key_status(key, key_aggregates)
                    if decision.reason is not None:
                        invalid[key.key] = invalid_key_info(decision.reason)
                    else:
                        valid.append(key.key)

                return AdminApiKeys(valid=valid, invalid=invalid, tiers=tiers)

        except Exception as e:
            logger.error(f"Error getting all API keys: {e!s}", exc_info=True)
            raise

    @staticmethod
    async def get_invalid_key_info(key: str) -> InvalidKeyInfo | None:
        """Why ``key`` is unusable right now, or None if it is usable — or unusable with no
        reason to show (an internal key, or one the whitelist hides outright).

        The whitelist's gate, run for a single key so a usage report can answer with the
        state that call left it in.
        """
        async with AsyncSessionLocal() as db:
            api_key = (await db.execute(GATEABLE_KEYS.where(ApiKeyDB.key == key))).scalars().first()
            if api_key is None:
                return None

            now = datetime.now()
            decision = static_key_status(api_key, now)
            if decision.status is KeyStatus.needs_usage:
                aggregates = await fetch_key_aggregates(db, [api_key], now)
                decision = usage_key_status(api_key, aggregates[api_key.id])
            return invalid_key_info(decision.reason) if decision.reason is not None else None

    @staticmethod
    async def register_inference_call(
        key: str,
        credits_used: float,
        model_name: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_tokens: int = 0,
        image_count: int = 0,
        db: AsyncSession | None = None,
    ) -> InferenceCall | None:
        """
        Log usage of an API key and deduct credits from the user's balance.
        This method is called after the actual API call has happened, so we only log
        usage and deduct credits without performing validation checks.

        Args:
            key: API key string
            credits_used: Number of credits used
            input_tokens: Number of input tokens processed
            output_tokens: Number of output tokens generated
            cached_tokens: Number of input tokens served from the prefix cache (subset of input_tokens)
            model_name: Name of the model used
            image_count: Number of images processed
            db: Optional session to run on (flushed, caller owns the commit) so the usage
                row and the overflow deduction share the caller's transaction. If None,
                a dedicated session is opened and committed.

        Returns:
            The flushed usage row, or None if the API key does not exist
        """
        logger.debug(f"Logging usage of {credits_used} credits for API key {key}")

        try:
            if db is not None:
                return await ApiKeyService._register_inference_call_on_session(
                    db, key, credits_used, model_name, input_tokens, output_tokens, cached_tokens, image_count
                )

            async with AsyncSessionLocal() as own_db:
                usage = await ApiKeyService._register_inference_call_on_session(
                    own_db, key, credits_used, model_name, input_tokens, output_tokens, cached_tokens, image_count
                )
                await own_db.commit()
                return usage
        except Exception as e:
            logger.error(f"Error logging API key usage for {key}: {e!s}", exc_info=True)
            raise

    @staticmethod
    async def _register_inference_call_on_session(
        db: AsyncSession,
        key: str,
        credits_used: float,
        model_name: str,
        input_tokens: int,
        output_tokens: int,
        cached_tokens: int,
        image_count: int,
    ) -> InferenceCall | None:
        """Billing split, usage row, and overflow deduction on one session — flushed only.

        The deduction runs in the same transaction as the usage row so a failure rolls
        back both: the reporting gateway's retry then registers once instead of
        duplicating the usage row or leaving it behind without deducting credits.
        """
        # Check if API key exists (even if inactive, we still want to log)
        api_key = (await db.execute(select(ApiKeyDB).where(ApiKeyDB.key == key))).scalars().first()

        if not api_key:
            logger.warning(f"API key {key} not found")
            return None

        # Anchor the usage row + windows to the same instant so this call counts
        # in the window it opens (avoids python/DB clock skew).
        now = datetime.now()

        # Chargeable keys (everything except liberclaw / x402, and the shared
        # anonymous chat service key) with an owner accrue against fixed windows
        # then prepaid balance. Per-user chat keys are chargeable like api/cli.
        is_shared_free_key = bool(config.LIBERTAI_CHAT_API_KEY) and key == config.LIBERTAI_CHAT_API_KEY
        chargeable_user_id = (
            api_key.user_id
            if api_key.type not in (ApiKeyType.liberclaw, ApiKeyType.x402) and not is_shared_free_key
            else None
        )

        # Split this call between the tier windows and prepaid *before* recording it:
        # only the portion that fits the remaining allowance is tier-covered (a call
        # straddling the cap is charged just for its overflow, not in full). Coverage
        # is bounded by the tighter remaining window, since a call is tier-covered
        # only while both have room. The split is persisted on the row so window
        # usage sums never count the prepaid-paid portion against the allowance.
        tier_covered = 0.0
        if chargeable_user_id is not None:
            # Open/reset this user's fixed windows so usage accrues against them.
            await open_windows(db, chargeable_user_id, now)
            # Billing split only needs the window fields — skip the cap queries.
            state = await get_allowance_state(db, chargeable_user_id, now, include_cap=False)
            remaining_5h = remaining_allowance(state.window_5h_limit, state.window_5h_used)
            remaining_weekly = remaining_allowance(state.weekly_limit, state.weekly_used)
            tier_covered = min(credits_used, remaining_5h, remaining_weekly)

        # Liberclaw keys: usage overflowing the tier's rolling-window cap is paid
        # from granted extra credits (upgrade remainders), consumed in this same
        # transaction. The grant-paid portion is persisted on the row so window
        # sums stay net of it; grants short of the overflow cover what they can
        # (post-hoc billing — the call already happened).
        liberclaw_extra_used: float | None = None
        if api_key.type == ApiKeyType.liberclaw and api_key.liberclaw_user_id is not None:
            from src.models.liberclaw_user import LiberclawUser
            from src.services.liberclaw import LiberclawService

            lc_user = await db.get(LiberclawUser, api_key.liberclaw_user_id)
            if lc_user is not None:
                # Lock grants BEFORE reading the window sum: concurrent
                # overflowing calls would otherwise split against the same
                # stale base and under-consume. No grants -> nothing to
                # consume, skip the window query entirely.
                grants = await LiberclawService.lock_grants(db, api_key.liberclaw_user_id)
                if grants:
                    tier_config = get_tier_config(lc_user.tier)
                    cutoff = now - timedelta(days=tier_config["rolling_window_days"])
                    window_usage = (
                        await db.execute(
                            select(
                                sql_func.coalesce(
                                    sql_func.sum(
                                        InferenceCall.credits_used
                                        - sql_func.coalesce(InferenceCall.liberclaw_extra_credits_used, 0.0)
                                    ),
                                    0.0,
                                )
                            ).where(
                                InferenceCall.api_key_id == api_key.id,
                                InferenceCall.used_at >= cutoff,
                            )
                        )
                    ).scalar()
                    remaining_cap = max(0.0, tier_config["credits_limit"] - float(window_usage or 0.0))
                    overflow = max(0.0, credits_used - remaining_cap)
                    if overflow > 0:
                        consumed = LiberclawService.decrement_grants(grants, overflow)
                        if consumed > 0:
                            liberclaw_extra_used = consumed

        # Monthly caps clamp the charge here because the gate only blocks once a cap is already
        # reached. Read before the usage row is added (autoflush would count it).
        overflow = credits_used - tier_covered
        charge = 0.0
        if chargeable_user_id is not None and overflow > 0:
            room = await monthly_charge_room(db, chargeable_user_id, api_key, tier_covered, now)
            charge = overflow if room is None else min(overflow, room)
            if charge < overflow:
                logger.warning(
                    f"Monthly limit reached: charging {charge} of {overflow} overflow credits, "
                    f"{overflow - charge} carried to the next window, for user {chargeable_user_id}, key {api_key.id}"
                )
                await db.execute(
                    update(User)
                    .where(User.id == chargeable_user_id)
                    .values(window_debt_credits=User.window_debt_credits + (overflow - charge))
                )

        usage = InferenceCall(
            api_key_id=api_key.id,
            credits_used=credits_used,
            model_name=model_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            image_count=image_count,
            tier_credits_used=tier_covered,
            liberclaw_extra_credits_used=liberclaw_extra_used,
        )
        usage.used_at = now
        db.add(usage)

        # Deduct the overflow from the user's prepaid balance in this same
        # transaction (skip for liberclaw, x402 and the shared free chat key):
        # usage row and deduction commit together, so a failure rolls back both
        # and the reporting gateway's retry re-registers once.
        if chargeable_user_id is not None and charge > 0:
            # Post-hoc billing: the call already happened, so capture what the
            # balance can cover rather than nothing if it falls short.
            deducted = await CreditService.use_credits(chargeable_user_id, charge, db=db, allow_partial=True)
            if not deducted:
                logger.warning(f"Failed to fully deduct {charge} credits for API key {key}")

        await db.flush()
        return usage
