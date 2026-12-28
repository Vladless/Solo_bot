from uuid import uuid4

import aiohttp

from aiogram import F, Router, types
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.ext.asyncio import AsyncSession

from core.settings.payments_config import PAYMENTS_CONFIG
from database import register_pending_payment
from database.access.resolution import TelegramId
from database.payments import resolve_payment_creation_owner
from database.users import get_user_language
from handlers.menu_dialog import menu_response, remember_menu
from handlers.payments.access import balance_topup_enabled
from handlers.payments.keyboards import (
    back_keyboard,
    build_amounts_keyboard,
    parse_amount_from_callback,
    pay_keyboard,
    payment_options_for_user,
    reject_payment_amount,
)
from handlers.utils import edit_or_send_message
from logger import logger
from services.payments.checkout_snapshot import capture_payment_checkout
from services.payments.currency_rates import (
    format_for_user,
    pick_currency,
    to_rub,
)
from services.payments.kassai.merchant import merchant_request_nonce, sign_merchant_request
from services.payments.kassai.sberpay import resolve_sberpay_method
from services.payments.limits import payment_limit_error
from services.payments.owner_refs import payment_owner_token
from services.payments.payment_links import register_payment_creator
from settings.buttons import BACK, KASSAI_CARDS, KASSAI_SBERPAY, KASSAI_SBP, PAY_2
from settings.config import (
    KASSAI_API_KEY,
    KASSAI_DOMAIN,
    KASSAI_FAILURE_URL,
    KASSAI_IP,
    KASSAI_SHOP_ID,
    KASSAI_SUCCESS_URL,
)
from settings.texts import (
    KASSAI_CARDS_DESCRIPTION,
    KASSAI_PAYMENT_MESSAGE,
    KASSAI_SBERPAY_DESCRIPTION,
    KASSAI_SBP_DESCRIPTION,
)


router = Router()


class ReplenishBalanceKassaiState(StatesGroup):
    """Состояния FSM для пополнения баланса через KassaI."""

    choosing_method = State()
    choosing_amount = State()
    waiting_for_payment_confirmation = State()
    entering_custom_amount = State()


KASSAI_METHODS = {
    "cards": {
        "provider_key": "KASSAI_CARDS",
        "method": 36,
        "button": KASSAI_CARDS,
        "desc": KASSAI_CARDS_DESCRIPTION,
    },
    "sberpay": {
        "provider_key": "KASSAI_SBERPAY",
        "method": None,
        "button": KASSAI_SBERPAY,
        "desc": KASSAI_SBERPAY_DESCRIPTION,
    },
    "sbp": {
        "provider_key": "KASSAI_SBP",
        "method": 44,
        "button": KASSAI_SBP,
        "desc": KASSAI_SBP_DESCRIPTION,
    },
}


@router.callback_query(F.data == "pay_kassai", flags={"popup": True, "balance_topup": "checkout"})
async def process_callback_pay_kassai(
    callback_query: types.CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    method_name: str = None,
):
    """Запускает оплату через KassaI."""
    try:
        tg_id = TelegramId(callback_query.from_user.id)
        logger.info(f"User {tg_id} initiated KassaAI payment.")
        await state.clear()

        if method_name:
            method = KASSAI_METHODS.get(method_name)
            if not method or not PAYMENTS_CONFIG.get(method["provider_key"], False):
                await edit_or_send_message(
                    target_message=callback_query.message,
                    text="Ошибка: выбранный способ оплаты недоступен.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
                )
                return

            language_code = await get_user_language(session, tg_id)
            opts = await payment_options_for_user(session, tg_id, language_code, force_currency="RUB")
            builder = build_amounts_keyboard(
                prefix=f"kassai_{method_name}",
                pattern="{prefix}_amount|{price}",
                back_cb="balance",
                custom_cb=f"kassai_custom_amount|{method_name}",
                opts=opts,
            )

            await edit_or_send_message(
                target_message=callback_query.message,
                text=method["desc"],
                reply_markup=builder,
            )
            await state.update_data(
                kassai_method=method_name,
                message_id=callback_query.message.message_id,
                chat_id=callback_query.message.chat.id,
            )
            await state.set_state(ReplenishBalanceKassaiState.choosing_amount)
            return

        builder = InlineKeyboardBuilder()
        for name, method in KASSAI_METHODS.items():
            if PAYMENTS_CONFIG.get(method["provider_key"], False):
                builder.row(
                    InlineKeyboardButton(
                        text=method["button"],
                        callback_data=f"kassai_method|{name}",
                    )
                )
        builder.row(InlineKeyboardButton(text=BACK, callback_data="balance" if balance_topup_enabled() else "profile"))

        await edit_or_send_message(
            target_message=callback_query.message,
            text="Выберите способ оплаты через KassaAI:",
            reply_markup=builder.as_markup(),
        )
        await state.update_data(
            message_id=callback_query.message.message_id,
            chat_id=callback_query.message.chat.id,
        )
        await state.set_state(ReplenishBalanceKassaiState.choosing_method)

    except Exception as e:
        logger.error(f"Error in process_callback_pay_kassai for user {callback_query.message.chat.id}: {e}")
        await callback_query.answer(
            "Произошла ошибка при инициализации платежа. Попробуйте позже.",
            show_alert=True,
        )


@router.callback_query(F.data.startswith("kassai_method|"), flags={"balance_topup": True})
async def process_method_selection(callback_query: types.CallbackQuery, state: FSMContext, session: AsyncSession):
    method_name = callback_query.data.split("|")[1]
    method = KASSAI_METHODS.get(method_name)

    if not method or not PAYMENTS_CONFIG.get(method["provider_key"], False):
        await edit_or_send_message(
            target_message=callback_query.message,
            text="Ошибка: выбранный способ оплаты недоступен.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        return

    await state.update_data(kassai_method=method_name)
    tg_id = TelegramId(callback_query.from_user.id)

    language_code = await get_user_language(session, tg_id)
    opts = await payment_options_for_user(session, tg_id, language_code, force_currency="RUB")
    builder = build_amounts_keyboard(
        prefix=f"kassai_{method_name}",
        pattern="{prefix}_amount|{price}",
        back_cb="pay_kassai",
        custom_cb=f"kassai_custom_amount|{method_name}",
        opts=opts,
    )

    await edit_or_send_message(
        target_message=callback_query.message,
        text=method["desc"],
        reply_markup=builder,
    )
    await state.update_data(message_id=callback_query.message.message_id, chat_id=callback_query.message.chat.id)
    await state.set_state(ReplenishBalanceKassaiState.choosing_amount)


@router.callback_query(F.data.startswith("kassai_custom_amount|"), flags={"balance_topup": True})
async def process_custom_amount_button(callback_query: types.CallbackQuery, state: FSMContext, session: AsyncSession):
    method_name = callback_query.data.split("|")[1]
    await state.update_data(kassai_method=method_name)

    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text=BACK, callback_data=f"pay_kassai_{method_name}"))

    language_code = await get_user_language(session, callback_query.from_user.id)
    currency = pick_currency(language_code)

    currency_text = "рублях (₽)" if currency == "RUB" else "долларах ($)"
    await edit_or_send_message(
        target_message=callback_query.message,
        text=f"Пожалуйста, введите сумму пополнения в {currency_text}.",
        reply_markup=builder.as_markup(),
    )
    await remember_menu(callback_query.message, state, "kassai_prompt")
    await state.set_state(ReplenishBalanceKassaiState.entering_custom_amount)


@router.message(ReplenishBalanceKassaiState.entering_custom_amount, flags={"balance_topup": True})
async def handle_custom_amount_input(message: types.Message, state: FSMContext, session: AsyncSession):
    respond = await menu_response(message, state, "kassai_prompt")
    data = await state.get_data()
    method_name = data.get("kassai_method")
    method = KASSAI_METHODS.get(method_name)

    if not method or not PAYMENTS_CONFIG.get(method["provider_key"], False):
        await respond(
            text="Ошибка: выбранный способ оплаты недоступен.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        return

    language_code = await get_user_language(session, message.from_user.id)
    currency = pick_currency(language_code)

    try:
        user_amount = int(message.text.strip())
        if user_amount <= 0:
            raise ValueError

    except Exception:
        await respond(
            text="❌ Некорректная сумма. Введите целое число больше 0.",
            reply_markup=back_keyboard(f"pay_kassai_{method_name}"),
        )
        return

    if currency == "RUB":
        amount_rub = user_amount
    else:
        timeout = aiohttp.ClientTimeout(total=30, connect=10)
        async with aiohttp.ClientSession(timeout=timeout) as session_http:
            amount_rub = int(await to_rub(user_amount, "USD", session=session_http))

    if await reject_payment_amount(
        message, method["provider_key"], amount_rub, respond=respond, back_cb=f"pay_kassai_{method_name}"
    ):
        return
    await state.update_data(amount=amount_rub)
    payment_url = await generate_kassai_payment_link(amount_rub, TelegramId(message.from_user.id), method, session)

    if not payment_url or payment_url == "https://fk.life/":
        await respond(
            text="❌ Произошла ошибка при создании платежа. Попробуйте позже или выберите другой способ оплаты.",
            reply_markup=back_keyboard(f"pay_kassai_{method_name}"),
        )
        return

    confirm_keyboard = pay_keyboard(payment_url, pay_text=PAY_2, back_cb="balance")

    tg_id = TelegramId(message.from_user.id)
    amount_text = await format_for_user(session, tg_id, float(amount_rub), language_code, force_currency="RUB")

    await respond(
        text=KASSAI_PAYMENT_MESSAGE.format(amount=amount_text),
        reply_markup=confirm_keyboard,
    )

    await state.set_state(ReplenishBalanceKassaiState.waiting_for_payment_confirmation)


@router.callback_query(
    F.data.startswith(tuple(f"kassai_{name}_amount|" for name in KASSAI_METHODS)),
    flags={"balance_topup": True},
)
async def process_amount_selection(callback_query: types.CallbackQuery, state: FSMContext, session: AsyncSession):
    method_name = callback_query.data.split("_amount|", 1)[0].removeprefix("kassai_")
    amount = parse_amount_from_callback(callback_query.data, prefixes=[f"kassai_{name}" for name in KASSAI_METHODS])
    if amount is None:
        await edit_or_send_message(
            target_message=callback_query.message,
            text="Некорректная сумма.",
            reply_markup=back_keyboard(f"pay_kassai_{method_name}"),
        )
        return

    method = KASSAI_METHODS.get(method_name)

    if not method or not PAYMENTS_CONFIG.get(method["provider_key"], False):
        await edit_or_send_message(
            target_message=callback_query.message,
            text="Ошибка: выбранный способ оплаты недоступен.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        return

    if await reject_payment_amount(
        callback_query.message, method["provider_key"], amount, back_cb=f"pay_kassai_{method_name}"
    ):
        return

    await state.update_data(amount=amount)
    payment_url = await generate_kassai_payment_link(amount, TelegramId(callback_query.from_user.id), method, session)

    if not payment_url or payment_url == "https://fk.life/":
        await edit_or_send_message(
            target_message=callback_query.message,
            text="❌ Произошла ошибка при создании платежа. Попробуйте позже или выберите другой способ оплаты.",
            reply_markup=back_keyboard(f"pay_kassai_{method_name}"),
        )
        return

    confirm_keyboard = pay_keyboard(payment_url, pay_text=PAY_2, back_cb="balance")

    tg_id = TelegramId(callback_query.from_user.id)
    language_code = await get_user_language(session, tg_id)
    amount_text = await format_for_user(session, tg_id, float(amount), language_code, force_currency="RUB")

    await edit_or_send_message(
        target_message=callback_query.message,
        text=KASSAI_PAYMENT_MESSAGE.format(amount=amount_text),
        reply_markup=confirm_keyboard,
    )

    await state.set_state(ReplenishBalanceKassaiState.waiting_for_payment_confirmation)


async def generate_kassai_payment_link(
    amount: int,
    tg_id: int,
    method: dict,
    session: AsyncSession | None = None,
    *,
    payment_id: str | None = None,
    success_url: str | None = None,
    failure_url: str | None = None,
    metadata: dict | None = None,
) -> str:
    """Создаёт заказ KassaI и возвращает ссылку на оплату."""
    method_id = method["method"]
    if method.get("provider_key") == "KASSAI_SBERPAY":
        method_id = await resolve_sberpay_method()
        if method_id is None:
            logger.warning("KassaAI: не удалось однозначно определить доступный способ SberPay")
            return ""
    tg_id = await resolve_payment_creation_owner(session, tg_id)
    metadata = await capture_payment_checkout(session, tg_id, metadata)
    if session is not None:
        await session.commit()
    unique_payment_id = payment_id or f"{uuid4().hex}_{payment_owner_token(tg_id)}"
    url = "https://api.fk.life/v1/orders/create"

    headers = {"Content-Type": "application/json"}

    client_email = f"{tg_id}@{KASSAI_DOMAIN}"
    client_ip = KASSAI_IP

    data_for_signature = {
        "shopId": KASSAI_SHOP_ID,
        "i": method_id,
        "email": client_email,
        "ip": client_ip,
        "amount": int(amount),
        "currency": "RUB",
        "success_url": success_url or KASSAI_SUCCESS_URL,
        "failure_url": failure_url or KASSAI_FAILURE_URL,
        "paymentId": unique_payment_id,
    }

    timeout = aiohttp.ClientTimeout(total=60, connect=10)
    try:
        async with (
            merchant_request_nonce(KASSAI_SHOP_ID) as nonce,
            aiohttp.ClientSession(timeout=timeout) as http_session,
        ):
            data_for_signature["nonce"] = nonce
            data = {**data_for_signature, "signature": sign_merchant_request(data_for_signature, KASSAI_API_KEY)}
            async with http_session.post(url, headers=headers, json=data, timeout=60) as resp:
                if resp.status == 200:
                    try:
                        resp_json = await resp.json()
                        if resp_json.get("type") == "success":
                            payment_url = resp_json.get("location")
                            if payment_url:
                                await register_pending_payment(
                                    payment_id=unique_payment_id,
                                    tg_id=tg_id,
                                    amount=float(amount),
                                    payment_system="kassai",
                                    currency="RUB",
                                    metadata=metadata,
                                )
                                logger.info(f"KassaAI payment URL created for user {tg_id}")
                                return payment_url
                            logger.error(f"KassaAI: No location in response: {resp_json}")
                            return "https://fk.life/"
                        logger.error(f"KassaAI: Unsuccessful response: {resp_json}")
                        return "https://fk.life/"
                    except Exception as e:
                        logger.error(f"KassaAI: Error parsing JSON response: {e}")
                        text = await resp.text()
                        logger.error(f"KassaAI: Response content: {text}")
                        return "https://fk.life/"
                else:
                    try:
                        error_json = await resp.json()
                        logger.error(f"KassaAI API error: status={resp.status}, response={error_json}")
                    except Exception:
                        text = await resp.text()
                        logger.error(f"KassaAI API error: status={resp.status}, non-JSON response: {text}")
                    return "https://fk.life/"
    except Exception as e:
        logger.error(f"Error creating KassaAI order: {e}")
        return "https://fk.life/"


def create_link_factory(method_name: str):
    async def create_link(
        session: AsyncSession,
        tg_id: int,
        amount: float,
        currency: str,
        success_url: str | None,
        failure_url: str | None,
        metadata: dict | None,
    ) -> tuple[str, str | None]:
        tg_id = await resolve_payment_creation_owner(session, tg_id)
        if currency != "RUB":
            raise ValueError("KassaI поддерживает только RUB")
        method = KASSAI_METHODS.get(method_name)
        if not method or not PAYMENTS_CONFIG.get(method["provider_key"], False):
            raise ValueError("Способ оплаты KassaI недоступен")
        amount_int = int(amount)
        payment_id = f"{uuid4().hex}_{payment_owner_token(tg_id)}"
        if error := payment_limit_error(method["provider_key"], amount):
            raise ValueError(error)
        url = await generate_kassai_payment_link(
            amount_int,
            tg_id,
            method,
            session,
            payment_id=payment_id,
            success_url=success_url,
            failure_url=failure_url,
            metadata=metadata,
        )
        if not url or url == "https://fk.life/":
            raise ValueError("Не удалось создать платёж KassaI")
        return (url, payment_id)

    return create_link


register_payment_creator("KASSAI_CARDS", create_link_factory("cards"))
register_payment_creator("KASSAI_SBP", create_link_factory("sbp"))
register_payment_creator("KASSAI_SBERPAY", create_link_factory("sberpay"))
