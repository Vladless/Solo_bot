import importlib

from math import ceil
from typing import Any

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.bootstrap import PAYMENTS_CONFIG
from core.rate_limit import rate_limit_hit
from core.settings.buttons_config import BUTTONS_CONFIG
from core.settings.money_config import get_currency_mode
from database import get_balance, get_coupon_by_code_ci
from database.access.resolution import TelegramId, user_id_from_legacy_ref
from database.temporary_data import create_temporary_data, get_temporary_data
from database.users import get_locked_balance
from handlers.payments.access import balance_topup_enabled
from handlers.payments.cashback_display import cashback_preview
from handlers.payments.checkout_coupon import apply_checkout_coupon, checkout_price
from handlers.payments.currency_flow import (
    build_currency_choice_kb,
    currency_label,
    shortfall_lead_text,
)
from handlers.utils import edit_or_send_message
from logger import logger
from middlewares.session import operation_session
from services.coupons import apply_fixed_coupon
from services.errors import ServiceError
from services.payments.limits import payment_limit_error
from services.payments.providers import get_provider_menu_currency, get_providers_with_hooks, sort_provider_names
from settings import (
    buttons as btn,
    texts,
)
from settings.cache_config import COUPON_ATTEMPTS_PER_MINUTE
from settings.config import TRIBUTE_LINK, USE_NEW_PAYMENT_FLOW
from settings.texts import (
    FAST_PAY_CHOOSE_CURRENCY,
    FAST_PAY_CHOOSE_PROVIDER,
    RESUME_CHECKOUT_EXPIRED,
)


router = Router()


class FastFlowCouponState(StatesGroup):
    waiting_for_coupon_code = State()


async def get_payment_providers_config() -> dict[str, bool]:
    config = PAYMENTS_CONFIG or {}
    return dict(config)


def _configured_fast_providers(providers_map: dict) -> list[str]:
    if not USE_NEW_PAYMENT_FLOW and not balance_topup_enabled():
        return [
            name
            for name, config in providers_map.items()
            if config.get("enabled") and (config.get("fast") or name == "TRIBUTE")
        ]
    configured = [str(provider).upper() for provider in (USE_NEW_PAYMENT_FLOW or [])]
    if (
        "YOOKASSA" in configured
        and (providers_map.get("YOOKASSA_SBP") or {}).get("enabled")
        and "YOOKASSA_SBP" not in configured
    ):
        configured.append("YOOKASSA_SBP")
    if (providers_map.get("YOOKASSA_AUTOPAY") or {}).get("enabled") and "YOOKASSA_AUTOPAY" not in configured:
        configured.append("YOOKASSA_AUTOPAY")
    if (providers_map.get("KASSAI_AUTOPAY") or {}).get("enabled") and "KASSAI_AUTOPAY" not in configured:
        configured.append("KASSAI_AUTOPAY")
    if (providers_map.get("OVERPAY_AUTOPAY") or {}).get("enabled") and "OVERPAY_AUTOPAY" not in configured:
        configured.append("OVERPAY_AUTOPAY")
    if (providers_map.get("PAYHOT_AUTOPAY") or {}).get("enabled") and "PAYHOT_AUTOPAY" not in configured:
        configured.append("PAYHOT_AUTOPAY")
    if USE_NEW_PAYMENT_FLOW and (providers_map.get("KASSA2328") or {}).get("enabled") and "KASSA2328" not in configured:
        configured.append("KASSA2328")
    if (
        "WATA_RU" in configured
        and "WATA_CARDS" not in configured
        and (providers_map.get("WATA_CARDS") or {}).get("enabled")
    ):
        configured.append("WATA_CARDS")
    if USE_NEW_PAYMENT_FLOW:
        for provider in ("PAYHOT_CARDS", "PAYHOT_SBP", "PAYHOT_SBERPAY", "PAYRED"):
            if (providers_map.get(provider) or {}).get("enabled") and provider not in configured:
                configured.append(provider)
    return configured


def _eligible_providers(providers_map: dict, amount) -> list[str]:
    """Отбирает кассы до показа меню и автоматического перехода."""
    return [name for name in _configured_fast_providers(providers_map) if not payment_limit_error(name, amount)]


async def _show_payment_error(message, error: str | None = None) -> None:
    """Предлагает выйти из оплаты без создания счёта."""
    keyboard = InlineKeyboardBuilder().row(InlineKeyboardButton(text=btn.MAIN_MENU, callback_data="profile"))
    if balance_topup_enabled():
        keyboard.row(InlineKeyboardButton(text=btn.BALANCE, callback_data="balance"))
    await edit_or_send_message(
        target_message=message,
        text=error or getattr(texts, "PAYMENT_NO_METHODS", "Для этой суммы нет доступных способов оплаты."),
        reply_markup=keyboard.as_markup(),
    )


def _checkout_cashback(temp_key: str, payload: dict, shortfall: int | None) -> str:
    """Оценивает кэшбэк по полной стоимости или сумме пополнения."""
    operations = {
        "waiting_for_payment": "gift_create" if payload.get("payment_flow") == "gift_create" else "tariff_purchase",
        "waiting_for_gift_payment": "gift_create",
        "waiting_for_addons_payment": "key_addons",
        "waiting_for_renewal_payment": payload.get(
            "cashback_operation", "key_renewal" if payload.get("renewal_is_switch") is False else None
        ),
    }
    if temp_key not in operations:
        return ""
    operation = operations[temp_key]
    price = checkout_price(temp_key, payload)
    if operation is None or price is None:
        return cashback_preview("balance_topup", shortfall) if shortfall is not None and shortfall > 0 else ""
    return cashback_preview(operation, price, topup_rub=shortfall)


async def _prepare_checkout(
    session,
    user_ref: int,
    temp_key: str,
    payload: dict,
    required_amount: int | None,
    *,
    resume: bool,
    apply_coupon: bool,
    coupon_code: str | None = None,
) -> tuple[dict, int | None, str] | None:
    """Проверяет корзину и обновляет доплату по текущему балансу."""
    async with operation_session(session) as checkout_session:
        owner = await user_id_from_legacy_ref(checkout_session, user_ref)
        if owner is None:
            return None
        balance = await get_locked_balance(checkout_session, owner)
        if balance is None:
            return None
        if resume:
            current = await get_temporary_data(checkout_session, owner)
            if not current or current.get("state") != temp_key or current.get("data") != payload:
                return None
        else:
            await create_temporary_data(checkout_session, owner, temp_key, payload)
        price = checkout_price(temp_key, payload)
        if price is None:
            return None
        coupon_note = ""
        if apply_coupon:
            coupon = await get_coupon_by_code_ci(checkout_session, coupon_code) if coupon_code is not None else None
            if coupon and int(coupon.percent or 0) <= 0 and int(coupon.amount or 0) > 0:
                result = await apply_fixed_coupon(
                    session=checkout_session,
                    user_id=owner,
                    tg_id=user_ref if isinstance(user_ref, TelegramId) else None,
                    code=coupon_code,
                )
                balance = result.balance
            else:
                payload, required_amount, coupon_note = await apply_checkout_coupon(
                    checkout_session, owner, temp_key, payload, required_amount, coupon_code=coupon_code
                )
        price = checkout_price(temp_key, payload)
        if price is not None:
            required_amount = max(0, ceil(price - balance))
        if required_amount is not None and payload.get("required_amount") != required_amount:
            payload = {**payload, "required_amount": required_amount}
            await create_temporary_data(checkout_session, owner, temp_key, payload)
    return payload, required_amount, coupon_note


async def _show_expired_checkout(message):
    """Сообщает, что корзина больше недоступна."""
    await edit_or_send_message(
        target_message=message,
        text=RESUME_CHECKOUT_EXPIRED,
        reply_markup=InlineKeyboardBuilder()
        .row(InlineKeyboardButton(text=btn.MAIN_MENU, callback_data="profile"))
        .as_markup(),
    )


async def _run_provider_flow(
    provider: str,
    callback_query: CallbackQuery,
    session: Any,
    state: FSMContext,
    required_amount: int | None,
) -> bool:
    data = await state.get_data()
    temp_key = data.get("temp_key")
    payload = data.get("temp_payload")
    if not temp_key or not isinstance(payload, dict):
        await _show_expired_checkout(callback_query.message)
        return True
    user_ref = TelegramId(callback_query.from_user.id)
    prepared = await _prepare_checkout(
        session, user_ref, str(temp_key), payload, required_amount, resume=True, apply_coupon=False
    )
    if prepared is None:
        await _show_expired_checkout(callback_query.message)
        return True
    payload, required_amount, _ = prepared
    await state.update_data(temp_payload=payload, required_amount=required_amount)
    if required_amount == 0:
        await state.set_state(None)
        await _finish_from_balance(callback_query.message, session, str(temp_key), payload, user_ref, state=state)
        return True
    if required_amount is None or required_amount < 0:
        await _show_expired_checkout(callback_query.message)
        return True

    payment_config = await get_payment_providers_config()
    providers_map = await get_providers_with_hooks(payment_config)
    provider_upper = provider.upper()
    cfg = providers_map.get(provider_upper) or {}
    error = payment_limit_error(provider_upper, required_amount)
    if error or not cfg.get("enabled", True):
        await _show_payment_error(callback_query.message, error)
        return True
    fast_handler_name = cfg.get("fast")
    if not fast_handler_name:
        return False

    module_name_from_config = cfg.get("module")
    if provider_upper == "FREEKASSA":
        module_name = "handlers.payments.freekassa.freekassa_pay"
    elif module_name_from_config:
        module_name = f"handlers.payments.{module_name_from_config}.handlers"
    else:
        module_name = f"handlers.payments.{provider_upper.lower()}.handlers"

    try:
        module = importlib.import_module(module_name)
        func = getattr(module, fast_handler_name)
    except Exception as error:
        logger.error(f"[FAST_FLOW] Импорт {provider_upper}.{fast_handler_name} из {module_name} не удался: {error}")
        return False

    try:
        if provider_upper == "STARS":
            try:
                await callback_query.message.delete()
            except Exception as error:
                logger.warning(f"[FAST_FLOW] Не удалось удалить меню перед STARS: {error}")
        if provider_upper == "FREEKASSA":
            await func(callback_query, state=state, session=session)
        elif provider_upper == "PAYRED":
            await func(callback_query, session, checkout={"state": temp_key, "data": payload})
        elif provider_upper in {
            "YOOKASSA_AUTOPAY",
            "KASSAI_AUTOPAY",
            "OVERPAY_AUTOPAY",
            "PAYHOT_AUTOPAY",
            "PAYHOT_SBERPAY",
        }:
            await func(callback_query, session, state=state)
        else:
            await func(callback_query, session)
        return True
    except Exception as error:
        logger.error(f"[FAST_FLOW] Ошибка при вызове {provider_upper}.{fast_handler_name}(): {error}")
        return False


async def try_fast_payment_flow(
    callback_query: CallbackQuery,
    session: Any,
    state: FSMContext,
    *,
    tg_id: int,
    temp_key: str,
    temp_payload: dict,
    required_amount: int | None = None,
    resume: bool = False,
) -> bool:
    if not USE_NEW_PAYMENT_FLOW and balance_topup_enabled():
        if not resume:
            await create_temporary_data(session, tg_id, temp_key, temp_payload)
        return False

    prepared = await _prepare_checkout(
        session, tg_id, temp_key, temp_payload, required_amount, resume=resume, apply_coupon=True
    )
    if prepared is None:
        await _show_expired_checkout(callback_query.message)
        return True
    temp_payload, required_amount, coupon_note = prepared
    if required_amount == 0:
        await state.update_data(temp_key=temp_key, temp_payload=temp_payload, required_amount=0)
        await state.set_state(None)
        await _finish_from_balance(callback_query.message, session, temp_key, temp_payload, tg_id, state=state)
        return True

    preview = _checkout_cashback(temp_key, temp_payload, required_amount)
    note_block = "".join(f"{note}\n\n" for note in (coupon_note, preview) if note)

    payment_config = await get_payment_providers_config()
    providers_map = await get_providers_with_hooks(payment_config)

    configured_upper = _eligible_providers(providers_map, required_amount)
    configured_set = set(configured_upper)

    providers: list[str] = []
    for p_up in configured_upper:
        cfg = providers_map.get(p_up) or {}
        if cfg.get("fast") and cfg.get("enabled", True):
            providers.append(p_up)
    providers = sort_provider_names(providers, providers_map)

    mode, one_screen = get_currency_mode()
    multicurrency_mode = mode == "RUB+USD"

    if not multicurrency_mode:
        allowed_currency = "RUB" if mode == "RUB" else "USD"
        filtered: list[str] = []
        for p_up in providers:
            cfg = providers_map.get(p_up) or {}
            curr = get_provider_menu_currency(cfg)
            if curr in (allowed_currency, "RUB+USD"):
                filtered.append(p_up)
        providers = filtered

    tribute_cfg = providers_map.get("TRIBUTE") or {}
    tribute_link = (TRIBUTE_LINK or "").strip()
    tribute_enabled = "TRIBUTE" in configured_set and tribute_cfg.get("enabled", True) and bool(tribute_link)

    stars_cfg = providers_map.get("STARS") or {}
    stars_enabled_for_fast = "STARS" in configured_set and stars_cfg.get("fast") and stars_cfg.get("enabled", True)

    if not providers and not tribute_enabled:
        await _show_payment_error(callback_query.message)
        return True

    if multicurrency_mode and not one_screen:
        show_stars = stars_enabled_for_fast
        show_tribute = tribute_enabled

        keyboard_original = build_currency_choice_kb(show_stars=show_stars, show_tribute=show_tribute)

        currencies = {get_provider_menu_currency(providers_map[name]) for name in providers}
        rows = [
            row
            for row in keyboard_original.export()
            if not any(
                (button.callback_data or "").startswith("choose_payment_currency|")
                and button.callback_data.split("|")[1] not in currencies
                for button in row
            )
        ]
        profile_row = None
        kept_rows: list[list[InlineKeyboardButton]] = []

        for row in rows:
            if any(getattr(button, "callback_data", None) == "profile" for button in row):
                if profile_row is None:
                    profile_row = row
                continue
            kept_rows.append(row)

        keyboard = InlineKeyboardBuilder()
        for row in kept_rows:
            keyboard.row(*row)

        if BUTTONS_CONFIG.get("COUPON_BUTTON_ENABLE", True):
            keyboard.row(InlineKeyboardButton(text=btn.COUPON, callback_data="fastflow_coupon"))

        if profile_row:
            keyboard.row(*profile_row)
        else:
            keyboard.row(InlineKeyboardButton(text=btn.MAIN_MENU, callback_data="profile"))

        lead_text = await shortfall_lead_text(
            session,
            tg_id,
            required_amount,
            getattr(callback_query.from_user, "language_code", None),
        )
        text = f"{lead_text}\n\n{note_block}{FAST_PAY_CHOOSE_CURRENCY}"
        await state.update_data(
            temp_key=temp_key,
            temp_payload=temp_payload,
            required_amount=required_amount,
            fastflow_providers=providers,
        )
        await edit_or_send_message(
            target_message=callback_query.message,
            text=text,
            reply_markup=keyboard.as_markup(),
        )
        return True

    total_options = len(providers) + (1 if tribute_enabled else 0)
    coupon_offer = bool(BUTTONS_CONFIG.get("COUPON_BUTTON_ENABLE", True)) and not temp_payload.get(
        "applied_coupon_code"
    )
    if len(providers) == 1 and total_options == 1 and not coupon_offer and not preview:
        single_provider = providers[0]
        cfg = providers_map.get(single_provider) or {}
        currency = get_provider_menu_currency(cfg)
        if currency:
            await state.update_data(chosen_currency=currency)
        await state.update_data(temp_key=temp_key, temp_payload=temp_payload, required_amount=required_amount)
        if await _run_provider_flow(single_provider, callback_query, session, state, required_amount):
            return True
        return False

    keyboard = InlineKeyboardBuilder()
    for provider_upper in providers:
        button_text = getattr(btn, provider_upper, provider_upper)
        if one_screen:
            cfg = providers_map.get(provider_upper) or {}
            curr = get_provider_menu_currency(cfg)
            if curr and curr != "RUB+USD":
                button_text = f"{button_text} ({currency_label(curr)})"
        keyboard.row(
            InlineKeyboardButton(
                text=button_text,
                callback_data=f"choose_payment_provider|{provider_upper}",
            )
        )

    if tribute_enabled:
        keyboard.row(
            InlineKeyboardButton(
                text=getattr(btn, "TRIBUTE", "TRIBUTE"),
                url=tribute_link,
            )
        )

    if BUTTONS_CONFIG.get("COUPON_BUTTON_ENABLE", True):
        keyboard.row(InlineKeyboardButton(text=btn.COUPON, callback_data="fastflow_coupon"))
    keyboard.row(InlineKeyboardButton(text=btn.MAIN_MENU, callback_data="profile"))

    lead_text = await shortfall_lead_text(
        session,
        tg_id,
        required_amount,
        getattr(callback_query.from_user, "language_code", None),
    )
    await state.update_data(
        temp_key=temp_key,
        temp_payload=temp_payload,
        required_amount=required_amount,
    )
    await edit_or_send_message(
        target_message=callback_query.message,
        text=f"{lead_text}\n\n{note_block}{FAST_PAY_CHOOSE_PROVIDER}",
        reply_markup=keyboard.as_markup(),
    )
    return True


@router.callback_query(F.data == "resume_checkout")
async def resume_checkout(callback_query: CallbackQuery, state: FSMContext, session: Any):
    tg_id = TelegramId(callback_query.from_user.id)

    expired_markup = (
        InlineKeyboardBuilder().row(InlineKeyboardButton(text=btn.MAIN_MENU, callback_data="profile")).as_markup()
    )

    temp = await get_temporary_data(session, tg_id)
    if not temp or not isinstance(temp.get("data"), dict):
        await edit_or_send_message(
            target_message=callback_query.message,
            text=RESUME_CHECKOUT_EXPIRED,
            reply_markup=expired_markup,
        )
        await callback_query.answer()
        return

    temp_key = str(temp["state"])
    payload = dict(temp["data"])

    required_amount = payload.get("required_amount")
    if required_amount is None:
        price = checkout_price(temp_key, payload)
        if price is not None:
            balance = await get_balance(session, tg_id)
            required_amount = max(0, ceil(float(price) - float(balance)))

    handled = False
    if required_amount is not None:
        handled = await try_fast_payment_flow(
            callback_query,
            session,
            state,
            tg_id=tg_id,
            temp_key=temp_key,
            temp_payload=payload,
            required_amount=int(required_amount),
            resume=True,
        )

    if not handled:
        await edit_or_send_message(
            target_message=callback_query.message,
            text=RESUME_CHECKOUT_EXPIRED,
            reply_markup=expired_markup,
        )

    await callback_query.answer()


@router.callback_query(F.data == "fastflow_back")
async def fastflow_back(callback_query: CallbackQuery, state: FSMContext, session: Any):
    """Возвращает к выбору способа оплаты в быстром потоке."""
    amount_not_found_text = "Сумма не найдена"
    data = await state.get_data()
    temp_key = data.get("temp_key")
    temp_payload = data.get("temp_payload")
    required_amount = data.get("required_amount")

    if not temp_key or not isinstance(temp_payload, dict) or required_amount is None:
        await edit_or_send_message(
            target_message=callback_query.message,
            text=amount_not_found_text,
            reply_markup=InlineKeyboardBuilder()
            .row(InlineKeyboardButton(text=btn.MAIN_MENU, callback_data="profile"))
            .as_markup(),
        )
        await callback_query.answer()
        return

    await try_fast_payment_flow(
        callback_query,
        session,
        state,
        tg_id=TelegramId(callback_query.from_user.id),
        temp_key=str(temp_key),
        temp_payload=dict(temp_payload),
        required_amount=int(required_amount),
        resume=True,
    )
    await callback_query.answer()


@router.callback_query(F.data == "fastflow_coupon_back")
async def fastflow_coupon_back(callback_query: CallbackQuery, state: FSMContext, session: Any):
    amount_not_found_text = "Сумма не найдена"

    data = await state.get_data()
    temp_key = data.get("temp_key")
    temp_payload = data.get("temp_payload")
    required_amount = data.get("required_amount")

    await state.set_state(None)

    if not temp_key or not isinstance(temp_payload, dict) or required_amount is None:
        await edit_or_send_message(
            target_message=callback_query.message,
            text=amount_not_found_text,
            reply_markup=InlineKeyboardBuilder()
            .row(InlineKeyboardButton(text=btn.MAIN_MENU, callback_data="profile"))
            .as_markup(),
        )
        await callback_query.answer()
        return

    await try_fast_payment_flow(
        callback_query,
        session,
        state,
        tg_id=TelegramId(callback_query.from_user.id),
        temp_key=str(temp_key),
        temp_payload=dict(temp_payload),
        required_amount=int(required_amount),
        resume=True,
    )
    await callback_query.answer()


@router.callback_query(F.data == "fastflow_coupon", flags={"popup": True})
async def fastflow_coupon(callback_query: CallbackQuery, state: FSMContext):
    input_text = "Введите купон:"
    amount_not_found_text = "Сумма не найдена"

    data = await state.get_data()
    if data.get("required_amount") is None:
        await callback_query.answer(amount_not_found_text, show_alert=True)
        return

    await edit_or_send_message(
        target_message=callback_query.message,
        text=input_text,
        reply_markup=InlineKeyboardBuilder()
        .row(InlineKeyboardButton(text=btn.BACK, callback_data="fastflow_coupon_back"))
        .as_markup(),
        edit_only=True,
    )
    await state.update_data(
        fastflow_coupon_prompt={
            "chat_id": callback_query.message.chat.id,
            "message_id": callback_query.message.message_id,
            "has_caption": callback_query.message.caption is not None
            or callback_query.message.content_type in {"photo", "video", "animation", "audio", "document", "voice"},
        }
    )
    await state.set_state(FastFlowCouponState.waiting_for_coupon_code)


@router.callback_query(F.data == "buy_confirm_balance")
async def buy_confirm_balance(callback_query: CallbackQuery, state: FSMContext, session: Any):
    """Оформляет покупку с баланса после предложения купона."""
    data = await state.get_data()
    temp_key = data.get("temp_key")
    payload = data.get("temp_payload")
    if not temp_key or not isinstance(payload, dict):
        await callback_query.answer("Данные покупки не найдены", show_alert=True)
        return
    await callback_query.answer()
    await state.set_state(None)
    await _finish_from_balance(
        callback_query.message, session, str(temp_key), payload, TelegramId(callback_query.from_user.id), state=state
    )


async def _finish_from_balance(
    message, session, temp_key: str, payload: dict, user_ref: int, *, state: FSMContext | None = None
) -> bool:
    """Закрывает покупку с баланса без экрана касс."""
    from handlers.keys.view.payload import send_key_info
    from handlers.payments.utils import _handle_temp_state

    class CheckoutNotApplied(Exception):
        pass

    async with operation_session(session) as checkout_session:
        try:
            async with checkout_session.begin_nested():
                owner = await user_id_from_legacy_ref(checkout_session, user_ref)
                if owner is None:
                    raise CheckoutNotApplied
                balance = await get_locked_balance(checkout_session, owner)
                current = await get_temporary_data(checkout_session, owner)
                price = checkout_price(temp_key, payload)
                if (
                    balance is None
                    or price is None
                    or balance < price
                    or not current
                    or current.get("state") != temp_key
                    or current.get("data") != payload
                    or payload.get("required_amount") != 0
                ):
                    raise CheckoutNotApplied
                done = await _handle_temp_state(checkout_session, owner, temp_key, payload, 0, notify_addons=False)
                if not done:
                    raise CheckoutNotApplied
        except CheckoutNotApplied:
            done = False
    if done and temp_key == "waiting_for_addons_payment":
        try:
            target_message = message if message.from_user is not None and message.from_user.is_bot else None
            if target_message is None and state is not None:
                prompt = (await state.get_data()).get("fastflow_coupon_prompt")
                if (
                    isinstance(prompt, dict)
                    and prompt.get("chat_id") == message.chat.id
                    and type(prompt.get("message_id")) is int
                    and prompt["message_id"] > 0
                ):
                    target_message = Message(
                        message_id=prompt["message_id"],
                        date=message.date,
                        chat=message.chat,
                        message_thread_id=message.message_thread_id,
                        business_connection_id=message.business_connection_id,
                        caption="" if prompt.get("has_caption") else None,
                    ).as_(message.bot)
            if target_message is None:
                logger.warning("[ADDONS] Дополнения применены, но сообщение для обновления карточки не найдено")
            else:
                await send_key_info(message.bot, session, owner, payload["email"], target_message=target_message)
        except Exception as error:
            logger.warning("[ADDONS] Дополнения применены, но карточка не обновлена: {}", error)
    if done and state is not None:
        await state.update_data(
            temp_key=None,
            temp_payload=None,
            required_amount=None,
            fastflow_providers=[],
            chosen_currency=None,
            fastflow_coupon_prompt=None,
        )
    if not done:
        try:
            await message.answer("❌ Не удалось завершить покупку. Попробуйте ещё раз.")
        except Exception as error:
            logger.warning("[FastFlow] Не удалось сообщить о незавершённой покупке: {}", error)
    return done


@router.message(FastFlowCouponState.waiting_for_coupon_code)
async def fastflow_apply_coupon(message: Message, state: FSMContext, session: Any):
    tg_id = TelegramId(message.from_user.id)
    input_text = "Введите купон:"
    amount_not_found_text = "Сумма не найдена"
    not_found_text = "Купон не найден"
    not_applicable_text = "Купон не применим к текущей сумме"
    days_coupon_text = "Это купон на дни подписки — активируйте его в меню «Купон», он продлит активный ключ."
    no_methods_text = getattr(texts, "PAYMENT_NO_METHODS", "Для этой суммы нет доступных способов оплаты.")
    too_many_tries_text = "Слишком много попыток. Попробуйте через минуту."

    back_markup = (
        InlineKeyboardBuilder()
        .row(InlineKeyboardButton(text=btn.BACK, callback_data="fastflow_coupon_back"))
        .as_markup()
    )

    code = (message.text or "").strip()
    if not code:
        await message.answer(input_text, reply_markup=back_markup)
        return

    _, exceeded = await rate_limit_hit(f"coupon_try:{message.from_user.id}", COUPON_ATTEMPTS_PER_MINUTE, 60)
    if exceeded:
        await message.answer(too_many_tries_text, reply_markup=back_markup)
        return

    data = await state.get_data()
    required_amount = data.get("required_amount")
    if required_amount is None:
        await state.set_state(None)
        await message.answer(amount_not_found_text, reply_markup=back_markup)
        return

    temp_key = data.get("temp_key")
    temp_payload = data.get("temp_payload")
    if not temp_key or not isinstance(temp_payload, dict):
        await state.set_state(None)
        await message.answer(amount_not_found_text, reply_markup=back_markup)
        return

    coupon = await get_coupon_by_code_ci(session, code)
    if not coupon:
        await message.answer(not_found_text, reply_markup=back_markup)
        return

    percent_raw = int(getattr(coupon, "percent", 0) or 0)
    amount_raw = int(getattr(coupon, "amount", 0) or 0)
    days_raw = int(getattr(coupon, "days", 0) or 0)

    if percent_raw <= 0 and days_raw > 0:
        await message.answer(days_coupon_text, reply_markup=back_markup)
        return

    if percent_raw <= 0 and amount_raw > 0:
        try:
            prepared = await _prepare_checkout(
                session,
                tg_id,
                str(temp_key),
                temp_payload,
                required_amount,
                resume=True,
                apply_coupon=True,
                coupon_code=code,
            )
        except ServiceError as e:
            await message.answer(f"❌ {e.message}", reply_markup=back_markup)
            return
        except Exception as e:
            logger.error("[FastFlow] купон на баланс не применён: {}", e)
            await message.answer(not_applicable_text, reply_markup=back_markup)
            return

        if prepared is None:
            await _show_expired_checkout(message)
            return
        payload_after, left, _ = prepared
        await state.update_data(required_amount=left, temp_payload=payload_after)
        await state.set_state(None)
        if left == 0:
            await _finish_from_balance(message, session, str(temp_key), payload_after, tg_id, state=state)
            return
        coupon_message = f"✅ Купон активирован, на баланс начислено {amount_raw}. Осталось доплатить {left}."
        preview = _checkout_cashback(str(temp_key), payload_after, left)
        await message.answer(
            f"{coupon_message}\n\n{preview}" if preview else coupon_message,
            reply_markup=back_markup,
        )
        return

    try:
        prepared = await _prepare_checkout(
            session,
            tg_id,
            str(temp_key),
            temp_payload,
            required_amount,
            resume=True,
            apply_coupon=True,
            coupon_code=code,
        )
    except ServiceError as e:
        await message.answer(f"❌ {e.message}", reply_markup=back_markup)
        return

    if prepared is None:
        await _show_expired_checkout(message)
        return
    temp_payload_updated, required_amount_new, coupon_text = prepared
    if not coupon_text:
        await message.answer(not_applicable_text, reply_markup=back_markup)
        return

    await state.update_data(
        required_amount=int(required_amount_new),
        temp_payload=temp_payload_updated,
    )
    await state.set_state(None)

    preview = _checkout_cashback(str(temp_key), temp_payload_updated, required_amount_new)
    if preview:
        coupon_text = f"{coupon_text}\n\n{preview}"

    if required_amount_new == 0:
        await _finish_from_balance(message, session, str(temp_key), temp_payload_updated, tg_id, state=state)
        return

    payment_config = await get_payment_providers_config()
    providers_map = await get_providers_with_hooks(payment_config)

    configured_upper = _eligible_providers(providers_map, required_amount_new)
    configured_set = set(configured_upper)

    providers: list[str] = []
    for p_up in configured_upper:
        cfg = providers_map.get(p_up) or {}
        if cfg.get("fast") and cfg.get("enabled", True):
            providers.append(p_up)
    providers = sort_provider_names(providers, providers_map)

    mode, one_screen = get_currency_mode()
    multicurrency_mode = mode == "RUB+USD"

    if not multicurrency_mode:
        allowed_currency = "RUB" if mode == "RUB" else "USD"
        filtered: list[str] = []
        for p_up in providers:
            cfg = providers_map.get(p_up) or {}
            curr = get_provider_menu_currency(cfg)
            if curr in (allowed_currency, "RUB+USD"):
                filtered.append(p_up)
        providers = filtered

    tribute_cfg = providers_map.get("TRIBUTE") or {}
    tribute_link = (TRIBUTE_LINK or "").strip()
    tribute_enabled = "TRIBUTE" in configured_set and tribute_cfg.get("enabled", True) and bool(tribute_link)

    stars_cfg = providers_map.get("STARS") or {}
    stars_enabled_for_fast = "STARS" in configured_set and stars_cfg.get("fast") and stars_cfg.get("enabled", True)

    await state.update_data(fastflow_providers=providers)
    if not providers and not tribute_enabled:
        await message.answer(
            no_methods_text,
            reply_markup=InlineKeyboardBuilder()
            .row(InlineKeyboardButton(text=btn.MAIN_MENU, callback_data="profile"))
            .as_markup(),
        )
        return

    lead_text = await shortfall_lead_text(
        session,
        tg_id,
        int(required_amount_new),
        getattr(message.from_user, "language_code", None),
    )

    if multicurrency_mode and not one_screen:
        keyboard_original = build_currency_choice_kb(show_stars=stars_enabled_for_fast, show_tribute=tribute_enabled)

        currencies = {get_provider_menu_currency(providers_map[name]) for name in providers}
        rows = [
            row
            for row in keyboard_original.export()
            if not any(
                (button.callback_data or "").startswith("choose_payment_currency|")
                and button.callback_data.split("|")[1] not in currencies
                for button in row
            )
        ]
        profile_row = None
        kept_rows: list[list[InlineKeyboardButton]] = []

        for row in rows:
            if any(getattr(button, "callback_data", None) == "profile" for button in row):
                if profile_row is None:
                    profile_row = row
                continue
            kept_rows.append(row)

        keyboard = InlineKeyboardBuilder()
        for row in kept_rows:
            keyboard.row(*row)

        if BUTTONS_CONFIG.get("COUPON_BUTTON_ENABLE", True):
            keyboard.row(InlineKeyboardButton(text=btn.COUPON_RESTART, callback_data="fastflow_coupon"))

        if profile_row:
            keyboard.row(*profile_row)
        else:
            keyboard.row(InlineKeyboardButton(text=btn.MAIN_MENU, callback_data="profile"))

        await message.answer(
            f"{lead_text}\n\n{coupon_text}\n\n{FAST_PAY_CHOOSE_CURRENCY}",
            reply_markup=keyboard.as_markup(),
        )
        return

    keyboard = InlineKeyboardBuilder()
    for provider_upper in providers:
        button_text = getattr(btn, provider_upper, provider_upper)
        if one_screen:
            cfg = providers_map.get(provider_upper) or {}
            curr = get_provider_menu_currency(cfg)
            if curr and curr != "RUB+USD":
                button_text = f"{button_text} ({currency_label(curr)})"
        keyboard.row(
            InlineKeyboardButton(
                text=button_text,
                callback_data=f"choose_payment_provider|{provider_upper}",
            )
        )

    if tribute_enabled:
        keyboard.row(
            InlineKeyboardButton(
                text=getattr(btn, "TRIBUTE", "TRIBUTE"),
                url=tribute_link,
            )
        )

    if BUTTONS_CONFIG.get("COUPON_BUTTON_ENABLE", True):
        keyboard.row(InlineKeyboardButton(text=btn.COUPON_RESTART, callback_data="fastflow_coupon"))
    keyboard.row(InlineKeyboardButton(text=btn.MAIN_MENU, callback_data="profile"))

    await message.answer(
        f"{lead_text}\n\n{coupon_text}\n\n{FAST_PAY_CHOOSE_PROVIDER}",
        reply_markup=keyboard.as_markup(),
    )


@router.callback_query(F.data.startswith("choose_payment_currency|"))
async def choose_payment_currency(callback_query: CallbackQuery, state: FSMContext, session: Any):
    payment_config = await get_payment_providers_config()
    providers_map = await get_providers_with_hooks(payment_config)

    currency = callback_query.data.split("|")[1]
    data = await state.get_data()

    providers = data.get("fastflow_providers") or []
    if not providers:
        providers = _configured_fast_providers(providers_map)

    filtered = sort_provider_names(
        [
            provider_upper
            for provider_upper in (p.upper() for p in providers)
            if get_provider_menu_currency(providers_map.get(provider_upper) or {}) == currency
            and not payment_limit_error(provider_upper, data.get("required_amount"))
            and (providers_map.get(provider_upper) or {}).get("fast")
            and (providers_map.get(provider_upper) or {}).get("enabled", True)
        ],
        providers_map,
    )
    await state.update_data(chosen_currency=currency)

    if not filtered:
        keyboard = InlineKeyboardBuilder().row(InlineKeyboardButton(text=btn.BACK, callback_data="profile"))
        await edit_or_send_message(
            target_message=callback_query.message,
            text="Для выбранной валюты нет доступных касс. Выберите другую валюту или вернитесь в меню.",
            reply_markup=keyboard.as_markup(),
        )
        return

    if len(filtered) == 1:
        only_provider = filtered[0]
        if await _run_provider_flow(only_provider, callback_query, session, state, data.get("required_amount")):
            return
        await edit_or_send_message(
            target_message=callback_query.message,
            text="Этот способ временно недоступен.",
            reply_markup=InlineKeyboardBuilder()
            .row(InlineKeyboardButton(text=btn.MAIN_MENU, callback_data="profile"))
            .as_markup(),
        )
        return

    keyboard = InlineKeyboardBuilder()
    for provider_upper in filtered:
        button_text = getattr(btn, provider_upper, provider_upper)
        keyboard.row(
            InlineKeyboardButton(
                text=button_text,
                callback_data=f"choose_payment_provider|{provider_upper}",
            )
        )

    if BUTTONS_CONFIG.get("COUPON_BUTTON_ENABLE", True):
        keyboard.row(InlineKeyboardButton(text=btn.COUPON, callback_data="fastflow_coupon"))
    keyboard.row(InlineKeyboardButton(text=btn.MAIN_MENU, callback_data="profile"))

    lead_text = await shortfall_lead_text(
        session,
        TelegramId(callback_query.from_user.id),
        data.get("required_amount"),
        getattr(callback_query.from_user, "language_code", None),
        force_currency=currency,
    )
    text = f"{lead_text}\n\nВалюта: {currency_label(currency)}\n{FAST_PAY_CHOOSE_PROVIDER}"
    await edit_or_send_message(
        target_message=callback_query.message,
        text=text,
        reply_markup=keyboard.as_markup(),
    )


@router.callback_query(F.data.startswith("choose_payment_provider|"))
async def choose_payment_provider(callback_query: CallbackQuery, state: FSMContext, session: Any):
    payment_config = await get_payment_providers_config()
    providers_map = await get_providers_with_hooks(payment_config)

    provider = callback_query.data.split("|")[1].upper()
    cfg = providers_map.get(provider) or {}
    if not cfg.get("fast") or not cfg.get("enabled", True):
        await edit_or_send_message(
            target_message=callback_query.message,
            text="Этот способ временно недоступен.",
            reply_markup=InlineKeyboardBuilder()
            .row(InlineKeyboardButton(text=btn.MAIN_MENU, callback_data="profile"))
            .as_markup(),
        )
        return

    currency = get_provider_menu_currency(cfg)
    if currency:
        await state.update_data(chosen_currency=currency)

    data = await state.get_data()
    await _run_provider_flow(provider, callback_query, session, state, data.get("required_amount"))
