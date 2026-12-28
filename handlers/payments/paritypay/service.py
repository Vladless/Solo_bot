import json
import time
import uuid

from urllib.parse import urlsplit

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
from handlers.payments.access import balance_topup_enabled
from handlers.payments.keyboards import (
    build_amounts_keyboard,
    parse_amount_from_callback,
    pay_keyboard,
    payment_options_for_user,
    reject_payment_amount,
)
from handlers.utils import edit_or_send_message
from logger import logger
from services.payments.checkout_snapshot import capture_payment_checkout
from services.payments.currency_rates import format_for_user
from services.payments.limits import payment_limit_error
from services.payments.owner_refs import payment_owner_token
from services.payments.payment_links import register_payment_creator
from settings import texts
from settings.buttons import BACK, PARITYPAY_CRYPTO, PARITYPAY_FORM, PARITYPAY_SBP, PAY_2
from settings.config import (
    PARITYPAY_API_SECRET_KEY,
    PARITYPAY_API_URL,
    PARITYPAY_CALLBACK_URL,
    PARITYPAY_FAIL_URL,
    PARITYPAY_SHOP_ID,
    PARITYPAY_SUCCESS_URL,
)
from settings.texts import (
    PARITYPAY_PAYMENT_MESSAGE,
    PARITYPAY_SBP_DESCRIPTION,
)


router = Router()


class ReplenishBalanceParityPay(StatesGroup):
    choosing_method = State()
    choosing_amount = State()
    waiting_for_payment_confirmation = State()
    entering_custom_amount = State()


PARITYPAY_METHODS = {
    "sbp": {
        "provider_key": "PARITYPAY_SBP",
        "service": "sbp",
        "button": PARITYPAY_SBP,
        "desc": PARITYPAY_SBP_DESCRIPTION,
    },
    "crypto": {
        "provider_key": "PARITYPAY_CRYPTO",
        "service": "crypto",
        "button": PARITYPAY_CRYPTO,
        "desc": getattr(texts, "PARITYPAY_CRYPTO_DESCRIPTION", PARITYPAY_CRYPTO),
    },
    "form": {
        "provider_key": "PARITYPAY_FORM",
        "service": None,
        "button": PARITYPAY_FORM,
        "desc": getattr(texts, "PARITYPAY_FORM_DESCRIPTION", PARITYPAY_FORM),
    },
}


def _new_paritypay_order_id(tg_id: int) -> str:
    return f"{int(time.time())}_{payment_owner_token(tg_id)}_{uuid.uuid4().hex}"


def _paritypay_invoice_create_url() -> str:
    configured_url = (PARITYPAY_API_URL or "").strip().rstrip("/")
    configured_host = (urlsplit(configured_url).hostname or "").casefold()
    if configured_host in {"api.paritypay.ru", "api.paritypay.net"}:
        return "https://api.paritypay.net/v2/invoice/create"
    if not configured_url:
        configured_url = "https://api.paritypay.net"
    return f"{configured_url}/v2/invoice/create"


async def process_callback_pay_paritypay(
    callback_query: types.CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    method_name: str | None = None,
):
    try:
        tg_id = TelegramId(callback_query.from_user.id)
        logger.info(f"User {tg_id} initiated ParityPay payment.")
        await state.clear()

        if method_name:
            method = PARITYPAY_METHODS.get(method_name)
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
                prefix=f"paritypay_{method_name}",
                pattern="{prefix}_amount|{price}",
                back_cb="balance",
                custom_cb=f"paritypay_custom_amount|{method_name}",
                opts=opts,
            )

            await edit_or_send_message(
                target_message=callback_query.message,
                text=method["desc"],
                reply_markup=builder,
            )
            await state.update_data(
                paritypay_method=method_name,
                message_id=callback_query.message.message_id,
                chat_id=callback_query.message.chat.id,
            )
            await state.set_state(ReplenishBalanceParityPay.choosing_amount)
            return

        builder = InlineKeyboardBuilder()
        for name, method in PARITYPAY_METHODS.items():
            if PAYMENTS_CONFIG.get(method["provider_key"], False):
                builder.row(InlineKeyboardButton(text=method["button"], callback_data=f"paritypay_method|{name}"))
        builder.row(InlineKeyboardButton(text=BACK, callback_data="balance" if balance_topup_enabled() else "profile"))

        await edit_or_send_message(
            target_message=callback_query.message,
            text="Выберите способ оплаты ParityPay:",
            reply_markup=builder.as_markup(),
        )
        await state.update_data(
            message_id=callback_query.message.message_id,
            chat_id=callback_query.message.chat.id,
        )
        await state.set_state(ReplenishBalanceParityPay.choosing_method)
    except Exception as e:
        logger.error(f"Error in process_callback_pay_paritypay for user {callback_query.from_user.id}: {e}")
        await callback_query.answer("Произошла ошибка при инициализации платежа. Попробуйте позже.", show_alert=True)


@router.callback_query(F.data.startswith("paritypay_method|"), flags={"balance_topup": True})
async def process_method_selection(callback_query: types.CallbackQuery, state: FSMContext, session: AsyncSession):
    method_name = callback_query.data.split("|")[1]
    method = PARITYPAY_METHODS.get(method_name)
    if not method or not PAYMENTS_CONFIG.get(method["provider_key"], False):
        await edit_or_send_message(
            target_message=callback_query.message,
            text="Ошибка: выбранный способ оплаты недоступен.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        return

    await state.update_data(paritypay_method=method_name)
    tg_id = TelegramId(callback_query.from_user.id)
    language_code = await get_user_language(session, tg_id)
    opts = await payment_options_for_user(session, tg_id, language_code, force_currency="RUB")
    builder = build_amounts_keyboard(
        prefix=f"paritypay_{method_name}",
        pattern="{prefix}_amount|{price}",
        back_cb="pay",
        custom_cb=f"paritypay_custom_amount|{method_name}",
        opts=opts,
    )

    await edit_or_send_message(
        target_message=callback_query.message,
        text=method["desc"],
        reply_markup=builder,
    )
    await state.update_data(message_id=callback_query.message.message_id, chat_id=callback_query.message.chat.id)
    await state.set_state(ReplenishBalanceParityPay.choosing_amount)


@router.callback_query(F.data.startswith("paritypay_custom_amount|"), flags={"balance_topup": True})
async def process_custom_amount_button(callback_query: types.CallbackQuery, state: FSMContext, session: AsyncSession):
    method_name = callback_query.data.split("|")[1]
    await state.update_data(paritypay_method=method_name)

    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text=BACK, callback_data="pay_paritypay"))

    await edit_or_send_message(
        target_message=callback_query.message,
        text="Пожалуйста, введите сумму пополнения в рублях (₽).",
        reply_markup=builder.as_markup(),
    )
    await state.set_state(ReplenishBalanceParityPay.entering_custom_amount)


@router.message(ReplenishBalanceParityPay.entering_custom_amount, flags={"balance_topup": True})
async def handle_custom_amount_input(message: types.Message, state: FSMContext, session: AsyncSession):
    data = await state.get_data()
    method_name = data.get("paritypay_method")
    method = PARITYPAY_METHODS.get(method_name)
    if not method or not PAYMENTS_CONFIG.get(method["provider_key"], False):
        await edit_or_send_message(
            target_message=message,
            text="Ошибка: выбранный способ оплаты недоступен.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        return

    try:
        user_amount = int(message.text.strip())
        if user_amount <= 0:
            raise ValueError
    except Exception:
        await edit_or_send_message(
            target_message=message,
            text="❌ Некорректная сумма. Введите целое число больше 0.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        return

    if await reject_payment_amount(message, method["provider_key"], user_amount):
        return
    await state.update_data(amount=user_amount)
    payment_url = await generate_paritypay_payment_link(user_amount, TelegramId(message.from_user.id), method, session)
    if not payment_url:
        await edit_or_send_message(
            target_message=message,
            text="❌ Произошла ошибка при создании платежа. Попробуйте позже или выберите другой способ оплаты.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        return

    confirm_keyboard = pay_keyboard(payment_url, pay_text=PAY_2, back_cb="balance")
    tg_id = TelegramId(message.from_user.id)
    language_code = await get_user_language(session, tg_id)
    amount_text = await format_for_user(session, tg_id, float(user_amount), language_code, force_currency="RUB")
    await edit_or_send_message(
        target_message=message,
        text=PARITYPAY_PAYMENT_MESSAGE.format(amount=amount_text),
        reply_markup=confirm_keyboard,
    )
    await state.set_state(ReplenishBalanceParityPay.waiting_for_payment_confirmation)


@router.callback_query(F.data.startswith("paritypay_sbp_amount|"), flags={"balance_topup": True})
async def process_amount_selection_sbp(callback_query: types.CallbackQuery, state: FSMContext, session: AsyncSession):
    await _process_amount_selection(callback_query, state, session, "sbp")


@router.callback_query(F.data.startswith("paritypay_crypto_amount|"), flags={"balance_topup": True})
async def process_amount_selection_crypto(callback_query: types.CallbackQuery, state: FSMContext, session: AsyncSession):
    await _process_amount_selection(callback_query, state, session, "crypto")


@router.callback_query(F.data.startswith("paritypay_form_amount|"), flags={"balance_topup": True})
async def process_amount_selection_form(callback_query: types.CallbackQuery, state: FSMContext, session: AsyncSession):
    await _process_amount_selection(callback_query, state, session, "form")


async def _process_amount_selection(
    callback_query: types.CallbackQuery,
    state: FSMContext,
    session: AsyncSession,
    method_name: str,
):
    amount = parse_amount_from_callback(callback_query.data, prefixes=[f"paritypay_{method_name}"])
    if amount is None:
        await edit_or_send_message(
            target_message=callback_query.message,
            text="Некорректная сумма.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        return

    method = PARITYPAY_METHODS.get(method_name)
    if not method or not PAYMENTS_CONFIG.get(method["provider_key"], False):
        await edit_or_send_message(
            target_message=callback_query.message,
            text="Ошибка: выбранный способ оплаты недоступен.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        return

    if await reject_payment_amount(callback_query.message, method["provider_key"], amount):
        return

    await state.update_data(amount=amount)
    payment_url = await generate_paritypay_payment_link(
        amount, TelegramId(callback_query.from_user.id), method, session
    )
    if not payment_url:
        await edit_or_send_message(
            target_message=callback_query.message,
            text="❌ Произошла ошибка при создании платежа. Попробуйте позже или выберите другой способ оплаты.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
        )
        return

    confirm_keyboard = pay_keyboard(payment_url, pay_text=PAY_2, back_cb="balance")
    tg_id = TelegramId(callback_query.from_user.id)
    language_code = await get_user_language(session, tg_id)
    amount_text = await format_for_user(session, tg_id, float(amount), language_code, force_currency="RUB")
    await edit_or_send_message(
        target_message=callback_query.message,
        text=PARITYPAY_PAYMENT_MESSAGE.format(amount=amount_text),
        reply_markup=confirm_keyboard,
    )
    await state.set_state(ReplenishBalanceParityPay.waiting_for_payment_confirmation)


async def generate_paritypay_payment_link(
    amount: int,
    tg_id: int,
    method: dict,
    session: AsyncSession | None = None,
    *,
    order_id: str | None = None,
    success_url: str | None = None,
    fail_url: str | None = None,
    metadata: dict | None = None,
) -> str | None:
    tg_id = await resolve_payment_creation_owner(session, tg_id)
    metadata = await capture_payment_checkout(session, tg_id, metadata)
    unique_order_id = order_id or _new_paritypay_order_id(tg_id)
    payload = {
        "amount": int(amount),
        "order_id": unique_order_id,
        "service": method["service"],
        "success_url": success_url or PARITYPAY_SUCCESS_URL or "",
        "fail_url": fail_url or PARITYPAY_FAIL_URL or "",
        "callback_url": PARITYPAY_CALLBACK_URL or "",
    }
    payload = {k: v for k, v in payload.items() if v not in (None, "")}
    headers = {
        "Content-Type": "application/json",
        "X-ShopId": PARITYPAY_SHOP_ID,
        "X-SecretKey": PARITYPAY_API_SECRET_KEY,
    }
    url = _paritypay_invoice_create_url()

    timeout = aiohttp.ClientTimeout(total=30, connect=10)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as http_session:
            async with http_session.post(url, headers=headers, json=payload) as resp:
                text = await resp.text()
                if resp.status != 200:
                    logger.error(f"ParityPay API error: status={resp.status}, body={text}")
                    return None
                try:
                    resp_json = json.loads(text)
                except Exception as e:
                    logger.error(f"ParityPay: невалидный JSON в ответе ({e}): {text}")
                    return None
                if "error" in resp_json:
                    logger.error(f"ParityPay error: {resp_json}")
                    return None
                payment_url = resp_json.get("link")
                if not payment_url:
                    logger.error(f"ParityPay: пустая ссылка в ответе: {resp_json}")
                    return None
                await register_pending_payment(
                    payment_id=unique_order_id,
                    tg_id=tg_id,
                    amount=float(amount),
                    payment_system="paritypay",
                    currency="RUB",
                    metadata=metadata,
                )
                logger.info(f"ParityPay payment URL created for user {tg_id}, order_id={unique_order_id}")
                return payment_url
    except Exception as e:
        logger.error(f"Error creating ParityPay payment: {e}")
        return None


def _create_link_factory(method_name: str):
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
            raise ValueError("ParityPay поддерживает только RUB")
        method = PARITYPAY_METHODS.get(method_name)
        if not method or not PAYMENTS_CONFIG.get(method["provider_key"], False):
            raise ValueError("Способ оплаты ParityPay недоступен")
        amount_int = int(amount)
        if error := payment_limit_error(method["provider_key"], amount):
            raise ValueError(error)
        order_id = _new_paritypay_order_id(tg_id)
        url = await generate_paritypay_payment_link(
            amount_int,
            tg_id,
            method,
            session,
            order_id=order_id,
            success_url=success_url,
            fail_url=failure_url,
            metadata=metadata,
        )
        if not url:
            raise ValueError("Не удалось создать платёж ParityPay")
        return (url, order_id)

    return create_link


register_payment_creator("PARITYPAY_SBP", _create_link_factory("sbp"))
register_payment_creator("PARITYPAY_CRYPTO", _create_link_factory("crypto"))
register_payment_creator("PARITYPAY_FORM", _create_link_factory("form"))
