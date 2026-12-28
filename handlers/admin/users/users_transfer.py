import secrets
import time

from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.ext.asyncio import AsyncSession

from database.access.resolution import UserId
from filters.admin import IsSuperAdminFilter
from handlers.menu_dialog import menu_response, remember_menu
from logger import logger
from services.profile_transfer import (
    TransferError,
    can_transfer_profile,
    preview_transfer,
    sync_transferred_subscription,
    transfer_profile,
)
from services.users_utils import resolve_admin_key

from ..panel.headers import menu_text, section
from .keyboard import AdminUserEditorCallback, build_editor_btn, build_editor_kb, build_editor_singleton_kb


router = Router()
router.callback_query.filter(IsSuperAdminFilter(), F.message.chat.type == "private")
router.message.filter(IsSuperAdminFilter(), F.chat.type == "private")


class ProfileTransfer(StatesGroup):
    recipient = State()
    confirmation = State()


def _summary(title: str, user: dict) -> str:
    """Показывает владельца и состав профиля."""
    tg = user["tg"] if (user["tg"] or 0) > 0 else "—"
    return section(
        title,
        f"Telegram ID: {tg}",
        f"ID клиента: {user['id']}",
        f"Логин: @{escape(user['username'])}" if user["username"] else "",
        f"Баланс: {user['balance']:.2f} ₽",
        f"Подписки: {user['keys']}",
        f"Рефералы: {user['referrals']}",
        f"Партнёрский баланс: {user['partner']:.2f} ₽" if user["partner"] is not None else "",
    )


@router.callback_query(AdminUserEditorCallback.filter(F.action.in_({"users_transfer", "users_move_key"})))
async def start_transfer(
    callback: CallbackQuery, callback_data: AdminUserEditorCallback, session: AsyncSession, state: FSMContext
):
    """Запрашивает аккаунт получателя."""
    if not await can_transfer_profile(session, callback.from_user.id):
        await callback.answer("Недостаточно прав.", show_alert=True)
        return
    data = {"source_id": int(callback_data.user_id)}
    title = "Перенос профиля"
    if callback_data.action == "users_move_key":
        key = await resolve_admin_key(session, UserId(callback_data.user_id), callback_data.data)
        if not key or not key.client_id:
            await callback.answer("Подписка не найдена.", show_alert=True)
            return
        data["client_id"] = key.client_id
        title = "Смена владельца подписки"
    await state.clear()
    await state.set_state(ProfileTransfer.recipient)
    await state.set_data(data)
    await callback.message.edit_text(
        menu_text(
            title,
            "Введите Telegram ID получателя или ID клиента с символом #, например <code>#123</code>.",
            "Перед переносом проверьте, что оба аккаунта принадлежат одному человеку.",
        ),
        reply_markup=build_editor_kb(callback_data.user_id, edit=True),
    )
    await remember_menu(callback.message, state)


def _payer_hint(price: int, source: dict, target: dict) -> str:
    """Объясняет доступность выбора плательщика."""
    if not price:
        return ""
    if max(source["balance"], target["balance"]) < price:
        return "Ни на одном балансе не хватает средств для переноса."
    return "Выберите плательщика. Доступны только владельцы с достаточным балансом."


@router.message(ProfileTransfer.recipient)
async def show_transfer(message: Message, session: AsyncSession, state: FSMContext):
    """Предлагает сверить оба профиля перед подтверждением."""
    respond = await menu_response(message, state)
    data = await state.get_data()
    src = data["source_id"]
    raw = (message.text or "").strip()
    internal = raw.startswith("#")
    raw = raw.removeprefix("#")
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 19 or not 0 < int(raw) < 2**63:
        await respond(
            "Введите Telegram ID цифрами или ID клиента в формате #123.", reply_markup=build_editor_kb(src, edit=True)
        )
        return
    try:
        preview = await preview_transfer(
            session, message.from_user.id, src, UserId(raw) if internal else int(raw), client_id=data.get("client_id")
        )
    except TransferError as error:
        await respond(str(error), reply_markup=build_editor_kb(src, edit=True))
        return
    nonce = secrets.token_hex(7)
    kb = InlineKeyboardBuilder()
    price = preview.get("subscription", {}).get("price", 0)
    if price:
        for side, label in (("source", "Прежний владелец"), ("target", "Новый владелец")):
            balance = preview[side]["balance"]
            if balance >= price:
                kb.button(
                    text=f"{label} · {balance:.2f} ₽",
                    callback_data=AdminUserEditorCallback(
                        action="users_move_ok", user_id=src, data=side[0] + nonce
                    ).pack(),
                )
        kb.adjust(1)
    else:
        kb.button(
            text="Подтвердить перенос",
            callback_data=AdminUserEditorCallback(action="users_move_ok", user_id=src, data=nonce).pack(),
        )
    kb.row(build_editor_btn("Отмена", src, edit=True))
    await state.set_data({"preview": preview, "nonce": nonce, "expires": time.time() + 300})
    await state.set_state(ProfileTransfer.confirmation)
    source, target = preview["source"], preview["target"]
    if key := preview.get("subscription"):
        await respond(
            menu_text(
                "Смена владельца подписки",
                section("Подписка", escape(key["email"] or key["client_id"])),
                _summary("Откуда", source),
                _summary("Куда", target),
                "Передаётся только эта подписка. Оба профиля сохранятся.",
                f"Стоимость переноса · <b>{price} ₽</b>" if price else "Перенос бесплатный.",
                "Автоплатёж по этой подписке будет отключён." if key["autopays"] else "",
                "<b>Ссылка останется прежней. Все, у кого она есть, сохранят доступ.</b>",
                _payer_hint(price, source, target),
            ),
            reply_markup=kb.as_markup(),
        )
        return
    await respond(
        menu_text(
            "Перенос профиля",
            _summary("Откуда", source),
            _summary("Куда", target),
            f"Итоговый баланс: <b>{source['balance'] + target['balance']:.2f} ₽</b>.",
            "Сохранятся партнёрский код и пригласивший получателя, если они уже есть."
            if source["partner"] is not None
            else "",
            "Подписки, рефералы, история платежей и подарки перейдут получателю. Старые ссылки подписок останутся действительными.",
            "Автоплатежи старого аккаунта отключатся. Данные входа и реквизиты выплат не переносятся.",
            "<b>Старый профиль будет удалён. Отменить перенос нельзя.</b>",
        ),
        reply_markup=kb.as_markup(),
    )


@router.callback_query(AdminUserEditorCallback.filter(F.action == "users_move_ok"))
async def confirm_transfer(
    callback: CallbackQuery, callback_data: AdminUserEditorCallback, session: AsyncSession, state: FSMContext
):
    """Выполняет только актуальный подтверждённый перенос."""
    data = await state.get_data()
    preview = data.get("preview")
    price = (preview or {}).get("subscription", {}).get("price", 0)
    choosing = price and not data.get("payer")
    token = str(callback_data.data or "")
    if (
        await state.get_state() != ProfileTransfer.confirmation.state
        or not preview
        or preview["actor"] != callback.from_user.id
        or preview["source"]["id"] != callback_data.user_id
        or not data.get("nonce")
        or data["nonce"] != (token[1:] if choosing else token)
        or data["expires"] < time.time()
    ):
        await callback.answer("Подтверждение устарело. Откройте карточку заново.", show_alert=True)
        return
    if choosing:
        payer = {"s": "source", "t": "target"}.get(token[0])
        if not payer or preview[payer]["balance"] < price:
            await callback.answer("Недостаточно средств.", show_alert=True)
            return
        nonce = secrets.token_hex(7)
        await state.update_data(payer=payer, nonce=nonce)
        kb = InlineKeyboardBuilder()
        kb.button(
            text=f"Списать {price} ₽ и перенести",
            callback_data=AdminUserEditorCallback(
                action="users_move_ok", user_id=callback_data.user_id, data=nonce
            ).pack(),
        )
        kb.row(build_editor_btn("Отмена", callback_data.user_id, edit=True))
        key = preview["subscription"]
        owner = preview[payer]
        role = "Прежний владелец" if payer == "source" else "Новый владелец"
        await callback.message.edit_text(
            menu_text(
                "Подтверждение переноса",
                section(
                    "Подписка",
                    escape(key["email"] or key["client_id"]),
                    f"ID клиента {preview['source']['id']} → {preview['target']['id']}",
                ),
                section(
                    "Плательщик",
                    f"{role} · ID {owner['id']}",
                    f"Списание · {price} ₽",
                    f"Остаток · {owner['balance'] - price:.2f} ₽",
                ),
                "Ссылка останется прежней. Автоплатёж отключится." if key["autopays"] else "Ссылка останется прежней.",
            ),
            reply_markup=kb.as_markup(),
        )
        await callback.answer()
        return
    single = "subscription" in preview
    await state.clear()
    try:
        await transfer_profile(session, callback.from_user.id, preview, payer=data.get("payer"))
        await session.commit()
    except Exception as error:
        await session.rollback()
        if isinstance(error, TransferError):
            reason = str(error)
        else:
            logger.exception("Ошибка переноса профиля {} → {}", callback_data.user_id, preview["target"]["id"])
            reason = "Не удалось подтвердить перенос. Проверьте обе карточки."
        await callback.message.edit_text(
            menu_text("Смена владельца" if single else "Перенос профиля", reason),
            reply_markup=build_editor_kb(callback_data.user_id, edit=True),
        )
        return
    target = preview["target"]
    warning = ""
    if single and not await sync_transferred_subscription(session, preview):
        warning = "Проверьте контакты в панели. Подтвердить их обновление не удалось."
    await callback.message.edit_text(
        menu_text(
            "Владелец подписки изменён" if single else "Профиль перенесён",
            f"Получатель · ID клиента <code>{target['id']}</code>",
            f"Списано {price} ₽ с баланса клиента №{preview[data['payer']]['id']}." if price else "",
            warning,
        ),
        reply_markup=build_editor_singleton_kb("Открыть профиль", target["id"], edit=True),
    )
