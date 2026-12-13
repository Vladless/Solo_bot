from datetime import datetime, timezone
from urllib.parse import quote

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_servers, get_tariff_by_id, update_key_expiry
from database.access.resolution import UserId, chat_id_for_user
from database.keys import (
    delete_key,
    lock_owned_key_for_operation,
    mark_key_as_frozen,
    mark_key_as_unfrozen,
)
from database.models import Key
from logger import logger
from middlewares.session import operation_session
from services.operations import (
    delete_key_from_cluster,
    renew_key_in_cluster,
    toggle_client_on_cluster,
    update_subscription,
)
from services.operations.update import rotate_remnawave_subscription_link
from services.renewal_access import resolve_key_server_scope


DAY_MS = 86400 * 1000


def _subscription_href(client_id: str | None) -> str:
    """Возвращает ссылку на подписку в кабинете."""
    key = str(client_id or "").strip()
    return f"/dashboard?tab=keys&subKey={quote(key)}" if key else "/dashboard?tab=keys"


async def bulk_reissue(session: AsyncSession, keys: list[Key]) -> tuple[int, int, int]:
    targets = [(key.user_id, key.email) for key in keys]
    ok = fail = skipped = 0
    for user_id, email in targets:
        if not user_id:
            skipped += 1
            continue
        try:
            await update_subscription(user_id=user_id, email=email, session=session)
            ok += 1
        except Exception as e:
            fail += 1
            logger.error(f"[Bulk] reissue {email}: {type(e).__name__}: {e!r}")
    return ok, fail, skipped


async def _notify_reissue(
    bot, session: AsyncSession, user_id: int, email: str, new_link: str, client_id: str | None = None
) -> bool:
    """Уведомляет клиента о новой ссылке на подписку."""
    delivered = False
    chat_id = await chat_id_for_user(session, user_id)
    if chat_id is not None:
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=(
                    "🔄 <b>Ваша подписка была перевыпущена</b>\n\n"
                    f"🔗 <b>Новая ссылка подписки:</b>\n<code>{new_link}</code>\n\n"
                    "<i>Старая ссылка больше не работает.</i>"
                ),
            )
            delivered = True
        except Exception as e:
            logger.warning(f"[Bulk] reissue_link notify {user_id}: {type(e).__name__}: {e!r}")
    try:
        from database import async_session_maker
        from database.web_notifications import notify_web

        async with async_session_maker() as notify_session:
            notification = await notify_web(
                notify_session,
                user_ref=UserId(user_id),
                type="system",
                title="Подписка перевыпущена",
                message="Ссылка подписки обновлена, старая больше не работает.",
                data={"email": email, "link": new_link, "client_id": client_id, "href": _subscription_href(client_id)},
            )
            await notify_session.commit()
        delivered = delivered or notification is not None
    except Exception as e:
        logger.warning(f"[Bulk] reissue_link web-notify {user_id}: {type(e).__name__}: {e!r}")
    return delivered


async def bulk_reissue_link(session: AsyncSession, keys: list[Key], bot) -> tuple[int, int, int, int]:
    servers = await get_servers(session, include_enabled=True)
    targets = [(key.user_id, key.email, key.client_id, key.server_id) for key in keys]
    ok = fail = skipped = notified = 0
    for user_id, email, client_id, server_id in targets:
        try:
            scope = await resolve_key_server_scope(
                session, {"server_id": server_id}, servers_map=servers, case_insensitive_node=True
            )
            if not any(node.get("enabled") for node in scope.servers):
                fail += 1
                continue
            if client_id and any(node.get("panel_type", "3x-ui").lower() == "remnawave" for node in scope.servers):
                _, new_link = await rotate_remnawave_subscription_link(
                    session, user_id=user_id, client_id=client_id, email=email, server_id=server_id
                )
                ok += 1
                if await _notify_reissue(bot, session, user_id, email, new_link, client_id):
                    notified += 1
            else:
                if not user_id:
                    skipped += 1
                    continue
                await update_subscription(user_id=user_id, email=email, session=session)
                ok += 1
        except Exception as e:
            fail += 1
            logger.error(f"[Bulk] reissue_link {email}: {type(e).__name__}: {e!r}")
    return ok, fail, skipped, notified


async def _key_limits(session: AsyncSession, key: Key) -> tuple[int, int]:
    traffic = 0
    device = 0
    if key.tariff_id:
        tariff = await get_tariff_by_id(session, key.tariff_id)
        if tariff:
            traffic = int(tariff.get("traffic_limit") or 0)
            device = int(tariff.get("device_limit") or 0)
    if key.current_traffic_limit is not None:
        traffic = int(key.current_traffic_limit)
    if key.current_device_limit is not None:
        device = int(key.current_device_limit)
    return traffic, device


async def bulk_add_days(session: AsyncSession, keys: list[Key], days: int) -> tuple[int, int, int]:
    add_ms = days * DAY_MS
    ok = fail = skipped = 0
    for key in keys:
        if not key.client_id:
            skipped += 1
            continue
        try:
            async with operation_session(session) as operation:
                current = await lock_owned_key_for_operation(operation, key.user_id, key.client_id, key.email)
                if current is None or current.is_frozen:
                    fail += 1
                    continue
                renewed = await renew_key_in_cluster(
                    current.server_id,
                    email=current.email,
                    client_id=current.client_id,
                    new_expiry_time=current.expiry_time + add_ms,
                    total_gb=0,
                    session=operation,
                    reset_traffic=False,
                    expiry_only=True,
                )
                if not renewed:
                    fail += 1
                    continue
            ok += 1
        except Exception as e:
            fail += 1
            logger.error(f"[Bulk] add_days {key.email}: {type(e).__name__}: {e!r}")
    return ok, fail, skipped


async def bulk_add_gb(session: AsyncSession, keys: list[Key], gb: int) -> tuple[int, int, int]:
    ok = fail = skipped = 0
    for key in keys:
        if not key.client_id:
            skipped += 1
            continue
        try:
            traffic, device = await _key_limits(session, key)
            if traffic <= 0:
                skipped += 1
                continue
            new_total = traffic + int(gb)
            renewed = await renew_key_in_cluster(
                key.server_id,
                email=key.email,
                client_id=key.client_id,
                new_expiry_time=key.expiry_time,
                total_gb=new_total,
                session=session,
                hwid_device_limit=device,
                reset_traffic=False,
                plan=key.tariff_id,
            )
            if not renewed:
                fail += 1
                continue
            await session.execute(
                update(Key)
                .where(Key.user_id == key.user_id, Key.client_id == key.client_id)
                .values(current_traffic_limit=new_total)
            )
            ok += 1
        except Exception as e:
            fail += 1
            logger.error(f"[Bulk] add_gb {key.email}: {type(e).__name__}: {e!r}")
    return ok, fail, skipped


async def bulk_delete(session: AsyncSession, keys: list[Key]) -> tuple[int, int, int]:
    ok = fail = skipped = 0
    for key in keys:
        if not key.client_id:
            skipped += 1
            continue
        try:
            await delete_key_from_cluster(key.server_id, key.email, key.client_id, session=session)
            await delete_key(session, key.client_id, user_id=key.user_id)
            ok += 1
        except Exception as e:
            fail += 1
            logger.error(f"[Bulk] delete {key.email}: {type(e).__name__}: {e!r}")
    return ok, fail, skipped


async def bulk_freeze(session: AsyncSession, keys: list[Key]) -> tuple[int, int, int]:
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    ok = fail = skipped = 0
    for key in keys:
        if not key.client_id or key.is_frozen:
            skipped += 1
            continue
        try:
            result = await toggle_client_on_cluster(
                key.server_id, key.email, key.client_id, enable=False, session=session
            )
            if result.get("status") != "success":
                fail += 1
                continue
            time_left = max(0, key.expiry_time - now_ms)
            await mark_key_as_frozen(session, UserId(key.user_id), key.client_id, time_left)
            ok += 1
        except Exception as e:
            fail += 1
            logger.error(f"[Bulk] freeze {key.email}: {type(e).__name__}: {e!r}")
    return ok, fail, skipped


async def bulk_unfreeze(session: AsyncSession, keys: list[Key]) -> tuple[int, int, int]:
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    ok = fail = skipped = 0
    for key in keys:
        if not key.client_id or not key.is_frozen:
            skipped += 1
            continue
        try:
            result = await toggle_client_on_cluster(
                key.server_id, key.email, key.client_id, enable=True, session=session
            )
            if result.get("status") != "success":
                fail += 1
                continue
            traffic, device = await _key_limits(session, key)
            stored_left = max(0, key.expiry_time)
            new_expiry = stored_left if stored_left > now_ms else now_ms + stored_left
            renewed = await renew_key_in_cluster(
                key.server_id,
                email=key.email,
                client_id=key.client_id,
                new_expiry_time=new_expiry,
                total_gb=traffic,
                session=session,
                hwid_device_limit=device,
                reset_traffic=False,
                plan=key.tariff_id,
            )
            if not renewed:
                fail += 1
                continue
            await mark_key_as_unfrozen(session, UserId(key.user_id), key.client_id, new_expiry)
            ok += 1
        except Exception as e:
            fail += 1
            logger.error(f"[Bulk] unfreeze {key.email}: {type(e).__name__}: {e!r}")
    return ok, fail, skipped
