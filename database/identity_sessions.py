from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from core.client_origin import client_origin
from core.redis_cache import cache_delete, cache_key
from database.admins import is_configured_web_admin
from database.models import Identity, IdentitySession, ManualBan, User
from database.timestamps import utc_now_naive
from settings.config import ADMIN_ID, API_TOKEN_TTL_DAYS


_LAST_SEEN_TOUCH_SECONDS = 60


async def _drop_auth_cache(*token_hashes: str | None) -> None:
    for th in token_hashes:
        if th:
            await cache_delete(cache_key("auth_actor", th))


def _device_label_from_user_agent(user_agent: str | None) -> str:
    if not user_agent:
        return "Unknown device"
    ua = user_agent.lower()
    browser = "Browser"
    for needle, label in (
        ("edg/", "Edge"),
        ("opr/", "Opera"),
        ("yabrowser", "Yandex"),
        ("firefox", "Firefox"),
        ("chrome", "Chrome"),
        ("safari", "Safari"),
    ):
        if needle in ua:
            browser = label
            break
    platform = "Desktop"
    if "iphone" in ua or "ipad" in ua or "ios" in ua:
        platform = "iOS"
    elif "android" in ua:
        platform = "Android"
    elif "macintosh" in ua or "mac os" in ua:
        platform = "macOS"
    elif "windows" in ua:
        platform = "Windows"
    elif "linux" in ua:
        platform = "Linux"
    return f"{browser} · {platform}"[:128]


class SessionUnavailableError(Exception):
    """Веб-сессия недоступна для этого клиента."""


def _shadow_ban(identity_id, tg_id):
    """Проверяет бан владельца, включая ещё не привязанный Telegram-профиль."""
    owner = User.identity_id == identity_id
    if tg_id is not None:
        owner = or_(owner, and_(User.identity_id.is_(None), User.tg_id == tg_id, User.tg_id > 0))
    return (
        select(ManualBan.user_id)
        .join(User, User.id == ManualBan.user_id)
        .where(owner, ManualBan.reason == "shadow", or_(ManualBan.until.is_(None), ManualBan.until > datetime.now(UTC)))
        .exists()
    )


def _protected_admin(identity: Identity) -> bool:
    """Сохраняет доступ назначенным в конфигурации администраторам."""
    admins = ADMIN_ID if isinstance(ADMIN_ID, list | tuple | set) else (ADMIN_ID,)
    return (identity.tg_id is not None and identity.tg_id in admins) or is_configured_web_admin(identity)


async def create_identity_session(
    session: AsyncSession,
    *,
    identity: Identity,
    token_hash: str,
    user_agent: str | None = None,
    ip: str | None = None,
    device_label: str | None = None,
) -> IdentitySession:
    """Создаёт/переиспользует сессию: один и тот же device (identity + user_agent) не плодит дубли."""
    if not _protected_admin(identity) and await session.scalar(select(_shadow_ban(identity.id, identity.tg_id))):
        raise SessionUnavailableError
    origin = client_origin()
    now = utc_now_naive()
    expires_at = now + timedelta(days=API_TOKEN_TTL_DAYS) if API_TOKEN_TTL_DAYS else None
    label = device_label or _device_label_from_user_agent(user_agent)

    if user_agent:
        stale_hashes = list(
            (
                await session.execute(
                    select(IdentitySession.token_hash).where(
                        IdentitySession.identity_id == identity.id,
                        IdentitySession.user_agent == user_agent,
                    )
                )
            ).scalars()
        )
        existing = await session.scalar(
            select(IdentitySession)
            .where(
                IdentitySession.identity_id == identity.id,
                IdentitySession.user_agent == user_agent,
            )
            .order_by(IdentitySession.last_seen_at.desc())
            .limit(1)
        )
        if existing is not None:
            await session.execute(
                delete(IdentitySession).where(
                    IdentitySession.identity_id == identity.id,
                    IdentitySession.user_agent == user_agent,
                    IdentitySession.id != existing.id,
                )
            )
            existing.token_hash = token_hash
            existing.device_label = label
            existing.origin = origin
            existing.ip = ip
            existing.last_seen_at = now
            existing.expires_at = expires_at
            await session.flush()
            await _drop_auth_cache(*stale_hashes)
            return existing

    obj = IdentitySession(
        identity_id=identity.id,
        token_hash=token_hash,
        device_label=label,
        origin=origin,
        user_agent=user_agent,
        ip=ip,
        created_at=now,
        last_seen_at=now,
        expires_at=expires_at,
    )
    session.add(obj)
    await session.flush()
    return obj


async def get_session_by_token_hash(
    session: AsyncSession, token_hash: str, *, owner_id: int | None = None
) -> IdentitySession | None:
    """Сверяет токен, теневой бан и при необходимости владельца потока."""
    query = (
        select(IdentitySession, Identity, _shadow_ban(Identity.id, Identity.tg_id))
        .join(Identity, Identity.id == IdentitySession.identity_id)
        .where(IdentitySession.token_hash == token_hash)
    )
    if owner_id is not None:
        query = query.where(select(User.id).where(User.id == owner_id, User.identity_id == Identity.id).exists())
    row = (await session.execute(query)).one_or_none()
    if row is None:
        return None
    auth_session, identity, shadow = row
    if shadow and not _protected_admin(identity):
        return None
    return auth_session


async def list_sessions_for_identity(session: AsyncSession, identity_id: str) -> list[IdentitySession]:
    now = utc_now_naive()
    result = await session.execute(
        select(IdentitySession)
        .where(IdentitySession.identity_id == identity_id)
        .where((IdentitySession.expires_at.is_(None)) | (IdentitySession.expires_at > now))
        .order_by(IdentitySession.last_seen_at.desc())
    )
    return list(result.scalars().all())


async def delete_session_by_id(session: AsyncSession, *, session_id: str, identity_id: str) -> bool:
    """Удаляет сессию по id при условии, что она принадлежит identity_id."""
    th = await session.scalar(
        select(IdentitySession.token_hash)
        .where(IdentitySession.id == session_id)
        .where(IdentitySession.identity_id == identity_id)
    )
    result = await session.execute(
        delete(IdentitySession)
        .where(IdentitySession.id == session_id)
        .where(IdentitySession.identity_id == identity_id)
    )
    await _drop_auth_cache(th)
    return (result.rowcount or 0) > 0


async def delete_session_by_token_hash(session: AsyncSession, token_hash: str) -> bool:
    result = await session.execute(delete(IdentitySession).where(IdentitySession.token_hash == token_hash))
    await _drop_auth_cache(token_hash)
    return (result.rowcount or 0) > 0


async def delete_other_sessions(session: AsyncSession, *, identity_id: str, keep_token_hash: str) -> int:
    """Удаляет все сессии identity кроме той, которая соответствует keep_token_hash."""
    stale_hashes = list(
        (
            await session.execute(
                select(IdentitySession.token_hash)
                .where(IdentitySession.identity_id == identity_id)
                .where(IdentitySession.token_hash != keep_token_hash)
            )
        ).scalars()
    )
    result = await session.execute(
        delete(IdentitySession)
        .where(IdentitySession.identity_id == identity_id)
        .where(IdentitySession.token_hash != keep_token_hash)
    )
    await _drop_auth_cache(*stale_hashes)
    return int(result.rowcount or 0)


async def touch_session_last_seen(session: AsyncSession, sess: IdentitySession) -> None:
    """Обновляет время активности без ожидания занятой сессии."""
    now = utc_now_naive()
    cutoff = now - timedelta(seconds=_LAST_SEEN_TOUCH_SECONDS)
    if sess.last_seen_at > cutoff:
        return
    available = (
        select(IdentitySession.id)
        .where(
            IdentitySession.id == sess.id,
            IdentitySession.token_hash == sess.token_hash,
            IdentitySession.last_seen_at <= cutoff,
        )
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    updated = await session.scalar(
        update(IdentitySession)
        .where(IdentitySession.id == available)
        .values(last_seen_at=now)
        .returning(IdentitySession.last_seen_at)
        .execution_options(synchronize_session=False)
    )
    if updated is not None:
        set_committed_value(sess, "last_seen_at", updated)


async def cleanup_expired_sessions(session: AsyncSession) -> int:
    """Удаляет все сессии с expires_at в прошлом. Возвращает количество удалённых."""
    now = utc_now_naive()
    result = await session.execute(
        delete(IdentitySession).where(IdentitySession.expires_at.is_not(None)).where(IdentitySession.expires_at <= now)
    )
    return int(result.rowcount or 0)
