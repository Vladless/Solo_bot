from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

from core.bootstrap import NOTIFICATIONS_CONFIG, update_notifications_config
from core.settings.notifications_config import NotificationRouteError
from filters.admin import IsAdminFilter, IsSuperAdminFilter
from handlers.menu_dialog import menu_response, remember_menu

from ..panel.headers import menu_text, quote, section
from ..panel.keyboard import AdminPanelCallback, build_admin_back_kb
from .keyboard import (
    ADMIN_NOTIFICATION_TITLES,
    NOTIFICATION_TIME_FIELDS,
    NOTIFICATION_TITLES,
    build_settings_notifications_admin_kb,
    build_settings_notifications_intervals_kb,
    build_settings_notifications_kb,
)
from .settings_config import ADMIN_ROUTE_TITLES
from .settings_descriptions import SETTING_HINTS


EXPIRY_SKIP_TRIAL_HINT = "Не отправлять первое напоминание об истечении подпискам с текущим пробным тарифом."
TRAFFIC_SETTINGS_HINT = (
    "Уровни задаются в процентах оставшегося трафика: от 1 до 100. "
    "Первый включённый порог должен быть выше второго. "
    "Исчерпание лимита — отдельное уведомление при 0%."
)
TRAFFIC_SETTINGS_INVALID = "Пороги должны быть целыми числами от 1 до 100; первый включённый порог — выше второго."


router = Router(name="admin_settings_notifications")
router.callback_query.filter(IsAdminFilter())


class NotificationIntervalEditState(StatesGroup):
    waiting_for_value = State()
    waiting_for_route = State()


async def load_notification_settings() -> dict[str, object]:
    return dict(NOTIFICATIONS_CONFIG or {})


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_notifications"))
async def open_settings_notifications_menu(callback: CallbackQuery, session: AsyncSession) -> None:
    notifications_state = await load_notification_settings()
    text = menu_text(
        "Уведомления",
        "Что бот шлёт клиентам и админам.",
        quote("Нажмите на уведомление, чтобы включить или выключить его."),
        quote(EXPIRY_SKIP_TRIAL_HINT, TRAFFIC_SETTINGS_HINT),
    )
    await callback.message.edit_text(text=text, reply_markup=build_settings_notifications_kb(notifications_state))
    await callback.answer()


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_notifications_intervals"))
async def open_settings_notifications_intervals_menu(
    callback: CallbackQuery, session: AsyncSession, state: FSMContext
) -> None:
    await state.clear()
    notifications_state = await load_notification_settings()
    text = menu_text(
        "Интервалы",
        "Задержки и периоды фоновых задач.",
        quote("Нажмите на параметр, чтобы задать новое значение."),
    )
    await callback.message.edit_text(
        text=text,
        reply_markup=build_settings_notifications_intervals_kb(notifications_state),
    )
    await callback.answer()


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_notifications_admin"))
async def open_settings_notifications_admin_menu(
    callback: CallbackQuery, session: AsyncSession, state: FSMContext
) -> None:
    await state.clear()
    notifications_state = await load_notification_settings()
    markup = build_settings_notifications_admin_kb(notifications_state)
    text = menu_text(
        "Уведомления админу",
        section(
            "🔔 События",
            "Клиенты: регистрация и успешная оплата",
            "Бэкапы: результат выгрузки в S3",
        ),
        "Регистрации и оплаты можно направить в закрытую группу. ID группы 0 — только личные сообщения, ID темы 0 — общая тема.",
        "Бэкапы по-прежнему приходят лично. Отключение этих сообщений не влияет на резервное копирование.",
        quote("Нажмите на уведомление, чтобы включить или выключить его."),
    )
    await callback.message.edit_text(text=text, reply_markup=markup)
    await callback.answer()


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_admin_route"))
async def edit_admin_route(callback: CallbackQuery, callback_data: AdminPanelCallback, state: FSMContext):
    """Запрашивает ID группы или темы."""
    if not await IsSuperAdminFilter()(callback):
        await callback.answer("Нужны полные права администратора.", show_alert=True)
        return
    if not 1 <= callback_data.page <= len(ADMIN_ROUTE_TITLES):
        await callback.answer("Неизвестная настройка", show_alert=True)
        return
    key = list(ADMIN_ROUTE_TITLES)[callback_data.page - 1]
    await state.set_state(NotificationIntervalEditState.waiting_for_route)
    await state.update_data(setting_key=key)
    await callback.message.edit_text(
        menu_text(ADMIN_ROUTE_TITLES[key], SETTING_HINTS[key], "Введите ID целым числом."),
        reply_markup=build_admin_back_kb("settings_notifications_admin"),
    )
    await callback.answer()
    await remember_menu(callback.message, state)


@router.message(NotificationIntervalEditState.waiting_for_route, IsSuperAdminFilter())
async def save_admin_route(message: Message, state: FSMContext, session: AsyncSession):
    """Сохраняет адрес уведомлений администратора."""
    respond = await menu_response(message, state)
    key = (await state.get_data()).get("setting_key")
    if key not in ADMIN_ROUTE_TITLES:
        await state.clear()
        return
    try:
        value = int((message.text or "").strip())
        await update_notifications_config(session, {key: value})
    except ValueError as exc:
        hint = str(exc) if isinstance(exc, NotificationRouteError) else "Введите целое число."
        await respond(
            menu_text(ADMIN_ROUTE_TITLES[key], hint), reply_markup=build_admin_back_kb("settings_notifications_admin")
        )
        return
    await state.clear()
    await respond(
        menu_text("Уведомления админу", "Настройка сохранена.", SETTING_HINTS[key]),
        reply_markup=build_settings_notifications_admin_kb(await load_notification_settings()),
    )


@router.callback_query(
    AdminPanelCallback.filter(F.action == "settings_notification_admin_toggle"), flags={"popup": True}
)
async def toggle_admin_notification_setting(
    callback: CallbackQuery,
    callback_data: AdminPanelCallback,
    session: AsyncSession,
) -> None:
    keys = list(ADMIN_NOTIFICATION_TITLES.keys())
    idx = callback_data.page

    if not 1 <= idx <= len(keys):
        await callback.answer("Неизвестная настройка", show_alert=True)
        return

    key = keys[idx - 1]
    config = dict(NOTIFICATIONS_CONFIG or {})
    config[key] = not bool(config.get(key, False))
    await update_notifications_config(session, config)

    notifications_state = await load_notification_settings()
    await callback.message.edit_reply_markup(
        reply_markup=build_settings_notifications_admin_kb(notifications_state),
    )
    await callback.answer(menu_text("Уведомления админу", "Настройка обновлена"))


@router.callback_query(AdminPanelCallback.filter(F.action == "settings_notification_toggle"), flags={"popup": True})
async def toggle_notification_setting(
    callback: CallbackQuery,
    callback_data: AdminPanelCallback,
    session: AsyncSession,
) -> None:
    keys = list(NOTIFICATION_TITLES.keys())
    idx = callback_data.page

    if not 1 <= idx <= len(keys):
        await callback.answer("Неизвестная настройка", show_alert=True)
        return

    key = keys[idx - 1]

    config = dict(NOTIFICATIONS_CONFIG or {})
    current = bool(config.get(key, False))
    config[key] = not current

    try:
        await update_notifications_config(session, config)
    except ValueError:
        await callback.answer(TRAFFIC_SETTINGS_INVALID, show_alert=True)
        return

    notifications_state = await load_notification_settings()
    await callback.message.edit_reply_markup(reply_markup=build_settings_notifications_kb(notifications_state))
    await callback.answer(menu_text("Уведомления", "Настройка обновлена"))


@router.callback_query(
    AdminPanelCallback.filter(F.action == "settings_notification_interval_edit"), flags={"popup": True}
)
async def edit_notification_interval_setting(
    callback: CallbackQuery,
    callback_data: AdminPanelCallback,
    state: FSMContext,
    session: AsyncSession,
) -> None:
    keys = list(NOTIFICATION_TIME_FIELDS.keys())
    idx = callback_data.page

    if not 1 <= idx <= len(keys):
        await callback.answer("Неизвестная настройка", show_alert=True)
        return

    key = keys[idx - 1]
    title = NOTIFICATION_TIME_FIELDS[key]
    current_value = (NOTIFICATIONS_CONFIG or {}).get(key)

    await state.set_state(NotificationIntervalEditState.waiting_for_value)
    await state.update_data(setting_key=key)

    text = menu_text(
        title,
        f"Сейчас: <b>{current_value if current_value is not None else 'не задано'}</b>",
        "Введите новое значение целым числом.",
    )
    await callback.message.edit_text(text=text, reply_markup=build_admin_back_kb("settings_notifications_intervals"))
    await callback.answer()
    await remember_menu(callback.message, state)


@router.message(NotificationIntervalEditState.waiting_for_value, IsAdminFilter())
async def notification_interval_value_input(message: Message, state: FSMContext, session: AsyncSession) -> None:
    respond = await menu_response(message, state)
    text_value = (message.text or "").strip()

    try:
        new_value = int(text_value)
    except ValueError:
        await respond(
            menu_text("Уведомления", "Введите целое число."),
            reply_markup=build_admin_back_kb("settings_notifications_intervals"),
        )
        return

    data = await state.get_data()
    key = data.get("setting_key")
    if key not in NOTIFICATION_TIME_FIELDS:
        await state.clear()
        await respond(
            menu_text("Уведомления", "Ошибка состояния. Попробуйте ещё раз."),
            reply_markup=build_admin_back_kb("settings_notifications_intervals"),
        )
        return

    config = dict(NOTIFICATIONS_CONFIG or {})
    config[key] = new_value

    try:
        await update_notifications_config(session, config)
    except ValueError:
        await respond(TRAFFIC_SETTINGS_INVALID, reply_markup=build_admin_back_kb("settings_notifications_intervals"))
        return
    await state.clear()

    notifications_state = await load_notification_settings()
    await respond(
        menu_text("Уведомления", "Интервал обновлён."),
        reply_markup=build_settings_notifications_intervals_kb(notifications_state),
    )
