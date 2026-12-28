from __future__ import annotations

from math import isfinite
from time import time
from typing import TYPE_CHECKING

from sqlalchemy import select, update

from core.redis_cache import cache_key
from core.referral_rates import parse_referral_rates, referral_bonus
from core.settings.money_config import MONEY_CONFIG, CashbackQuote, cashback_quote, get_referral_new_client_source
from database import add_payment
from database.access.resolution import UserId, resolve_user_optional
from database.cache_purge import defer_purge
from database.invite_attribution import confirmed_signup_kind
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


_REFERRAL_SIGNUP_EVENTS = {
    "link": ("referral",),
    "gift": ("gift",),
    "link_or_gift": ("referral", "gift"),
}


async def process_referrals(session: AsyncSession, user_id: int, amount: float) -> dict[int, float]:
    """Начисляет реферальные бонусы по цепочке."""
    if not isfinite(amount) or amount <= 0:
        return {}
    u = await resolve_user_optional(session, user_id)
    if u is None:
        return {}

    first_level_referral = await get_referral_by_referred_id(session, UserId(u.id))
    if first_level_referral is None:
        return {}
    if CHECK_REFERRAL_REWARD_ISSUED and first_level_referral.get("reward_issued"):
        return {}

    new_only = MONEY_CONFIG.get("REFERRAL_REWARD_NEW_ONLY") is True
    schedules = {
        "referral": MONEY_CONFIG.get("REFERRAL_LINK_REWARD_RATES", ""),
        "gift": MONEY_CONFIG.get("REFERRAL_GIFT_REWARD_RATES", ""),
    }
    overrides = {}
    if new_only or any(schedules.values()):
        source = get_referral_new_client_source() if new_only else "link_or_gift"
        kind = await confirmed_signup_kind(
            session,
            kinds=_REFERRAL_SIGNUP_EVENTS[source],
            inviter_id=first_level_referral["referrer_user_id"],
            invitee_id=u.id,
        )
        if kind is None and new_only:
            return {}
        if kind is not None:
            overrides = parse_referral_rates(schedules[kind])

    max_levels = max(REFERRAL_BONUS_PERCENTAGES.keys() | overrides.keys(), default=0)
    current_id = UserId(u.id)
    visited = {current_id}
    bonus_by_chain: dict[int, tuple[float, int]] = {}

    for level in range(1, max_levels + 1):
        referral = first_level_referral if level == 1 else await get_referral_by_referred_id(session, current_id)
        if not referral:
            break
        referrer_id = UserId(referral["referrer_user_id"])
        if referrer_id in visited:
            logger.warning(f"Повторный участник в цепочке рефералов пользователя {u.id}")
            break
        visited.add(referrer_id)
        bonus = referral_bonus(amount, REFERRAL_BONUS_PERCENTAGES.get(level, 0), overrides.get(level))
        if bonus > 0:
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
    if reward <= 0 or quote.gift_rule != "purchase":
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
    if operation == "gift_create":
        metadata["gift_rule"] = quote.gift_rule
        if session.info.get("cashback_invoice_id"):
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
    carried_credit_rub: int = 0,
    switched: bool = False,
    cashback_withheld_rub: int = 0,
    quote: CashbackQuote | None = None,
) -> int:
    """Учитывает покупку, бонус и его возвращаемую часть в транзакции списания."""
    if amount <= 0 and operation == "gift_create":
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
    if operation == "gift_create":
        return reward

    key_filter = (Key.user_id == uid, Key.client_id == reference)
    if new_expiry_ms is None:
        from services.keys import normalize_expiry_ms

        key = await session.scalar(
            select(Key).where(*key_filter).with_for_update().execution_options(populate_existing=True)
        )
        if key is None:
            if not reward:
                return 0
            raise ValueError("Подписка для учёта кэшбэка не найдена")
        new_expiry_ms = normalize_expiry_ms(key.expiry_time)
        previous_basis = key.cashback_basis
        previous_expiry_ms = 0 if operation == "tariff_purchase" else new_expiry_ms
    now_ms = int(time() * 1000)
    new_basis = roll_cashback_basis(
        previous_basis,
        max(0, int(previous_expiry_ms or 0) - now_ms),
        max(0, new_expiry_ms - now_ms),
        reward,
        switched=switched,
        withheld=cashback_withheld_rub,
        paid_rub=amount + carried_credit_rub - cashback_withheld_rub,
    )
    result = await session.execute(
        update(Key).where(*key_filter).values(cashback_basis=new_basis or None).returning(Key.email)
    )
    email = result.scalar_one()
    if email:
        defer_purge(session, cache_key("key_details", email))
        await invalidate_key_details(email)
    return reward
