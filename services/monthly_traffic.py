import asyncio

from datetime import UTC, datetime

from sqlalchemy import and_, func, or_, select

from database import get_servers
from database.access.resolution import UserId
from database.models import Key, Tariff
from database.traffic_notifications import reset_traffic_notification_state
from logger import logger
from panels.remnawave_runtime import with_remnawave_api
from services.cluster_access import resolve_tariff_servers
from services.operations.traffic import _reset_xui_traffic
from services.renewal_access import remnawave_api_urls, resolve_key_server_scope
from services.subscription_links import key_panel_subscription_url
from services.tariffs.traffic_reset import month_start_ms, traffic_strategy
from settings.config import SUPERNODE
from utils.traffic_resources import traffic_resource_id


def _due(now: datetime, placements=None):
    """Выбирает активные ключи для смены режима или ежемесячного сброса."""
    start = month_start_ms(now)
    timestamp = int(now.timestamp() * 1000)
    return (
        select(Key)
        .join(Tariff, Tariff.id == Key.tariff_id)
        .where(
            Key.is_frozen.is_not(True),
            or_(
                (Key.expiry_time < 10**10) & (Key.expiry_time > timestamp // 1000),
                (Key.expiry_time <= 10**13) & (Key.expiry_time > timestamp),
                Key.expiry_time > timestamp * 1000,
            ),
            or_(
                Key.traffic_reset_state["pending"].as_boolean().is_(True),
                and_(
                    Key.server_id.in_(placements) if placements is not None else True,
                    Tariff.monthly_traffic_reset.is_(True),
                    func.coalesce(Key.current_traffic_limit, Key.selected_traffic_limit, Tariff.traffic_limit, 0) > 0,
                    or_(
                        (Key.created_at < 10**10) & (Key.created_at < start // 1000),
                        (Key.created_at >= 10**10) & (Key.created_at < start),
                        (Key.created_at > 10**13) & (Key.created_at < start * 1000),
                    ),
                    or_(
                        Key.last_tariff_change_at.is_(None),
                        Key.last_tariff_change_at < datetime.fromtimestamp(start / 1000, UTC).replace(tzinfo=None),
                    ),
                    func.coalesce(Key.traffic_reset_state["completed"].as_string(), "") != now.strftime("%Y-%m"),
                ),
            ),
        )
    )


async def reset_monthly_key(session, email: str, servers: dict, now: datetime) -> None:
    """Применяет смену режима или сбрасывает оставшиеся счётчики 3x-ui."""
    key = await session.scalar(_due(now).where(Key.email == email).with_for_update(of=Key, skip_locked=True))
    if not key:
        return
    tariff = await session.get(Tariff, key.tariff_id)
    if not tariff:
        return
    scope = await resolve_key_server_scope(session, key, servers_map=servers)
    nodes = resolve_tariff_servers(
        scope.servers, tariff.to_dict(), binding_scope=scope.binding_scope, selected_server=scope.selected_server
    )
    month = now.strftime("%Y-%m")
    previous = key.traffic_reset_state or {}
    if previous.get("pending"):
        if not nodes:
            return
        urls = remnawave_api_urls(nodes)
        if len(urls) > 1:
            logger.warning("[Traffic] Неоднозначная панель подписки {}", key.client_id)
            return
        if urls:

            async def apply_strategy(api):
                return await api.update_user(
                    uuid=key.client_id,
                    lookup_username=email,
                    status=None,
                    traffic_limit_bytes=None,
                    traffic_limit_strategy=traffic_strategy(tariff),
                )

            updated = await with_remnawave_api(
                session,
                key.server_id,
                apply_strategy,
                api_url=urls.pop(),
                fallback_any=False,
                client_id=key.client_id,
                username=email,
                subscription_url=key_panel_subscription_url(key),
            )
            if updated is not True:
                logger.warning("[Traffic] Не подтверждена смена режима {}", key.client_id)
                return
        key.traffic_reset_state = {"completed": previous.get("completed")}
        return
    done = set(previous.get("resources", [])) if previous.get("month") == month else set()
    required = {}
    confirmed = set()
    for server in nodes:
        if str(server.get("panel_type") or "3x-ui").lower() != "3x-ui":
            continue
        url = server["api_url"]
        inbound = int(server["inbound_id"])
        username = f"{email}_{server['server_name'].lower()}" if SUPERNODE else email
        resource = traffic_resource_id("3x-ui", url, inbound, username)
        required[resource] = (url, inbound, username, server.get("server_name"))
    for resource, (url, inbound, username, name) in required.items():
        if resource in done:
            continue
        try:
            if await _reset_xui_traffic(url, inbound, username, key.client_id) is not True:
                raise RuntimeError("Панель не подтвердила сброс")
        except Exception as exc:
            logger.warning("[Traffic] Не сброшен трафик {} на {}: {}", key.client_id, name, exc)
            continue
        done.add(resource)
        confirmed.update((resource, traffic_resource_id("3x-ui", url, None, username)))
    if not required:
        return
    if confirmed:
        await reset_traffic_notification_state(session, UserId(key.user_id), key.client_id, confirmed)
    key.traffic_reset_state = (
        {"completed": month} if required.keys() <= done else {"month": month, "resources": sorted(done)}
    )


async def reset_monthly_traffic(sessionmaker) -> None:
    """Обходит по страницам только ожидающие обработки ключи."""
    async with sessionmaker() as session:
        servers = await get_servers(session, include_enabled=True)
    placements = {
        str(ref)
        for cluster, nodes in servers.items()
        for node in nodes
        if node.get("enabled") and str(node.get("panel_type") or "3x-ui").lower() == "3x-ui"
        for ref in (cluster, node.get("server_name"), node.get("server_id"))
        if ref
    }
    cursor = ""
    while True:
        async with sessionmaker() as session:
            query = _due(datetime.now(UTC), placements).with_only_columns(Key.email)
            emails = list(await session.scalars(query.where(Key.email > cursor).order_by(Key.email).limit(100)))
        if not emails:
            return
        for email in emails:
            try:
                async with sessionmaker() as session:
                    await reset_monthly_key(session, email, servers, datetime.now(UTC))
                    await session.commit()
            except Exception:
                logger.exception("[Traffic] Ошибка ежемесячного сброса для {}", email)
        cursor = emails[-1]


async def monthly_traffic_loop(_bot, sessionmaker) -> None:
    """Выполняет пропущенные сбросы и повторяет попытки после сбоев панели."""
    while True:
        try:
            await reset_monthly_traffic(sessionmaker)
        except Exception:
            logger.exception("[Traffic] Ошибка проверки месячных лимитов")
        await asyncio.sleep(300)
