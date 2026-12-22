import inspect
import re

from datetime import UTC, datetime
from html import unescape
from types import SimpleNamespace

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from core.redis_cache import cache_delete, cache_delete_pattern, cache_get, cache_key, cache_set
from database.access.resolution import UserId, public_tg_id, resolve_user_optional
from database.models import User, WebNotification, WebPushSubscription
from logger import logger
from services.resource_events import defer_resource_change
from utils.custom_emojis import strip_emoji_markers


_NOTIF_LIST_TTL_SEC = 30
_NOTIF_UNREAD_TTL_SEC = 60
_TELEGRAM_TAG = re.compile(
    r"""</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|blockquote|a|span|tg-spoiler|tg-emoji|tg-time|br)"""
    r"""(?:\s(?:[^<>"']|"[^"]*"|'[^']*')*)?/?>""",
    re.IGNORECASE,
)


def notification_text(text: str, *, stored: bool = False) -> str:
    """Готовит текст для сайта и push, включая старые записи с метками."""
    if stored and not _TELEGRAM_TAG.search(text) and strip_emoji_markers(text) == text:
        return text
    plain = _TELEGRAM_TAG.sub(lambda tag: "\n" if tag[0].lower().startswith("<br") else "", text)
    plain = re.sub(r"&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[a-zA-Z]+);", lambda entity: unescape(entity[0]), plain)
    return strip_emoji_markers(plain).strip()


async def _invalidate_notif_cache(session: AsyncSession, identity_id: str | None, changed: bool) -> None:
    if not identity_id:
        return
    if changed:
        defer_resource_change(session, "core.notifications", identity_id=identity_id)
    await cache_delete(cache_key("notif_unread", identity_id))
    await cache_delete_pattern(cache_key("notif_list", identity_id, "*"))


async def upsert_push_subscription(
    session: AsyncSession,
    *,
    user_id: int,
    identity_id: str | None,
    endpoint: str,
    keys_json: dict,
) -> WebPushSubscription:
    """Сохраняет push-подписку по уникальному endpoint."""
    from services.web.push import validate_push_endpoint

    endpoint = validate_push_endpoint(endpoint)
    stmt = (
        pg_insert(WebPushSubscription)
        .values(
            user_id=user_id,
            identity_id=identity_id,
            endpoint=endpoint,
            keys_json=keys_json,
            created_at=datetime.now(UTC),
        )
        .on_conflict_do_update(
            index_elements=["endpoint"],
            set_={
                "user_id": user_id,
                "identity_id": identity_id,
                "keys_json": keys_json,
                "created_at": datetime.now(UTC),
            },
        )
        .returning(WebPushSubscription)
    )
    result = await session.execute(stmt)
    return result.scalar_one()


async def get_push_subscriptions_by_identity(
    session: AsyncSession,
    identity_id: str,
    *,
    user_id: int | None = None,
) -> list[WebPushSubscription]:
    if user_id is not None:
        owner = await session.scalar(select(User.id).where(User.id == int(user_id), User.identity_id == identity_id))
        if owner is not None:
            await session.execute(
                update(WebPushSubscription)
                .where(WebPushSubscription.identity_id == identity_id, WebPushSubscription.user_id != owner)
                .values(user_id=owner)
            )
    result = await session.execute(select(WebPushSubscription).where(WebPushSubscription.identity_id == identity_id))
    return list(result.scalars().all())


async def delete_push_subscription_by_endpoint(
    session: AsyncSession,
    endpoint: str,
) -> None:
    await session.execute(delete(WebPushSubscription).where(WebPushSubscription.endpoint == endpoint))


async def get_notifications_for_identity(
    session: AsyncSession,
    identity_id: str,
    limit: int = 20,
    offset: int = 0,
) -> list[WebNotification]:
    ckey = cache_key("notif_list", identity_id, limit, offset)
    cached = await cache_get(ckey)
    if isinstance(cached, list):
        return [
            SimpleNamespace(**{
                **d,
                "created_at": datetime.fromisoformat(d["created_at"]) if d.get("created_at") else None,
            })
            for d in cached
        ]
    result = await session.execute(
        select(WebNotification)
        .where(WebNotification.identity_id == identity_id)
        .order_by(WebNotification.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = list(result.scalars().all())
    serialized = [
        {
            "id": n.id,
            "type": n.type,
            "title": n.title,
            "message": n.message,
            "read": bool(n.read),
            "created_at": n.created_at.isoformat() if n.created_at else None,
            "data": n.data,
        }
        for n in rows
    ]
    await cache_set(ckey, serialized, _NOTIF_LIST_TTL_SEC)
    return rows


async def count_unread_for_identity(
    session: AsyncSession,
    identity_id: str,
) -> int:
    ckey = cache_key("notif_unread", identity_id)
    cached = await cache_get(ckey)
    if cached is not None:
        try:
            return int(cached)
        except (TypeError, ValueError):
            pass
    result = await session.execute(
        select(func.count())
        .select_from(WebNotification)
        .where(
            WebNotification.identity_id == identity_id,
            WebNotification.read.is_(False),
        )
    )
    count = result.scalar() or 0
    await cache_set(ckey, count, _NOTIF_UNREAD_TTL_SEC)
    return count


async def mark_all_read_for_identity(
    session: AsyncSession,
    identity_id: str,
) -> int:
    result = await session.execute(
        update(WebNotification)
        .where(
            WebNotification.identity_id == identity_id,
            WebNotification.read.is_(False),
        )
        .values(read=True)
    )
    await _invalidate_notif_cache(session, identity_id, bool(result.rowcount))
    return result.rowcount


async def mark_one_read_for_identity(
    session: AsyncSession,
    identity_id: str,
    notification_id: str,
) -> bool:
    """Отмечает уведомление владельца прочитанным."""
    result = await session.execute(
        update(WebNotification)
        .where(
            WebNotification.identity_id == identity_id,
            WebNotification.id == notification_id,
        )
        .values(read=True)
    )
    await _invalidate_notif_cache(session, identity_id, bool(result.rowcount))
    return (result.rowcount or 0) > 0


async def delete_one_for_identity(
    session: AsyncSession,
    identity_id: str,
    notification_id: str,
) -> bool:
    """Удаляет уведомление указанной идентичности."""
    from sqlalchemy import delete as sql_delete

    result = await session.execute(
        sql_delete(WebNotification).where(
            WebNotification.identity_id == identity_id,
            WebNotification.id == notification_id,
        )
    )
    await _invalidate_notif_cache(session, identity_id, bool(result.rowcount))
    return (result.rowcount or 0) > 0


async def delete_all_for_identity(
    session: AsyncSession,
    identity_id: str,
) -> int:
    from sqlalchemy import delete as sql_delete

    result = await session.execute(sql_delete(WebNotification).where(WebNotification.identity_id == identity_id))
    await _invalidate_notif_cache(session, identity_id, bool(result.rowcount))
    return result.rowcount or 0


async def create_notification(
    session: AsyncSession,
    *,
    user_id: int,
    identity_id: str | None,
    type: str = "system",
    title: str,
    message: str = "",
    data: dict | None = None,
) -> WebNotification:
    notif = WebNotification(
        user_id=user_id,
        identity_id=identity_id,
        type=type,
        title=notification_text(title or "", stored=True) or type,
        message=notification_text(message or "", stored=True),
        data=data,
    )
    add_result = session.add(notif)
    if inspect.isawaitable(add_result):
        await add_result
    await session.flush()
    await _invalidate_notif_cache(session, identity_id, True)
    return notif


class _SafeFormatDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def _render_template(template: str, **kwargs: object) -> str:
    """Подставляет известные переменные в шаблон."""
    template = strip_emoji_markers(template)
    try:
        return template.format_map(_SafeFormatDict({k: str(v) for k, v in kwargs.items() if v is not None}))
    except Exception:
        return template


def _get_web_config_str(key: str, default: str) -> str:
    try:
        from core.settings.web_config import WEB_CONFIG

        val = WEB_CONFIG.get(key)
        return str(val).strip() if val else default
    except Exception:
        return default


def _push_url(data: dict | None) -> str:
    """Возвращает адрес перехода для push-уведомления."""
    href = str((data or {}).get("href") or "").strip()
    if href.startswith("/") and not href.startswith("//"):
        return href
    return "/dashboard/notifications"


async def notify_inviter_joined(session: AsyncSession, inviter: User, invitee: User, registration: str) -> None:
    """Уведомляет пригласившего с учётом программы, в которой сохранена связь."""
    if registration == "partner":
        await notify_web(
            session,
            user_ref=UserId(inviter.id),
            type="partner_joined",
            title="У вас новый приглашённый",
            message="Пользователь присоединился по вашей ссылке и появился в списке приглашённых партнёрской программы.",
            data={"joined_user_id": invitee.id, "joined_tg_id": public_tg_id(invitee.tg_id)},
        )
    elif registration == "referral":
        await notify_web(
            session,
            user_ref=UserId(inviter.id),
            type="referral_joined",
            title="Ваш реферал присоединился",
            message="Пользователь присоединился по вашей реферальной ссылке.",
            data={"referred_user_id": invitee.id, "referred_tg_id": public_tg_id(invitee.tg_id)},
        )


async def notify_web(
    session: AsyncSession,
    *,
    user_ref: int,
    type: str = "system",
    title: str | None = None,
    message: str | None = None,
    data: dict | None = None,
    template_vars: dict | None = None,
) -> WebNotification | None:
    """Создаёт уведомление сайта для выбранного клиента."""
    try:
        user = await resolve_user_optional(session, user_ref)
        if user is None or user.identity_id is None:
            return None
        identity_id = user.identity_id
        notif_user_id = int(user.id)

        vars_ = template_vars or {}

        type_key_map = {
            "payment": ("WEB_NOTIFY_PAYMENT_TITLE", "WEB_NOTIFY_PAYMENT_MESSAGE"),
            "key_created": ("WEB_NOTIFY_KEY_CREATED_TITLE", "WEB_NOTIFY_KEY_CREATED_MESSAGE"),
            "key_expiry": ("WEB_NOTIFY_KEY_EXPIRY_TITLE", "WEB_NOTIFY_KEY_EXPIRY_MESSAGE"),
            "key_expired": ("WEB_NOTIFY_KEY_EXPIRED_TITLE", "WEB_NOTIFY_KEY_EXPIRED_MESSAGE"),
            "key_renewed": ("WEB_NOTIFY_KEY_RENEWED_TITLE", "WEB_NOTIFY_KEY_RENEWED_MESSAGE"),
            "gift_received": ("WEB_NOTIFY_GIFT_TITLE", "WEB_NOTIFY_GIFT_MESSAGE"),
        }
        title_key, msg_key = type_key_map.get(type, (None, None))

        resolved_title = title
        if resolved_title is None and title_key:
            resolved_title = _render_template(_get_web_config_str(title_key, ""), **vars_)
        resolved_title = notification_text(resolved_title or "") or type

        resolved_message = message
        if resolved_message is None and msg_key:
            resolved_message = _render_template(_get_web_config_str(msg_key, ""), **vars_)
        resolved_message = notification_text(resolved_message or "")

        notif = await create_notification(
            session,
            user_id=notif_user_id,
            identity_id=identity_id,
            type=type,
            title=resolved_title,
            message=resolved_message,
            data=data,
        )

        try:
            from services.web.push import push_enabled, send_push_to_many

            if push_enabled():
                subs = await get_push_subscriptions_by_identity(session, identity_id, user_id=notif_user_id)
                if subs:
                    sub_infos = [{"endpoint": s.endpoint, "keys": s.keys_json} for s in subs]
                    sent, dead = await send_push_to_many(
                        sub_infos,
                        title=resolved_title,
                        body=resolved_message,
                        url=_push_url(data),
                    )
                    for endpoint in dead:
                        await delete_push_subscription_by_endpoint(session, endpoint)
                    logger.debug(
                        "[notify_web] push sent to {}/{} subscriptions, removed {} dead",
                        sent,
                        len(sub_infos),
                        len(dead),
                    )
        except Exception as push_err:
            logger.warning("[notify_web] push delivery failed: {}", push_err)

        return notif
    except Exception:
        return None
