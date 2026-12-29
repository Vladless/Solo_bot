import asyncio

from core import redis_cache
from database.servers import get_servers
from logger import logger
from panels.remnawave_runtime import with_remnawave_api
from services.renewal_access import key_panel_placement
from services.subscription_links import valid_subscription_page_url
from settings.cache_config import REMNAWAVE_ACTION_TIMEOUT_SEC, REMNAWAVE_PROFILE_ERROR_CACHE_TTL_SEC


async def _legacy_page(session, key, api_url: str, owner_id: int, defer_pages_to: set[str] | None) -> str | None:
    """Возвращает страницу из кэша или запрашивает её у панели владельца."""
    client_id = str(key.client_id or "")
    username = str(key.email or "")
    if not client_id or not username:
        return None
    cache_id = redis_cache.cache_key(
        "key_subscription_page", api_url, owner_id, client_id, username, getattr(key, "created_at", 0)
    )
    saved = await redis_cache.cache_get(cache_id)
    if isinstance(saved, str):
        return valid_subscription_page_url(saved)
    if defer_pages_to is not None:
        defer_pages_to.add(client_id)
        return None

    async def read_page(api):
        profile = await api.get_user_by_uuid(client_id, username=username, preserve_subscription_url=True)
        if not isinstance(profile, dict) or profile.get("username") != username:
            return None
        identities = {str(profile[field]).lower() for field in ("vlessUuid", "uuid", "id") if profile.get(field)}
        if client_id.lower() not in identities:
            return None
        url = valid_subscription_page_url(profile.get("subscriptionUrl"))
        if not url and profile.get("shortUuid"):
            subscription = await api.get_subscription_by_username(username, preserve_subscription_url=True)
            if isinstance(subscription, dict) and subscription.get("shortUuid") == profile["shortUuid"]:
                url = valid_subscription_page_url(subscription.get("subscriptionUrl"))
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


async def key_import_metadata(
    session,
    keys,
    owner_id: int,
    *,
    defer_pages_to: set[str] | None = None,
) -> list[tuple[str | None, str | None]]:
    """Определяет способ подключения каждого ключа кабинета."""
    if not keys:
        return []
    servers_map = await get_servers(session, include_enabled=True)
    tariffs = {}
    metadata = []
    legacy = []
    for key in keys:
        stored_page = valid_subscription_page_url(getattr(key, "remnawave_link", None))
        _, panel_type, api_url = await key_panel_placement(
            session,
            key,
            servers_map=servers_map,
            tariffs=tariffs,
            resolve_api=not stored_page,
        )
        if panel_type == "3x-ui":
            metadata.append(("3x-ui", None))
            continue
        if panel_type != "remnawave":
            metadata.append((None, None))
            continue
        if not stored_page and api_url:
            legacy.append((len(metadata), key, api_url))
        metadata.append(("remnawave", stored_page))
    if legacy:
        pages = await asyncio.gather(
            *(_legacy_page(session, key, url, owner_id, defer_pages_to) for _, key, url in legacy)
        )
        for (index, _, _), page in zip(legacy, pages, strict=True):
            metadata[index] = ("remnawave", page)
    return metadata
