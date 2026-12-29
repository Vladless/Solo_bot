import asyncio
import uuid

from datetime import datetime, timezone
from typing import Any

from aiogram import F, types
from aiogram.types import CallbackQuery
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.bootstrap import MODES_CONFIG
from database import get_servers
from database.access.resolution import UserId, panel_identity_fields
from database.keys import invalidate_key_details, update_key_link
from database.models import Key, Server, Tariff, User
from filters.admin import IsAdminFilter
from logger import logger
from panels import remnawave as remnawave_panel
from panels._3xui import _get_inbound_cached, _panel_request, get_inbound_node, get_xui_instance
from services.cluster_access import is_server_configured, resolve_tariff_servers
from services.hwid_limits import saved_device_limit, sync_user_limits
from services.operations import create_client_on_server
from services.operations.aggregated_links import make_aggregated_link
from services.subscription_links import (
    key_panel_subscription_url,
    panel_subscription_short_uuid,
    preserve_saved_public_link,
)
from settings.config import (
    PUBLIC_LINK,
    REMNAWAVE_LOGIN,
    REMNAWAVE_PASSWORD,
    USE_COUNTRY_SELECTION,
)
from utils.backup import create_backup_and_send_to_admins

from ..panel.headers import menu_text, quote, section
from ..panel.keyboard import build_admin_back_kb
from .base import router
from .keyboard import AdminClusterCallback, build_availability_kb, build_sync_cluster_kb


SYNC_CONCURRENCY = 200


async def _fetch_all_panel_uuids(remna: "remnawave_panel.RemnawaveAPI", subscriptions: list | None = None) -> set[str]:
    uuids: set[str] = set()
    observed_uuids: set[str] = set()
    expected_total = None
    bound_subscriptions: dict[str, list[str]] = {}
    for key in subscriptions or []:
        client_id = str(key["client_id"])
        username = key.get("email")
        remna.bind_subscription(client_id, username, key_panel_subscription_url(key))
        if username:
            bound_subscriptions.setdefault(username, []).append(client_id)
    page_size = 1000
    start = 0

    while True:
        try:
            r = await remna._request("GET", "/users", params={"size": page_size, "start": start})
        except Exception as e:
            logger.error(f"[Sync] GET /users error at start={start}: {e}")
            raise ValueError("Не удалось получить полный список клиентов Remnawave") from e

        if r.status_code != 200:
            logger.error(f"[Sync] GET /users returned {r.status_code}: {r.text[:200]}")
            raise ValueError("Не удалось получить полный список клиентов Remnawave")

        try:
            raw = r.json()
        except Exception as e:
            logger.error(f"[Sync] GET /users JSON parse error: {e}")
            raise ValueError("Некорректный список клиентов Remnawave") from e

        body = (raw.get("response") or raw.get("data") or raw) if isinstance(raw, dict) else None
        users = body.get("users") if isinstance(body, dict) else None
        total = body.get("total") if isinstance(body, dict) else None
        if not isinstance(users, list) or type(total) is not int or total < 0:
            raise ValueError("Некорректный список клиентов Remnawave")
        if expected_total is None:
            expected_total = total
        elif total != expected_total:
            raise ValueError("Список клиентов Remnawave изменился во время чтения")
        if total < start + len(users):
            raise ValueError("Некорректное число клиентов Remnawave")

        if not users:
            if total > start:
                raise ValueError("Получен неполный список клиентов Remnawave")
            break

        for u in users:
            if not isinstance(u, dict):
                raise ValueError("Некорректные данные клиента Remnawave")
            uid = u.get("vlessUuid") or u.get("uuid")
            if not isinstance(uid, str) or not uid.strip():
                raise ValueError("UUID клиента Remnawave не получен")
            uid = uid.lower()
            if uid in observed_uuids:
                raise ValueError("Повторяющийся клиент в списке Remnawave")
            observed_uuids.add(uid)
            uuids.add(uid)
            for client_id in bound_subscriptions.get(u.get("username"), []):
                if remna._matches_subscription_binding(client_id, u):
                    uuids.add(client_id)

        start += len(users)
        if total and start >= total:
            break
        if not total and len(users) < page_size:
            break

    return uuids


def _allowed_sync_servers(
    key,
    tariff: dict | None,
    cluster_servers: list[dict],
    use_country_selection: bool,
    *,
    binding_scope: list[dict] | None = None,
) -> list[dict]:
    """Определяет разрешённые тарифом серверы синхронизации."""
    if not key.get("tariff_id") or not tariff or tariff.get("id") != key["tariff_id"]:
        return []
    allowed = resolve_tariff_servers(
        cluster_servers,
        tariff,
        binding_scope=binding_scope,
        selected_server=str(key.get("server_id") or "") if use_country_selection else None,
    )
    return allowed if all(is_server_configured(server) for server in allowed) else []


def _compute_user_fields(
    key,
    tariff: dict | None,
    cluster_servers: list[dict],
    use_country_selection: bool,
    *,
    binding_scope: list[dict] | None = None,
    api_url: str | None = None,
) -> tuple[int, int, str | None, list[str]]:
    traffic_limit_bytes = 0
    hwid_limit = 0

    current_device_limit_from_key = key.get("current_device_limit")
    current_traffic_limit_gb_from_key = key.get("current_traffic_limit")
    selected_device_limit_from_key = key.get("selected_device_limit")
    selected_traffic_limit_gb_from_key = key.get("selected_traffic_limit")

    if tariff:
        if current_traffic_limit_gb_from_key is not None:
            traffic_limit_bytes = int(current_traffic_limit_gb_from_key * 1024**3)
        elif selected_traffic_limit_gb_from_key is not None:
            traffic_limit_bytes = int(selected_traffic_limit_gb_from_key * 1024**3)
        elif tariff.get("traffic_limit") is not None:
            traffic_limit_bytes = int(tariff.get("traffic_limit") * 1024**3)

        if current_device_limit_from_key is not None:
            hwid_limit = int(current_device_limit_from_key)
        elif selected_device_limit_from_key is not None:
            hwid_limit = int(selected_device_limit_from_key)
        else:
            hwid_limit = int(tariff.get("device_limit") or 0)

    expire_iso: str | None = None
    if key.get("expiry_time"):
        expire_iso = datetime.utcfromtimestamp(key["expiry_time"] / 1000).replace(tzinfo=timezone.utc).isoformat()

    filtered_servers = _allowed_sync_servers(
        key, tariff, cluster_servers, use_country_selection, binding_scope=binding_scope
    )
    if api_url is not None:
        panel_url = api_url.strip().rstrip("/")
        filtered_servers = [
            server
            for server in filtered_servers
            if str(server.get("api_url") or "").strip().rstrip("/") == panel_url
            and str(server.get("panel_type") or "").lower() == "remnawave"
        ]
    inbound_ids = list(dict.fromkeys(s["inbound_id"] for s in filtered_servers if s.get("inbound_id")))

    return traffic_limit_bytes, hwid_limit, expire_iso, inbound_ids


@router.callback_query(AdminClusterCallback.filter(F.action == "availability"), IsAdminFilter())
async def handle_cluster_availability(
    callback_query: types.CallbackQuery,
    callback_data: AdminClusterCallback,
    session: Any,
):
    from panels.remnawave_runtime import remnawave_api

    cluster_name = callback_data.data
    servers = await get_servers(session)
    cluster_servers = servers.get(cluster_name, [])

    if not cluster_servers:
        await callback_query.message.edit_text(
            text=menu_text("Синхронизация", f"Кластер '{cluster_name}' не содержит серверов.")
        )
        return

    await callback_query.message.edit_text(
        text=(
            menu_text(
                "Синхронизация",
                f"🖥️ Проверка доступности серверов для кластера {cluster_name}.",
                quote("Это может занять до 1 минуты, пожалуйста, подождите..."),
            )
        )
    )

    total_online_users = 0
    lines: list[str] = []

    for server in cluster_servers:
        server_name = server["server_name"]
        panel_type = server.get("panel_type", "3x-ui").lower()
        prefix = "[3x]" if panel_type == "3x-ui" else "[Re]"

        try:
            if panel_type == "3x-ui":
                xui = await get_xui_instance(server["api_url"])
                inbound_id = int(server["inbound_id"])
                online_clients = await _panel_request(xui, "panel/api/clients/onlines", method="POST", data={}) or []
                inbound = await _get_inbound_cached(xui, inbound_id, refresh=True)
                inbound_emails = {client.email for client in inbound.settings.clients}
                online_inbound_users = len(set(online_clients) & inbound_emails)

                total_online_users += online_inbound_users
                lines.append(f"🌍 <b>{prefix} {server_name}</b> — {online_inbound_users} онлайн")

                node = await get_inbound_node(xui, server["api_url"], inbound_id)
                if node:
                    node_name = str(node.get("name") or "узел")
                    node_address = str(node.get("address") or "").strip() or "адрес не задан"
                    node_status = str(node.get("status") or "unknown").lower()
                    mark = "🔴 " if node_status == "offline" or not node.get("enable", True) else ""
                    lines.append(f"  ↳ {mark}{node_name} ({node_address})")

            elif panel_type == "remnawave":
                server_inbound_id = server.get("inbound_id")
                if not server_inbound_id:
                    raise Exception("Не указан inbound_id сервера")

                async with remnawave_api(server["api_url"]) as remna:
                    nodes_data = await remna.get_all_nodes_with_online(
                        username=REMNAWAVE_LOGIN,
                        password=REMNAWAVE_PASSWORD,
                        inbound_id=server_inbound_id,
                    )

                    if nodes_data.get("error"):
                        raise Exception(nodes_data["error"])

                    online_remna_users = nodes_data["total_online"]
                    total_online_users += online_remna_users

                    nodes_info = nodes_data["nodes"]
                    lines.append(f"🌍 <b>{prefix} {server_name}</b> — {online_remna_users} онлайн")
                    seen = set()
                    unique_nodes = []
                    for node_info in nodes_info:
                        node_name = node_info.get("name", "Unknown")
                        if node_name in seen:
                            continue
                        seen.add(node_name)
                        unique_nodes.append(node_info)

                    unique_nodes.sort(key=lambda n: n.get("online_users", 0), reverse=True)

                    for node_info in unique_nodes:
                        node_name = node_info.get("name", "Unknown")
                        country_code = node_info.get("country_code", "Unknown")
                        online_users = node_info.get("online_users", 0)

                        flag = (
                            "".join(chr(ord(c) + 127397) for c in country_code.upper())
                            if country_code != "Unknown" and len(country_code) == 2
                            else country_code
                        )
                        status = "🔴 " if not node_info.get("is_online", True) else ""
                        lines.append(f"  ↳ {status}{flag} ({node_name}): {online_users} онлайн")

        except Exception as e:
            error_text = str(e) or "Сервер недоступен"
            lines.append(f"❌ <b>{prefix} {server_name}</b> — {error_text}")

    result_text = menu_text(
        "Доступность серверов",
        f"Кластер <b>{cluster_name}</b>",
        quote("\n".join(lines)),
        quote(f"Всего онлайн: <b>{total_online_users}</b>"),
    )
    await callback_query.message.edit_text(
        text=result_text,
        reply_markup=build_availability_kb(cluster_name),
    )


@router.callback_query(AdminClusterCallback.filter(F.action == "backup"), IsAdminFilter())
async def handle_clusters_backup(
    callback_query: types.CallbackQuery,
    callback_data: AdminClusterCallback,
    session: Any,
):
    cluster_name = callback_data.data

    servers = await get_servers(session)
    cluster_servers = servers.get(cluster_name, [])

    for server in cluster_servers:
        if server.get("panel_type") == "remnawave":
            continue

        xui = await get_xui_instance(server["api_url"])
        await create_backup_and_send_to_admins(xui)

    text = menu_text(
        "Бэкап кластера",
        f"Готово: <b>{cluster_name}</b>",
        quote("Копии отправлены администраторам через боты панелей 3x-ui."),
    )

    await callback_query.message.edit_text(
        text=text,
        reply_markup=build_admin_back_kb("clusters"),
    )


@router.callback_query(AdminClusterCallback.filter(F.action == "sync"), IsAdminFilter())
async def handle_sync(
    callback_query: types.CallbackQuery,
    callback_data: AdminClusterCallback,
    session: Any,
):
    cluster_name = callback_data.data

    servers = await get_servers(session)
    cluster_servers = servers.get(cluster_name, [])

    await callback_query.message.edit_text(
        text=menu_text("Синхронизация", f"Кластер <b>{cluster_name}</b>"),
        reply_markup=build_sync_cluster_kb(cluster_servers, cluster_name),
    )


@router.callback_query(AdminClusterCallback.filter(F.action == "sync-server"), IsAdminFilter())
async def handle_sync_server(
    callback_query: types.CallbackQuery,
    callback_data: AdminClusterCallback,
    session: AsyncSession,
):
    from panels.remnawave_runtime import remnawave_api
    from services.tariffs.traffic_reset import traffic_strategy

    server_name = callback_data.data

    try:
        server_result = await session.execute(
            select(Server.cluster_name).where(Server.server_name == server_name).limit(1)
        )
        cluster_name = server_result.scalar()

        if not cluster_name:
            await callback_query.message.edit_text(
                text=menu_text("Синхронизация", f"❌ Сервер {server_name} не найден."),
                reply_markup=build_admin_back_kb("clusters"),
            )
            return

        use_country_selection = bool(MODES_CONFIG.get("COUNTRY_SELECTION_ENABLED", USE_COUNTRY_SELECTION))

        if use_country_selection:
            stmt = (
                select(
                    Server.api_url,
                    Server.inbound_id,
                    Server.server_name,
                    Server.panel_type,
                    Key.user_id,
                    User.tg_id.label("owner_tg_id"),
                    Key.client_id,
                    Key.email,
                    Key.key,
                    Key.expiry_time,
                    Key.tariff_id,
                    Key.server_id,
                    Key.remnawave_link,
                    Key.selected_device_limit,
                    Key.selected_traffic_limit,
                    Key.current_device_limit,
                    Key.current_traffic_limit,
                )
                .join(Key, Server.server_name == Key.server_id)
                .join(User, Key.user_id == User.id)
                .where(Server.server_name == server_name, Key.is_frozen.is_(False))
            )
        else:
            stmt = (
                select(
                    Server.api_url,
                    Server.inbound_id,
                    Server.server_name,
                    Server.panel_type,
                    Key.user_id,
                    User.tg_id.label("owner_tg_id"),
                    Key.client_id,
                    Key.email,
                    Key.key,
                    Key.expiry_time,
                    Key.tariff_id,
                    Key.server_id,
                    Key.remnawave_link,
                    Key.selected_device_limit,
                    Key.selected_traffic_limit,
                    Key.current_device_limit,
                    Key.current_traffic_limit,
                )
                .join(Key, Server.cluster_name == Key.server_id)
                .join(User, Key.user_id == User.id)
                .where(Server.server_name == server_name, Key.is_frozen.is_(False))
            )

        result = await session.execute(stmt)
        keys_to_sync = result.mappings().all()

        if not keys_to_sync:
            await callback_query.message.edit_text(
                text=menu_text("Синхронизация", f"❌ Нет ключей для синхронизации в сервере {server_name}."),
                reply_markup=build_admin_back_kb("clusters"),
            )
            return

        await callback_query.message.edit_text(
            text=menu_text(
                "Синхронизация",
                f"Сервер <b>{server_name}</b>",
                quote(f"🔑 Количество ключей: <b>{len(keys_to_sync)}</b>"),
            )
        )

        all_servers = await get_servers(session, include_enabled=True)
        cluster_servers = all_servers.get(cluster_name, [])
        binding_scope = [server for servers in all_servers.values() for server in servers]

        server_info = None
        for s in cluster_servers:
            if s.get("server_name") == server_name:
                server_info = s
                break

        tariff_ids = {key["tariff_id"] for key in keys_to_sync if key["tariff_id"]}
        tariffs_cache = {}
        if tariff_ids:
            tariffs_result = await session.execute(select(Tariff).where(Tariff.id.in_(tariff_ids)))
            tariffs_list = tariffs_result.scalars().all()
            tariffs_cache = {t.id: dict(t.__dict__) for t in tariffs_list}

        semaphore = asyncio.Semaphore(2)
        confirmed_count = 0
        failed_count = 0
        skipped_count = 0
        for key in keys_to_sync:
            try:
                tariff = tariffs_cache.get(key["tariff_id"]) if key["tariff_id"] else None
                allowed_servers = _allowed_sync_servers(
                    key,
                    tariff,
                    cluster_servers,
                    use_country_selection,
                    binding_scope=binding_scope,
                )
                target_server = next(
                    (server for server in allowed_servers if server.get("server_name") == server_name), None
                )
                if target_server is None or server_info is None or server_info.get("enabled") is False:
                    skipped_count += 1
                    logger.warning(
                        f"[Sync] Ключ {key['client_id']} пропущен: сервер {server_name} "
                        "не разрешён действующим тарифом или выключен"
                    )
                    continue

                panel_api_url = str(target_server.get("api_url") or "").strip().rstrip("/")
                if not panel_api_url or not target_server.get("inbound_id"):
                    skipped_count += 1
                    logger.warning(f"[Sync] Ключ {key['client_id']} пропущен: сервер {server_name} не настроен")
                    continue

                traffic_limit_bytes, hwid_limit, expire_iso, _ = _compute_user_fields(
                    key, tariff, cluster_servers, use_country_selection, binding_scope=binding_scope
                )

                if str(target_server.get("panel_type") or key["panel_type"]).lower() == "remnawave":
                    inbound_ids = list(
                        dict.fromkeys(
                            str(server["inbound_id"]).strip()
                            for server in allowed_servers
                            if str(server.get("panel_type") or "").lower() == "remnawave"
                            and str(server.get("api_url") or "").strip().rstrip("/") == panel_api_url
                            and str(server.get("inbound_id") or "").strip()
                        )
                    )
                    if not inbound_ids:
                        skipped_count += 1
                        logger.warning(f"[Sync] Ключ {key['client_id']} пропущен: разрешённые squads не определены")
                        continue

                    async with remnawave_api(panel_api_url) as remna:
                        if not await remna.login(REMNAWAVE_LOGIN, REMNAWAVE_PASSWORD):
                            logger.error(f"Не удалось авторизоваться в Remnawave для сервера {server_name}")
                            failed_count += 1
                            continue

                        _ptg, _pemail = await panel_identity_fields(session, UserId(key["user_id"]))
                        remna.bind_subscription(key["client_id"], key.get("email"), key_panel_subscription_url(key))
                        success = await sync_user_limits(
                            remna,
                            uuid=key["client_id"],
                            lookup_username=key.get("email"),
                            expire_at=expire_iso,
                            telegram_id=_ptg,
                            email=_pemail or None,
                            active_user_inbounds=inbound_ids,
                            traffic_limit_strategy=traffic_strategy(tariff),
                            traffic_limit_bytes=traffic_limit_bytes,
                            hwid_device_limit=saved_device_limit(key, tariff),
                        )

                        if success:
                            await session.execute(
                                update(Key)
                                .where(Key.user_id == key["user_id"], Key.client_id == key["client_id"])
                                .values(location_revision=str(uuid.uuid4()))
                            )
                            try:
                                sub = await remna.get_subscription_by_username(key["email"])
                                if sub:
                                    new_remnawave_link = sub.get("subscriptionUrl")

                                    if new_remnawave_link:
                                        key_value = await make_aggregated_link(
                                            session=session,
                                            cluster_all=allowed_servers,
                                            cluster_id=cluster_name,
                                            email=key["email"],
                                            client_id=key["client_id"],
                                            tg_id=UserId(key["user_id"]),
                                            remna_link_override=None,
                                            plan=tariff,
                                        )
                                        key_value = preserve_saved_public_link(
                                            key_value, key.get("key"), key["email"], PUBLIC_LINK
                                        )

                                        await session.execute(
                                            update(Key)
                                            .where(Key.user_id == key["user_id"], Key.client_id == key["client_id"])
                                            .values(remnawave_link=new_remnawave_link, key=key_value)
                                        )
                                        logger.info(f"[Sync] Обновлена ссылка для {key['email']}: {new_remnawave_link}")
                            except Exception as e:
                                logger.warning(f"[Sync] Не удалось получить ссылку для {key['email']}: {e}")

                        if not success:
                            raise ValueError(
                                "Обновление Remnawave не подтверждено; существующий ключ сохранён. "
                                "Для восстановления используйте синхронизацию кластера."
                            )
                else:
                    confirmed = await create_client_on_server(
                        target_server,
                        UserId(key["user_id"]),
                        key["client_id"],
                        key["email"],
                        key["expiry_time"],
                        semaphore,
                        plan=key["tariff_id"],
                        session=session,
                        total_traffic_limit_bytes=traffic_limit_bytes,
                        device_limit_value=hwid_limit,
                    )
                    if confirmed is not True:
                        raise ValueError(f"Синхронизация ключа {key['client_id']} не подтверждена")
                    await asyncio.sleep(0.6)
                confirmed_count += 1
            except Exception as e:
                failed_count += 1
                logger.error(f"Ошибка при синхронизации ключа {key['client_id']} в сервер {server_name}: {e}")

        if failed_count:
            result_text = "⚠️ Синхронизация завершена с ошибками."
        elif confirmed_count:
            result_text = "✅ Ключи синхронизированы."
        else:
            result_text = "ℹ️ Все ключи пропущены."
        await callback_query.message.edit_text(
            text=menu_text(
                "Синхронизация",
                f"Сервер <b>{server_name}</b>",
                result_text,
                section(
                    "📊 Итог",
                    f"Подтверждено: {confirmed_count}",
                    f"Ошибок: {failed_count}",
                    f"Пропущено: {skipped_count}",
                ),
            ),
            reply_markup=build_admin_back_kb("clusters"),
        )
    except Exception as e:
        logger.error(f"Ошибка синхронизации ключей для сервера {server_name}: {e}")
        await callback_query.message.edit_text(
            text=menu_text("Синхронизация", f"❌ Не удалось синхронизировать: {e}"),
            reply_markup=build_admin_back_kb("clusters"),
        )


@router.callback_query(AdminClusterCallback.filter(F.action == "sync-cluster"), IsAdminFilter())
async def handle_sync_cluster(
    callback_query: CallbackQuery,
    callback_data: AdminClusterCallback,
    session: AsyncSession,
):
    from services.tariffs.traffic_reset import traffic_strategy

    cluster_name = callback_data.data

    try:
        servers = await get_servers(session, include_enabled=True)
        cluster_servers = servers.get(cluster_name, [])
        binding_scope = [server for group in servers.values() for server in group]
        enabled_servers = [server for server in cluster_servers if server.get("enabled") is True]

        if not enabled_servers:
            await callback_query.message.edit_text(
                text=menu_text("Синхронизация", f"❌ В кластере {cluster_name} нет включённых серверов."),
                reply_markup=build_admin_back_kb("clusters"),
            )
            return

        use_country_selection = bool(MODES_CONFIG.get("COUNTRY_SELECTION_ENABLED", USE_COUNTRY_SELECTION))

        if use_country_selection:
            server_names = [s.get("server_name") for s in cluster_servers if s.get("server_name")]
            if not server_names:
                await callback_query.message.edit_text(
                    text=menu_text("Синхронизация", f"❌ В кластере {cluster_name} нет серверов."),
                    reply_markup=build_admin_back_kb("clusters"),
                )
                return
            result = await session.execute(
                select(
                    Key.user_id,
                    User.tg_id.label("owner_tg_id"),
                    Key.client_id,
                    Key.email,
                    Key.key,
                    Key.expiry_time,
                    Key.remnawave_link,
                    Key.tariff_id,
                    Key.server_id,
                    Key.selected_device_limit,
                    Key.selected_traffic_limit,
                    Key.current_device_limit,
                    Key.current_traffic_limit,
                )
                .join(User, Key.user_id == User.id)
                .where(Key.server_id.in_(server_names), Key.is_frozen.is_(False))
            )
        else:
            result = await session.execute(
                select(
                    Key.user_id,
                    User.tg_id.label("owner_tg_id"),
                    Key.client_id,
                    Key.email,
                    Key.key,
                    Key.expiry_time,
                    Key.remnawave_link,
                    Key.tariff_id,
                    Key.server_id,
                    Key.selected_device_limit,
                    Key.selected_traffic_limit,
                    Key.current_device_limit,
                    Key.current_traffic_limit,
                )
                .join(User, Key.user_id == User.id)
                .where(Key.server_id == cluster_name, Key.is_frozen.is_(False))
            )

        keys_to_sync = result.mappings().all()

        if not keys_to_sync:
            await callback_query.message.edit_text(
                text=menu_text("Синхронизация", f"❌ Нет ключей для синхронизации в кластере {cluster_name}."),
                reply_markup=build_admin_back_kb("clusters"),
            )
            return
        remnawave_api_urls = {
            str(server.get("api_url") or "").strip().rstrip("/")
            for server in enabled_servers
            if str(server.get("panel_type") or "").lower() == "remnawave"
        }
        only_remnawave = (
            all(str(server.get("panel_type") or "").lower() == "remnawave" for server in enabled_servers)
            and len(remnawave_api_urls) == 1
            and "" not in remnawave_api_urls
        )

        await callback_query.message.edit_text(
            text=menu_text(
                "Синхронизация",
                f"Кластер <b>{cluster_name}</b>",
                quote(f"🔑 Количество ключей: <b>{len(keys_to_sync)}</b>"),
            )
        )

        tariff_ids = {key["tariff_id"] for key in keys_to_sync if key["tariff_id"]}
        tariffs_cache = {}
        if tariff_ids:
            tariffs_result = await session.execute(select(Tariff).where(Tariff.id.in_(tariff_ids)))
            tariffs_list = tariffs_result.scalars().all()
            tariffs_cache = {t.id: dict(t.__dict__) for t in tariffs_list}

        stats = {"updated": 0, "created": 0, "failed": 0, "skipped": 0, "done": 0}
        if only_remnawave:
            total_keys = len(keys_to_sync)

            api_url = enabled_servers[0]["api_url"]
            remna = remnawave_panel.RemnawaveAPI(api_url)
            login_ok = await remna.login(REMNAWAVE_LOGIN, REMNAWAVE_PASSWORD)
            if not login_ok:
                await callback_query.message.edit_text(
                    text=menu_text(
                        "Синхронизация", f"❌ Не удалось авторизоваться в Remnawave для кластера {cluster_name}."
                    ),
                    reply_markup=build_admin_back_kb("clusters"),
                )
                return

            try:
                await callback_query.message.edit_text(
                    text=(
                        menu_text(
                            "Синхронизация",
                            f"Кластер <b>{cluster_name}</b>",
                            quote(f"🔑 Ключей в БД: <b>{total_keys}</b>"),
                            quote("Забираю список клиентов с панели…"),
                        )
                    )
                )
                panel_uuids = await _fetch_all_panel_uuids(remna, keys_to_sync)
                logger.info(f"[Sync] В панели {cluster_name}: {len(panel_uuids)} юзеров")

                to_update: list = []
                to_create: list = []
                for key in keys_to_sync:
                    if str(key["client_id"]) in panel_uuids:
                        to_update.append(key)
                    else:
                        to_create.append(key)

                logger.info(f"[Sync] {cluster_name}: к update={len(to_update)}, к create={len(to_create)}")

                semaphore = asyncio.Semaphore(SYNC_CONCURRENCY)
                pending_db_updates: list[dict] = []
                pending_revisions: list[dict] = []
                pending_lock = asyncio.Lock()

                async def process_update(key):
                    async with semaphore:
                        try:
                            tariff = tariffs_cache.get(key["tariff_id"]) if key["tariff_id"] else None
                            traffic_limit_bytes, _hwid_limit, expire_iso, inbound_ids = _compute_user_fields(
                                key,
                                tariff,
                                cluster_servers,
                                use_country_selection,
                                binding_scope=binding_scope,
                                api_url=api_url,
                            )

                            if not inbound_ids:
                                stats["skipped"] += 1
                                logger.warning(
                                    f"[Sync] Пропуск {key.get('email')}: не найдены разрешённые инбаунды "
                                    f"для тарифа {key.get('tariff_id')} в кластере {cluster_name}"
                                )
                                return

                            _ptg, _pemail = await panel_identity_fields(session, UserId(key["user_id"]))
                            success = await sync_user_limits(
                                remna,
                                uuid=key["client_id"],
                                lookup_username=key.get("email"),
                                expire_at=expire_iso,
                                telegram_id=_ptg,
                                email=_pemail or None,
                                active_user_inbounds=inbound_ids,
                                traffic_limit_strategy=traffic_strategy(tariff),
                                traffic_limit_bytes=traffic_limit_bytes,
                                hwid_device_limit=saved_device_limit(key, tariff),
                            )

                            if not success:
                                stats["failed"] += 1
                                logger.warning(f"[Sync] update_user failed for {key.get('email')}")
                                return

                            async with pending_lock:
                                pending_revisions.append(key)

                            sub = await remna.get_subscription_by_username(key["email"])
                            new_link = sub.get("subscriptionUrl") if sub else None

                            stats["updated"] += 1
                            if new_link:
                                async with pending_lock:
                                    pending_db_updates.append({
                                        "key": key,
                                        "tariff": tariff,
                                        "new_link": new_link,
                                    })
                        except Exception as e:
                            stats["failed"] += 1
                            logger.error(f"[Sync] update error for {key.get('email')}: {e}")
                        finally:
                            stats["done"] += 1

                async def process_create(key):
                    async with semaphore:
                        try:
                            tariff = tariffs_cache.get(key["tariff_id"]) if key["tariff_id"] else None
                            traffic_limit_bytes, hwid_limit, expire_iso, inbound_ids = _compute_user_fields(
                                key,
                                tariff,
                                cluster_servers,
                                use_country_selection,
                                binding_scope=binding_scope,
                                api_url=api_url,
                            )

                            if not inbound_ids:
                                stats["skipped"] += 1
                                logger.warning(
                                    f"[Sync] Пропуск {key.get('email')}: не найдены разрешённые инбаунды "
                                    f"для тарифа {key.get('tariff_id')} в кластере {cluster_name}"
                                )
                                return

                            if not expire_iso:
                                stats["failed"] += 1
                                logger.warning(f"[Sync] create {key.get('email')}: no expiry_time")
                                return

                            payload = {
                                "uuid": str(key["client_id"]),
                                "username": key["email"],
                                "expireAt": expire_iso,
                                "status": "ACTIVE",
                                "trafficLimitStrategy": traffic_strategy(tariff),
                                "trafficLimitBytes": traffic_limit_bytes,
                                "hwidDeviceLimit": hwid_limit,
                                "activeInternalSquads": inbound_ids,
                            }
                            _ptg, _pemail = await panel_identity_fields(session, UserId(key["user_id"]))
                            if _ptg is not None:
                                payload["telegramId"] = _ptg
                            if _pemail:
                                payload["email"] = _pemail
                            short_uuid = panel_subscription_short_uuid(
                                key_panel_subscription_url(key), key.get("email")
                            )
                            if short_uuid:
                                payload["shortUuid"] = short_uuid

                            r = await remna._request("POST", "/users", json=remna._normalize_user_payload(payload))
                            if r.status_code not in (200, 201):
                                stats["failed"] += 1
                                logger.warning(
                                    f"[Sync] create failed for {key.get('email')}: {r.status_code} {r.text[:200]}"
                                )
                                return

                            async with pending_lock:
                                pending_revisions.append(key)

                            sub = await remna.get_subscription_by_username(key["email"])
                            new_link = sub.get("subscriptionUrl") if sub else None

                            stats["created"] += 1
                            if new_link:
                                async with pending_lock:
                                    pending_db_updates.append({
                                        "key": key,
                                        "tariff": tariff,
                                        "new_link": new_link,
                                    })
                        except Exception as e:
                            stats["failed"] += 1
                            logger.error(f"[Sync] create error for {key.get('email')}: {e}")
                        finally:
                            stats["done"] += 1

                async def progress_loop():
                    while True:
                        await asyncio.sleep(3)
                        done = stats["done"]
                        if total_keys == 0:
                            return
                        percent = int((done / total_keys) * 100)
                        bar = "█" * (percent // 5) + "░" * (20 - percent // 5)
                        try:
                            await callback_query.message.edit_text(
                                text=(
                                    menu_text(
                                        "Синхронизация",
                                        f"Кластер <b>{cluster_name}</b>",
                                        section(
                                            "🔑 План",
                                            f"Всего: {total_keys}",
                                            f"Обновить: {len(to_update)}",
                                            f"Создать: {len(to_create)}",
                                        ),
                                        section(
                                            "⏳ Прогресс", f"Готово: {done}/{total_keys}", f"Доля: {percent}%", bar
                                        ),
                                        section(
                                            "📊 Итог",
                                            f"Обновлено: {stats['updated']}",
                                            f"Создано: {stats['created']}",
                                            f"Ошибок: {stats['failed']}",
                                            f"Пропущено: {stats['skipped']}",
                                        ),
                                    )
                                )
                            )
                        except Exception:
                            pass

                progress_task = asyncio.create_task(progress_loop())
                try:
                    tasks = [process_update(k) for k in to_update] + [process_create(k) for k in to_create]
                    await asyncio.gather(*tasks, return_exceptions=True)
                finally:
                    progress_task.cancel()
                    try:
                        await progress_task
                    except (asyncio.CancelledError, Exception):
                        pass

                logger.info(
                    f"[Sync] HTTP-фаза завершена: updated={stats['updated']}, "
                    f"created={stats['created']}, failed={stats['failed']}"
                )

                bulk_updates: list[dict] = []
                for item in pending_db_updates:
                    key = item["key"]
                    try:
                        key_value = await make_aggregated_link(
                            session=session,
                            cluster_all=_allowed_sync_servers(
                                key,
                                item["tariff"],
                                cluster_servers,
                                use_country_selection,
                                binding_scope=binding_scope,
                            ),
                            cluster_id=cluster_name,
                            email=key["email"],
                            client_id=key["client_id"],
                            tg_id=UserId(key["user_id"]),
                            remna_link_override=None,
                            plan=item["tariff"],
                        )
                        key_value = preserve_saved_public_link(key_value, key.get("key"), key["email"], PUBLIC_LINK)
                        bulk_updates.append({
                            "user_id": key["user_id"],
                            "client_id": key["client_id"],
                            "remnawave_link": item["new_link"],
                            "key": key_value,
                        })
                    except Exception as e:
                        logger.error(f"[Sync] make_aggregated_link error for {key.get('email')}: {e}")

                if bulk_updates:
                    try:
                        await session.run_sync(
                            lambda sync_session: sync_session.bulk_update_mappings(Key, bulk_updates)
                        )
                        logger.info(f"[Sync] Bulk: обновлено {len(bulk_updates)} ключей в БД")
                    except Exception as bulk_error:
                        logger.warning(f"[Sync] Bulk упал, fallback: {bulk_error}")
                        await session.rollback()

                        for upd in bulk_updates:
                            try:
                                await session.execute(
                                    update(Key)
                                    .where(
                                        Key.user_id == upd["user_id"],
                                        Key.client_id == upd["client_id"],
                                    )
                                    .values(remnawave_link=upd["remnawave_link"], key=upd["key"])
                                )
                            except Exception as e:
                                logger.error(f"[Sync] Fallback ошибка {upd['client_id']}: {e}")
                                await session.rollback()
                for key in pending_revisions:
                    await session.execute(
                        update(Key)
                        .where(Key.user_id == key["user_id"], Key.client_id == key["client_id"])
                        .values(location_revision=str(uuid.uuid4()))
                    )
            finally:
                await remna.aclose()

        else:
            semaphore = asyncio.Semaphore(2)
            for key in keys_to_sync:
                try:
                    tariff = tariffs_cache.get(key["tariff_id"]) if key["tariff_id"] else None
                    allowed_servers = _allowed_sync_servers(
                        key, tariff, cluster_servers, use_country_selection, binding_scope=binding_scope
                    )
                    allowed_remna_urls = {
                        str(server.get("api_url") or "").strip().rstrip("/")
                        for server in allowed_servers
                        if str(server.get("panel_type") or "").lower() == "remnawave"
                    }
                    if not allowed_servers or len(allowed_remna_urls) > 1 or "" in allowed_remna_urls:
                        stats["skipped"] += 1
                        logger.warning(
                            f"[Sync] Пропуск {key.get('email')}: не удалось однозначно определить "
                            f"разрешённые серверы тарифа {key.get('tariff_id')} в кластере {cluster_name}"
                        )
                        continue

                    traffic_limit_bytes, hwid_limit, expire_iso, _ = _compute_user_fields(
                        key, tariff, cluster_servers, use_country_selection, binding_scope=binding_scope
                    )
                    new_remnawave_link = key.get("remnawave_link")
                    confirmations = []
                    for server in allowed_servers:
                        if str(server.get("panel_type") or "").lower() != "3x-ui":
                            continue
                        try:
                            confirmations.append(
                                await create_client_on_server(
                                    server,
                                    UserId(key["user_id"]),
                                    key["client_id"],
                                    key["email"],
                                    key["expiry_time"],
                                    semaphore,
                                    session=session,
                                    total_traffic_limit_bytes=traffic_limit_bytes,
                                    device_limit_value=hwid_limit,
                                )
                            )
                        except Exception as e:
                            confirmations.append(False)
                            logger.warning(f"[Sync] Сервер {server['server_name']} недоступен для {key['email']}: {e}")
                    if allowed_remna_urls:
                        api_url = next(iter(allowed_remna_urls))
                        _, _, _, inbound_ids = _compute_user_fields(
                            key,
                            tariff,
                            cluster_servers,
                            use_country_selection,
                            binding_scope=binding_scope,
                            api_url=api_url,
                        )
                        remna = remnawave_panel.RemnawaveAPI(api_url)
                        try:
                            if not await remna.login(REMNAWAVE_LOGIN, REMNAWAVE_PASSWORD):
                                raise ValueError("Не удалось авторизоваться в Remnawave")
                            saved_panel_link = key_panel_subscription_url(key)
                            remna.bind_subscription(key["client_id"], key.get("email"), saved_panel_link)
                            existing = await remna.get_user_by_uuid(key["client_id"], username=key["email"])
                            _ptg, _pemail = await panel_identity_fields(session, UserId(key["user_id"]))
                            if existing:
                                if (
                                    str(existing.get("vlessUuid") or existing.get("uuid") or "")
                                    != str(key["client_id"])
                                    and not remna._matches_subscription_binding(key["client_id"], existing)
                                ) or existing.get("username") != key["email"]:
                                    raise ValueError("Клиент Remnawave не совпадает с подпиской")
                                confirmed = await sync_user_limits(
                                    remna,
                                    uuid=key["client_id"],
                                    lookup_username=key["email"],
                                    expire_at=expire_iso,
                                    telegram_id=_ptg,
                                    email=_pemail or None,
                                    active_user_inbounds=inbound_ids,
                                    traffic_limit_strategy=traffic_strategy(tariff),
                                    traffic_limit_bytes=traffic_limit_bytes,
                                    hwid_device_limit=saved_device_limit(key, tariff),
                                )
                            else:
                                payload = {
                                    "uuid": str(key["client_id"]),
                                    "username": key["email"],
                                    "expireAt": expire_iso,
                                    "status": "ACTIVE",
                                    "trafficLimitStrategy": traffic_strategy(tariff),
                                    "trafficLimitBytes": traffic_limit_bytes,
                                    "hwidDeviceLimit": hwid_limit,
                                    "activeInternalSquads": inbound_ids,
                                }
                                if _ptg is not None:
                                    payload["telegramId"] = _ptg
                                if _pemail:
                                    payload["email"] = _pemail
                                short_uuid = panel_subscription_short_uuid(saved_panel_link, key.get("email"))
                                if short_uuid:
                                    payload["shortUuid"] = short_uuid
                                created = await remna.create_user(payload)
                                confirmed = bool(
                                    isinstance(created, dict)
                                    and str(created.get("vlessUuid") or created.get("uuid") or "")
                                    == str(key["client_id"])
                                    and created.get("username") == key["email"]
                                )
                            if confirmed:
                                subscription = await remna.get_subscription_by_username(key["email"])
                                if subscription and subscription.get("subscriptionUrl"):
                                    new_remnawave_link = subscription["subscriptionUrl"]
                            confirmations.append(confirmed)
                        finally:
                            await remna.aclose()
                    if not confirmations or not all(result is True for result in confirmations):
                        raise ValueError("Синхронизация подтверждена не на всех разрешённых серверах")
                    await session.execute(
                        update(Key)
                        .where(Key.user_id == key["user_id"], Key.client_id == key["client_id"])
                        .values(location_revision=str(uuid.uuid4()))
                    )
                    if new_remnawave_link != key.get("remnawave_link"):
                        await session.execute(
                            update(Key)
                            .where(Key.user_id == key["user_id"], Key.client_id == key["client_id"])
                            .values(remnawave_link=new_remnawave_link)
                        )
                        await invalidate_key_details(key["email"])
                    key_value = await make_aggregated_link(
                        session=session,
                        cluster_all=allowed_servers,
                        cluster_id=key["server_id"],
                        email=key["email"],
                        client_id=key["client_id"],
                        tg_id=UserId(key["user_id"]),
                        plan=tariff,
                    )
                    key_value = preserve_saved_public_link(key_value, key.get("key"), key["email"], PUBLIC_LINK)
                    if key_value and key_value != key.get("key"):
                        await update_key_link(session, key["email"], key_value)
                    stats["updated"] += 1

                except Exception as e:
                    stats["failed"] += 1
                    logger.error(f"[Sync] Ошибка при обработке ключа {key['client_id']} в {cluster_name}: {e}")

        if stats["failed"]:
            result_text = "⚠️ Синхронизация завершена с ошибками."
        elif stats["skipped"]:
            result_text = "⚠️ Синхронизация завершена с пропусками."
        else:
            result_text = "✅ Готово."
        await callback_query.message.edit_text(
            text=(
                menu_text(
                    "Синхронизация",
                    result_text,
                    section(
                        "📊 Итог",
                        f"Кластер: {cluster_name}",
                        f"Ключей: {len(keys_to_sync)}",
                        f"Обновлено: {stats['updated']}",
                        f"Создано: {stats['created']}",
                        f"Ошибок: {stats['failed']}",
                        f"Пропущено: {stats['skipped']}",
                    ),
                )
            ),
            reply_markup=build_admin_back_kb("clusters"),
        )

    except Exception as e:
        logger.error(f"[Sync] Ошибка синхронизации кластера {cluster_name}: {e}")
        await callback_query.message.edit_text(
            text=menu_text("Синхронизация", f"❌ Не удалось синхронизировать: {e}"),
            reply_markup=build_admin_back_kb("clusters"),
        )
