from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel

from core.settings.money_config import cashback_quote
from database.models.gifts import GiftCashbackRule


class CheckoutCashbackPreview(BaseModel):
    operation: str
    base_rub: float
    percent: float
    reward_rub: int
    gift_rule: GiftCashbackRule = "purchase"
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
            if topup <= 0:
                return None
            operation = "balance_topup"
            base = topup
            quote = cashback_quote(operation, base, at=now)
        if quote.status == "disabled":
            return None
        boundary = None
        if quote.status == "upcoming":
            boundary = quote.starts_at
        elif quote.status == "active":
            boundary = quote.ends_at
        delay = max(1, int((boundary - now).total_seconds() * 1000) + 1) if boundary else None
        return cls(
            operation=operation,
            base_rub=base,
            percent=quote.rate,
            reward_rub=quote.reward_rub,
            gift_rule=quote.gift_rule,
            new_recipient_only=quote.new_recipient_only,
            status=quote.status,
            starts_at=quote.starts_at,
            ends_at=quote.ends_at,
            configured_percent=quote.configured_rate,
            refresh_after_ms=delay,
        )
