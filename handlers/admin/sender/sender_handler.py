import asyncio
import re

from datetime import datetime, timezone
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.executor import run_io, should_run_heavy_tasks_separately, spawn
from database import async_session_maker
from database.broadcasts import RegistrationPeriod, get_broadcast_addresses
from database.models import Server
from database.scheduled_broadcasts import (
    cancel_scheduled_broadcast,
    create_scheduled_broadcast,
    get_scheduled_broadcast,
    list_scheduled_broadcasts,
    mark_scheduled_broadcast_cancelled,
    mark_scheduled_broadcast_failed,
    mark_scheduled_broadcast_sent,
    start_scheduled_broadcast,
    update_scheduled_broadcast,
)
from database.tracking_sources import get_all_tracking_sources
from filters.admin import HasPermission, IsAdminFilter
from filters.permissions import PERM_BROADCASTING
from handlers.menu_dialog import menu_response, remember_menu
from logger import logger
from middlewares.session import release_session_early
from services.broadcast_control import (
    BroadcastRun,
    consume_broadcast_draft,
    finish_broadcast_run,
    get_broadcast_run,
    start_broadcast_run,
    stop_broadcast_run,
)
from settings.config import API_TOKEN
from utils.telegram_delivery import blocked_observation_times

from ..panel.headers import card, menu_text, quote, section
from ..panel.keyboard import AdminPanelCallback, build_admin_back_kb
from .keyboard import (
    AdminSenderCallback,
    AdminSenderChannelCallback,
    ScheduledBroadcastCallback,
    build_broadcast_preview_kb,
    build_broadcast_stop_kb,
    build_channel_kb,
    build_clusters_kb,
    build_scheduled_broadcast_detail_kb,
    build_scheduled_broadcasts_list_kb,
    build_sender_kb,
    build_sources_kb,
    channel_label,
)
from .scheduled_service import (
    _watch_scheduled_cancellation,
    execute_scheduled_broadcast,
    finish_job,
    format_moscow_datetime,
    parse_moscow_datetime_input,
    persist_immediate,
    prepare_broadcast_payload,
)
from .sender_service import BroadcastService, run_broadcast_in_thread
from .sender_states import AdminSender
from .sender_utils import (
    channels_to_str,
    get_recipients,
    is_telegram_chat_id,
    parse_channels,
    parse_message_buttons,
)


def _broadcast_progress_text(completed: int, total: int, sent: int, failed: int, pending: int = 0) -> str:
    """Формирует текст статус-бара рассылки."""
    if total <= 0:
        pct = 0
        bar_filled = 0
    else:
        pct = min(100, int(100 * completed / total))
        bar_filled = min(10, int(10 * completed / total))
    bar = "█" * bar_filled + "░" * (10 - bar_filled)
    base = f"📤 <b>Рассылка...</b>\n\n[{bar}] <b>{pct}%</b> ({completed}/{total})\n✅ {sent}   ❌ {failed}"
    if pending > 0:
        base += f"   🔄 {pending}"
    return base


def _compose_message_text() -> str:
    return menu_text(
        "Текст рассылки",
        "Пришлите сообщение.",
        section("📨 Подойдёт", "текст", "картинка", "текст с картинкой", "сообщение с кнопками"),
        quote("Форматирование штатное телеграмное: жирный, курсив и прочее."),
        section(
            "⌨️ Кнопки",
            "Ваше сообщение",
            "BUTTONS:",
            '{"text": "Кабинет", "callback": "profile"}',
            '{"text": "Канал", "url": "https://t.me/channel"}',
        ),
    )


def _scheduled_status_label(status: str) -> str:
    mapping = {
        "scheduled": "Запланирована",
        "running": "Отправляется",
        "sent": "Отправлена",
        "cancelled": "Отменена",
        "failed": "Ошибка",
        "draft": "Черновик",
    }
    return mapping.get(status, status)


def _truncate_text(value: str, limit: int = 500) -> str:
    text = (value or "").strip()
    if len(text) <= limit:
        return escape(text)
    return escape(text[: limit - 1]) + "…"


def _audience_label(send_to: str, value: str | None) -> str:
    """Показывает дату регистрации в привычном формате."""
    if send_to == "joined_since" and value:
        period = RegistrationPeriod.parse(value)
        end = f" по {period.until:%d.%m.%Y}" if period.until else ""
        return f"Регистрация с {period.since:%d.%m.%Y}{end} (МСК)"
    return escape(f"{send_to} ({value})" if value else send_to)


def _scheduled_broadcast_text(item, result: dict | None = None) -> str:
    """Возвращает карточку запланированной рассылки."""
    target = _audience_label(item.send_to, item.cluster_name)
    blocks = [
        section(
            "🗓 Рассылка",
            f"Статус: {_scheduled_status_label(item.status)}",
            f"Время: {format_moscow_datetime(item.scheduled_for) or '—'}",
            f"Кому: {target}",
            f"Канал: {channel_label(item.channel or 'both')}",
            f"Фото: {'да' if item.photo else 'нет'}",
            f"Кнопки: {'да' if item.keyboard_json else 'нет'}",
        ),
        section("✏️ Текст", _truncate_text(item.text or "—")),
    ]
    if item.error_text:
        blocks.append(section("⚠️ Ошибка", _truncate_text(item.error_text, 250)))
    if result:
        blocks.append(_broadcast_result_text(result.get("recipients", 0), result.get("stats") or {}))
    elif item.stats_json:
        stats = item.stats_json.get("stats") or {}
        blocks.append(
            section(
                "📊 Итог",
                f"Доставлено: {stats.get('success_count', 0)}",
                f"Не дошло: {stats.get('failed_count', 0)}",
                f"Без подтверждения: {stats['uncertain_count']}" if stats.get("uncertain_count") else "",
            )
        )
    return card(*blocks)


def _scheduled_broadcasts_list_text(items: list, page: int) -> str:
    """Возвращает страницу списка запланированных рассылок."""
    if not items:
        return quote("Рассылок пока нет")
    blocks = []
    for item in items:
        target = _audience_label(item.send_to, item.cluster_name)
        blocks.append(
            section(
                f"🗓 {format_moscow_datetime(item.scheduled_for) or '—'}",
                f"Статус: {_scheduled_status_label(item.status)}",
                f"Кому: {target}",
                f"ID: {item.id[:8]}",
            )
        )
    return card(f"Страница: <b>{page + 1}</b>", *blocks)


def _broadcast_result_text(recipients: int, stats: dict) -> str:
    """Возвращает итог завершённой рассылки."""
    minutes = int(stats.get("total_duration", 0) // 60)
    seconds = int(stats.get("total_duration", 0) % 60)
    duration = f"{minutes} мин {seconds} сек" if minutes else f"{seconds} сек"

    rows = [
        f"Получателей: {recipients}",
        f"Доставлено: {stats.get('success_count', 0)}",
        f"Не дошло: {stats.get('failed_count', 0)}",
        f"Заблокировали: {stats.get('blocked_users', 0)}",
    ]
    if stats.get("uncertain_count"):
        rows.append(f"Без подтверждения, повторно не отправлялись: {stats['uncertain_count']}")
    if stats.get("stopped"):
        rows.insert(0, "Статус: остановлена")
        rows.append(f"Не отправлено в Telegram: {stats.get('unsent_count', 0)}")
    if "web_sent" in stats:
        rows.append(f"На сайт: {stats['web_sent']}")
    if "email_sent" in stats:
        rows.append(f"Писем: {stats['email_sent']}")
        if stats.get("email_failed"):
            rows.append(f"Ошибок почты: {stats['email_failed']}")

    return card(
        section("📤 Доставка", *rows),
        section("⚡ Скорость", f"Время: {duration}", f"В секунду: {stats.get('avg_speed', 0):.1f}"),
    )


router = Router()
router.callback_query.filter(HasPermission(PERM_BROADCASTING))
router.message.filter(HasPermission(PERM_BROADCASTING))


@router.callback_query(
    AdminPanelCallback.filter(F.action == "sender"),
    IsAdminFilter(),
)
async def handle_sender(callback_query: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await callback_query.message.edit_text(
            text=menu_text(
                "Рассылка", "Сообщение сразу всем или по расписанию.", quote("Сначала выберите, кому отправляем.")
            ),
            reply_markup=build_sender_kb(),
        )
    except TelegramBadRequest as e:
        if "message is not modified" in str(e):
            logger.debug("[Sender] Сообщение не изменено")
        else:
            raise


@router.callback_query(
    AdminSenderCallback.filter(F.type == "cluster-select"),
    IsAdminFilter(),
)
async def handle_cluster_select(callback_query: CallbackQuery, session: AsyncSession, state: FSMContext):
    result = await session.execute(select(Server.cluster_name).distinct())
    clusters = result.mappings().all()
    data = await state.get_data()
    text = menu_text("Рассылка", "✍️ Выберите кластер для рассылки сообщений:")
    if data.get("edit_action") == "audience":
        text = menu_text("Рассылка", "✍️ Выберите новый кластер для запланированной рассылки:")

    await callback_query.message.edit_text(
        text,
        reply_markup=build_clusters_kb(clusters),
    )


@router.callback_query(
    AdminSenderCallback.filter(F.type == "source-select"),
    IsAdminFilter(),
)
async def handle_source_select(callback_query: CallbackQuery, session: AsyncSession, state: FSMContext):
    sources = await get_all_tracking_sources(session)
    if not sources:
        await callback_query.message.edit_text(
            menu_text("Рассылка", "❌ Нет UTM-источников. Создайте источник трафика, чтобы делать рассылку по метке."),
            reply_markup=build_admin_back_kb("sender"),
        )
        return

    data = await state.get_data()
    text = menu_text("Рассылка", "✍️ Выберите UTM-источник для рассылки:")
    if data.get("edit_action") == "audience":
        text = menu_text("Рассылка", "✍️ Выберите новый UTM-источник для запланированной рассылки:")

    await callback_query.message.edit_text(
        text,
        reply_markup=build_sources_kb(sources),
    )


@router.callback_query(
    AdminSenderCallback.filter((F.type != "cluster-select") & (F.type != "source-select")),
    IsAdminFilter(),
)
async def handle_broadcast_type(
    callback_query: CallbackQuery,
    callback_data: AdminSenderCallback,
    state: FSMContext,
    session: AsyncSession,
):
    if callback_data.type == "joined_since":
        await state.set_state(AdminSender.waiting_for_joined_since)
        await remember_menu(callback_query.message, state)
        await callback_query.message.edit_text(
            menu_text(
                "Период регистрации",
                "Введите период одним сообщением, например <code>01.11.2026 — 30.11.2026</code>.",
                "Без конечной даты отправьте только <code>01.11.2026</code>.",
                quote("Обе даты включительно по Москве. Только пользователи с Telegram."),
            ),
            reply_markup=build_admin_back_kb("sender"),
        )
        return
    await _select_audience(callback_query.message.edit_text, callback_data, state, session)


@router.message(AdminSender.waiting_for_joined_since, IsAdminFilter())
async def handle_joined_since(message: Message, state: FSMContext, session: AsyncSession):
    """Проверяет дату регистрации для новой или отложенной рассылки."""
    respond = await menu_response(message, state)
    try:
        text = (message.text or "").strip().lower().removeprefix("с ").strip()
        parts = re.split(r"\s*(?:[-–—]|по)\s*|\s+", text, maxsplit=1)
        dates = [datetime.strptime(part, "%d.%m.%Y").date() for part in parts]
    except ValueError:
        await respond(
            menu_text(
                "Период регистрации", "Введите одну дату или период, например <code>01.11.2026 — 30.11.2026</code>."
            ),
            reply_markup=build_admin_back_kb("sender"),
        )
        return
    try:
        value = RegistrationPeriod(*dates).encode()
    except ValueError as exc:
        await respond(
            menu_text("Период регистрации", str(exc)),
            reply_markup=build_admin_back_kb("sender"),
        )
        return
    await _select_audience(respond, AdminSenderCallback(type="joined_since", data=value), state, session)


async def _select_audience(respond, callback_data: AdminSenderCallback, state: FSMContext, session: AsyncSession):
    """Сохраняет аудиторию или переходит к выбору каналов."""
    data = await state.get_data()
    if data.get("edit_action") == "audience":
        broadcast_id = data.get("edit_broadcast_id")
        page = int(data.get("edit_page", 0))
        item = await get_scheduled_broadcast(session, broadcast_id)
        if item is None:
            await state.clear()
            await respond(
                menu_text("Рассылка", "❌ Запланированная рассылка не найдена."),
                reply_markup=build_admin_back_kb("sender"),
            )
            return
        try:
            prepared = prepare_broadcast_payload(
                send_to=callback_data.type,
                text=item.text,
                photo=item.photo,
                cluster_name=callback_data.data,
                workers=item.workers,
                messages_per_second=item.messages_per_second,
                channel=item.channel,
            )
        except ValueError as exc:
            await respond(
                menu_text("Рассылка", str(exc)),
                reply_markup=build_admin_back_kb("sender"),
            )
            return
        updated = await update_scheduled_broadcast(
            session,
            broadcast_id,
            send_to=prepared["send_to"],
            cluster_name=prepared["cluster_name"],
            error_text=None,
        )
        await state.clear()
        if updated is None:
            await respond(
                menu_text("Рассылка", "❌ Эту рассылку уже нельзя изменить."),
                reply_markup=build_admin_back_kb("sender"),
            )
            return
        await respond(
            menu_text("Рассылка", _scheduled_broadcast_text(updated)),
            reply_markup=build_scheduled_broadcast_detail_kb(updated, page=page),
        )
        return
    await state.update_data(type=callback_data.type, cluster_name=callback_data.data, channels=["bot", "site"])
    await state.set_state(AdminSender.waiting_for_channel)
    await respond(
        text=menu_text("Рассылка", "📢 Куда отправить рассылку?", quote("Отметьте каналы и нажмите «Продолжить».")),
        reply_markup=build_channel_kb(["bot", "site"]),
    )


@router.callback_query(
    AdminSenderChannelCallback.filter(),
    AdminSender.waiting_for_channel,
    IsAdminFilter(),
)
async def handle_channel_select(
    callback_query: CallbackQuery,
    callback_data: AdminSenderChannelCallback,
    state: FSMContext,
):
    token = callback_data.channel
    data = await state.get_data()
    channels = list(data.get("channels", ["bot", "site"]))

    if token in ("bot", "site", "email"):
        if token in channels:
            channels.remove(token)
        else:
            channels.append(token)
        await state.update_data(channels=channels)
        try:
            await callback_query.message.edit_reply_markup(reply_markup=build_channel_kb(channels))
        except TelegramBadRequest as e:
            if "message is not modified" not in str(e).lower():
                raise
        await callback_query.answer()
        return

    if token == "continue":
        if not channels:
            await callback_query.answer("Выберите хотя бы один канал", show_alert=True)
            return
        await state.update_data(channel=channels_to_str(channels))
        await remember_menu(callback_query.message, state)
        await state.set_state(AdminSender.waiting_for_message)
        await callback_query.message.edit_text(
            text=_compose_message_text(),
            reply_markup=build_admin_back_kb("sender"),
        )
        await callback_query.answer()


@router.message(AdminSender.waiting_for_message, IsAdminFilter())
async def handle_message_input(message: Message, state: FSMContext, session: AsyncSession):
    respond = await menu_response(message, state)
    original_text = message.html_text or message.text or message.caption or ""
    photo = message.photo[-1].file_id if message.photo else None

    clean_text, keyboard = parse_message_buttons(original_text)

    max_len = 1024 if photo else 4096
    if len(clean_text) > max_len:
        await respond(
            menu_text(
                "Рассылка",
                "⚠️ Сообщение слишком длинное.",
                section("📏 Длина", f"Максимум: {max_len}", f"Сейчас: {len(clean_text)}"),
            ),
            reply_markup=build_admin_back_kb("sender"),
        )
        await state.clear()
        return

    data = await state.get_data()
    send_to = data.get("type", "all")
    cluster_name = data.get("cluster_name")
    channel = data.get("channel", "both")
    _, user_count = await get_recipients(session, send_to, cluster_name, channel=channel, canonical=True)

    if keyboard:
        try:
            keyboard_dict = keyboard.model_dump()
            InlineKeyboardMarkup.model_validate(keyboard_dict)
        except Exception as e:
            await respond(
                menu_text(
                    "Рассылка",
                    "❌ Клавиатура не собралась.",
                    quote(f"Проверьте формат кнопок.\nОшибка: {str(e)}"),
                    quote("Проверьте формат кнопок."),
                ),
                reply_markup=build_admin_back_kb("sender"),
            )
            await state.clear()
            return

    await state.update_data(text=clean_text, photo=photo, keyboard=keyboard.model_dump() if keyboard else None)
    await state.set_state(AdminSender.preview)

    if photo:
        await message.answer_photo(photo=photo, caption=clean_text, parse_mode="HTML", reply_markup=keyboard)
    else:
        await message.answer(text=clean_text, parse_mode="HTML", reply_markup=keyboard)

    await respond(
        menu_text(
            "Предпросмотр",
            "Отправить рассылку?",
            _audience_label(send_to, cluster_name) if send_to == "joined_since" else "",
            section("📊 Отправка", f"Получателей: {user_count}", f"Канал: {channel_label(channel)}"),
        ),
        reply_markup=build_broadcast_preview_kb(),
    )


async def _run_confirmed_broadcast(
    bot, status_message, tg_ids, text_message, photo, keyboard, channel, run: BroadcastRun, total_users_for_bar: int
) -> dict:
    """Выполняет рассылку и не даёт прогрессу затереть её завершение."""
    ui_lock = asyncio.Lock()
    finalized = False
    interrupted = False

    async def on_progress(completed: int, total: int, sent: int, failed: int, pending: int) -> None:
        async with ui_lock:
            if finalized:
                return
            try:
                await bot.edit_message_text(
                    chat_id=status_message.chat.id,
                    message_id=status_message.message_id,
                    text=_broadcast_progress_text(completed, total, sent, failed, pending),
                    reply_markup=None if run.stop_event.is_set() else build_broadcast_stop_kb(run.run_id),
                )
            except TelegramBadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    logger.debug("[Sender] Обновление прогресса: {}", exc)

    try:
        await status_message.edit_text(
            menu_text("Рассылка", _broadcast_progress_text(0, total_users_for_bar, 0, 0)),
            reply_markup=build_broadcast_stop_kb(run.run_id),
        )
        if should_run_heavy_tasks_separately():
            main_loop = asyncio.get_running_loop()

            def progress_cb(completed: int, total: int, sent: int, failed: int, pending: int) -> None:
                if finalized:
                    return
                main_loop.call_soon_threadsafe(
                    lambda c=completed, t=total, s=sent, f=failed, p=pending: spawn(on_progress(c, t, s, f, p))
                )

            return await run_io(
                run_broadcast_in_thread,
                API_TOKEN,
                tg_ids,
                text_message,
                photo,
                keyboard.model_dump() if keyboard else None,
                progress_cb,
                channel,
                run,
            )
        messages = [
            {"user_id": int(tg_id), "text": text_message, "photo": photo, "keyboard": keyboard} for tg_id in tg_ids
        ]
        broadcast_service = BroadcastService(bot=bot, session=None, run=run)
        return await broadcast_service.broadcast(
            messages,
            workers=5,
            on_progress=on_progress,
            progress_interval=2.0,
            progress_every=200,
            channel=channel,
        )
    except asyncio.CancelledError:
        interrupted = True
        run.stop_event.set()
        raise
    except BaseException:
        run.stop_event.set()
        raise
    finally:
        async with ui_lock:
            finalized = True
            try:
                if not interrupted:
                    await bot.edit_message_reply_markup(
                        chat_id=status_message.chat.id, message_id=status_message.message_id, reply_markup=None
                    )
            except Exception as exc:
                logger.debug("[Sender] Не удалось убрать кнопку остановки: {}", exc)


@router.callback_query(F.data == "send_broadcast", IsAdminFilter())
async def handle_broadcast_confirm(callback_query: CallbackQuery, state: FSMContext, session: AsyncSession):
    data = await consume_broadcast_draft(state, AdminSender.preview.state, ("text",))
    if data is None:
        await callback_query.answer("Черновик рассылки уже обработан или потерян", show_alert=True)
        return
    await callback_query.answer()
    text_message = data.get("text")
    photo = data.get("photo")
    keyboard_data = data.get("keyboard")
    send_to = data.get("type", "all")
    cluster_name = data.get("cluster_name")
    channel = data.get("channel", "both")

    keyboard = None
    if keyboard_data:
        try:
            keyboard = InlineKeyboardMarkup.model_validate(keyboard_data)
        except Exception as e:
            logger.error(f"[Sender] Ошибка восстановления клавиатуры: {e}")
            await callback_query.message.edit_text(
                menu_text(
                    "Рассылка",
                    "❌ Клавиатура не восстановилась.",
                    quote(f"Данные кнопок повреждены.\nОшибка: {str(e)}"),
                    quote("Создайте рассылку заново."),
                ),
                reply_markup=build_admin_back_kb("sender"),
            )
            return

    tg_ids, total_users = await get_recipients(
        session,
        send_to,
        cluster_name,
        channel=channel,
        canonical=True,
    )

    if not tg_ids:
        await callback_query.message.edit_text(
            menu_text("Рассылка", "⚠️ Не найдено получателей для рассылки."),
            reply_markup=build_admin_back_kb("sender"),
        )
        return

    status_message = callback_query.message
    if "bot" in parse_channels(channel):
        addresses = await get_broadcast_addresses(session, tg_ids)
        total_users_for_bar = sum(1 for address in addresses.values() if is_telegram_chat_id(address["tg_id"]))
    else:
        total_users_for_bar = 0
    bot = callback_query.bot
    job = await persist_immediate(
        session,
        {
            "send_to": send_to,
            "cluster_name": cluster_name,
            "channel": channel,
            "text": text_message,
            "photo": photo,
            "keyboard_json": keyboard_data,
            "workers": 5,
            "messages_per_second": 25,
        },
        callback_query.from_user.id,
        ids=tg_ids,
        status_message=status_message,
    )
    await release_session_early(session)
    run = start_broadcast_run(callback_query.from_user.id, "broadcast", run_id=job.id, worker_token=job.worker_token)
    monitor = asyncio.create_task(_watch_scheduled_cancellation(job.id, run))
    try:
        stats = await _run_confirmed_broadcast(
            bot, status_message, tg_ids, text_message, photo, keyboard, channel, run, total_users_for_bar
        )
        stopped = bool(stats.get("stopped"))
        result = {"success": not stopped, "stopped": stopped, "recipients": total_users, "stats": stats}
        async with async_session_maker() as db_session:
            await finish_job(db_session, job, result)
            await db_session.commit()
    except Exception as exc:
        async with async_session_maker() as db_session:
            await mark_scheduled_broadcast_failed(db_session, job.id, str(exc), worker_token=job.worker_token)
            await db_session.commit()
        raise
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)
        finish_broadcast_run(run.run_id)

    blocked_pairs = stats.get("blocked_user_pairs") or []
    paired_chats = {tg for _, tg in blocked_pairs}
    blocked_ids = [tg for tg in stats.get("blocked_user_ids", []) if tg not in paired_chats]
    reachable_at = blocked_observation_times(stats, "reachable_at")
    if blocked_ids or blocked_pairs or reachable_at:
        from database.bans import save_blocked_recipients

        try:
            async with async_session_maker() as db_session:
                await save_blocked_recipients(
                    db_session,
                    blocked_ids,
                    blocked_pairs,
                    observed_at=blocked_observation_times(stats),
                    reachable_at=reachable_at,
                )
                await db_session.commit()
        except Exception as e:
            logger.error(f"❌ Ошибка при сохранении заблокированных пользователей: {e}")

    await callback_query.message.edit_text(
        text=menu_text("Рассылка", _broadcast_result_text(total_users, stats)),
        reply_markup=build_admin_back_kb("sender"),
    )


@router.callback_query(F.data.startswith("admin_sender_stop:"), IsAdminFilter(), HasPermission(PERM_BROADCASTING))
async def handle_broadcast_stop(callback_query: CallbackQuery, session: AsyncSession) -> None:
    """Останавливает новые отправки рассылки её владельца."""
    run_id = (callback_query.data or "").partition(":")[2]
    owner = callback_query.from_user.id
    run = get_broadcast_run(run_id)
    if run is not None and run.kind != "scheduled" and run.owner_tg_id != owner:
        await callback_query.answer("Остановить рассылку может только её автор", show_alert=True)
        return
    if run is None or run.kind == "scheduled" or run.worker_token:
        item = await get_scheduled_broadcast(session, run_id)
        if item is None or item.status != "running":
            await callback_query.answer("Рассылка уже завершена или остановлена", show_alert=True)
            return
        if getattr(item, "status_chat", None) and item.created_by_tg_id != owner:
            await callback_query.answer("Остановить рассылку может только её автор", show_alert=True)
            return
        cancelled = await cancel_scheduled_broadcast(session, run_id)
        await session.commit()
        if cancelled is None:
            await callback_query.answer("Рассылка уже завершена или остановлена", show_alert=True)
            return
    if run is not None:
        if run.kind == "scheduled":
            run.stop_event.set()
        else:
            stop_broadcast_run(run_id, owner)
    await callback_query.answer("Останавливаю рассылку. Уже начатые отправки могут завершиться.")
    await callback_query.message.edit_reply_markup(reply_markup=None)


@router.callback_query(F.data == "schedule_broadcast", IsAdminFilter())
async def handle_schedule_broadcast(callback_query: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("text"):
        await callback_query.message.edit_text(
            menu_text("Рассылка", "⚠️ Не найден черновик рассылки. Создайте его заново."),
            reply_markup=build_admin_back_kb("sender"),
        )
        await state.clear()
        return
    await callback_query.message.edit_text(
        menu_text("Рассылка", "🕒 Дата и время по Москве в формате <code>ДД.ММ.ГГГГ ЧЧ:ММ</code>."),
        reply_markup=build_admin_back_kb("sender"),
    )
    await remember_menu(callback_query.message, state)
    await state.set_state(AdminSender.waiting_for_schedule_datetime)


@router.message(AdminSender.waiting_for_schedule_datetime, IsAdminFilter())
async def handle_schedule_datetime_input(message: Message, state: FSMContext, session: AsyncSession):
    respond = await menu_response(message, state)
    data = await state.get_data()
    try:
        scheduled_for = parse_moscow_datetime_input(message.text or "")
    except ValueError as exc:
        await respond(menu_text("Рассылка", str(exc)), reply_markup=build_admin_back_kb("sender"))
        return
    if scheduled_for <= datetime.now(timezone.utc):
        await respond(
            menu_text("Рассылка", "⚠️ Время отправки должно быть в будущем."), reply_markup=build_admin_back_kb("sender")
        )
        return
    created = await create_scheduled_broadcast(
        session,
        created_by_tg_id=message.from_user.id if message.from_user else None,
        send_to=data.get("type", "all"),
        channel=data.get("channel", "both"),
        cluster_name=data.get("cluster_name"),
        text=data.get("text", ""),
        photo=data.get("photo"),
        keyboard_json=data.get("keyboard"),
        scheduled_for=scheduled_for,
        workers=5,
        messages_per_second=25,
    )
    await state.clear()
    await respond(
        menu_text("Рассылка", _scheduled_broadcast_text(created)),
        reply_markup=build_scheduled_broadcast_detail_kb(created, page=0),
    )


@router.callback_query(ScheduledBroadcastCallback.filter(F.action == "list"), IsAdminFilter())
async def handle_scheduled_broadcasts_list(
    callback_query: CallbackQuery,
    callback_data: ScheduledBroadcastCallback,
    session: AsyncSession,
    state: FSMContext,
):
    await state.clear()
    page = max(0, int(callback_data.page or 0))
    items = await list_scheduled_broadcasts(session, limit=5, offset=page * 5)
    await callback_query.message.edit_text(
        menu_text("Рассылка", _scheduled_broadcasts_list_text(items, page)),
        reply_markup=build_scheduled_broadcasts_list_kb(items, page=page),
    )


@router.callback_query(ScheduledBroadcastCallback.filter(F.action == "view"), IsAdminFilter())
async def handle_scheduled_broadcast_view(
    callback_query: CallbackQuery,
    callback_data: ScheduledBroadcastCallback,
    session: AsyncSession,
):
    item = await get_scheduled_broadcast(session, callback_data.broadcast_id)
    if item is None:
        await callback_query.message.edit_text(
            menu_text("Рассылка", "❌ Запланированная рассылка не найдена."),
            reply_markup=build_admin_back_kb("sender"),
        )
        return
    await callback_query.message.edit_text(
        menu_text("Рассылка", _scheduled_broadcast_text(item)),
        reply_markup=build_scheduled_broadcast_detail_kb(item, page=callback_data.page),
    )


@router.callback_query(ScheduledBroadcastCallback.filter(F.action == "edit_message"), IsAdminFilter())
async def handle_scheduled_broadcast_edit_message(
    callback_query: CallbackQuery,
    callback_data: ScheduledBroadcastCallback,
    session: AsyncSession,
    state: FSMContext,
):
    item = await get_scheduled_broadcast(session, callback_data.broadcast_id)
    if item is None:
        await callback_query.message.edit_text(
            menu_text("Рассылка", "❌ Запланированная рассылка не найдена."),
            reply_markup=build_admin_back_kb("sender"),
        )
        return
    await state.update_data(edit_broadcast_id=item.id, edit_page=callback_data.page)
    await remember_menu(callback_query.message, state)
    await state.set_state(AdminSender.waiting_for_edit_message)
    await callback_query.message.edit_text(
        menu_text("Рассылка", "✏️ Пришлите новое сообщение рассылки."),
        reply_markup=build_admin_back_kb("sender"),
    )


@router.message(AdminSender.waiting_for_edit_message, IsAdminFilter())
async def handle_scheduled_broadcast_edit_message_input(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
):
    respond = await menu_response(message, state)
    data = await state.get_data()
    broadcast_id = data.get("edit_broadcast_id")
    page = int(data.get("edit_page", 0))
    item = await get_scheduled_broadcast(session, broadcast_id)
    if item is None:
        await state.clear()
        await respond(
            menu_text("Рассылка", "❌ Запланированная рассылка не найдена."),
            reply_markup=build_admin_back_kb("sender"),
        )
        return
    original_text = message.html_text or message.text or message.caption or ""
    photo = message.photo[-1].file_id if message.photo else item.photo
    try:
        prepared = prepare_broadcast_payload(
            send_to=item.send_to,
            text=original_text,
            photo=photo,
            cluster_name=item.cluster_name,
            workers=item.workers,
            messages_per_second=item.messages_per_second,
        )
    except ValueError as exc:
        await respond(menu_text("Рассылка", str(exc)), reply_markup=build_admin_back_kb("sender"))
        return
    updated = await update_scheduled_broadcast(
        session,
        broadcast_id,
        text=prepared["text"],
        photo=prepared["photo"],
        keyboard_json=prepared["keyboard_json"],
        error_text=None,
    )
    await state.clear()
    if updated is None:
        await respond(
            menu_text("Рассылка", "❌ Эту рассылку уже нельзя изменить."),
            reply_markup=build_admin_back_kb("sender"),
        )
        return
    await respond(
        menu_text("Рассылка", _scheduled_broadcast_text(updated)),
        reply_markup=build_scheduled_broadcast_detail_kb(updated, page=page),
    )


@router.callback_query(ScheduledBroadcastCallback.filter(F.action == "edit_time"), IsAdminFilter())
async def handle_scheduled_broadcast_edit_time(
    callback_query: CallbackQuery,
    callback_data: ScheduledBroadcastCallback,
    session: AsyncSession,
    state: FSMContext,
):
    item = await get_scheduled_broadcast(session, callback_data.broadcast_id)
    if item is None:
        await callback_query.message.edit_text(
            menu_text("Рассылка", "❌ Запланированная рассылка не найдена."),
            reply_markup=build_admin_back_kb("sender"),
        )
        return
    await state.update_data(edit_broadcast_id=item.id, edit_page=callback_data.page)
    await remember_menu(callback_query.message, state)
    await state.set_state(AdminSender.waiting_for_edit_schedule_datetime)
    await callback_query.message.edit_text(
        menu_text("Рассылка", "🕒 Новое время по Москве в формате <code>ДД.ММ.ГГГГ ЧЧ:ММ</code>."),
        reply_markup=build_admin_back_kb("sender"),
    )


@router.message(AdminSender.waiting_for_edit_schedule_datetime, IsAdminFilter())
async def handle_scheduled_broadcast_edit_time_input(
    message: Message,
    state: FSMContext,
    session: AsyncSession,
):
    respond = await menu_response(message, state)
    data = await state.get_data()
    broadcast_id = data.get("edit_broadcast_id")
    page = int(data.get("edit_page", 0))
    try:
        scheduled_for = parse_moscow_datetime_input(message.text or "")
    except ValueError as exc:
        await respond(menu_text("Рассылка", str(exc)), reply_markup=build_admin_back_kb("sender"))
        return
    if scheduled_for <= datetime.now(timezone.utc):
        await respond(
            menu_text("Рассылка", "⚠️ Время отправки должно быть в будущем."), reply_markup=build_admin_back_kb("sender")
        )
        return
    updated = await update_scheduled_broadcast(
        session,
        broadcast_id,
        scheduled_for=scheduled_for,
        status="scheduled",
        error_text=None,
    )
    await state.clear()
    if updated is None:
        await respond(
            menu_text("Рассылка", "❌ Эту рассылку уже нельзя изменить."),
            reply_markup=build_admin_back_kb("sender"),
        )
        return
    await respond(
        menu_text("Рассылка", _scheduled_broadcast_text(updated)),
        reply_markup=build_scheduled_broadcast_detail_kb(updated, page=page),
    )


@router.callback_query(ScheduledBroadcastCallback.filter(F.action == "edit_audience"), IsAdminFilter())
async def handle_scheduled_broadcast_edit_audience(
    callback_query: CallbackQuery,
    callback_data: ScheduledBroadcastCallback,
    session: AsyncSession,
    state: FSMContext,
):
    item = await get_scheduled_broadcast(session, callback_data.broadcast_id)
    if item is None:
        await callback_query.message.edit_text(
            menu_text("Рассылка", "❌ Запланированная рассылка не найдена."),
            reply_markup=build_admin_back_kb("sender"),
        )
        return
    await state.update_data(edit_broadcast_id=item.id, edit_page=callback_data.page, edit_action="audience")
    await callback_query.message.edit_text(
        menu_text("Рассылка", "👥 Выберите новую аудиторию для рассылки:"),
        reply_markup=build_sender_kb(include_scheduled=False),
    )


@router.callback_query(ScheduledBroadcastCallback.filter(F.action == "cancel"), IsAdminFilter())
async def handle_scheduled_broadcast_cancel(
    callback_query: CallbackQuery,
    callback_data: ScheduledBroadcastCallback,
    session: AsyncSession,
    state: FSMContext,
):
    await state.clear()
    item = await cancel_scheduled_broadcast(session, callback_data.broadcast_id)
    if item is None:
        await callback_query.message.edit_text(
            menu_text("Рассылка", "❌ Эту рассылку уже нельзя отменить."),
            reply_markup=build_admin_back_kb("sender"),
        )
        return
    await callback_query.message.edit_text(
        menu_text("Рассылка", _scheduled_broadcast_text(item)),
        reply_markup=build_scheduled_broadcast_detail_kb(item, page=callback_data.page),
    )


@router.callback_query(ScheduledBroadcastCallback.filter(F.action == "send_now"), IsAdminFilter())
async def handle_scheduled_broadcast_send_now(
    callback_query: CallbackQuery,
    callback_data: ScheduledBroadcastCallback,
    session: AsyncSession,
    state: FSMContext,
):
    await state.clear()
    item = await start_scheduled_broadcast(session, callback_data.broadcast_id)
    if item is None:
        await callback_query.message.edit_text(
            menu_text("Рассылка", "❌ Эту рассылку уже нельзя отправить сейчас."),
            reply_markup=build_admin_back_kb("sender"),
        )
        return
    await session.commit()
    run = start_broadcast_run(
        item.created_by_tg_id or callback_query.from_user.id,
        "scheduled",
        run_id=item.id,
        worker_token=getattr(item, "worker_token", None),
    )
    try:
        await callback_query.message.edit_text(
            menu_text("Рассылка", "⏳ Запускаю рассылку..."), reply_markup=build_broadcast_stop_kb(run.run_id)
        )
        await release_session_early(session)
        result = await execute_scheduled_broadcast(item, bot=callback_query.bot, run=run)
    except Exception as exc:
        failed_item = await mark_scheduled_broadcast_failed(
            session, callback_data.broadcast_id, str(exc), worker_token=run.worker_token
        )
        await session.commit()
        await callback_query.message.edit_text(
            menu_text("Рассылка", _scheduled_broadcast_text(failed_item)),
            reply_markup=build_scheduled_broadcast_detail_kb(failed_item, page=callback_data.page),
        )
        return
    finally:
        finish_broadcast_run(run.run_id)
    if result.get("stopped") or result.get("success"):
        finish = mark_scheduled_broadcast_cancelled if result.get("stopped") else mark_scheduled_broadcast_sent
        updated = await finish(session, callback_data.broadcast_id, result, worker_token=run.worker_token)
        await session.commit()
        if updated is None:
            await callback_query.answer("Рассылка не найдена.", show_alert=True)
            return
        await callback_query.message.edit_text(
            menu_text("Рассылка", _scheduled_broadcast_text(updated, result)),
            reply_markup=build_scheduled_broadcast_detail_kb(updated, page=callback_data.page),
        )
        return
    failed_item = await mark_scheduled_broadcast_failed(
        session,
        callback_data.broadcast_id,
        result.get("message", "Broadcast failed"),
        worker_token=run.worker_token,
    )
    await session.commit()
    await callback_query.message.edit_text(
        menu_text("Рассылка", _scheduled_broadcast_text(failed_item)),
        reply_markup=build_scheduled_broadcast_detail_kb(failed_item, page=callback_data.page),
    )


@router.callback_query(F.data == "cancel_broadcast", IsAdminFilter())
async def handle_broadcast_cancel(callback_query: CallbackQuery, state: FSMContext):
    await callback_query.message.edit_text(
        menu_text("Рассылка", "🚫 Рассылка отменена."),
        reply_markup=build_admin_back_kb("sender"),
    )
    await state.clear()
