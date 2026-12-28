from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from database.access.resolution import UserId, resolve_user_optional
from database.coupons import (
    apply_percent_coupon,
    check_coupon_usage,
    claim_coupon_slot,
    clear_coupon_hold,
    create_coupon_usage,
    get_coupon_by_code_ci,
    get_coupon_hold,
    lock_coupon_for_usage,
    release_coupon_slot,
    reserve_coupon_usage,
    set_coupon_hold,
)
from database.keys import count_active_keys_for_user
from database.models import Coupon
from database.payments import add_payment, count_successful_payments
from database.users import get_locked_balance, update_balance
from logger import logger

from .errors import LimitExceededError, NotFoundError, ServiceError, ValidationError


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def coupon_matches_tariff(coupon: Coupon, tariff_id: int | None) -> bool:
    """Проверяет целевой тариф заказа без расходования купона."""
    allowed = getattr(coupon, "tariff_ids", None)
    if allowed is None:
        return True
    return isinstance(allowed, list) and type(tariff_id) is int and tariff_id in allowed


async def resolve_percent_coupon(
    session: AsyncSession,
    billing_user_id: int,
    base_price_rub: int,
    coupon_code: str | None,
    *,
    tariff_id: int | None = None,
    cleanup_invalid_hold: bool = True,
) -> tuple[int, int, int | None, str | None]:
    """Рассчитывает скидку по введённому или закреплённому купону."""
    normalized = (coupon_code or "").strip()
    if not normalized:
        return await _resolve_held_coupon(
            session, billing_user_id, base_price_rub, tariff_id=tariff_id, cleanup_invalid_hold=cleanup_invalid_hold
        )

    coupon = await get_coupon_by_code_ci(session, normalized)
    if coupon is None:
        raise NotFoundError("Купон не найден")

    await _check_percent_coupon(session, coupon, billing_user_id)
    if not coupon_matches_tariff(coupon, tariff_id):
        raise ValidationError("Купон не действует для этого заказа")

    discounted_price, discount_rub = apply_percent_coupon(int(base_price_rub), coupon)
    if int(discount_rub) <= 0:
        raise ValidationError("Купон не применим к текущей сумме")

    return int(discounted_price), int(discount_rub), int(coupon.id), str(coupon.code or normalized)


async def resolve_percent_coupon_soft(
    session: AsyncSession,
    billing_user_id: int,
    base_price_rub: int,
    coupon_code: str | None,
    *,
    tariff_id: int | None = None,
    cleanup_invalid_hold: bool = True,
) -> tuple[int, int, int | None, str | None]:
    """Возвращает цену со скидкой, а при непригодном купоне — базовую цену."""
    try:
        return await resolve_percent_coupon(
            session=session,
            billing_user_id=billing_user_id,
            base_price_rub=base_price_rub,
            coupon_code=coupon_code,
            tariff_id=tariff_id,
            cleanup_invalid_hold=cleanup_invalid_hold,
        )
    except ServiceError as e:
        logger.info("[Coupon] Купон не применён ({}): {}", e.code, e.message)
        return int(base_price_rub), 0, None, None


async def _resolve_held_coupon(
    session: AsyncSession,
    billing_user_id: int,
    base_price_rub: int,
    *,
    tariff_id: int | None = None,
    cleanup_invalid_hold: bool,
) -> tuple[int, int, int | None, str | None]:
    """Применяет закреплённый купон или снимает непригодную скидку."""
    coupon = await get_coupon_hold(session, billing_user_id)
    if coupon is None or not coupon_matches_tariff(coupon, tariff_id):
        return int(base_price_rub), 0, None, None

    try:
        await _check_percent_coupon(session, coupon, billing_user_id)
    except ServiceError:
        if cleanup_invalid_hold:
            await clear_coupon_hold(session, billing_user_id)
        return int(base_price_rub), 0, None, None

    discounted_price, discount_rub = apply_percent_coupon(int(base_price_rub), coupon)
    if int(discount_rub) <= 0:
        return int(base_price_rub), 0, None, None

    return int(discounted_price), int(discount_rub), int(coupon.id), str(coupon.code or "")


async def check_coupon_eligibility(session: AsyncSession, coupon: Coupon, billing_user_id: int) -> None:
    """Проверяет доступность купона без расходования активации."""
    _check_coupon_limits(coupon)
    if await check_coupon_usage(session, int(coupon.id), billing_user_id):
        raise LimitExceededError("Вы уже использовали этот купон")
    if bool(getattr(coupon, "new_users_only", False)):
        await _check_new_user(session, billing_user_id)


async def _check_percent_coupon(session: AsyncSession, coupon: Coupon, billing_user_id: int) -> None:
    """Проверяет пригодность процентного купона для клиента."""
    await check_coupon_eligibility(session, coupon, billing_user_id)
    if getattr(coupon, "percent", None) is None:
        raise ValidationError("Поддерживаются только процентные купоны")


async def reserve_percent_coupon(
    session: AsyncSession,
    coupon_id: int,
    billing_user_id: UserId,
    *,
    tariff_id: int | None = None,
    paid_quote: bool = False,
) -> None:
    """Закрепляет одно использование скидки до обращения к панели."""
    coupon = await lock_coupon_for_usage(session, coupon_id)
    if coupon is None:
        raise NotFoundError("Купон не найден")
    if not coupon_matches_tariff(coupon, tariff_id):
        raise ValidationError("Купон не действует для этого заказа")
    if paid_quote:
        if coupon.percent is None:
            raise ValidationError("Поддерживаются только процентные купоны")
        if await check_coupon_usage(session, coupon_id, billing_user_id):
            raise LimitExceededError("Вы уже использовали этот купон")
    else:
        await _check_percent_coupon(session, coupon, billing_user_id)
    if not await reserve_coupon_usage(session, coupon_id, billing_user_id, honor_paid_quote=paid_quote):
        raise LimitExceededError("Купон уже использован или лимит активаций исчерпан")


@dataclass(slots=True, eq=False, repr=False, match_args=False)
class CouponHoldResult:
    coupon_code: str
    percent: int
    max_discount_amount: int | None
    min_order_amount: int | None
    tariff_ids: list[int] | None = None


async def hold_percent_coupon(session: AsyncSession, user_id: int, code: str) -> CouponHoldResult:
    """Закрепляет процентный купон за клиентом до ближайшей оплаты."""
    normalized = (code or "").strip()
    if not normalized:
        raise ValidationError("Введите код купона")

    coupon = await get_coupon_by_code_ci(session, normalized)
    if coupon is None:
        raise NotFoundError("Купон не найден")

    await _check_percent_coupon(session, coupon, user_id)

    if not await set_coupon_hold(session, user_id, int(coupon.id)):
        raise ValidationError("Не удалось сохранить скидку")

    return CouponHoldResult(
        tariff_ids=getattr(coupon, "tariff_ids", None),
        coupon_code=str(coupon.code or normalized),
        percent=int(getattr(coupon, "percent", 0) or 0),
        max_discount_amount=(
            int(coupon.max_discount_amount) if getattr(coupon, "max_discount_amount", None) is not None else None
        ),
        min_order_amount=(
            int(coupon.min_order_amount) if getattr(coupon, "min_order_amount", None) is not None else None
        ),
    )


async def peek_percent_hold(session: AsyncSession, user_id: int) -> CouponHoldResult | None:
    """Возвращает действующую закреплённую скидку клиента."""
    coupon = await get_coupon_hold(session, user_id)
    if coupon is None:
        return None

    try:
        await _check_percent_coupon(session, coupon, user_id)
    except ServiceError:
        await clear_coupon_hold(session, user_id)
        return None

    return CouponHoldResult(
        tariff_ids=getattr(coupon, "tariff_ids", None),
        coupon_code=str(coupon.code or ""),
        percent=int(getattr(coupon, "percent", 0) or 0),
        max_discount_amount=(
            int(coupon.max_discount_amount) if getattr(coupon, "max_discount_amount", None) is not None else None
        ),
        min_order_amount=(
            int(coupon.min_order_amount) if getattr(coupon, "min_order_amount", None) is not None else None
        ),
    )


async def drop_percent_coupon(session: AsyncSession, user_id: int) -> None:
    """Снимает закрепление скидки у клиента."""
    await clear_coupon_hold(session, user_id)


@dataclass(slots=True, eq=False, repr=False, match_args=False)
class CouponApplyResult:
    coupon_code: str
    amount: int
    balance: float


async def apply_fixed_coupon(
    session: AsyncSession,
    user_id: int,
    tg_id: int | None,
    code: str,
) -> CouponApplyResult:
    """Активирует купон с фиксированной суммой и зачисляет её на баланс."""
    from middlewares.session import operation_session

    async with operation_session(session) as session:
        owner = await resolve_user_optional(session, user_id)
        if owner is None:
            raise NotFoundError("Пользователь не найден")
        user_id = UserId(owner.id)
        normalized = code.strip()
        if not normalized:
            raise ValidationError("Введите код купона")
        if await get_locked_balance(session, user_id) is None:
            raise NotFoundError("Пользователь не найден")

        coupon = await get_coupon_by_code_ci(session, normalized)
        if coupon is None:
            raise NotFoundError("Купон не найден")

        await check_coupon_eligibility(session, coupon, user_id)

        percent = getattr(coupon, "percent", None)
        if percent is not None:
            raise ValidationError("Этот купон применяется при оплате тарифа")

        days = int(getattr(coupon, "days", 0) or 0)
        if days > 0:
            raise ValidationError("Купон на продление применяйте через Telegram-бота")

        amount = int(getattr(coupon, "amount", 0) or 0)
        if amount <= 0:
            raise ValidationError("Купон недействителен")

        async with session.begin_nested():
            if not await claim_coupon_slot(session, int(coupon.id)):
                raise ValidationError("Лимит активаций купона исчерпан")
            if not await create_coupon_usage(session, int(coupon.id), user_id):
                await release_coupon_slot(session, int(coupon.id))
                raise ValidationError("Купон уже активирован")
            balance = await update_balance(session, user_id, float(amount))
            if balance is None:
                raise ValidationError("Не удалось начислить купон")
            await add_payment(
                session=session,
                user_id=int(user_id),
                amount=float(amount),
                payment_system="coupon",
                status="success",
                currency="RUB",
            )

        return CouponApplyResult(
            coupon_code=str(coupon.code or normalized),
            amount=amount,
            balance=float(balance),
        )


def _check_coupon_limits(coupon: Coupon) -> None:
    usage_limit = int(getattr(coupon, "usage_limit", 0) or 0)
    usage_count = int(getattr(coupon, "usage_count", 0) or 0)
    is_used = bool(getattr(coupon, "is_used", False))
    if usage_limit > 0 and (is_used or usage_count >= usage_limit):
        raise LimitExceededError("Лимит активаций купона исчерпан")


async def is_new_user(session: AsyncSession, user_id: int) -> bool:
    """Проверяет, что у клиента нет ни успешных платежей, ни активных ключей."""
    owner = await resolve_user_optional(session, user_id)
    if owner is None:
        return True
    payments_count = await count_successful_payments(session, owner.id)
    keys_count = await count_active_keys_for_user(session, owner.id)
    return payments_count == 0 and keys_count == 0


async def _check_new_user(session: AsyncSession, user_id: int) -> None:
    if not await is_new_user(session, user_id):
        raise ValidationError("Этот купон доступен только для новых пользователей")
