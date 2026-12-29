from aiogram import F, Router
from aiogram.types import CallbackQuery

from filters.admin import HasPermission, IsAdminFilter
from filters.permissions import PERM_MANAGEMENT
from utils.backup import backup_database

from ..panel.headers import menu_text, quote
from ..panel.keyboard import AdminPanelCallback, build_admin_back_kb


router = Router()
router.callback_query.filter(HasPermission(PERM_MANAGEMENT))
router.message.filter(HasPermission(PERM_MANAGEMENT))


@router.callback_query(
    AdminPanelCallback.filter(F.action == "backups"),
    IsAdminFilter(),
)
async def handle_backups(callback_query: CallbackQuery):
    kb = build_admin_back_kb("management")

    await callback_query.message.edit_text(
        text=menu_text("Бэкап", "Создаю резервную копию базы…"),
        reply_markup=kb,
    )

    try:
        exception = await backup_database()

        if exception:
            text = menu_text("Бэкап", "Не удалось создать копию.", quote(f"<code>{exception}</code>"))
        else:
            text = menu_text("Бэкап", "Готово.", quote("Копия создана и отправлена администраторам."))

    except Exception as e:
        text = menu_text("Бэкап", f"❌ Непредвиденная ошибка: <code>{e}</code>")

    await callback_query.message.edit_text(text=text, reply_markup=kb)
