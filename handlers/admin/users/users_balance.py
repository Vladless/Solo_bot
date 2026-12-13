from datetime import datetime

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_balance, set_user_balance, update_balance
from database.access.resolution import UserId, resolve_user_optional, user_id_from_legacy_ref
from database.payments import add_payment, count_balance_activity, get_balance_activity
from database.users import get_locked_balance
from filters.admin import IsAdminFilter
from middlewares.session import operation_session
from services.formatting import cashback_history_purpose
from utils.csv_export import export_user_all_payments_csv

from ..panel.headers import card, menu_text, quote, section
from .keyboard import (
    AdminUserEditorCallback,
    build_users_balance_change_kb,
    build_users_balance_kb,
)
from .users_states import UserEditorState


router = Router()


def format_user_payment(
    amount: float,
    created_at: datetime,
    payment_system: str,
    status: str,
    payment_id: str | None = None,
    cashback_meta: dict | None = None,
) -> str:
    """Возвращает секцию платежа для истории баланса."""
    if payment_system == "cashback":
        return section(
            f"💰 {amount:g} ₽",
            cashback_history_purpose(cashback_meta),
            f"Статус: {status}",
            f"Дата: {created_at.strftime('%d.%m.%y %H:%M')}",
        )
    rows = [
        f"Способ: {payment_system or 'неизвестно'}",
        f"Статус: {status}",
        f"Дата: {created_at.strftime('%d.%m.%y %H:%M')}",
    ]
    if payment_id:
        rows.append(f"ID: {payment_id}")
    title = "Списание" if amount < 0 else "Пополнение"
    return section(f"💸 {title} {abs(amount)} ₽", *rows)


def format_gift_purchase(amount: float, created_at: datetime) -> str:
    """Возвращает секцию покупки подарка для истории баланса."""
    return section(
        f"🎁 Подарок −{abs(int(amount or 0))} ₽",
        f"Дата: {created_at.strftime('%d.%m.%y %H:%M')}",
    )


@router.callback_query(
    AdminUserEditorCallback.filter(F.action.in_({"users_balance_edit", "users_balance_page"})),
    IsAdminFilter(),
)
async def handle_balance_change(
    callback_query: CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
):
    user_id = callback_data.user_id
    page = int(callback_data.data or 0) if callback_data.action == "users_balance_page" else 0
    balance = await get_balance(session, user_id)
    balance = int(balance or 0)

    u = await resolve_user_optional(session, user_id)
    uid = u.id if u is not None else None
    tg_ref = u.tg_id if u is not None else user_id

    total = await count_balance_activity(session, uid=uid, tg_id=tg_ref)

    total_pages = max(1, (total + 4) // 5)
    page = max(0, min(page, total_pages - 1))

    records = await get_balance_activity(session, uid=uid, tg_id=tg_ref, limit=5, offset=page * 5)

    history = card(*[
        format_gift_purchase(row.amount, row.created_at)
        if row.kind == "gift"
        else format_user_payment(row.amount, row.created_at, row.system, row.status, row.ref, row.cashback_meta)
        for row in records
    ])

    text = menu_text(
        "Баланс",
        f"Клиент <code>{user_id}</code>",
        quote(f"Баланс: {balance} ₽\nОпераций: {total}\nСтраница: {page + 1}/{total_pages}"),
        history or quote("Операций пока нет"),
    )

    kb = await build_users_balance_kb(session, user_id, page=page, total_pages=total_pages)
    await callback_query.message.edit_text(text=text, reply_markup=kb)


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_balance_export"),
    IsAdminFilter(),
)
async def handle_balance_export(
    callback_query: CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
):
    user_id = callback_data.user_id
    csv_file = await export_user_all_payments_csv(user_id=user_id, session=session)
    await callback_query.message.answer_document(csv_file)
    await callback_query.answer()


async def _apply_balance_change(
    session: AsyncSession, user_ref: int | None, amount: int, *, set_total: bool = False
) -> float:
    """Меняет баланс и записывает фактическое изменение в историю одной транзакцией."""
    async with operation_session(session) as balance_session:
        owner_id = user_ref
        if user_ref is not None and not isinstance(user_ref, UserId):
            owner_id = await user_id_from_legacy_ref(balance_session, user_ref)
        balance = await get_locked_balance(balance_session, owner_id) if owner_id is not None else None
        if balance is None:
            raise ValueError("Пользователь для изменения баланса не найден")

        if set_total:
            delta = amount - balance
            await set_user_balance(balance_session, owner_id, amount)
        else:
            delta = -min(-amount, max(0, balance)) if amount < 0 else amount
            if delta and await update_balance(balance_session, owner_id, delta) is None:
                raise ValueError("Не удалось изменить баланс клиента")

        if delta:
            await add_payment(
                session=balance_session,
                legacy_user_ref=owner_id,
                amount=delta,
                payment_system="admin",
                status="success",
            )
    return delta


@router.callback_query(
    AdminUserEditorCallback.filter(F.action.in_({"users_balance_add", "users_balance_take", "users_balance_set"})),
    IsAdminFilter(),
)
async def handle_balance_operation(
    callback_query: CallbackQuery,
    callback_data: AdminUserEditorCallback,
    state: FSMContext,
    session: AsyncSession,
):
    user_id = callback_data.user_id
    operation = callback_data.action.removeprefix("users_balance_")

    if operation == "add" and callback_data.data is not None:
        if await _apply_balance_change(session, user_id, int(callback_data.data)):
            await handle_balance_change(callback_query, callback_data, session)
        return

    prompt = {
        "add": "✍️ Сколько добавить на баланс?",
        "take": "✍️ Сколько списать с баланса?",
        "set": "✍️ Новый баланс клиента.",
    }[operation]
    await state.update_data(user_id=user_id, op_type=operation)
    await state.set_state(UserEditorState.waiting_for_balance)
    await callback_query.message.edit_text(
        text=menu_text("Баланс", prompt),
        reply_markup=build_users_balance_change_kb(user_id),
    )


@router.message(UserEditorState.waiting_for_balance, IsAdminFilter())
async def handle_balance_input(message: Message, state: FSMContext, session: AsyncSession):
    data = await state.get_data()
    user_id = UserId(data["user_id"]) if data.get("user_id") is not None else None
    op_type = data.get("op_type")

    if not (message.text or "").isdecimal():
        await message.answer(
            text=menu_text("Баланс", "❌ Нужна сумма числом."),
            reply_markup=build_users_balance_change_kb(user_id),
        )
        return

    amount = int(message.text)
    if op_type == "add":
        await _apply_balance_change(session, user_id, amount)
        text = menu_text("Баланс", f"✅ Баланс пополнен на <b>{amount}Р</b>")
    elif op_type == "take":
        delta = await _apply_balance_change(session, user_id, -amount)
        text = menu_text("Баланс", f"✅ С баланса списано <b>{abs(delta)}Р</b>")
    else:
        await _apply_balance_change(session, user_id, amount, set_total=True)
        text = menu_text("Баланс", f"✅ Баланс теперь <b>{amount}Р</b>")
    await state.clear()
    await message.answer(text=text, reply_markup=build_users_balance_change_kb(user_id))
