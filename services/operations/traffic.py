import asyncio

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from core.redis_cache import cache_get, cache_key, cache_set
from database import get_key_details, get_servers
from database.access.resolution import UserId, resolve_user_optional
from database.keys import (
    get_key_by_user_and_email,
    lock_owned_key_for_operation,
    resolve_key_operation_owner,
)
from database.traffic_notifications import reset_traffic_notification_state
from logger import logger
from panels._3xui import get_client_traffic, get_xui_instance, reset_client_traffic
from panels.remnawave_runtime import (
    get_remnawave_profile,
    invalidate_remnawave_profile_cache,
    with_remnawave_api,
)
from services.errors import ValidationError
from services.renewal_access import key_panel_placement, remnawave_api_urls, resolve_key_server_scope
from services.subscription_links import key_panel_subscription_url
from settings.config import SUPERNODE
from utils.traffic_resources import traffic_resource_id


TRAFFIC_RESET_FAILED = "Не удалось сбросить трафик: панели не подтвердили операцию. Попробуйте позже."


async def _node_usage(session: AsyncSession, key, api_url: str, email: str) -> dict:
    """Сохраняет разбивку на время листания без повторного запроса к панели."""
    end = datetime.now(UTC).date()
    start = end - timedelta(days=29)
    period = f"{start:%d.%m.%Y} – {end:%d.%m.%Y} UTC"
    client_id = key.client_id
    url = key_panel_subscription_url(key, email)
    binding = sha256((url or "").encode()).hexdigest()
    token = cache_key("remna_node_usage", api_url.rstrip("/"), key.user_id, client_id, email, binding, end)
    nodes = await cache_get(token)
    if not isinstance(nodes, list):

        async def fetch(api):
            return await api.get_user_node_usage(client_id, email, start.isoformat(), end.isoformat())

        nodes = await with_remnawave_api(
            session,
            key.server_id,
            fetch,
            api_url=api_url,
            client_id=client_id,
            username=email,
            subscription_url=url,
            timeout_sec=8.0,
        )
        if nodes is not None:
            await cache_set(token, nodes, 60)
    return {"period": period, "nodes": nodes}


async def get_user_traffic(
    session: AsyncSession, tg_id: int, email: str, *, include_nodes: bool = False
) -> dict[str, Any]:
    """Получает трафик клиента на серверах его ключей."""
    user = await resolve_user_optional(session, tg_id)
    key = await get_key_by_user_and_email(session, user.id, email) if user is not None else None
    if key is None:
        return {"status": "error", "message": "У пользователя нет активных ключей."}
    try:
        scope = await resolve_key_server_scope(session, key)
    except ValidationError:
        return {"status": "error", "message": "У пользователя нет активных ключей."}
    servers = [server for server in scope.servers if server.get("enabled")]
    if not servers:
        return {"status": "error", "message": "У пользователя нет активных ключей."}

    async def fetch_traffic(server: dict) -> tuple[str, Any, str | None]:
        server_name = server["server_name"]
        try:
            api_url = server["api_url"]
            xui = await get_xui_instance(api_url)
            unique_email = f"{email}_{server_name.lower()}" if SUPERNODE else email
            info = await get_client_traffic(xui, key.client_id, unique_email)
            if info["status"] != "success":
                return server_name, "Ошибка получения трафика", None
            used_gb = int(info.get("used_bytes") or 0) / 1073741824
            resource_id = traffic_resource_id(
                "3x-ui",
                api_url,
                None if info.get("scope") == "client" else server.get("inbound_id"),
                unique_email,
            )
            return server_name, round(used_gb, 2), resource_id
        except Exception as error:
            return server_name, f"Ошибка: {error}", None

    user_traffic_data = {}
    tasks = [fetch_traffic(server) for server in servers if str(server.get("panel_type") or "").lower() == "3x-ui"]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    counters = {}
    for entry in results:
        if isinstance(entry, Exception):
            logger.warning("[Traffic] Ошибка получения счётчика: {}", entry)
            continue
        server, result, resource_id = entry
        if resource_id is None:
            user_traffic_data[server] = result
            continue
        names, used_gb = counters.get(resource_id, ([], 0))
        names.append(server)
        counters[resource_id] = (names, max(used_gb, result))
    for names, used_gb in counters.values():
        label = ", ".join(names) + " (общий)" if len(names) > 1 else names[0]
        user_traffic_data[label] = used_gb

    result_data = {"status": "success", "traffic": user_traffic_data}
    if remnawave_api_urls(servers):
        _, _, api_url = await key_panel_placement(session, key, scope=scope, require_enabled=True)
        used_gb = None
        if api_url:
            profile = await get_remnawave_profile(
                session,
                key.server_id,
                key.client_id,
                api_url=api_url,
                username=email,
                subscription_url=key_panel_subscription_url(key, email),
            )
            used_gb = profile.get("used_gb") if profile else None
        user_traffic_data["Remnawave (общий)"] = (
            round(float(used_gb), 2) if used_gb is not None else "Данные недоступны"
        )

        if include_nodes and api_url:
            try:
                result_data["node_usage"] = await _node_usage(session, key, api_url, email)
            except Exception as error:
                logger.warning("[Traffic] Не удалось получить разбивку по нодам: {}", type(error).__name__)
                result_data["node_usage"] = {"nodes": None}

    return result_data


async def _reset_xui_traffic(api_url: str, inbound_id: int, email: str, client_id: str):
    api = await get_xui_instance(api_url)
    return await reset_client_traffic(api, inbound_id, email, client_id)


async def reset_traffic_in_cluster(
    cluster_id: str, email: str, session: AsyncSession, *, expected_key: tuple[int, str] | None = None
) -> dict:
    """Сбрасывает трафик и возвращает подтверждённые результаты панелей."""
    from middlewares.session import operation_session

    async with operation_session(session) as current:
        if current is not session:
            return await reset_traffic_in_cluster(cluster_id, email, current, expected_key=expected_key)
    try:
        if expected_key is None:
            key = await get_key_details(session, email)
            if not key:
                raise ValueError("Ключ для сброса трафика не найден")
            expected_key = key["user_id"], key["client_id"]
        owner_id, client_id = expected_key
        user_id = UserId(owner_id)
        locked_key = await lock_owned_key_for_operation(session, user_id, client_id, email)
        if locked_key is None:
            raise ValueError("Владелец ключа изменился перед сбросом трафика")
        if locked_key.is_frozen:
            raise ValueError("Сначала разморозьте подписку для сброса трафика")
        if locked_key.server_id != cluster_id:
            raise ValueError("Размещение подписки изменилось перед сбросом трафика")
        servers = await get_servers(session, include_enabled=True)
        try:
            scope = await resolve_key_server_scope(session, locked_key, servers_map=servers, case_insensitive_node=True)
            cluster = scope.servers
        except ValidationError as error:
            raise ValueError(f"Кластер или сервер с ID/именем {cluster_id} не найден.") from error

        tasks = []
        resources = []
        global_resources = {}
        remnawave_done = set()
        skipped_servers = set()

        for server_info in cluster:
            if not server_info.get("enabled"):
                continue
            panel_type = server_info.get("panel_type", "3x-ui").lower()
            server_name = server_info.get("server_name", "unknown")
            api_url = server_info.get("api_url")
            inbound_id = server_info.get("inbound_id")

            if panel_type == "remnawave":
                api_url = str(api_url or "").strip().rstrip("/")
                if not api_url:
                    skipped_servers.add(server_name)
                    continue
                if api_url in remnawave_done:
                    continue

                async def _reset(api):
                    return await api.reset_user_traffic(client_id, username=email)

                tasks.append(
                    with_remnawave_api(
                        session,
                        server_name or cluster_id,
                        _reset,
                        fallback_any=False,
                        api_url=api_url,
                        client_id=client_id,
                        username=email,
                        subscription_url=key_panel_subscription_url(locked_key, email),
                    )
                )
                resources.append((api_url, traffic_resource_id(panel_type, api_url), server_name))
                remnawave_done.add(api_url)
                continue

            if panel_type == "3x-ui":
                if not inbound_id:
                    logger.warning(f"INBOUND_ID отсутствует для сервера {server_name}. Пропуск.")
                    skipped_servers.add(server_name)
                    continue

                unique_email = f"{email}_{server_name.lower()}" if SUPERNODE else email
                tasks.append(_reset_xui_traffic(api_url, int(inbound_id), unique_email, client_id))
                resource_id = traffic_resource_id(panel_type, api_url or "", inbound_id, unique_email)
                resources.append((None, resource_id, server_name))
                global_resources[resource_id] = traffic_resource_id(panel_type, api_url or "", None, unique_email)
            else:
                logger.warning(f"[Reset Traffic] Неизвестный тип панели '{panel_type}' на {server_name}")
                skipped_servers.add(server_name)

        results = await asyncio.gather(*tasks, return_exceptions=True)
        reset_resources = set()
        for (remnawave_url, resource_id, _server_name), result in zip(resources, results, strict=True):
            if result is not True:
                continue
            reset_resources.add(resource_id)
            if remnawave_url:
                try:
                    await invalidate_remnawave_profile_cache(api_url=remnawave_url, client_id=str(client_id))
                except Exception as e:
                    logger.warning(f"[Remnawave Reset] Не удалось сбросить кэш профиля {client_id}: {e}")
        reset_resources.update(
            global_resources[resource_id] for resource_id in tuple(reset_resources) if resource_id in global_resources
        )
        if not reset_resources:
            raise ValueError(TRAFFIC_RESET_FAILED)
        owner = await resolve_key_operation_owner(session, user_id, client_id, email)
        if owner is None:
            raise ValueError(TRAFFIC_RESET_FAILED)
        await reset_traffic_notification_state(session, owner, client_id, reset_resources)
        succeeded = sorted({name for _api_url, resource, name in resources if resource in reset_resources})
        failed = sorted(
            skipped_servers | {name for _api_url, resource, name in resources if resource not in reset_resources}
        )
        if failed:
            logger.warning("[Reset Traffic] Частичный сброс {}: успешно={}, отказ={}", email, succeeded, failed)
        else:
            logger.info(f"[Reset Traffic] Трафик клиента {email} успешно сброшен в кластере {cluster_id}")
        return {"status": "partial" if failed else "success", "succeeded": succeeded, "failed": failed}

    except Exception as e:
        logger.error(f"[Reset Traffic] Ошибка при сбросе трафика клиента {email} в кластере {cluster_id}: {e}")
        raise
