from datetime import UTC
from html import escape
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.ext.asyncio import AsyncSession

from database.access.resolution import UserId
from database.coupons import list_coupon_activations
from filters.admin import IsAdminFilter

from ..panel.headers import menu_text, quote
from .keyboard import AdminUserEditorCallback, build_editor_back_btn


router = Router()
PAGE_SIZE = 6
MOSCOW = ZoneInfo("Europe/Moscow")


def _activation_text(row) -> str:
    """Форматирует код, номинал и время активации."""
    code = row.code or f"ID {row.id}"
    code = escape(code if len(code) <= 128 else code[:127] + "…")
    used = row.used_at.replace(tzinfo=UTC).astimezone(MOSCOW).strftime("%d.%m.%Y %H:%M МСК") if row.used_at else "—"
    rewards = []
    if row.percent:
        rewards.append(f"Скидка {row.percent}%")
    if row.amount:
        rewards.append(f"+{row.amount} ₽")
    if row.days:
        rewards.append(f"+{row.days} дн.")
    status = " · Удалён" if row.archive_id is not None else ""
    return f"<code>{code}</code>{status}\n" + " · ".join([*rewards, used])


@router.callback_query(AdminUserEditorCallback.filter(F.action == "users_coupons"), IsAdminFilter())
async def handle_user_coupons(callback: CallbackQuery, callback_data: AdminUserEditorCallback, session: AsyncSession):
    """Показывает историю активаций из карточки клиента."""
    user_id = UserId(callback_data.user_id)
    page = max(0, int(callback_data.data or 0))
    rows, total = await list_coupon_activations(session, user_id, page=page, limit=PAGE_SIZE)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    if page >= pages:
        await callback.answer("Список изменился. Откройте промокоды заново.", show_alert=True)
        return
    buttons = []
    if pages > 1:
        nav = []
        for label, target in (("◀️", page - 1), (f"{page + 1}/{pages}", page), ("▶️", page + 1)):
            if 0 <= target < pages:
                data = AdminUserEditorCallback(action="users_coupons", user_id=user_id, data=str(target))
                nav.append(InlineKeyboardButton(text=label, callback_data="noop" if target == page else data.pack()))
        buttons.append(nav)
    buttons.append([build_editor_back_btn(user_id, True)])
    await callback.message.edit_text(
        text=menu_text(
            "Промокоды клиента",
            f"Клиент <code>{user_id}</code> · Активаций: {total}",
            *[_activation_text(row) for row in rows],
            "" if rows else quote("Нет сохранённых активаций."),
        ),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
