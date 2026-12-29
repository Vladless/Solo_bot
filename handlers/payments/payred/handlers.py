from decimal import Decimal

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from database.access.resolution import TelegramId
from handlers.payments.constants import ALLOWED_TEMP_PAYMENT_STATES
from handlers.payments.keyboards import (
    back_keyboard,
    build_amounts_keyboard,
    pay_keyboard,
    payment_options_for_user,
    reject_payment_amount,
)
from handlers.utils import edit_or_send_message
from logger import logger
from services.payments.payred import service
from services.payments.payred.client import rub_amount
from settings import buttons, texts


router = Router(name="payred")


class PayRedState(StatesGroup):
    entering_amount = State()


async def _allow_payment(event: CallbackQuery | Message) -> bool:
    """Проверяет доступность оплаты и сообщает об отключении кассы."""
    if service.available():
        return True
    if isinstance(event, CallbackQuery):
        await event.answer(texts.PAYRED_UNAVAILABLE, show_alert=True)
    else:
        await event.answer(texts.PAYRED_UNAVAILABLE, reply_markup=back_keyboard("pay"))
    return False


async def _show_invoice(
    message: Message, session: AsyncSession, user_ref: TelegramId, amount: Decimal, *, checkout: dict | None = None
) -> None:
    """Выставляет рублёвый счёт с оплатой криптовалютой."""
    if await reject_payment_amount(message, "PAYRED", amount):
        return
    back = "fastflow_back" if checkout else "pay_payred"
    try:
        url, _ = await service.create_link(
            session,
            user_ref,
            amount,
            "RUB",
            None,
            None,
            None if checkout else {"payment_flow": "balance_topup"},
            expected_checkout=checkout,
        )
    except Exception as exc:
        logger.warning("[PayRed] Не удалось создать счёт: {}", type(exc).__name__)
        await edit_or_send_message(
            message,
            texts.PAYRED_CREATE_ERROR,
            reply_markup=back_keyboard(back),
        )
        return
    amount_text = f"{amount:,.2f} ₽".replace(",", " ")
    await edit_or_send_message(
        message,
        texts.DEFAULT_PAYMENT_MESSAGE.format(amount=amount_text),
        reply_markup=pay_keyboard(url, pay_text=buttons.PAY_2, back_cb=back),
    )


@router.callback_query(F.data == "pay_payred", flags={"balance_topup": "checkout"})
async def choose_amount(callback: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    """Открывает выбор суммы пополнения через PayRed."""
    if not await _allow_payment(callback):
        return
    await callback.answer()
    await state.set_state(None)
    options = await payment_options_for_user(
        session, TelegramId(callback.from_user.id), callback.from_user.language_code, force_currency="RUB"
    )
    await edit_or_send_message(
        callback.message,
        texts.AMOUNT_TEXT,
        reply_markup=build_amounts_keyboard(
            prefix="payred", pattern="{prefix}_amount|{price}", custom_cb="payred_custom", back_cb="pay", opts=options
        ),
    )


@router.callback_query(F.data.startswith("payred_amount|"), flags={"balance_topup": True})
async def pay_preset(callback: CallbackQuery, state: FSMContext, session: AsyncSession) -> None:
    """Выставляет счёт на выбранную пользователем сумму."""
    if not await _allow_payment(callback):
        return
    try:
        amount = rub_amount(callback.data.partition("|")[2])
    except ValueError:
        await callback.answer(texts.PAYRED_INVALID_AMOUNT, show_alert=True)
        return
    await callback.answer()
    await state.set_state(None)
    await _show_invoice(callback.message, session, TelegramId(callback.from_user.id), amount)


@router.callback_query(F.data == "payred_custom", flags={"balance_topup": True})
async def ask_amount(callback: CallbackQuery, state: FSMContext) -> None:
    """Просит ввести сумму пополнения в рублях."""
    if not await _allow_payment(callback):
        return
    await callback.answer()
    await state.set_state(PayRedState.entering_amount)
    await edit_or_send_message(
        callback.message,
        texts.PAYRED_ENTER_AMOUNT,
        reply_markup=back_keyboard("pay_payred"),
    )


@router.message(PayRedState.entering_amount, flags={"balance_topup": True})
async def pay_custom(message: Message, state: FSMContext, session: AsyncSession) -> None:
    """Проверяет введённую сумму и открывает оплату."""
    if not await _allow_payment(message):
        await state.set_state(None)
        return
    try:
        amount = rub_amount((message.text or "").strip().replace(",", "."))
    except ValueError:
        await message.answer(
            texts.PAYRED_INVALID_AMOUNT,
            reply_markup=back_keyboard("pay_payred"),
        )
        return
    await state.set_state(None)
    await _show_invoice(message, session, TelegramId(message.from_user.id), amount)


async def pay_checkout(callback: CallbackQuery, session: AsyncSession, *, checkout: dict) -> None:
    """Выставляет счёт на недостающую сумму текущей покупки."""
    if not await _allow_payment(callback):
        return
    owner = TelegramId(callback.from_user.id)
    try:
        if checkout["state"] not in ALLOWED_TEMP_PAYMENT_STATES:
            raise ValueError
        amount = rub_amount(checkout["data"].get("required_amount"))
    except (ValueError, KeyError, AttributeError):
        await edit_or_send_message(
            callback.message, texts.RESUME_CHECKOUT_EXPIRED, reply_markup=back_keyboard("profile")
        )
        return
    await callback.answer()
    await _show_invoice(callback.message, session, owner, amount, checkout=checkout)
