import asyncio
import time

from collections import Counter
from html import escape

from sqlalchemy import or_, select

from core.settings.remnawave_config import REMNAWAVE_CONFIG
from database import get_servers, get_tariff_by_id
from database.access.resolution import UserId, public_tg_id
from database.models import Key, User
from database.web_notifications import notify_web
from logger import logger
from panels.remnawave_runtime import invalidate_key_devices_cache, with_remnawave_api
from services.hwid_limits import HwidCheck, check_hwid_limit, saved_device_limit
from services.renewal_access import key_panel_placement
from services.subscription_links import key_panel_subscription_url
from settings import texts
from settings.config import ADMIN_ID


def _active():
    """Выбирает действующие ключи со сроком в секундах, миллисекундах или микросекундах."""
    now = time.time()
    return (
        Key.is_frozen.is_not(True),
        or_(
            (Key.expiry_time < 10**10) & (Key.expiry_time > int(now)),
            (Key.expiry_time <= 10**13) & (Key.expiry_time > int(now * 1000)),
            Key.expiry_time > int(now * 1_000_000),
        ),
    )


async def _check_key(session, email, mode, servers, tariffs):
    """Перечитывает подписку и удерживает её при автоматическом сбросе."""
    query = select(Key).where(Key.email == email, *_active())
    if mode != "report":
        query = query.with_for_update(skip_locked=True)
    key = await session.scalar(query)
    if not key:
        return HwidCheck("busy"), None, None
    _, panel, url = await key_panel_placement(session, key, servers_map=servers, tariffs=tariffs, require_enabled=True)
    if panel and panel != "remnawave":
        return HwidCheck("other"), None, None
    if key.tariff_id and key.tariff_id not in tariffs and key.current_device_limit is None:
        tariffs[key.tariff_id] = await get_tariff_by_id(session, key.tariff_id)
    limit = saved_device_limit(key, tariffs.get(key.tariff_id))
    if limit == 0:
        return HwidCheck("unlimited"), limit, None
    if not url or limit is None:
        logger.warning("[HWID] Не удалось определить панель или лимит для {}", key.client_id)
        return HwidCheck("unknown"), limit, None
    client_id = key.client_id

    async def inspect(api):
        return await check_hwid_limit(api, url, client_id, email, limit, audit_mode=mode)

    result = await with_remnawave_api(
        session,
        key.server_id,
        inspect,
        api_url=url,
        client_id=client_id,
        username=email,
        subscription_url=key_panel_subscription_url(key),
    )
    if result is None:
        return HwidCheck("failed"), limit, None
    recipient = None
    if result.status == "reset":
        await invalidate_key_devices_cache(key, url)
        if mode == "notify":
            chat = public_tg_id(await session.scalar(select(User.tg_id).where(User.id == key.user_id)))
            recipient = (UserId(key.user_id), chat)
    return result, limit, recipient


async def _send(bot, chat, message):
    """Изолирует ошибки уведомлений от результата проверки."""
    try:
        await bot.send_message(chat, message)
    except Exception as exc:
        logger.warning("[HWID] Уведомление не доставлено ({})", type(exc).__name__)


async def _notify_client(bot, sessionmaker, recipient, email, count, limit):
    """Отправляет причину сброса в Telegram либо веб-кабинет."""
    user_ref, chat = recipient
    template = getattr(
        texts,
        "HWID_LIMIT_RESET",
        "Подписка {key} · обнаружено устройств {count}, разрешено {limit}. Привязки сброшены. Обновите подписку на нужных устройствах.",
    )
    try:
        message = template.format(key=escape(email), count=count, limit=limit)
        if chat:
            await _send(bot, chat, message)
        else:
            async with sessionmaker() as session:
                notification = await notify_web(
                    session,
                    user_ref=user_ref,
                    title=getattr(texts, "HWID_LIMIT_RESET_TITLE", "Превышен лимит устройств"),
                    message=message,
                )
                if notification is None:
                    logger.warning("[HWID] Не удалось создать уведомление в кабинете")
                await session.commit()
    except Exception as exc:
        logger.warning("[HWID] Уведомление не доставлено ({})", type(exc).__name__)


async def audit_hwid(bot, sessionmaker, mode: str) -> Counter:
    """Обходит активные ключи небольшими порциями и отправляет сводку."""
    stats = Counter()
    if mode not in {"report", "reset", "notify"}:
        return stats
    async with sessionmaker() as session:
        servers = await get_servers(session, include_enabled=True)
    tariffs = {}
    cursor = ""
    details = []
    while True:
        async with sessionmaker() as session:
            emails = list(
                await session.scalars(
                    select(Key.email).where(Key.email > cursor, *_active()).order_by(Key.email).limit(100)
                )
            )
        if not emails:
            break
        for email in emails:
            if REMNAWAVE_CONFIG.get("HWID_AUDIT_MODE") != mode:
                return stats
            try:
                async with sessionmaker() as session:
                    result, limit, recipient = await _check_key(session, email, mode, servers, tariffs)
                stats[result.status] += 1
                if result.count is not None and limit is not None and result.count > limit:
                    details.append(f"{escape(email)} · {result.count}/{limit}")
                if recipient:
                    await _notify_client(bot, sessionmaker, recipient, email, result.count, limit)
            except Exception as exc:
                stats["failed"] += 1
                logger.warning("[HWID] Проверка подписки не завершена ({})", type(exc).__name__)
            await asyncio.sleep(0.25)
        cursor = emails[-1]
    errors = sum(stats[key] for key in ("unknown", "unconfirmed", "failed", "busy"))
    summary = (
        f"Проверка устройств · {stats['ok'] + len(details)} проверено\n"
        f"Превышений · {len(details)}\nСбросов · {stats['reset']}\nТребуют повторной проверки · {errors}"
    )
    messages = [summary]
    for line in details:
        if len(messages[-1]) + len(line) > 3700:
            messages.append("Превышения HWID")
        messages[-1] += "\n" + line
    admins = ADMIN_ID if isinstance(ADMIN_ID, list | tuple | set) else (ADMIN_ID,)
    for admin in admins:
        for message in messages:
            await _send(bot, admin, message)
    return stats


async def hwid_audit_loop(bot, sessionmaker) -> None:
    """Запускает проверку с выбранным интервалом и учитывает смену режима."""
    last_run = 0
    previous_mode = None
    while True:
        try:
            mode = REMNAWAVE_CONFIG.get("HWID_AUDIT_MODE", "off")
            hours = max(1, int(REMNAWAVE_CONFIG.get("HWID_AUDIT_HOURS", 24)))
            if mode != "off" and (mode != previous_mode or time.monotonic() - last_run >= hours * 3600):
                await audit_hwid(bot, sessionmaker, mode)
                last_run = time.monotonic()
            previous_mode = mode
        except Exception as exc:
            logger.warning("[HWID] Фоновая проверка не выполнена ({})", type(exc).__name__)
        await asyncio.sleep(60)
