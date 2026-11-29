from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel

from core.settings.money_config import CASHBACK_RATE_FIELDS, cashback_quote


class CheckoutCashbackPreview(BaseModel):
    operation: str
    base_rub: float
    percent: float
    reward_rub: int
    new_recipient_only: bool = False
    eligible_gift_new_only: bool = False
    eligible_rates: dict[str, float] | None = None
    status: Literal["disabled", "upcoming", "active", "expired"]
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    configured_percent: float = 0
    refresh_after_ms: int | None = None

    @classmethod
    def for_checkout(cls, operation: str, cost: float, topup: float) -> "CheckoutCashbackPreview | None":
        """Показывает ожидаемый бонус за покупку или внешнее пополнение."""
        now = datetime.now(UTC)
        base = max(0.0, cost)
        quote = cashback_quote(operation, base, at=now)
        if quote.mode == "payments" and operation != "balance_topup":
            operation = "balance_topup"
            base = max(0.0, topup)
            quote = cashback_quote(operation, base, at=now)
        eligible_gift_new_only = False
        eligible_rates = None
        schedules = [quote]
        if not quote.rate:
            rules = {key: cashback_quote(key, 0, at=now) for key in CASHBACK_RATE_FIELDS}
            eligible_rates = {key: rule.rate for key, rule in rules.items() if rule.rate > 0}
            eligible_gift_new_only = bool(eligible_rates.get("gift_create") and rules["gift_create"].new_recipient_only)
            schedules = rules.values()
            if not eligible_rates and quote.status == "disabled":
                return None
        boundaries = [
            rule.starts_at if rule.status == "upcoming" else rule.ends_at
            for rule in schedules
            if rule.status in ("upcoming", "active")
        ]
        boundary = min((date for date in boundaries if date is not None), default=None)
        delay = max(1, int((boundary - now).total_seconds() * 1000) + 1) if boundary else None
        return cls(
            operation=operation,
            base_rub=base,
            percent=quote.rate,
            reward_rub=quote.reward_rub,
            eligible_rates=eligible_rates,
            new_recipient_only=quote.new_recipient_only,
            eligible_gift_new_only=eligible_gift_new_only,
            status=quote.status,
            starts_at=quote.starts_at,
            ends_at=quote.ends_at,
            configured_percent=quote.configured_rate,
            refresh_after_ms=delay,
        )
