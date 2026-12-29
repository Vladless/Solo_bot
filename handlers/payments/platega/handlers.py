from aiogram import Router
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_temporary_data
from database.access.resolution import TelegramId
from database.models import User
from handlers.payments.keyboards import reject_payment_amount
from handlers.utils import edit_or_send_message
from logger import logger
from services.payments.currency_rates import format_for_user
from settings.buttons import MAIN_MENU, PAY_2
from settings.texts import PLATEGA_PAYMENT_MESSAGE

from ..constants import ALLOWED_TEMP_PAYMENT_STATES
from .service import (
    PLATEGA_METHODS,
    _platega_credentials_ok,
    _platega_method_enabled,
    generate_platega_payment_link,
    router as service_router,
)


router = Router(name="platega_router")
router.include_router(service_router)


async def _handle_custom_amount_input_platega(
    event,
    session: AsyncSession,
    method_name: str,
    pay_button_text: str = PAY_2,
    main_menu_text: str = MAIN_MENU,
):
    message = event.message
    from_user = event.from_user
    tg_id = TelegramId(from_user.id)

    temp_data = await get_temporary_data(session, tg_id)
    if not temp_data or temp_data["state"] not in ALLOWED_TEMP_PAYMENT_STATES:
        await edit_or_send_message(
            target_message=message,
            text="❌ Не удалось получить данные для оплаты.",
        )
        return

    amount = int(temp_data["data"].get("required_amount", 0))
    if amount <= 0:
        await edit_or_send_message(
            target_message=message,
            text="❌ Не удалось определить сумму оплаты.",
        )
        return

    method = PLATEGA_METHODS.get(method_name)
    if not method or not _platega_method_enabled(method):
        await edit_or_send_message(
            target_message=message,
            text="❌ Этот способ оплаты Platega временно недоступен.",
        )
        return

    if not _platega_credentials_ok():
        await edit_or_send_message(
            target_message=message,
            text="❌ Платёжная система Platega временно недоступна.",
        )
        return

    if await reject_payment_amount(message, method["provider_key"], amount):
        return

    try:
        payment_url = await generate_platega_payment_link(amount, tg_id, method, session)

        if not payment_url:
            await edit_or_send_message(
                target_message=message,
                text="❌ Произошла ошибка при создании платежа. Попробуйте позже или выберите другой способ оплаты.",
            )
            return

        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text=pay_button_text, url=payment_url)],
                [InlineKeyboardButton(text=main_menu_text, callback_data="profile")],
            ]
        )

        result = await session.execute(select(User.language_code).where(User.tg_id == tg_id))
        language_code = result.scalar_one_or_none()
        amount_text = await format_for_user(
            session,
            tg_id,
            float(amount),
            language_code,
            force_currency=method["currency"],
        )
        text_out = PLATEGA_PAYMENT_MESSAGE.format(amount=amount_text)

        await edit_or_send_message(target_message=message, text=text_out, reply_markup=markup)
    except Exception as e:
        logger.error(f"[Platega] Ошибка при создании платежа ({method_name}) для пользователя {tg_id}: {e}")
        await edit_or_send_message(
            target_message=message,
            text="Произошла ошибка при создании платежа. Попробуйте позже.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )


async def handle_custom_amount_input_platega_sbp(
    event,
    session: AsyncSession,
    pay_button_text: str = PAY_2,
    main_menu_text: str = MAIN_MENU,
):
    await _handle_custom_amount_input_platega(event, session, "sbp", pay_button_text, main_menu_text)


async def handle_custom_amount_input_platega_cards(
    event,
    session: AsyncSession,
    pay_button_text: str = PAY_2,
    main_menu_text: str = MAIN_MENU,
):
    await _handle_custom_amount_input_platega(event, session, "cards", pay_button_text, main_menu_text)


async def handle_custom_amount_input_platega_int(
    event,
    session: AsyncSession,
    pay_button_text: str = PAY_2,
    main_menu_text: str = MAIN_MENU,
):
    await _handle_custom_amount_input_platega(event, session, "int", pay_button_text, main_menu_text)


async def handle_custom_amount_input_platega_crypto(
    event,
    session: AsyncSession,
    pay_button_text: str = PAY_2,
    main_menu_text: str = MAIN_MENU,
):
    await _handle_custom_amount_input_platega(event, session, "crypto", pay_button_text, main_menu_text)
