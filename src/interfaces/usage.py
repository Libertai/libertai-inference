from typing import Annotated, Literal

from pydantic import BaseModel, Field

from src.interfaces.common import UtcDatetime


class UsageWindow(BaseModel):
    """One allowance window's fill level. Shares only the share: the credit amounts
    behind it (spend and plan limit) stay server-side."""

    used_percent: float  # 0-100, clamped
    resets_at: UtcDatetime | None  # None while no window of this kind is open


class PlanUsageResponse(BaseModel):
    """Allowance state of a key owner on the free tier or a paid plan."""

    plan: Literal["free", "go", "plus", "max"]
    window_5h: UsageWindow
    weekly: UsageWindow
    # End of the paid subscription's current cycle, None on the free tier. A renewing
    # subscription moves it forward each cycle; it is the date the plan stops only for a
    # subscription already set to cancel.
    current_period_end: UtcDatetime | None
    # Prepaid balance still spendable once the plan allowance runs out, with the account's
    # monthly extra-credit cap already applied — so it is what the next call can actually draw on.
    extra_usage_credits: float


class SpendWindows(BaseModel):
    """Credits charged across the owner's keys: rolling 24h / 7d, and the UTC calendar month."""

    last_24h: float
    last_7d: float
    this_month: float


class SpendCap(BaseModel):
    limit: float
    used: float  # this calendar month, the figure the cap is enforced against


class KeyLimit(BaseModel):
    limit: float
    remaining: float  # this calendar month, floored at 0; at 0 the key is refused


class KeyUsage(BaseModel):
    """The calling key's own limit. Balance and spend are the account's, shared by all its keys."""

    monthly_limit: KeyLimit | None


class PaygUsageResponse(BaseModel):
    """A credits-only key owner: no plan or allowance windows, only balance and spend."""

    plan: Literal["payg"]
    # Spendable now, with the monthly spend cap already applied.
    balance: float
    spend: SpendWindows
    monthly_spend_cap: SpendCap | None
    key: KeyUsage


UsageResponse = Annotated[PaygUsageResponse | PlanUsageResponse, Field(discriminator="plan")]
