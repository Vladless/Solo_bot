import asyncio

from urllib.parse import urlsplit

from core import redis_cache
from database.servers import get_servers
from database.tariffs import get_tariff_by_id
from logger import logger
from panels.remnawave_runtime import with_remnawave_api
from services.cluster_access import resolve_tariff_servers
from services.errors import ValidationError
from services.renewal_access import resolve_key_server_scope
from settings.cache_config import REMNAWAVE_ACTION_TIMEOUT_SEC, REMNAWAVE_PROFILE_ERROR_CACHE_TTL_SEC


def _web_url(value: object) -> str | None:
    """Проверяет адрес страницы, сохраняя параметры ссылки."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or "\\" in value or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        return None
    try:
        url = urlsplit(value)
        if url.scheme in {"http", "https"} and url.hostname and url.username is None and url.password is None:
            if url.port == 0:
                return None
            return value
    except ValueError:
        pass
    return None


def _panel_types(servers: list[dict]) -> set[str]:
    """Возвращает типы всех серверов размещения."""
    return {str(server.get("panel_type") or "").strip().lower() for server in servers}


def _remnawave_urls(servers: list[dict]) -> set[str]:
    """Собирает адреса панелей только внутри выбранного размещения."""
    return {
        str(server.get("api_url") or "").strip().rstrip("/")
        for server in servers
        if str(server.get("panel_type") or "").strip().lower() == "remnawave"
    }


async def _recover_page(session, key, api_url: str, owner_id: int) -> str | None:
    """Читает страницу подтверждённого владельца на его панели."""
    client_id = str(key.client_id or "")
    username = str(key.email or "")
    if not client_id or not username:
        return None
    cache_id = redis_cache.cache_key(
        "key_subscription_page", api_url, owner_id, client_id, username, getattr(key, "created_at", 0)
    )
    saved = await redis_cache.cache_get(cache_id)
    if isinstance(saved, str):
        return _web_url(saved)

    async def read_page(api):
        profile = await api.get_user_by_uuid(client_id, username=username, preserve_subscription_url=True)
        if not isinstance(profile, dict) or profile.get("username") != username:
            return None
        identities = {str(profile[field]).lower() for field in ("vlessUuid", "uuid", "id") if profile.get(field)}
        if client_id.lower() not in identities:
            return None
        url = _web_url(profile.get("subscriptionUrl"))
        if not url and profile.get("shortUuid"):
            subscription = await api.get_subscription_by_username(username, preserve_subscription_url=True)
            if isinstance(subscription, dict) and subscription.get("shortUuid") == profile["shortUuid"]:
                url = _web_url(subscription.get("subscriptionUrl"))
        return url

    try:
        async with asyncio.timeout(REMNAWAVE_ACTION_TIMEOUT_SEC):
            page = await with_remnawave_api(
                session, key.server_id, read_page, api_url=api_url, timeout_sec=REMNAWAVE_ACTION_TIMEOUT_SEC
            )
    except Exception as error:
        logger.debug("[Keys] Не удалось получить страницу подписки: {}", type(error).__name__)
        page = None
    await redis_cache.cache_set(cache_id, page or "", 300 if page else REMNAWAVE_PROFILE_ERROR_CACHE_TTL_SEC)
    return page


async def key_import_metadata(session, keys, owner_id: int) -> list[tuple[str | None, str | None]]:
    """Определяет способ подключения каждого ключа кабинета."""
    if not keys:
        return []
    servers_map = await get_servers(session, include_enabled=True)
    tariffs = {}
    metadata = []
    legacy = []
    for key in keys:
        try:
            scope = await resolve_key_server_scope(session, key, servers_map=servers_map)
        except ValidationError:
            metadata.append((None, None))
            continue
        servers = scope.servers
        types = _panel_types(servers)
        stored = str(getattr(key, "remnawave_link", None) or "").strip()
        stored_page = _web_url(stored)
        remna_marker = bool(stored_page or stored.lower().startswith(("vless://", "happ://")))
        urls = _remnawave_urls(servers)
        if (len(types) > 1 and not remna_marker) or (len(urls) > 1 and not stored_page):
            tariff_id = getattr(key, "tariff_id", None)
            if tariff_id:
                if tariff_id not in tariffs:
                    tariffs[tariff_id] = await get_tariff_by_id(session, tariff_id)
                candidates = [{**server, "enabled": True} for server in servers]
                allowed = resolve_tariff_servers(candidates, tariffs[tariff_id], binding_scope=scope.binding_scope)
                if allowed:
                    if not remna_marker:
                        types = _panel_types(allowed)
                    urls = _remnawave_urls(allowed)
        if types == {"3x-ui"}:
            metadata.append(("3x-ui", None))
            continue
        if types != {"remnawave"} and not (remna_marker and "remnawave" in types):
            metadata.append((None, None))
            continue
        if not stored_page and len(urls) == 1 and "" not in urls:
            legacy.append((len(metadata), key, urls.pop()))
        metadata.append(("remnawave", stored_page))
    if legacy:
        pages = await asyncio.gather(*(_recover_page(session, key, url, owner_id) for _, key, url in legacy))
        for (index, _, _), page in zip(legacy, pages, strict=True):
            metadata[index] = ("remnawave", page)
    return metadata
