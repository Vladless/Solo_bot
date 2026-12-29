import asyncio
import hashlib

from datetime import datetime, timezone

import orjson
import pytz

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import InlineKeyboardMarkup

from core.executor import spawn
from core.settings.modes_config import resolve_protect_content
from database import async_session_maker
from database.broadcast_delivery import renew_lease, save_audience, saved_audience
from database.broadcasts import RegistrationPeriod
from database.models import ScheduledBroadcast
from database.scheduled_broadcasts import (
    SCHEDULED_BROADCAST_STATUS_CANCELLED,
    SCHEDULED_BROADCAST_STATUS_FAILED,
    SCHEDULED_BROADCAST_STATUS_RUNNING,
    SCHEDULED_BROADCAST_STATUS_SCHEDULED,
    SCHEDULED_BROADCAST_STATUS_SENT,
    claim_due_scheduled_broadcasts,
    create_scheduled_broadcast,
    get_scheduled_broadcast,
    mark_scheduled_broadcast_cancelled,
    mark_scheduled_broadcast_failed,
    mark_scheduled_broadcast_sent,
    start_scheduled_broadcast,
)
from handlers.admin.sender.sender_service import BroadcastService
from handlers.admin.sender.sender_utils import get_recipients, parse_message_buttons
from logger import logger
from services.broadcast_control import BroadcastRun, finish_broadcast_run, start_broadcast_run, wait_broadcast_delay
from settings.config import API_TOKEN
from utils.telegram_delivery import blocked_observation_times


MOSCOW_TZ = pytz.timezone("Europe/Moscow")


def clamp_broadcast_workers(value: int | None) -> int:
    return max(1, min(int(value or 5), 30))


def clamp_broadcast_rate(value: int | None) -> int:
    return max(1, min(int(value or 25), 60))


def ensure_utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return MOSCOW_TZ.localize(value).astimezone(timezone.utc)
    return value.astimezone(timezone.utc)


def parse_moscow_datetime_input(raw_value: str) -> datetime:
    value = (raw_value or "").strip()
    formats = ("%d.%m.%Y %H:%M", "%d.%m.%y %H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M")
    for fmt in formats:
        try:
            parsed = datetime.strptime(value, fmt)
            return ensure_utc_datetime(parsed)
        except ValueError:
            continue
    raise ValueError("Неверный формат даты. Используйте ДД.ММ.ГГГГ ЧЧ:ММ")


def format_moscow_datetime(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(MOSCOW_TZ).strftime("%d.%m.%Y %H:%M")


def prepare_broadcast_payload(
    *,
    send_to: str,
    text: str,
    photo: str | None = None,
    cluster_name: str | None = None,
    workers: int | None = None,
    messages_per_second: int | None = None,
    channel: str = "both",
) -> dict:
    text_raw = (text or "").strip()
    if not text_raw:
        raise ValueError("Broadcast text is required")
    from .sender_utils import channels_to_str, parse_channels

    channel = channels_to_str(parse_channels(channel))
    normalized_cluster_name = (cluster_name or "").strip() or None
    if send_to == "joined_since":
        RegistrationPeriod.parse(normalized_cluster_name)
    if send_to == "cluster" and not normalized_cluster_name:
        raise ValueError("Cluster name is required for cluster broadcast")
    if send_to == "source" and not normalized_cluster_name:
        raise ValueError("UTM source is required for source broadcast")
    clean_text, keyboard = parse_message_buttons(text_raw)
    max_len = 1024 if photo else 4096
    if len(clean_text) > max_len:
        raise ValueError(f"Message too long. Max {max_len} symbols")
    keyboard_json = keyboard.model_dump() if keyboard else None
    return {
        "send_to": send_to,
        "channel": channel,
        "text": clean_text,
        "photo": photo,
        "cluster_name": normalized_cluster_name,
        "workers": clamp_broadcast_workers(workers),
        "messages_per_second": clamp_broadcast_rate(messages_per_second),
        "keyboard_json": keyboard_json,
    }


def scheduled_broadcast_to_dict(broadcast: ScheduledBroadcast) -> dict:
    period = RegistrationPeriod.parse(broadcast.cluster_name) if broadcast.send_to == "joined_since" else None
    return {
        "id": broadcast.id,
        "created_by_tg_id": broadcast.created_by_tg_id,
        "status": broadcast.status,
        "send_to": broadcast.send_to,
        "channel": broadcast.channel,
        "cluster_name": broadcast.cluster_name if broadcast.send_to != "joined_since" else None,
        "joined_since": period.since.isoformat() if period else None,
        "joined_until": period.until.isoformat() if period and period.until else None,
        "text": broadcast.text,
        "photo": broadcast.photo,
        "keyboard_json": broadcast.keyboard_json,
        "scheduled_for": broadcast.scheduled_for.isoformat() if broadcast.scheduled_for else None,
        "scheduled_for_moscow": format_moscow_datetime(broadcast.scheduled_for),
        "workers": broadcast.workers,
        "messages_per_second": broadcast.messages_per_second,
        "stats": broadcast.stats_json,
        "error_text": broadcast.error_text,
        "started_at": broadcast.started_at.isoformat() if broadcast.started_at else None,
        "sent_at": broadcast.sent_at.isoformat() if broadcast.sent_at else None,
        "cancelled_at": broadcast.cancelled_at.isoformat() if broadcast.cancelled_at else None,
        "created_at": broadcast.created_at.isoformat() if broadcast.created_at else None,
        "updated_at": broadcast.updated_at.isoformat() if broadcast.updated_at else None,
        "is_editable": broadcast.status in {SCHEDULED_BROADCAST_STATUS_SCHEDULED, SCHEDULED_BROADCAST_STATUS_FAILED},
        "is_terminal": broadcast.status in {SCHEDULED_BROADCAST_STATUS_SENT, SCHEDULED_BROADCAST_STATUS_CANCELLED},
        "is_running": broadcast.status == SCHEDULED_BROADCAST_STATUS_RUNNING,
    }


async def persist_immediate(session, payload, owner, *, ids=None, status_message=None):
    """Фиксирует немедленный запуск до первого внешнего вызова."""
    values = {"cluster_name": None, "photo": None, "keyboard_json": None, **payload}
    values["workers"] = clamp_broadcast_workers(values.get("workers"))
    values["messages_per_second"] = clamp_broadcast_rate(values.get("messages_per_second"))
    values.pop("created_by_tg_id", None)
    audience = values.pop("approved_audience", None)
    job = await create_scheduled_broadcast(
        session, created_by_tg_id=owner, scheduled_for=datetime.now(timezone.utc), **values
    )
    if audience:
        job.stats_json = {"audience": audience}
    if status_message:
        job.status_chat = status_message.chat.id
        job.status_message = status_message.message_id
    if ids:
        await save_audience(session, job, ids)
    await session.flush()
    job = await start_scheduled_broadcast(session, job.id)
    await session.commit()
    return job


async def finish_job(session, job, result):
    """Фиксирует результат только от актуального исполнителя."""
    token = getattr(job, "worker_token", None)
    if result.get("stopped"):
        return await mark_scheduled_broadcast_cancelled(session, job.id, result, worker_token=token)
    if result.get("success"):
        return await mark_scheduled_broadcast_sent(session, job.id, result, worker_token=token)
    return await mark_scheduled_broadcast_failed(
        session, job.id, result.get("message", "Broadcast failed"), worker_token=token
    )


async def _load_audience(session, payload, run=None):
    """Продолжает сохранённую очередь или однократно определяет получателей."""
    if payload["send_to"] == "trial_restored":
        from database.broadcasts import restored_trial_recipients
        from services.trial_restore import trial_restored_text

        if not run or not run.worker_token:
            return [], 0
        text = await trial_restored_text(session)
        if not text:
            return [], 0
        payload["text"] = text
        ids = await restored_trial_recipients(session, await saved_audience(session, run.run_id))
        return ids, len(ids)
    if run and run.worker_token:
        ids = await saved_audience(session, run.run_id)
        if ids:
            return ids, len(ids)
    ids, total = await get_recipients(
        session, payload["send_to"], payload.get("cluster_name"), channel=payload.get("channel", "both"), canonical=True
    )
    expected = payload.get("approved_audience")
    if expected and hashlib.sha256(orjson.dumps(sorted(map(int, ids)))).hexdigest() != expected:
        return [], -1
    if ids and run and run.worker_token:
        if not await renew_lease(session, run):
            run.stop_event.set()
            return [], 0
        job = await get_scheduled_broadcast(session, run.run_id)
        await save_audience(session, job, ids)
    return ids, total


async def _execute_immediate(job, bot, *, background=False):
    """Выполняет сохранённую рассылку из API и записывает итог."""
    try:
        result = await execute_scheduled_broadcast(job, bot=bot)
        async with async_session_maker() as session:
            await finish_job(session, job, result)
            await session.commit()
        return {**result, "broadcast_id": job.id}
    except Exception as exc:
        async with async_session_maker() as session:
            await mark_scheduled_broadcast_failed(session, job.id, str(exc), worker_token=job.worker_token)
            await session.commit()
        if not background:
            raise
        logger.error("[Broadcast] Ошибка фоновой рассылки {}: {}", job.id, type(exc).__name__)


async def execute_broadcast_payload(
    payload: dict, bot: Bot | None = None, *, run: BroadcastRun | None = None, background: bool = False
) -> dict:
    if run is None:
        async with async_session_maker() as session:
            ids, total = await _load_audience(session, payload)
            if not ids:
                message = "Состав аудитории изменился" if total < 0 else "No recipients found"
                return {"success": False, "recipients": 0, "message": message, "stats": {"total_messages": 0}}
            job = await persist_immediate(session, payload, payload.get("created_by_tg_id"), ids=ids)
        if background:
            spawn(_execute_immediate(job, bot, background=True))
            return {"success": True, "broadcast_id": job.id, "recipients": total, "status": "running"}
        return await _execute_immediate(job, bot)
    own_bot = bot is None
    if own_bot:
        bot = Bot(
            token=API_TOKEN,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML, protect_content=resolve_protect_content()),
        )
    try:
        async with async_session_maker() as session:
            tg_ids, total_users = await _load_audience(session, payload, run)
            await session.commit()
        if total_users < 0:
            return {"success": False, "recipients": 0, "message": "Состав аудитории изменился", "stats": {}}
        if not tg_ids:
            return {
                "success": False,
                "message": "No recipients found",
                "recipients": 0,
                "stats": {"total_messages": 0},
            }
        keyboard = (
            InlineKeyboardMarkup.model_validate(payload["keyboard_json"]) if payload.get("keyboard_json") else None
        )
        messages = [
            {
                "user_id": int(tg_id),
                "text": payload["text"],
                "photo": payload.get("photo"),
                "keyboard": keyboard,
            }
            for tg_id in tg_ids
        ]
        broadcast_service = BroadcastService(
            bot=bot,
            session=None,
            messages_per_second=clamp_broadcast_rate(payload.get("messages_per_second")),
            run=run,
        )
        stats = await broadcast_service.broadcast(
            messages,
            workers=clamp_broadcast_workers(payload.get("workers")),
            channel=payload.get("channel", "both"),
        )
        blocked_pairs = stats.get("blocked_user_pairs") or []
        paired_chats = {tg for _, tg in blocked_pairs}
        blocked_ids = [tg for tg in stats.get("blocked_user_ids", []) if tg not in paired_chats]
        reachable_at = blocked_observation_times(stats, "reachable_at")
        if blocked_ids or blocked_pairs or reachable_at:
            from database.bans import save_blocked_recipients

            async with async_session_maker() as session:
                try:
                    await save_blocked_recipients(
                        session,
                        blocked_ids,
                        blocked_pairs,
                        observed_at=blocked_observation_times(stats),
                        reachable_at=reachable_at,
                    )
                    await session.commit()
                except Exception as e:
                    logger.warning("[Broadcast] Ошибка сохранения blocked_ids: {}", e)
        return {
            "success": not stats.get("stopped", False),
            "stopped": stats.get("stopped", False),
            "message": "Broadcast stopped" if stats.get("stopped") else "Broadcast completed",
            "recipients": total_users,
            "stats": stats,
        }
    finally:
        if own_bot and bot is not None and bot.session is not None:
            await bot.session.close()


async def _watch_scheduled_cancellation(broadcast_id: str, run: BroadcastRun) -> None:
    """Передаёт отмену из базы рабочему процессу рассылки."""
    next_renewal = 0
    while not run.stop_event.is_set():
        try:
            async with async_session_maker() as session:
                now = asyncio.get_running_loop().time()
                if run.worker_token and now >= next_renewal:
                    active = await renew_lease(session, run)
                    await session.commit()
                    next_renewal = now + 10
                else:
                    item = await get_scheduled_broadcast(session, broadcast_id)
                    active = (
                        item is not None
                        and item.status == SCHEDULED_BROADCAST_STATUS_RUNNING
                        and (not run.worker_token or item.worker_token == run.worker_token)
                    )
                if not active:
                    run.stop_event.set()
                    return
        except Exception as exc:
            logger.warning("[ScheduledBroadcasts] Не удалось проверить отмену {}: {}", broadcast_id, exc)
        await wait_broadcast_delay(run, 0.25)


async def execute_scheduled_broadcast(
    broadcast: ScheduledBroadcast, bot: Bot | None = None, *, run: BroadcastRun | None = None
) -> dict:
    payload = {
        "send_to": broadcast.send_to,
        "channel": broadcast.channel,
        "text": broadcast.text,
        "photo": broadcast.photo,
        "cluster_name": broadcast.cluster_name,
        "workers": broadcast.workers,
        "messages_per_second": broadcast.messages_per_second,
        "keyboard_json": broadcast.keyboard_json,
    }
    guard = getattr(broadcast, "stats_json", None) or {}
    if guard.get("audience"):
        payload["approved_audience"] = guard["audience"]
    own_run = run is None
    if run is None:
        run = start_broadcast_run(
            broadcast.created_by_tg_id or 0,
            "scheduled",
            run_id=broadcast.id,
            worker_token=getattr(broadcast, "worker_token", None),
        )
    monitor = None
    try:
        async with async_session_maker() as session:
            current = await get_scheduled_broadcast(session, broadcast.id)
            if current is None or current.status != SCHEDULED_BROADCAST_STATUS_RUNNING:
                run.stop_event.set()
        monitor = asyncio.create_task(_watch_scheduled_cancellation(broadcast.id, run))
        result = await execute_broadcast_payload(payload, bot=bot, run=run)
        if run.stop_event.is_set():
            result["stopped"] = True
            result["success"] = False
            result["message"] = "Broadcast stopped"
            result.setdefault("stats", {})["stopped"] = True
        return result
    finally:
        if monitor is not None:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
        if own_run:
            finish_broadcast_run(run.run_id)


async def record_schedule_result(session, broadcast, result):
    """Связывает результат фоновой отправки с ранее согласованной заявкой."""
    guard = getattr(broadcast, "stats_json", None) or {}
    approval_id = guard.get("approval_id")
    if not approval_id:
        return
    from audit import record_audit_event

    stats = result.get("stats") or {}
    failed = stats.get("failed_count", 0)
    state = "success" if result.get("success") and not failed else ("partial" if stats.get("success_count") else "fail")
    await record_audit_event(
        session,
        event_type="mcp.delivery",
        channel="mcp",
        actor_tg_id=broadcast.created_by_tg_id,
        path_or_handler="scheduled_broadcast",
        entity_id=approval_id,
        result=state,
        metadata={
            "approval_id": approval_id,
            "broadcast_id": broadcast.id,
            "failed_count": failed,
            "delivered": stats.get("success_count", 0),
        },
    )


async def _finish_progress_message(bot, job, result):
    """Обновляет исходное сообщение после автоматического продолжения."""
    if not getattr(job, "status_chat", None) or not job.status_message:
        return
    from .sender_handler import _broadcast_result_text, menu_text

    try:
        await bot.edit_message_text(
            chat_id=job.status_chat,
            message_id=job.status_message,
            text=menu_text("Рассылка", _broadcast_result_text(result.get("recipients", 0), result.get("stats") or {})),
            reply_markup=None,
        )
    except Exception as exc:
        logger.warning("[Broadcast] Не удалось обновить итог {}: {}", job.id, type(exc).__name__)


async def process_due_scheduled_broadcasts_once(bot: Bot, limit: int = 3) -> int:
    processed = 0
    for _ in range(max(1, min(limit, 50))):
        async with async_session_maker() as session:
            broadcasts = await claim_due_scheduled_broadcasts(session, limit=1)
            await session.commit()
        if not broadcasts:
            break
        broadcast = broadcasts[0]
        processed += 1
        try:
            result = await execute_scheduled_broadcast(broadcast, bot=bot)
            async with async_session_maker() as session:
                final = await finish_job(session, broadcast, result)
                if getattr(final, "worker_token", None) != getattr(broadcast, "worker_token", None):
                    continue
                await record_schedule_result(session, broadcast, result)
                await session.commit()
            await _finish_progress_message(bot, broadcast, result)
        except Exception as exc:
            async with async_session_maker() as session:
                await mark_scheduled_broadcast_failed(
                    session, broadcast.id, str(exc), worker_token=getattr(broadcast, "worker_token", None)
                )
                await record_schedule_result(session, broadcast, {})
                await session.commit()
    return processed


async def scheduled_broadcasts_loop(
    bot: Bot,
    *,
    interval_seconds: int = 15,
    limit: int = 3,
) -> None:
    while True:
        try:
            await process_due_scheduled_broadcasts_once(bot, limit=limit)
        except Exception as exc:
            logger.error("[ScheduledBroadcasts] Loop error: {}", exc)
        await asyncio.sleep(interval_seconds)
