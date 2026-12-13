import asyncio

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from database import get_key_details, get_servers
from logger import logger
from panels._3xui import get_xui_instance, toggle_client
from panels.remnawave_runtime import remnawave_api
from services.subscription_links import key_panel_subscription_url
from settings.config import REMNAWAVE_LOGIN, REMNAWAVE_PASSWORD, REMNAWAVE_TOKEN_LOGIN_ENABLED, SUPERNODE


async def toggle_client_on_cluster(
    cluster_id: str,
    email: str,
    client_id: str,
    enable: bool = True,
    session: AsyncSession = None,
) -> dict[str, Any]:
    """Меняет состояние клиента с подтверждением всех панелей."""
    try:
        if session is None:
            raise ValueError("Не передана сессия для изменения состояния подписки")
        servers = await get_servers(session)
        cluster = servers.get(cluster_id)
        if not cluster:
            cluster = [
                server
                for server_list in servers.values()
                for server in server_list
                if server.get("server_name", "").lower() == cluster_id.lower()
            ]
        if not cluster:
            raise ValueError(f"Кластер или сервер с ID/именем '{cluster_id}' не найден.")
        subscription_url = None
        if any(str(server.get("panel_type", "")).lower() == "remnawave" for server in cluster):
            key = await get_key_details(session, email)
            if key:
                if key.get("client_id") != client_id:
                    raise ValueError("Идентификатор сохранённой подписки изменился")
                subscription_url = key_panel_subscription_url(key, email)

        async def toggle_one(server):
            name = server.get("server_name", "unknown")
            try:
                api_url = str(server.get("api_url") or "").strip().rstrip("/")
                if not api_url:
                    raise ValueError("Не задан адрес панели")
                panel_type = server.get("panel_type", "3x-ui").lower()
                if panel_type == "3x-ui":
                    inbound_id = int(server.get("inbound_id") or 0)
                    if inbound_id <= 0:
                        raise ValueError("Не задан корректный inbound")
                    xui = await get_xui_instance(api_url)
                    unique_email = f"{email}_{name.lower()}" if SUPERNODE else email
                    confirmed = await toggle_client(xui, inbound_id, unique_email, client_id, enable)
                elif panel_type == "remnawave":
                    async with remnawave_api(api_url) as api:
                        if subscription_url:
                            api.bind_subscription(client_id, email, subscription_url)
                        if not REMNAWAVE_TOKEN_LOGIN_ENABLED and not await api.login(
                            REMNAWAVE_LOGIN, REMNAWAVE_PASSWORD
                        ):
                            raise ValueError("Авторизация не удалась")
                        method = api.enable_user if enable else api.disable_user
                        try:
                            await method(client_id, username=email)
                        except Exception as exc:
                            logger.warning(f"[Cluster Toggle] {name}: проверяем состояние после ошибки команды: {exc}")
                        user = await api.get_user_by_uuid(client_id, username=email)
                        user_uuid = (user.get("vlessUuid") or user.get("uuid")) if isinstance(user, dict) else None
                        confirmed = (
                            isinstance(user_uuid, str)
                            and bool(user_uuid.strip())
                            and isinstance(client_id, str)
                            and (
                                user_uuid.strip().lower() == client_id.strip().lower()
                                or (subscription_url and api._matches_subscription_binding(client_id, user))
                            )
                            and user.get("status") == ("ACTIVE" if enable else "DISABLED")
                        )
                else:
                    raise ValueError(f"Неизвестный тип панели '{panel_type}'")
                return name, confirmed is True
            except Exception as exc:
                logger.warning(f"[Cluster Toggle] {name}: изменение состояния не подтверждено: {exc}")
                return name, False

        groups = {}
        for index, server in enumerate(cluster):
            panel_type = str(server.get("panel_type", "3x-ui")).lower()
            api_url = str(server.get("api_url") or "").strip().rstrip("/")
            target = ("remnawave", api_url) if panel_type == "remnawave" and api_url else ("server", index)
            groups.setdefault(target, []).append(server)
        targets = list(groups.values())
        confirmations = await asyncio.gather(*(toggle_one(group[0]) for group in targets))
        results = {
            server.get("server_name", "unknown"): confirmed
            for group, (_, confirmed) in zip(targets, confirmations, strict=True)
            for server in group
        }
        success = all(confirmed for _, confirmed in confirmations)
        logger.info(f"[Cluster Toggle] Клиент {email}, enable={enable}, подтверждено={success}: {results}")
        return {"status": "success" if success else "error", "results": results}
    except Exception as exc:
        logger.error(f"[Cluster Toggle] Ошибка изменения состояния клиента {email}: {exc}")
        return {"status": "error", "error": str(exc)}
