from __future__ import annotations

import asyncio
import time

from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from core.executor import run_io
from core.redis_cache import cache_delete, cache_delete_pattern, cache_get, cache_key, cache_set, close_loop_client
from database import get_servers
from logger import logger
from settings.cache_config import (
    REMNAWAVE_ACTION_TIMEOUT_SEC,
    REMNAWAVE_MAX_CONCURRENCY,
    REMNAWAVE_PROFILE_CACHE_TTL_SEC,
    REMNAWAVE_PROFILE_ERROR_CACHE_TTL_SEC,
    REMNAWAVE_PROFILE_TIMEOUT_SEC,
    REMNAWAVE_SERVER_CACHE_TTL_SEC,
)
from settings.config import REMNAWAVE_LOGIN, REMNAWAVE_PASSWORD, REMNAWAVE_TOKEN_LOGIN_ENABLED


if TYPE_CHECKING:
    from database.models import Key
    from panels.remnawave import RemnawaveAPI


_remnawave_semaphore = asyncio.Semaphore(REMNAWAVE_MAX_CONCURRENCY)


def _panel_api(api_url: str) -> RemnawaveAPI:
    """Создаёт клиент панели отложенным импортом её модуля."""
    from panels.remnawave import RemnawaveAPI

    return RemnawaveAPI(api_url)


_PANEL_ERROR = object()

_BREAKER_FAILS = 5
_BREAKER_COOLDOWN_SEC = 30
_BREAKER_WINDOW_SEC = 60
_breaker_fails: dict[str, tuple[int, float]] = {}
_breaker_down_until: dict[str, float] = {}


def _breaker_open(api_url: str, kind: str) -> bool:
    return time.monotonic() < _breaker_down_until.get(f"{kind}:{api_url}", 0.0)


def _breaker_record(api_url: str, kind: str, ok: bool) -> None:
    key = f"{kind}:{api_url}"
    if ok:
        _breaker_fails.pop(key, None)
        return
    now = time.monotonic()
    fails, last_ts = _breaker_fails.get(key, (0, now))
    fails = fails + 1 if now - last_ts <= _BREAKER_WINDOW_SEC else 1
    _breaker_fails[key] = (fails, now)
    if fails >= _BREAKER_FAILS:
        _breaker_down_until[key] = now + _BREAKER_COOLDOWN_SEC
        _breaker_fails.pop(key, None)
        logger.warning(
            f"[Remnawave] Панель {api_url} не отвечает ({fails} фейлов {kind} за {_BREAKER_WINDOW_SEC} c) — "
            f"пауза {kind}-запросов на {_BREAKER_COOLDOWN_SEC} c"
        )


async def _fetch_profile_http_only(
    api_url: str, client_id: str, username: str | None = None, subscription_url: str | None = None
) -> dict[str, Any] | None | object:
    """Загружает устройства и профиль панели без обращения к БД."""
    api = _panel_api(api_url)
    try:
        if subscription_url:
            api.bind_subscription(client_id, username, subscription_url)
        logged_in = True
        if not REMNAWAVE_TOKEN_LOGIN_ENABLED:
            logged_in = await asyncio.wait_for(
                api.login(REMNAWAVE_LOGIN, REMNAWAVE_PASSWORD),
                timeout=REMNAWAVE_PROFILE_TIMEOUT_SEC,
            )
        if not logged_in:
            return _PANEL_ERROR
        devices = await asyncio.wait_for(
            api.get_user_hwid_devices(client_id, username=username),
            timeout=REMNAWAVE_PROFILE_TIMEOUT_SEC,
        )
        user_data = await asyncio.wait_for(
            api.get_user_by_uuid(client_id, username=username),
            timeout=REMNAWAVE_PROFILE_TIMEOUT_SEC,
        )
        hwid_count = len(devices) if devices is not None else None
        used_gb = None
        traffic_limit_bytes = None
        hwid_device_limit = None
        is_online = None
        online_at = None
        last_connected_node = None
        if user_data:
            user_traffic = user_data.get("userTraffic", {})
            used_bytes = user_traffic.get("usedTrafficBytes", 0)
            used_gb = round(used_bytes / 1073741824, 1)
            traffic_limit_bytes = user_data.get("trafficLimitBytes")
            hwid_device_limit = user_data.get("hwidDeviceLimit")
            online_at = user_data.get("onlineAt") or user_traffic.get("onlineAt")
            is_online = bool(online_at)
            last_connected_node = user_data.get("lastConnectedNodeUuid") or user_traffic.get("lastConnectedNodeUuid")
        return {
            "api_url": api_url,
            "hwid_count": hwid_count,
            "used_gb": used_gb,
            "traffic_limit_bytes": traffic_limit_bytes,
            "hwid_device_limit": hwid_device_limit,
            "is_online": is_online,
            "online_at": online_at,
            "last_connected_node": last_connected_node,
        }
    except (TimeoutError, Exception):
        return _PANEL_ERROR
    finally:
        if hasattr(api, "aclose"):
            try:
                await api.aclose()
            except Exception:
                pass


def _run_profile_http_in_thread(
    api_url: str, client_id: str, username: str | None = None, subscription_url: str | None = None
) -> dict[str, Any] | None:
    """Загружает профиль панели в отдельном цикле событий."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(_fetch_profile_http_only(api_url, client_id, username, subscription_url))
    finally:
        loop.close()


def _run_with_api_in_thread(
    api_url: str,
    operation: Callable[[RemnawaveAPI], Awaitable[Any]],
    timeout_sec: float,
    client_id: str | None = None,
    username: str | None = None,
    subscription_url: str | None = None,
) -> Any:
    """Выполняет операцию панели в отдельном цикле событий."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    api = _panel_api(api_url)
    try:
        if client_id is not None and subscription_url:
            api.bind_subscription(client_id, username, subscription_url)
        logged_in = True
        if not REMNAWAVE_TOKEN_LOGIN_ENABLED:
            logged_in = loop.run_until_complete(
                asyncio.wait_for(api.login(REMNAWAVE_LOGIN, REMNAWAVE_PASSWORD), timeout=timeout_sec)
            )
        if not logged_in:
            return _PANEL_ERROR
        coro = operation(api)
        return loop.run_until_complete(asyncio.wait_for(coro, timeout=timeout_sec))
    except (TimeoutError, Exception):
        return _PANEL_ERROR
    finally:
        if hasattr(api, "aclose"):
            try:
                loop.run_until_complete(api.aclose())
            except Exception:
                pass
        loop.run_until_complete(close_loop_client())
        loop.close()


async def invalidate_remnawave_profile_cache(*, api_url: str | None = None, client_id: str | None = None) -> None:
    """Сбрасывает кэш профилей Remnawave по адресу API, клиенту или обоим параметрам."""
    if api_url is not None:
        api_url = api_url.rstrip("/")
    if api_url is None and client_id is None:
        await cache_delete_pattern("remna_profile:*")
        return
    if api_url is not None and client_id is not None:
        await cache_delete(cache_key("remna_profile", api_url, client_id))
        return
    if api_url is not None:
        await cache_delete_pattern(f"remna_profile:{api_url}:*")
        return
    await cache_delete_pattern(f"remna_profile:*:{client_id}")


async def invalidate_key_devices_cache(key: Key, api_url: str) -> None:
    """Сбрасывает список устройств и профиль после изменения привязок."""
    await invalidate_remnawave_profile_cache(api_url=api_url, client_id=key.client_id)
    await cache_delete(cache_key("key_devices", key.user_id, key.client_id, key.server_id, api_url.rstrip("/")))


async def resolve_remnawave_api_url(
    session: AsyncSession,
    server_ref: str,
    *,
    fallback_any: bool = False,
) -> str | None:
    ckey = cache_key("remna_server", str(server_ref), int(bool(fallback_any)), "v2")
    cached_api_url = await cache_get(ckey)
    if isinstance(cached_api_url, str) or cached_api_url is None:
        if cached_api_url is not None:
            return cached_api_url

    servers = await get_servers(session, include_enabled=True)
    ref = str(server_ref).strip()
    remna_server = None
    cluster_servers = servers.get(ref)
    all_servers = [srv for cluster in servers.values() for srv in cluster]
    selected = None
    if cluster_servers is not None:
        remna_server = next(
            (srv for srv in cluster_servers if str(srv.get("panel_type") or "").lower() == "remnawave"), None
        )
    else:
        selected = next((srv for srv in all_servers if srv.get("server_name") == ref), None)
        if selected is None and ref.isascii() and ref.isdecimal():
            selected = next((srv for srv in all_servers if str(srv.get("server_id")) == ref), None)
        if selected and str(selected.get("panel_type") or "").lower() == "remnawave":
            remna_server = selected

    if remna_server is None and cluster_servers is None and selected is None and fallback_any:
        remna_server = next(
            (
                srv
                for srv in all_servers
                if srv.get("enabled") is True and str(srv.get("panel_type") or "").lower() == "remnawave"
            ),
            None,
        )

    api_url = remna_server.get("api_url") if remna_server else None
    await cache_set(ckey, api_url, REMNAWAVE_SERVER_CACHE_TTL_SEC)
    return api_url


async def get_remnawave_profile(
    session: AsyncSession,
    server_ref: str,
    client_id: str,
    *,
    fallback_any: bool = False,
    api_url: str | None = None,
    username: str | None = None,
    subscription_url: str | None = None,
) -> dict[str, Any] | None:
    if api_url is None:
        api_url = await resolve_remnawave_api_url(session, server_ref, fallback_any=fallback_any)
    if not api_url:
        return None

    pkey = cache_key("remna_profile", api_url.rstrip("/"), client_id)
    binding = [username, sha256(subscription_url.encode()).hexdigest() if subscription_url else None]
    cached = await cache_get(pkey)
    if isinstance(cached, dict) and cached.get("binding") == binding and isinstance(cached.get("profile"), dict):
        return cached["profile"]

    if _breaker_open(api_url, "profile"):
        return None

    async with _remnawave_semaphore:
        profile = await run_io(_run_profile_http_in_thread, api_url, client_id, username, subscription_url)
        _breaker_record(api_url, "profile", profile is not _PANEL_ERROR)
        if profile is _PANEL_ERROR:
            logger.warning(f"[Remnawave] Таймаут или ошибка профиля для client_id={client_id}")
            profile = None

    ttl = REMNAWAVE_PROFILE_CACHE_TTL_SEC if profile else REMNAWAVE_PROFILE_ERROR_CACHE_TTL_SEC
    if profile is None or profile.get("hwid_count") is not None:
        await cache_set(pkey, {"binding": binding, "profile": profile} if profile is not None else None, ttl)
    return profile


async def invalidate_remnawave_profile(
    session: AsyncSession,
    server_ref: str,
    client_id: str,
    *,
    fallback_any: bool = False,
) -> None:
    api_url = await resolve_remnawave_api_url(session, server_ref, fallback_any=fallback_any)
    if api_url:
        await invalidate_remnawave_profile_cache(api_url=api_url, client_id=client_id)
    else:
        await invalidate_remnawave_profile_cache(client_id=client_id)


async def fetch_all_remnawave_traffic(
    session: AsyncSession,
    needed_uuids: set[str] | None = None,
) -> dict[str, int]:
    """Bulk-запрос: возвращает {uuid: usedTrafficBytes} для всех (или нужных) юзеров Remnawave."""
    servers = await get_servers(session)
    api_url = None
    for cluster in servers.values():
        for srv in cluster:
            if srv.get("panel_type") == "remnawave":
                api_url = srv.get("api_url")
                break
        if api_url:
            break

    if not api_url:
        logger.warning("[Bulk Traffic] Нет доступных Remnawave-серверов")
        return {}

    api = _panel_api(api_url)
    try:
        all_users = await asyncio.wait_for(
            api.get_all_users_time(
                username=REMNAWAVE_LOGIN,
                password=REMNAWAVE_PASSWORD,
            ),
            timeout=60,
        )
    except TimeoutError:
        logger.warning("[Bulk Traffic] Таймаут bulk-запроса к Remnawave")
        return {}
    finally:
        await api.aclose()

    if not all_users:
        return {}

    result: dict[str, int] = {}
    for user in all_users:
        uuid = user.get("vlessUuid") or user.get("uuid")
        if not uuid:
            continue
        if needed_uuids and uuid not in needed_uuids:
            continue
        traffic = user.get("userTraffic") or {}
        result[uuid] = traffic.get("usedTrafficBytes", 0)

    logger.info(f"[Bulk Traffic] Получено {len(result)} профилей трафика из {len(all_users)} юзеров Remnawave")
    return result


@asynccontextmanager
async def remnawave_api(api_url: str):
    """Отдаёт клиент панели и закрывает его на выходе."""
    api = _panel_api(api_url)
    try:
        yield api
    finally:
        try:
            await api.aclose()
        except Exception as error:
            logger.debug(f"[Remnawave] Клиент не закрылся: {error}")


async def with_remnawave_api(
    session: AsyncSession,
    server_ref: str,
    operation: Callable[[RemnawaveAPI], Awaitable[Any]],
    *,
    fallback_any: bool = False,
    timeout_sec: float = REMNAWAVE_ACTION_TIMEOUT_SEC,
    client_id: str | None = None,
    username: str | None = None,
    subscription_url: str | None = None,
    api_url: str | None = None,
) -> Any | None:
    if api_url is None:
        api_url = await resolve_remnawave_api_url(session, server_ref, fallback_any=fallback_any)
    if not api_url:
        return None

    if _breaker_open(api_url, "action"):
        logger.warning(f"[Remnawave] Панель на паузе (breaker), операция для server_ref={server_ref} пропущена")
        return None

    async with _remnawave_semaphore:
        result = await run_io(
            _run_with_api_in_thread, api_url, operation, timeout_sec, client_id, username, subscription_url
        )
        _breaker_record(api_url, "action", result is not _PANEL_ERROR)
        if result is _PANEL_ERROR:
            logger.warning(f"[Remnawave] Таймаут или ошибка операции для server_ref={server_ref}")
            return None
        return result
