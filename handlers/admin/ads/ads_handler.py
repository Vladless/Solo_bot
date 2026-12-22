import re

from datetime import UTC, datetime
from html import escape
from urllib.parse import parse_qsl, urlencode

import pytz

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.client_origin import TRACKING_SUFFIX_PATTERN, UTM_FIELDS
from core.redis_cache import cache_key
from core.settings.web_config import get_site_url, is_web_enabled
from database import create_tracking_source, get_tracking_source_stats
from database.cache_purge import defer_purge
from database.models import TrackingSource, User
from database.tracking_journeys import get_source_journeys
from database.users import exclude_shadow_placeholders
from filters.admin import HasPermission, IsAdminFilter
from filters.permissions import PERM_ADS, PERM_USERS
from logger import logger
from settings.config import USERNAME_BOT

from ..panel.headers import card, menu_text, quote, section, wrap_text
from ..panel.keyboard import AdminPanelCallback
from .keyboard import (
    AdminAdsCallback,
    AdsClientsPage,
    build_ads_clients_kb,
    build_ads_delete_confirm_kb,
    build_ads_kb,
    build_ads_list_kb,
    build_ads_stats_kb,
    build_cancel_input_kb,
)


router = Router()
router.callback_query.filter(HasPermission(PERM_ADS))
router.message.filter(HasPermission(PERM_ADS))


class AdminAdsState(StatesGroup):
    waiting_for_new_name = State()
    waiting_for_new_code = State()
    waiting_for_parameters = State()
    waiting_for_inviter = State()


def _ads_menu_text() -> str:
    return menu_text(
        "Аналитика рекламы",
        "UTM-ссылки и что они принесли.",
        quote("По каждой ссылке видно переходы, плательщиков и оплаченные покупки."),
    )


@router.callback_query(AdminPanelCallback.filter(F.action == "ads"), IsAdminFilter())
async def handle_ads_menu(callback_query: CallbackQuery):
    await callback_query.message.edit_text(
        text=wrap_text(_ads_menu_text()),
        reply_markup=build_ads_kb(show_contests=await HasPermission(PERM_USERS)(callback_query)),
    )


@router.callback_query(AdminAdsCallback.filter(F.action == "create"), IsAdminFilter())
async def handle_ads_create(callback_query: CallbackQuery, state: FSMContext):
    await state.set_state(AdminAdsState.waiting_for_new_name)
    await callback_query.message.edit_text(
        menu_text("Аналитика рекламы", "📝 Введите <b>название</b> новой ссылки:"),
        reply_markup=build_cancel_input_kb(),
    )


@router.message(AdminAdsState.waiting_for_new_name, IsAdminFilter())
async def handle_ads_name_input(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if not 1 <= len(name) <= 128:
        await message.answer("Введите название длиной от 1 до 128 символов.", reply_markup=build_cancel_input_kb())
        return
    await state.update_data(name=name)
    await state.set_state(AdminAdsState.waiting_for_new_code)
    await message.answer(
        menu_text(
            "Аналитика рекламы",
            f"Придумайте код ссылки для «{escape(name)}».",
            quote("От 1 до 35 знаков. Можно использовать латинские буквы, цифры и подчёркивание."),
        ),
        reply_markup=build_cancel_input_kb(),
    )


@router.message(AdminAdsState.waiting_for_new_code, IsAdminFilter())
async def handle_ads_code_input(message: Message, state: FSMContext, session: AsyncSession):
    code = (message.text or "").strip()
    data = await state.get_data()
    name = data["name"]

    if not re.fullmatch(TRACKING_SUFFIX_PATTERN, code):
        await message.answer(
            menu_text(
                "Аналитика рекламы", "Введите от 1 до 35 знаков. Подойдут латинские буквы, цифры и подчёркивание."
            ),
            reply_markup=build_cancel_input_kb(),
        )
        return

    code_with_prefix = f"utm_{code}"

    try:
        source = await create_tracking_source(
            name=name,
            code=code_with_prefix,
            type_="utm",
            created_by=message.from_user.id,
            session=session,
        )
        if source is None:
            await message.answer("Этот код уже занят. Введите другой.", reply_markup=build_cancel_input_kb())
            return
        await state.clear()
        stats = await get_tracking_source_stats(session, code_with_prefix)
        if not stats:
            await message.answer(menu_text("Аналитика рекламы", "❌ Источник не найден или не содержит данных."))
            return
        msg = format_ads_stats(stats, USERNAME_BOT)
        await message.answer(
            text=menu_text("Аналитика рекламы", msg),
            reply_markup=build_ads_stats_kb(code_with_prefix, show_clients=await HasPermission(PERM_USERS)(message)),
        )

    except Exception as e:
        logger.error(f"Ошибка при создании ссылки: {e}", exc_info=True)
        await message.answer(menu_text("Аналитика рекламы", "❌ Не удалось создать ссылку."))


def raffle_settings(source: TrackingSource):
    """Показывает условия учёта приглашений по метке."""
    from aiogram.utils.keyboard import InlineKeyboardBuilder

    kb = InlineKeyboardBuilder()
    for text, action in (
        ("Назначить участника", "owner"),
        (
            "Учитывать всех клиентов" if source.new_only else "Учитывать только новых",
            "everyone" if source.new_only else "new",
        ),
        ("⬅️ Назад", "view"),
    ):
        kb.button(text=text, callback_data=AdminAdsCallback(action=action, code=source.code).pack())
    kb.adjust(1)
    return menu_text(
        "Условия розыгрыша",
        f"Участник: клиент #{source.inviter_user_id}" if source.inviter_user_id else "Участник не назначен.",
        "Засчитываются только зарегистрировавшиеся по метке."
        if source.new_only
        else "Засчитываются новые и существующие клиенты.",
        "Изменения применяются к следующим назначениям метки.",
    ), kb.as_markup()


@router.callback_query(
    AdminAdsCallback.filter(F.action.in_({"raffle", "new", "everyone", "owner"})),
    IsAdminFilter(),
    HasPermission(PERM_USERS),
)
async def edit_raffle_terms(
    callback: CallbackQuery, callback_data: AdminAdsCallback, state: FSMContext, session: AsyncSession
):
    """Изменяет условия участия по рекламной ссылке."""
    code = callback_data.code
    source = await session.scalar(select(TrackingSource).where(TrackingSource.code == code).with_for_update())
    if source is None:
        await callback.answer("Рекламная ссылка удалена.", show_alert=True)
        return
    if callback_data.action == "owner":
        await state.set_state(AdminAdsState.waiting_for_inviter)
        await state.update_data(source_code=code)
        await callback.message.edit_text(
            menu_text("Участник розыгрыша", "Введите ID клиента из его карточки. Чтобы убрать участника, отправьте 0."),
            reply_markup=build_cancel_input_kb(),
        )
    else:
        if callback_data.action in ("new", "everyone"):
            source.new_only = callback_data.action == "new"
        text, kb = raffle_settings(source)
        await callback.message.edit_text(text, reply_markup=kb)
    await callback.answer()


@router.message(AdminAdsState.waiting_for_inviter, IsAdminFilter(), HasPermission(PERM_USERS))
async def save_raffle_owner(message: Message, state: FSMContext, session: AsyncSession):
    """Назначает владельца метки для следующих приглашений."""
    code = (await state.get_data())["source_code"]
    raw = (message.text or "").strip()
    owner = int(raw) if re.fullmatch(r"[0-9]{1,19}", raw) else -1
    if not 0 <= owner < 2**63 or (
        owner
        and not await session.scalar(
            select(User.id)
            .where(User.id == owner, User.is_bot.is_not(True), exclude_shadow_placeholders())
            .with_for_update(read=True, key_share=True)
        )
    ):
        await message.answer(
            "Клиент с таким ID не найден. Введите ID из карточки или 0.", reply_markup=build_cancel_input_kb()
        )
        return
    source = await session.scalar(select(TrackingSource).where(TrackingSource.code == code).with_for_update())
    await state.clear()
    if source is None:
        await message.answer(
            "Рекламная ссылка удалена.",
            reply_markup=build_ads_kb(show_contests=await HasPermission(PERM_USERS)(message)),
        )
        return
    source.inviter_user_id = owner or None
    text, kb = raffle_settings(source)
    await message.answer(text, reply_markup=kb)


@router.callback_query(AdminAdsCallback.filter(F.action == "parameters"), IsAdminFilter())
async def handle_edit_parameters(callback_query: CallbackQuery, callback_data: AdminAdsCallback, state: FSMContext):
    await state.set_state(AdminAdsState.waiting_for_parameters)
    await state.update_data(source_code=callback_data.code)
    await callback_query.message.edit_text(
        menu_text(
            "UTM-параметры",
            "Пришлите параметры одной строкой, например <code>utm_source=telegram&amp;utm_campaign=winter</code>.",
            "Поддерживаются <code>utm_source</code>, <code>utm_medium</code>, <code>utm_campaign</code>, "
            "<code>utm_content</code> и <code>utm_term</code>. Чтобы очистить поле, оставьте его значение пустым.",
        ),
        reply_markup=build_cancel_input_kb(),
    )


def parse_utm_parameters(text: str) -> dict[str, str | None]:
    """Разбирает строку параметров кампании, введённую администратором."""
    pairs = parse_qsl(text.strip().removeprefix("?"), keep_blank_values=True, strict_parsing=True, max_num_fields=5)
    values = {}
    for key, raw in pairs:
        value = raw.strip()
        if key not in UTM_FIELDS or key in values or len(value) > 64:
            raise ValueError
        values[key] = value or None
    if not values:
        raise ValueError
    return values


@router.message(AdminAdsState.waiting_for_parameters, IsAdminFilter())
async def save_parameters(message: Message, state: FSMContext, session: AsyncSession):
    try:
        values = parse_utm_parameters(message.text or "")
    except ValueError:
        await message.answer(
            "Проверьте названия полей и формат. Каждое поле можно указать один раз, значение — до 64 символов.",
            reply_markup=build_cancel_input_kb(),
        )
        return
    code = (await state.get_data())["source_code"]
    await session.execute(update(TrackingSource).where(TrackingSource.code == code).values(**values))
    stats = await get_tracking_source_stats(session, code)
    await state.clear()
    if stats is None:
        await message.answer(
            "Рекламная ссылка удалена.",
            reply_markup=build_ads_kb(show_contests=await HasPermission(PERM_USERS)(message)),
        )
        return
    await message.answer(
        menu_text("Аналитика рекламы", format_ads_stats(stats, USERNAME_BOT)),
        reply_markup=build_ads_stats_kb(code, show_clients=await HasPermission(PERM_USERS)(message)),
    )


@router.callback_query(AdminAdsCallback.filter(F.action == "list"), IsAdminFilter())
async def handle_ads_list(callback_query: CallbackQuery, session: AsyncSession, callback_data: AdminAdsCallback):
    try:
        result = await session.execute(select(TrackingSource).order_by(TrackingSource.created_at.desc()))
        ads = result.scalars().all()
        items_per_page = 6
        if callback_data.code and callback_data.code.isdigit():
            current_page = int(callback_data.code)
        else:
            current_page = 1
        total_pages = (len(ads) + items_per_page - 1) // items_per_page
        reply_markup = build_ads_list_kb(ads, current_page, total_pages)
        await callback_query.message.edit_text(
            menu_text("Аналитика рекламы", "📋 Выберите ссылку для просмотра статистики:"),
            reply_markup=reply_markup,
        )
    except Exception as e:
        logger.error(f"Ошибка при получении списка UTM: {e}", exc_info=True)
        await callback_query.message.edit_text(menu_text("Аналитика рекламы", "❌ Не удалось получить список."))


@router.callback_query(AdminAdsCallback.filter(F.action == "view"), IsAdminFilter())
async def handle_ads_view(
    callback_query: CallbackQuery,
    callback_data: AdminAdsCallback,
    session: AsyncSession,
):
    code = callback_data.code
    try:
        stats = await get_tracking_source_stats(session, code)
        if not stats:
            await callback_query.message.edit_text(
                menu_text("Аналитика рекламы", "❌ Источник не найден или не содержит данных.")
            )
            return
        msg = format_ads_stats(stats, USERNAME_BOT)
        await callback_query.message.edit_text(
            text=menu_text("Аналитика рекламы", msg),
            reply_markup=build_ads_stats_kb(code, show_clients=await HasPermission(PERM_USERS)(callback_query)),
        )
    except Exception as e:
        logger.error(f"Ошибка при просмотре статистики: {e}", exc_info=True)
        await callback_query.message.edit_text(menu_text("Аналитика рекламы", "❌ Ошибка при получении статистики."))


@router.callback_query(AdsClientsPage.filter(), HasPermission(PERM_USERS))
async def handle_ads_clients(callback_query: CallbackQuery, callback_data: AdsClientsPage, session: AsyncSession):
    """Показывает клиентов источника и подтверждённые события после назначения."""
    page = max(0, min(callback_data.page, 2**31 - 1))
    result = await get_source_journeys(session, callback_data.code, limit=5, offset=page * 5)
    if result is None:
        await callback_query.answer("Источник не найден.", show_alert=True)
        return
    blocks = []
    moscow = pytz.timezone("Europe/Moscow")
    for client in result["items"]:
        name = client["first_name"] or client["username"] or "Клиент"
        trial = client["trial_at"]
        action = client["last_action"]
        last_action = ""
        if action:
            destination = f" · {escape(action['destination'])}" if action["destination"] else ""
            last_action = f"Последнее действие: {escape(action['label'][:90])}{destination}"
        blocks.append(
            section(
                f"{escape(name[:48])} · #{client['user_id']}",
                f"Триал выдан {trial.astimezone(moscow):%d.%m.%y}" if trial else "Выдача триала не зафиксирована",
                f"Оплаты: <code>{client['payment_count']}</code> · <code>{client['paid_amount']:.2f} ₽</code>",
                last_action,
            )
        )
    await callback_query.message.edit_text(
        menu_text("Клиенты и аудит", escape(callback_data.code), *(blocks or ["На этой странице пока нет клиентов."])),
        reply_markup=build_ads_clients_kb(callback_data.code, page, result["items"], result["has_more"]),
    )
    await callback_query.answer()


@router.callback_query(AdminAdsCallback.filter(F.action == "delete_confirm"), IsAdminFilter())
async def handle_ads_delete_confirm(callback_query: CallbackQuery, callback_data: AdminAdsCallback):
    code = callback_data.code
    await callback_query.message.edit_text(
        text=menu_text("Аналитика рекламы", f"Удалить ссылку <code>{code}</code>?"),
        reply_markup=build_ads_delete_confirm_kb(code),
    )


@router.callback_query(AdminAdsCallback.filter(F.action == "delete"), IsAdminFilter())
async def handle_ads_delete(
    callback_query: CallbackQuery,
    callback_data: AdminAdsCallback,
    session: AsyncSession,
):
    code = callback_data.code
    try:
        await session.execute(
            update(User)
            .where(User.source_code == code)
            .values(source_code=None, source_assigned_at=None, source_on_signup=None)
        )
        await session.execute(delete(TrackingSource).where(TrackingSource.code == code))
        defer_purge(session, cache_key("utm_exists", code))
        await callback_query.message.edit_text(
            menu_text("Аналитика рекламы", f"🗑️ Ссылка <code>{code}</code> удалена."),
            reply_markup=build_ads_kb(show_contests=await HasPermission(PERM_USERS)(callback_query)),
        )
    except Exception as e:
        logger.error(f"Ошибка при удалении метки {code}: {e}", exc_info=True)
        await callback_query.message.edit_text(menu_text("Аналитика рекламы", "❌ Не удалось удалить ссылку."))


@router.callback_query(AdminAdsCallback.filter(F.action == "cancel_input"), IsAdminFilter())
async def handle_ads_cancel_input(callback_query: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback_query.message.edit_text(
        text=wrap_text(_ads_menu_text()),
        reply_markup=build_ads_kb(show_contests=await HasPermission(PERM_USERS)(callback_query)),
    )


def format_ads_stats(stats: dict, username_bot: str) -> str:
    """Возвращает экран статистики рекламной ссылки."""
    moscow_tz = pytz.timezone("Europe/Moscow")
    update_time = datetime.now(moscow_tz).strftime("%d.%m.%y %H:%M")
    parameters = {key: stats[key] for key in UTM_FIELDS if stats.get(key)}
    created = stats["created_at"].replace(tzinfo=UTC).astimezone(moscow_tz)
    site_url = get_site_url() if is_web_enabled() else ""
    query = urlencode({"utm": stats["code"], **parameters})
    labels = {
        "tariff_purchase": "Тарифы",
        "key_renewal": "Продления",
        "gift_create": "Подарки",
        "key_addons": "Дополнения",
        "tariff_switch": "Смена тарифа",
    }

    return card(
        section(
            f"📌 {escape(stats['name'])}",
            f"Создана: {created:%d.%m.%y %H:%M}",
            f"https://t.me/{username_bot}?start={escape(stats['code'])}",
        ),
        f'<a href="{escape(site_url + "/?" + query)}">Ссылка на сайт</a>' if site_url else "",
        section("Параметры", *(f"{key}: {escape(value)}" for key, value in parameters.items())),
        section(
            "💡 Активность",
            f"Запуски бота: {stats.get('bot_starts', 0)}",
            f"Клиенты с меткой: {stats.get('registrations', 0)}",
            f"Получили триал после метки: {stats.get('trials', 0)}",
            f"Новые регистрации: {stats.get('signups', 0)}",
        ),
        section(
            "Сайт · до 90 дней",
            f"Переходы: {stats.get('web_visits', 0)}",
            f"Уникальные браузеры: {stats.get('web_visitors', 0)}",
        ),
        section(
            "💰 Деньги",
            f"Плательщики: {stats.get('payments', 0)}",
            f"Успешные оплаты: {stats.get('payment_count', 0)}",
            f"Сумма оплат: {stats.get('total_amount', 0):.2f} ₽",
        ),
        section(
            "Оплаченные покупки",
            *(
                f"{labels.get(item['category'], escape(item['category']))}: <code>{item['count']}</code> · <code>{item['amount']:.2f} ₽</code>"
                for item in stats.get("purchases_by_category", ())
            ),
        ),
        "Новые регистрации и покупки по видам учитываются с момента обновления.",
        section("⏱ Обновлено", update_time),
    )
