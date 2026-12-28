from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import (
    KassaIAutopayAttempt,
    KassaISubscription,
    OverPayAutopayAttempt,
    OverPaySubscription,
    PayHotAutopayAttempt,
    PayHotSubscription,
    YooKassaAutopayAttempt,
    YooKassaSubscription,
)
from settings import texts


_PROVIDERS = (
    ("YOOKASSA_AUTOPAY", YooKassaSubscription, YooKassaAutopayAttempt),
    ("KASSAI_AUTOPAY", KassaISubscription, KassaIAutopayAttempt),
    ("OVERPAY_AUTOPAY", OverPaySubscription, OverPayAutopayAttempt),
    ("PAYHOT_AUTOPAY", PayHotSubscription, PayHotAutopayAttempt),
)
_UNFINISHED = ("prepared", "unknown", "pending", "succeeded", "manual_review")


async def ensure_no_other_autopay(session: AsyncSession, user_id: int, client_id: str, provider: str) -> None:
    """Исключает конкурирующее автопродление под блокировкой владельца."""
    for provider_id, subscription, attempt in _PROVIDERS:
        if provider_id == provider:
            continue
        found = await session.scalar(
            select(subscription.id)
            .where(
                subscription.user_id == user_id,
                subscription.client_id == client_id,
                or_(
                    subscription.is_active.is_(True),
                    select(attempt.id)
                    .where(
                        attempt.subscription_id == subscription.id,
                        attempt.status.in_(_UNFINISHED),
                    )
                    .exists(),
                ),
            )
            .limit(1)
        )
        if found is not None:
            raise ValueError(texts.AUTOPAY_OTHER_PROVIDER_ACTIVE)


async def subscription_autopays(session: AsyncSession, user_id: int, client_id: str, *, lock: bool = False) -> dict:
    """Находит автопродления ключа и запрещает перенос во время списания."""
    active = {}
    for provider, subscription, attempt in _PROVIDERS:
        query = (
            select(subscription)
            .where(subscription.user_id == user_id, subscription.client_id == client_id)
            .order_by(subscription.id)
            .execution_options(populate_existing=True)
        )
        if lock:
            query = query.with_for_update()
        rows = (await session.scalars(query)).all()
        if not rows:
            continue
        if (
            any(getattr(row, "is_processing", False) for row in rows)
            or await session.scalar(
                select(attempt.id)
                .where(attempt.subscription_id.in_([row.id for row in rows]), attempt.status.in_(_UNFINISHED))
                .limit(1)
            )
            is not None
        ):
            raise ValueError("Дождитесь завершения автоплатежа по этой подписке.")
        if ids := [row.id for row in rows if row.is_active]:
            active[provider] = ids
    return active


async def cancel_subscription_autopays(session: AsyncSession, user_id: int, active: dict) -> None:
    """Отзывает согласия только на продление передаваемой подписки."""
    from database import kassai_autopay, overpay_autopay, payhot_autopay, yookassa_autopay

    providers = {
        "YOOKASSA_AUTOPAY": yookassa_autopay,
        "KASSAI_AUTOPAY": kassai_autopay,
        "OVERPAY_AUTOPAY": overpay_autopay,
        "PAYHOT_AUTOPAY": payhot_autopay,
    }
    for provider, ids in active.items():
        for subscription_id in ids:
            if not await providers[provider].cancel_subscription(session, user_id, subscription_id):
                raise ValueError("Не удалось отключить автоплатёж. Повторите проверку.")
