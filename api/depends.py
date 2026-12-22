import hashlib

from collections.abc import AsyncGenerator
from datetime import datetime
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Header, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.admin_permissions import require_admin_action, require_legacy_resource_permission
from audit import set_api_actor
from core.redis_cache import cache_get, cache_key, cache_set
from core.settings.runtime_sync import maybe_sync_runtime_configs
from database import (
    async_session_maker,
    identities as idb,
    identity_sessions as idsess,
)
from database.access.resolution import (
    ActorSurface,
    ResolvedActor,
    get_user_by_id,
    public_tg_id,
    resolve_actor_from_identity,
    telegram_chat_id,
)
from database.admins import get_admin_by_tg_id, is_configured_web_admin
from database.models import Admin, Identity
from database.timestamps import utc_now_naive
from filters.admin_actions import granular_permissions_enabled
from logger import logger
from settings.cache_config import AUTH_ACTOR_CACHE_TTL_SEC
from settings.config import ADMIN_ID


async def get_session(request: Request = None) -> AsyncGenerator[AsyncSession, None]:
    try:
        await maybe_sync_runtime_configs()
    except Exception as exc:
        logger.debug("[Site] Не удалось подтянуть свежие настройки бота: {}", exc)
    async with async_session_maker() as session:
        try:
            if request is not None:
                from database.web_domains import bind_domain, request_domain

                host = request_domain(request.headers.get("host", ""))
                if host in (None, "host.docker.internal"):
                    host = request_domain(request.headers.get("x-solo-site", ""))
                request.state.site_host = host
                if host and not await bind_domain(session, host):
                    raise HTTPException(421, "Сайт отключён")
            yield session
            await session.commit()
            from database.cache_purge import flush_purges

            await flush_purges(session)
        except idsess.SessionUnavailableError:
            await session.rollback()
            raise HTTPException(status_code=401, detail="Unauthorized") from None
        except Exception:
            await session.rollback()
            raise


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def bind_identity_actor(
    request: Request | None,
    session: AsyncSession,
    identity: Identity,
) -> ResolvedActor:
    actor = await resolve_actor_from_identity(session, identity)
    set_api_actor(request, identity_id=actor.identity_id, tg_id=actor.telegram_chat_id)
    if request is not None:
        request.state.actor = actor
    return actor


def get_request_actor(request: Request | None) -> ResolvedActor | None:
    if request is None:
        return None
    return getattr(request.state, "actor", None)


async def verify_admin_token(
    admin_id: int = Query(..., alias="tg_id"),
    token: str = Header(..., alias="X-Token"),
    request: Request = None,
    session: AsyncSession = Depends(get_session),
) -> Admin:
    hashed = hash_token(token)
    result = await session.execute(select(Admin).where(Admin.tg_id == admin_id, Admin.token == hashed))
    admin = result.scalar_one_or_none()
    if not admin:
        raise HTTPException(status_code=401, detail="Unauthorized")
    await require_legacy_resource_permission(session, admin, request)
    set_api_actor(request, tg_id=admin.tg_id)
    return admin


AUTH_COOKIE_NAME = "auth_token"


IS_ADMIN_COOKIE_NAME = "is_admin"


AUTH_COOKIE_MAX_AGE_SECONDS = 30 * 24 * 60 * 60


def _is_secure_request(request: Request | None) -> bool:
    if request is None:
        return False
    if request.url.scheme == "https":
        return True
    forwarded_proto = request.headers.get("x-forwarded-proto", "").lower()
    return forwarded_proto == "https"


def set_auth_cookie(response: Response, token: str, request: Request | None = None) -> None:
    """Устанавливает защищённую cookie с токеном авторизации."""
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        max_age=AUTH_COOKIE_MAX_AGE_SECONDS,
        path="/",
        httponly=True,
        secure=_is_secure_request(request),
        samesite="lax",
    )


def clear_auth_cookie(response: Response, request: Request | None = None) -> None:
    """Удаляет cookie авторизации."""
    response.delete_cookie(
        key=AUTH_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=_is_secure_request(request),
        samesite="lax",
    )

    clear_is_admin_cookie(response, request)


def set_is_admin_cookie(response: Response, identity: Identity, request: Request | None = None) -> None:
    """Обновляет cookie административного доступа."""
    if getattr(identity, "web_signup", False) is True:
        response.headers["X-Solo-Signup"] = "1"
    if getattr(identity, "is_admin", False):
        response.set_cookie(
            key=IS_ADMIN_COOKIE_NAME,
            value="1",
            max_age=AUTH_COOKIE_MAX_AGE_SECONDS,
            path="/",
            httponly=True,
            secure=_is_secure_request(request),
            samesite="lax",
        )
    else:
        clear_is_admin_cookie(response, request)


def clear_is_admin_cookie(response: Response, request: Request | None = None) -> None:
    response.delete_cookie(
        key=IS_ADMIN_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=_is_secure_request(request),
        samesite="lax",
    )


def _read_auth_cookie(request: Request | None) -> str | None:
    if request is None:
        return None
    raw = request.cookies.get(AUTH_COOKIE_NAME)
    if not raw:
        return None
    raw = raw.strip()
    return raw or None


async def _identity_from_cookie(session: AsyncSession, request: Request | None) -> Identity | None:
    token = _read_auth_cookie(request)
    if not token:
        return None
    token_hash = hash_token(token)
    sess = await idsess.get_session_by_token_hash(session, token_hash)
    if sess is None:
        return None
    if sess.expires_at is not None and sess.expires_at <= utc_now_naive():
        return None
    identity = await idb.get_identity_by_id(session, sess.identity_id)
    if identity is None:
        return None
    await idsess.touch_session_last_seen(session, sess)
    if request is not None:
        try:
            request.state.auth_session = sess
        except Exception as exc:
            logger.debug("[Site] Не удалось сохранить сессию в контексте запроса ({})", type(exc).__name__)
    return identity


def _auth_cache_key(token_hash: str) -> str:
    return cache_key("auth_actor", token_hash)


async def _identity_from_auth_cache(session: AsyncSession, request: Request | None, token_hash: str) -> Identity | None:
    cached = await cache_get(_auth_cache_key(token_hash))
    if not isinstance(cached, dict):
        return None
    if not isinstance(cached.get("iid"), str) or not cached["iid"]:
        return None
    uid = cached.get("uid")
    if type(uid) is not int or not 0 < uid <= 2**63 - 1:
        return None
    for field in ("itg", "atg"):
        value = cached.get(field)
        if field not in cached or (value is not None and (type(value) is not int or not 0 < value <= 2**63 - 1)):
            return None
    exp = cached.get("exp")
    if exp is not None:
        try:
            if datetime.fromisoformat(exp) <= utc_now_naive():
                return None
        except (TypeError, ValueError):
            return None
    auth_session = await idsess.get_session_by_token_hash(session, token_hash)
    if auth_session is None or auth_session.identity_id != cached["iid"]:
        return None
    if auth_session.expires_at is not None and auth_session.expires_at <= utc_now_naive():
        return None
    identity = await idb.get_identity_by_id(session, cached["iid"])
    if identity is None:
        return None
    if (identity.tg_id or None) != cached.get("itg"):
        return None
    user = await get_user_by_id(session, uid)
    if user is None or user.identity_id != identity.id:
        return None
    chat_id = telegram_chat_id(user)
    if chat_id != cached["atg"] or chat_id != public_tg_id(identity.tg_id):
        return None
    actor = ResolvedActor(
        surface=ActorSurface.WEB,
        billing_user_id=user.id,
        telegram_chat_id=chat_id,
        identity_id=identity.id,
    )
    set_api_actor(request, identity_id=actor.identity_id, tg_id=actor.telegram_chat_id)
    if request is not None:
        request.state.actor = actor
        request.state.auth_session = auth_session
    return identity


async def _store_auth_cache(request: Request | None, token_hash: str, identity: Identity, actor: ResolvedActor) -> None:
    sess = getattr(request.state, "auth_session", None) if request is not None else None
    exp = sess.expires_at.isoformat() if sess is not None and sess.expires_at is not None else None
    await cache_set(
        _auth_cache_key(token_hash),
        {
            "iid": identity.id,
            "itg": identity.tg_id or None,
            "uid": actor.billing_user_id,
            "atg": actor.telegram_chat_id,
            "exp": exp,
        },
        AUTH_ACTOR_CACHE_TTL_SEC,
    )


async def verify_session_identity(request: Request, session: AsyncSession = Depends(get_session)) -> Identity:
    """Проверяет сессию без создания или объединения расчётных записей."""
    identity = await _identity_from_cookie(session, request)
    if identity is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    set_api_actor(request, identity_id=identity.id, tg_id=identity.tg_id)
    return identity


async def verify_identity_token(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Проверяет токен из cookie и возвращает личность пользователя."""
    from database.site_state import mark_site_initialized

    token = _read_auth_cookie(request)
    if not token:
        raise HTTPException(status_code=401, detail="Unauthorized")
    token_hash = hash_token(token)

    identity = await _identity_from_auth_cache(session, request, token_hash)
    if identity is None:
        identity = await _identity_from_cookie(session, request)
        if identity is None:
            raise HTTPException(status_code=401, detail="Unauthorized")
        actor = await bind_identity_actor(request, session, identity)
        await _store_auth_cache(request, token_hash, identity, actor)
    if getattr(identity, "is_admin", False):
        await mark_site_initialized(session)
    return identity


async def resolve_identity_role(session: AsyncSession, identity: Identity) -> str:
    if is_configured_web_admin(identity):
        return "admin"
    tg_id = getattr(identity, "tg_id", None)
    if tg_id is not None:
        configured = (ADMIN_ID,) if isinstance(ADMIN_ID, int) else ADMIN_ID
        if int(tg_id) in configured:
            return "admin"
        row = await get_admin_by_tg_id(session, int(tg_id))
        if row is None:
            return "user"
        role = (getattr(row, "role", None) or "admin").strip().lower()
        return role if role in ("moderator", "designer") else "admin"
    if getattr(identity, "is_admin", False):
        return "admin"
    return "user"


async def verify_identity_admin(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Проверяет авторизацию и права администратора."""
    from database.site_state import mark_site_initialized

    identity = await _identity_from_cookie(session, request)
    if identity is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not identity.is_admin:
        raise HTTPException(status_code=403, detail="Forbidden")
    await require_admin_action(session, identity)
    if await resolve_identity_role(session, identity) != "admin":
        raise HTTPException(status_code=403, detail="Forbidden")
    await bind_identity_actor(request, session, identity)
    await mark_site_initialized(session)
    return identity


async def verify_identity_designer(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Проверяет доступ администратора или дизайнера."""
    from database.site_state import mark_site_initialized

    identity = await _identity_from_cookie(session, request)
    if identity is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not identity.is_admin:
        raise HTTPException(status_code=403, detail="Forbidden")
    if await resolve_identity_role(session, identity) not in ("admin", "designer"):
        raise HTTPException(status_code=403, detail="Forbidden")
    await bind_identity_actor(request, session, identity)
    await mark_site_initialized(session)
    return identity


async def verify_identity_agent(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Проверяет доступ администратора или модератора."""
    from database.site_state import mark_site_initialized

    identity = await _identity_from_cookie(session, request)
    if identity is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if await resolve_identity_role(session, identity) not in ("admin", "moderator"):
        raise HTTPException(status_code=403, detail="Forbidden")
    await bind_identity_actor(request, session, identity)
    await mark_site_initialized(session)
    return identity


async def verify_identity_admin_short(
    request: Request,
):
    """Проверяет права администратора и закрывает сессию базы данных."""
    identity = None
    actor = None
    async with async_session_maker() as session:
        identity = await _identity_from_cookie(session, request)
        if identity:
            if await resolve_identity_role(session, identity) != "admin":
                raise HTTPException(status_code=403, detail="Forbidden")
            if granular_permissions_enabled():
                await require_admin_action(session, identity)
            actor = await resolve_actor_from_identity(session, identity)
        await session.commit()
    if not identity:
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not identity.is_admin:
        raise HTTPException(status_code=403, detail="Forbidden")
    if actor is not None:
        set_api_actor(request, identity_id=identity.id, tg_id=actor.telegram_chat_id)
        if request is not None:
            request.state.actor = actor
    else:
        set_api_actor(request, identity_id=identity.id, tg_id=identity.tg_id)
    return identity


async def verify_admin_token_short(
    admin_id: int = Query(..., alias="tg_id"),
    token: str = Header(..., alias="X-Token"),
    request: Request = None,
) -> Admin:
    """Проверяет токен администратора и закрывает сессию базы данных."""
    hashed = hash_token(token)
    async with async_session_maker() as session:
        result = await session.execute(select(Admin).where(Admin.tg_id == admin_id, Admin.token == hashed))
        admin = result.scalar_one_or_none()
        if admin is not None:
            await require_legacy_resource_permission(session, admin, request)
        await session.commit()
    if not admin:
        raise HTTPException(status_code=401, detail="Unauthorized")
    set_api_actor(request, tg_id=admin.tg_id)
    return admin


def validate_redirect_url(url: str, base_url: str) -> str:
    """Проверяет адрес перенаправления и подставляет адрес сайта при отказе."""
    url = url.strip()
    if not url:
        return base_url
    if url.startswith("/"):
        return url
    try:
        parsed = urlparse(url)
        base_parsed = urlparse(base_url)
        if parsed.scheme in ("http", "https") and parsed.netloc == base_parsed.netloc:
            return url
    except ValueError:
        return base_url
    return base_url
