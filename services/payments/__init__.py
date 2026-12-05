from __future__ import annotations

from time import time
from typing import TYPE_CHECKING

from sqlalchemy import select, update

from core.redis_cache import cache_key
from core.settings.money_config import MONEY_CONFIG, CashbackQuote, cashback_quote
from database import add_payment
from database.access.resolution import UserId, resolve_user_optional
from database.cache_purge import defer_purge
from database.invite_attribution import is_new_invitation
from database.keys import invalidate_key_details
from database.models import Key
from database.referrals import get_referral_by_referred_id, mark_referral_reward_issued
from database.users import update_balance
from logger import logger
from services.payments.cashback_basis import roll_cashback_basis
from settings import texts
from settings.config import (
    CHECK_REFERRAL_REWARD_ISSUED,
    REFERRAL_BONUS_PERCENTAGES,
)


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def process_referrals(session: AsyncSession, user_id: int, amount: float) -> dict[int, float]:
    """Начисляет реферальные бонусы по цепочке."""
    u = await resolve_user_optional(session, user_id)
    if u is None:
        return {}

    first_level_referral = await get_referral_by_referred_id(session, UserId(u.id))
    if first_level_referral is None:
        return {}
    if MONEY_CONFIG.get("REFERRAL_REWARD_NEW_ONLY") is True and not await is_new_invitation(
        session, kind="referral", inviter_id=first_level_referral["referrer_user_id"], invitee_id=u.id
    ):
        return {}

    if CHECK_REFERRAL_REWARD_ISSUED and first_level_referral.get("reward_issued"):
        return {}

    max_levels = len(REFERRAL_BONUS_PERCENTAGES)
    current_id = UserId(u.id)
    bonus_by_chain: dict[int, tuple[float, int]] = {}

    for level in range(1, max_levels + 1):
        referral = first_level_referral if level == 1 else await get_referral_by_referred_id(session, current_id)
        if not referral:
            break
        referrer_id = UserId(referral["referrer_user_id"])
        if referrer_id == current_id:
            logger.warning(f"⚠️ Самореферал в цепочке пользователя {u.id}, бонус не начислен")
            break
        percent = REFERRAL_BONUS_PERCENTAGES.get(level)
        if not percent:
            current_id = referrer_id
            continue
        bonus = amount * percent if isinstance(percent, float) else percent
        bonus_by_chain[referrer_id] = (bonus, level)
        current_id = referrer_id

    result_map: dict[int, float] = {}
    for referrer_id, (bonus, lvl) in bonus_by_chain.items():
        await update_balance(session, referrer_id, float(bonus))
        await add_payment(session, user_id=referrer_id, amount=bonus, payment_system="referral")
        defer_purge(session, cache_key("referral_stats", referrer_id))
        logger.info(f"Начислен бонус {bonus}₽ пользователю {referrer_id} за уровень {lvl}")
        result_map[referrer_id] = bonus

    if CHECK_REFERRAL_REWARD_ISSUED and result_map:
        await mark_referral_reward_issued(session, UserId(u.id))

    return result_map


async def process_cashback(
    session: AsyncSession,
    user_id: int,
    amount: float,
    *,
    operation: str = "balance_topup",
    reference: str | None = None,
    quote: CashbackQuote | None = None,
) -> float:
    """Зачисляет кэшбэк за операцию по действующей ставке."""
    quote = quote or cashback_quote(operation, amount)
    reward = quote.reward_rub
    if reward <= 0 or quote.new_recipient_only:
        return 0.0

    metadata = cashback_metadata(session, operation, reference, amount, quote)
    return await credit_cashback(session, user_id, reward, metadata)


def cashback_metadata(session, operation: str, reference: str | None, amount: float, quote: CashbackQuote) -> dict:
    """Сохраняет условия начисления, действовавшие при оплате."""
    metadata = {"operation": operation, "reference": reference, "base_rub": amount, "percent": quote.rate}
    if quote.starts_at:
        metadata["starts_at"] = quote.starts_at.isoformat()
    if quote.ends_at:
        metadata["ends_at"] = quote.ends_at.isoformat()
    if operation == "gift_create" and session.info.get("cashback_invoice_id"):
        metadata["invoice_id"] = session.info["cashback_invoice_id"]
    return metadata


async def credit_cashback(session: AsyncSession, user_id: int, reward: int, metadata: dict) -> float:
    """Зачисляет рассчитанную сумму и записывает её в историю операций."""
    owner = await resolve_user_optional(session, user_id)
    if owner is None:
        raise ValueError(texts.CASHBACK_USER_NOT_FOUND)
    uid = UserId(owner.id)
    if await update_balance(session, uid, reward) is None:
        raise ValueError(texts.CASHBACK_CREDIT_FAILED)
    await add_payment(
        session,
        user_id=uid,
        amount=reward,
        payment_system="cashback",
        metadata=metadata,
    )
    logger.info("Начислен кэшбэк {} ₽ пользователю {} за {}", reward, uid, metadata["operation"])
    return float(reward)


async def record_paid_purchase(
    session: AsyncSession,
    user_ref: int,
    amount: float,
    operation: str,
    reference: str,
    *,
    previous_expiry_ms: int | None = None,
    new_expiry_ms: int | None = None,
    previous_basis: list | None = None,
    switched: bool = False,
    cashback_withheld_rub: int = 0,
    quote: CashbackQuote | None = None,
) -> int:
    """Учитывает покупку, бонус и его возвращаемую часть в транзакции списания."""
    if amount <= 0 and not previous_basis:
        return 0
    from database.tracking_sources import record_campaign_purchase

    if isinstance(user_ref, UserId):
        uid = user_ref
    else:
        owner = await resolve_user_optional(session, user_ref)
        if owner is None:
            raise ValueError("Владелец покупки не найден")
        uid = UserId(owner.id)
    reward = 0
    if amount > 0:
        await record_campaign_purchase(session, uid, operation, amount)
        reward = int(
            await process_cashback(session, uid, amount, operation=operation, reference=reference, quote=quote)
        )
    if operation == "gift_create" or not (previous_basis or reward):
        return reward

    key_filter = (Key.user_id == uid, Key.client_id == reference)
    if new_expiry_ms is None:
        from services.keys import normalize_expiry_ms

        key = await session.scalar(
            select(Key).where(*key_filter).with_for_update().execution_options(populate_existing=True)
        )
        if key is None:
            raise ValueError("Подписка для учёта кэшбэка не найдена")
        new_expiry_ms = normalize_expiry_ms(key.expiry_time)
        previous_basis = key.cashback_basis
        previous_expiry_ms = new_expiry_ms
    now_ms = int(time() * 1000)
    new_basis = roll_cashback_basis(
        previous_basis,
        max(0, int(previous_expiry_ms or 0) - now_ms),
        max(0, new_expiry_ms - now_ms),
        reward,
        switched=switched,
        withheld=cashback_withheld_rub,
    )
    result = await session.execute(
        update(Key).where(*key_filter).values(cashback_basis=new_basis or None).returning(Key.email)
    )
    email = result.scalar_one()
    if email:
        defer_purge(session, cache_key("key_details", email))
        await invalidate_key_details(email)
    return reward
