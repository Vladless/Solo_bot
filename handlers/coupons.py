import html

from datetime import datetime
from typing import Any

import pytz

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import (
    add_user,
    check_coupon_usage,
    claim_coupon_slot,
    create_coupon_usage,
    get_coupon_by_code_ci,
    get_keys,
    get_tariff_by_id,
    release_coupon_slot,
    update_key_expiry,
)
from database.access.resolution import TelegramId, resolve_user_optional
from database.keys import lock_owned_key_for_operation
from database.models import Coupon, Key
from handlers.admin.panel.headers import section
from handlers.profile import process_callback_view_profile
from handlers.utils import edit_or_send_message
from logger import logger
from middlewares.session import operation_session
from services.coupons import is_new_user
from services.errors import ValidationError
from services.formatting import format_days
from services.operations import renew_key_in_cluster
from services.payments.currency_rates import format_for_user
from settings.buttons import MAIN_MENU
from settings.cache_config import COUPON_ATTEMPTS_PER_MINUTE
from settings.config import ADMIN_ID
from settings.texts import (
    COUPONS_DAYS_HINT,
    COUPONS_DAYS_TITLE,
    COUPON_ALREADY_USED_MSG,
    COUPON_DAYS_ACTIVATED_MSG,
    COUPON_INPUT_PROMPT,
    COUPON_NOT_FOUND_MSG,
)


class CouponActivationState(StatesGroup):
    waiting_for_coupon_code = State()
    waiting_for_key_selection = State()


router = Router()


@router.callback_query(F.data == "activate_coupon")
@router.message(F.text == "/activate_coupon")
async def handle_activate_coupon(callback_query_or_message: Message | CallbackQuery, state: FSMContext, session: Any):
    from services.coupons import peek_percent_hold

    if isinstance(callback_query_or_message, CallbackQuery):
        target_message = callback_query_or_message.message
    else:
        target_message = callback_query_or_message

    user_id = TelegramId(callback_query_or_message.from_user.id)
    held = await peek_percent_hold(session, user_id)

    builder = InlineKeyboardBuilder()
    text = COUPON_INPUT_PROMPT
    if held is not None:
        text = f"{COUPON_INPUT_PROMPT}\n\nСейчас активна скидка {held.percent}% по купону {held.coupon_code}."
        builder.row(InlineKeyboardButton(text="🚫 Снять скидку", callback_data="drop_coupon_hold"))
    builder.row(InlineKeyboardButton(text=MAIN_MENU, callback_data="profile"))

    await edit_or_send_message(
        target_message=target_message,
        text=text,
        reply_markup=builder.as_markup(),
        media_path=None,
    )
    await state.set_state(CouponActivationState.waiting_for_coupon_code)


@router.callback_query(F.data == "drop_coupon_hold")
async def drop_coupon_hold(callback_query: CallbackQuery, state: FSMContext, session: Any):
    """Снимает закрепление скидки и возвращает экран ввода купона."""
    from services.coupons import drop_percent_coupon

    await drop_percent_coupon(session, TelegramId(callback_query.from_user.id))
    await callback_query.answer("Скидка снята")
    await handle_activate_coupon(callback_query, state, session)


@router.message(CouponActivationState.waiting_for_coupon_code, F.text)
async def process_coupon_code(message: Message, state: FSMContext, session: Any):
    coupon_code = message.text.strip()
    await activate_coupon(message, state, session, coupon_code=coupon_code)


async def activate_coupon(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
    coupon_code: str,
    admin: bool = False,
    user_data: dict | None = None,
):
    logger.info(f"Активация купона: {coupon_code}")

    if not admin:
        from core.rate_limit import rate_limit_hit

        _u = user_data or message.from_user or message.chat
        _uid = _u["tg_id"] if isinstance(_u, dict) else getattr(_u, "id", 0)
        _, exceeded = await rate_limit_hit(f"coupon_try:{_uid}", COUPON_ATTEMPTS_PER_MINUTE, 60)
        if exceeded:
            await message.answer("❌ Слишком много попыток. Попробуйте через минуту.")
            await state.clear()
            return

    coupon = await get_coupon_by_code_ci(session, coupon_code)

    if not coupon:
        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(text=MAIN_MENU, callback_data="exit_coupon_input"))
        await message.answer(COUPON_NOT_FOUND_MSG, reply_markup=builder.as_markup())
        return

    if (int(coupon.usage_limit or 0) > 0 and int(coupon.usage_count or 0) >= int(coupon.usage_limit)) or coupon.is_used:
        await message.answer("❌ Лимит активаций купона исчерпан.")
        await state.clear()
        return

    user = user_data or message.from_user or message.chat
    language_code = user.get("language_code") if isinstance(user, dict) else getattr(user, "language_code", None)
    user_id = TelegramId(user["tg_id"] if isinstance(user, dict) else user.id)

    usage = await check_coupon_usage(session, coupon.id, user_id)
    if usage:
        await message.answer(COUPON_ALREADY_USED_MSG)
        await state.clear()
        return

    if getattr(coupon, "new_users_only", False):
        from services.coupons import is_new_user

        if not await is_new_user(session, user_id):
            await message.answer("❌ Этот купон доступен только для новых пользователей.")
            await state.clear()
            return

    if isinstance(user, dict):
        await add_user(session=session, **user)
    else:
        await add_user(
            session=session,
            tg_id=user.id,
            username=getattr(user, "username", None),
            first_name=getattr(user, "first_name", None),
            last_name=getattr(user, "last_name", None),
            language_code=getattr(user, "language_code", None),
            is_bot=getattr(user, "is_bot", False),
        )

    if coupon.amount > 0:
        try:
            from services.coupons import apply_fixed_coupon
            from services.errors import ServiceError

            result = await apply_fixed_coupon(
                session=session,
                user_id=user_id,
                tg_id=user_id,
                code=coupon_code,
            )
            amount_txt = await format_for_user(session, user_id, result.amount, language_code)
            await message.answer(f"✅ Купон активирован, на баланс начислено {amount_txt}.")
            await state.clear()
        except ServiceError as e:
            await message.answer(f"❌ {e.message}")
            await state.clear()
        except Exception as e:
            logger.error(f"Ошибка при активации купона на баланс: {e}")
            await message.answer("❌ Ошибка при активации купона.")
            await state.clear()
        return

    if coupon.days:
        try:
            keys = await get_keys(session, user_id)
            active_keys = [k for k in keys if not k.is_frozen]

            if not active_keys:
                await message.answer("❌ У вас нет активных подписок для продления.")
                await state.clear()
                return

            builder = InlineKeyboardBuilder()
            moscow_tz = pytz.timezone("Europe/Moscow")
            key_rows = []

            for key in active_keys:
                key_display = html.escape((key.alias or key.email).strip())
                expiry_date = datetime.fromtimestamp(key.expiry_time / 1000, tz=moscow_tz).strftime("до %d.%m.%y")
                key_rows.append(f"{key_display}: {expiry_date}")
                builder.button(
                    text=key_display,
                    callback_data=f"extend_key|{key.client_id}|{coupon.id}",
                )

            response_message = section(COUPONS_DAYS_TITLE, *key_rows) + f"\n{COUPONS_DAYS_HINT}"
            builder.button(text="Отмена", callback_data="cancel_coupon_activation")
            builder.adjust(1)

            await message.answer(response_message, reply_markup=builder.as_markup())
            await state.set_state(CouponActivationState.waiting_for_key_selection)
            await state.update_data(coupon_id=coupon.id, user_id=user_id)
        except Exception as e:
            logger.error(f"Ошибка при обработке купона на дни: {e}")
            await message.answer("❌ Ошибка при активации купона.")
            await state.clear()
        return

    if coupon.percent:
        try:
            from services.coupons import hold_percent_coupon
            from services.errors import ServiceError

            held = await hold_percent_coupon(session=session, user_id=user_id, code=coupon_code)
        except ServiceError as e:
            await message.answer(f"❌ {e.message}")
            await state.clear()
            return
        except Exception as e:
            logger.error(f"Ошибка при сохранении скидки: {e}")
            await message.answer("❌ Ошибка при активации купона.")
            await state.clear()
            return

        conditions = []
        if held.tariff_ids:
            from database.tariffs import get_tariff_names_groups_subgroups_durations

            names, _, _, days = await get_tariff_names_groups_subgroups_durations(session, held.tariff_ids)
            labels = [f"{names[i]} · {days[i]} дн." for i in held.tariff_ids if i in names]
            conditions.append("только для тарифов: " + html.escape(", ".join(labels)[:1500] or "—"))
        if held.min_order_amount:
            conditions.append(f"от {held.min_order_amount} ₽")
        if held.max_discount_amount:
            conditions.append(f"не больше {held.max_discount_amount} ₽")
        tail = f" ({', '.join(conditions)})" if conditions else ""
        when = "применится при оплате выбранного тарифа" if held.tariff_ids else "применится при ближайшей оплате"
        await message.answer(f"✅ Скидка {held.percent}% сохранена{tail} — {when}.")
        await state.clear()
        return

    await message.answer("❌ Купон недействителен (нет суммы или дней).")
    await state.clear()


@router.callback_query(F.data.startswith("extend_key|"))
async def handle_key_extension(
    callback_query: CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    admin: bool = False,
):
    parts = callback_query.data.split("|")
    client_id = parts[1]
    coupon_id = int(parts[2])
    tg_id = TelegramId(callback_query.from_user.id)

    try:
        async with operation_session(session) as billing_session:
            async with billing_session.begin_nested():
                result = await billing_session.execute(select(Coupon).where(Coupon.id == coupon_id))
                coupon = result.scalar_one_or_none()
                if (
                    not coupon
                    or not coupon.days
                    or int(coupon.days) <= 0
                    or getattr(coupon, "percent", None) is not None
                    or (int(coupon.usage_limit or 0) > 0 and int(coupon.usage_count or 0) >= int(coupon.usage_limit))
                ):
                    await callback_query.message.edit_text("❌ Купон недействителен или лимит исчерпан.")
                    await state.clear()
                    return

                usage = await check_coupon_usage(billing_session, coupon.id, tg_id)
                if usage:
                    await callback_query.message.edit_text("❌ Вы уже активировали этот купон.")
                    await state.clear()
                    return

                if getattr(coupon, "new_users_only", False):
                    if not await is_new_user(billing_session, tg_id):
                        await callback_query.message.edit_text("❌ Этот купон доступен только для новых пользователей.")
                        await state.clear()
                        return

                owner = await resolve_user_optional(billing_session, tg_id)
                if owner is None:
                    await callback_query.message.edit_text("❌ Выбранная подписка не найдена или заморожена.")
                    await state.clear()
                    return
                result = await billing_session.execute(
                    select(Key).where(Key.user_id == owner.id, Key.client_id == client_id)
                )
                key = result.scalar_one_or_none()
                if key is not None:
                    key = await lock_owned_key_for_operation(billing_session, owner.id, client_id, key.email)
                if not key or key.is_frozen:
                    await callback_query.message.edit_text("❌ Выбранная подписка не найдена или заморожена.")
                    await state.clear()
                    return

                now_ms = int(datetime.now().timestamp() * 1000)
                current_expiry = key.expiry_time
                new_expiry = max(now_ms, current_expiry) + (coupon.days * 86400 * 1000)

                tariff = None
                if key.tariff_id:
                    tariff = await get_tariff_by_id(billing_session, key.tariff_id)
                tariff_gb = int(tariff["traffic_limit"]) if tariff and tariff.get("traffic_limit") else 0
                tariff_devices = int(tariff["device_limit"]) if tariff and tariff.get("device_limit") else 0

                total_gb = (
                    int(key.current_traffic_limit)
                    if getattr(key, "current_traffic_limit", None) is not None
                    else int(key.selected_traffic_limit)
                    if getattr(key, "selected_traffic_limit", None) is not None
                    else tariff_gb
                )
                device_limit = (
                    int(key.current_device_limit)
                    if getattr(key, "current_device_limit", None) is not None
                    else int(key.selected_device_limit)
                    if getattr(key, "selected_device_limit", None) is not None
                    else tariff_devices
                )

                key_subgroup = None
                if tariff:
                    key_subgroup = tariff.get("subgroup_title")

                if not await claim_coupon_slot(billing_session, coupon.id):
                    await edit_or_send_message(
                        target_message=callback_query.message,
                        text="❌ Лимит активаций купона исчерпан.",
                    )
                    await state.clear()
                    return
                reserved = await create_coupon_usage(billing_session, coupon.id, tg_id)
                if not reserved:
                    await release_coupon_slot(billing_session, coupon.id)
                    await edit_or_send_message(
                        target_message=callback_query.message,
                        text="❌ Вы уже активировали этот купон.",
                    )
                    await state.clear()
                    return

                applied = await renew_key_in_cluster(
                    cluster_id=key.server_id,
                    email=key.email,
                    client_id=client_id,
                    new_expiry_time=new_expiry,
                    total_gb=total_gb,
                    session=billing_session,
                    hwid_device_limit=device_limit,
                    reset_traffic=False,
                    target_subgroup=key_subgroup,
                    old_subgroup=key_subgroup,
                    plan=key.tariff_id,
                )
                if not applied:
                    raise ValidationError("Не удалось продлить подписку, купон не использован")
                await update_key_expiry(billing_session, client_id, new_expiry, user_id=key.user_id)

        alias = key.alias or key.email
        expiry_date = datetime.fromtimestamp(new_expiry / 1000, tz=pytz.timezone("Europe/Moscow")).strftime(
            "%d.%m.%y, %H:%M"
        )
        await callback_query.message.answer(
            COUPON_DAYS_ACTIVATED_MSG.format(alias=alias, days=format_days(coupon.days), expiry=expiry_date)
        )
        await process_callback_view_profile(callback_query.message, state, admin, session)
        await state.clear()
    except Exception as e:
        logger.error(f"Ошибка при продлении ключа: {e}")
        await edit_or_send_message(
            target_message=callback_query.message,
            text="❌ Ошибка при активации купона.",
        )
        await state.clear()


@router.callback_query(F.data == "cancel_coupon_activation")
async def cancel_coupon_activation(
    callback_query: CallbackQuery,
    state: FSMContext,
    admin: bool = False,
    session: AsyncSession = None,
):
    await callback_query.message.edit_text("⚠️ Активация купона отменена.")
    await process_callback_view_profile(callback_query.message, state, admin, session)
    await state.clear()


@router.callback_query(F.data == "exit_coupon_input")
async def handle_exit_coupon_input(
    callback_query: CallbackQuery,
    state: FSMContext,
    session: AsyncSession = None,
):
    await state.clear()
    is_admin = callback_query.from_user.id in ADMIN_ID
    await process_callback_view_profile(callback_query.message, state, admin=is_admin, session=session)
