import html

from aiogram import F, Router
from aiogram.types import CallbackQuery
from sqlalchemy.ext.asyncio import AsyncSession

from filters.admin import IsAdminFilter
from panels.remnawave_runtime import invalidate_key_devices_cache, with_remnawave_api
from services.renewal_access import key_panel_placement
from services.subscription_links import key_panel_subscription_url
from services.users_utils import resolve_admin_key
from settings.texts import MY_DEVICES_UNAVAILABLE_TEXT

from ..panel.headers import card, menu_text, quote, section
from .keyboard import AdminUserEditorCallback, build_editor_kb, build_hwid_menu_kb


router = Router()

DEVICES_PER_PAGE = 3


def _format_device_block(idx: int, device: dict) -> str:
    hwid = html.escape(str(device.get("hwid") or "—"))
    model = html.escape(str(device.get("deviceModel") or "—"))
    platform = html.escape(str(device.get("platform") or "—"))
    os_version = html.escape(str(device.get("osVersion") or "—"))
    user_agent = html.escape(str(device.get("userAgent") or "—"))
    created_raw = str(device.get("createdAt") or "")[:19].replace("T", " ")
    updated_raw = str(device.get("updatedAt") or "")[:19].replace("T", " ")
    created = html.escape(created_raw or "—")
    updated = html.escape(updated_raw or "—")
    return section(
        f"📟 {idx}. {model}",
        f"Система: <code>{platform}</code> <code>{os_version}</code>",
        f"Клиент: {user_agent}",
        f"HWID: {hwid}",
        f"Создано: {created}",
        f"Обновлено: {updated}",
    )


async def _render_admin_devices(
    callback_query: CallbackQuery,
    session: AsyncSession,
    key_ref: str,
    user_id: int,
    page: int,
) -> None:
    key_obj = await resolve_admin_key(session, user_id, key_ref)
    if not key_obj:
        await callback_query.message.edit_text(
            menu_text("Устройства", "❌ Подписка не найдена."),
            reply_markup=build_editor_kb(user_id),
        )
        return
    client_id = key_obj.client_id
    key_email = key_obj.email
    server_id = str(key_obj.server_id or "")

    _, _, api_url = await key_panel_placement(session, key_obj)
    if not api_url:
        await callback_query.message.edit_text(
            menu_text("Устройства", "❌ Нет доступного сервера Remnawave."),
            reply_markup=build_editor_kb(user_id),
        )
        return

    async def _fetch(api):
        user_info = await api.get_user_by_uuid(client_id, username=key_email)
        devices = await api.get_user_hwid_devices(client_id, username=key_email)
        return user_info, devices

    result = await with_remnawave_api(
        session,
        server_id,
        _fetch,
        api_url=api_url,
        timeout_sec=8.0,
        client_id=client_id,
        username=key_email,
        subscription_url=key_panel_subscription_url(key_obj, key_email),
    )
    if result is None:
        await callback_query.message.edit_text(menu_text("Устройства", "❌ Ошибка авторизации в Remnawave."))
        return

    user_info, devices = result
    if devices is None:
        await callback_query.answer(MY_DEVICES_UNAVAILABLE_TEXT, show_alert=True)
        return

    status_emoji = "⚪️"
    status_text = "Не найден"
    online_at_str = "—"
    first_connected_str = "—"
    last_node_uuid = "—"

    if user_info:
        is_online = bool(user_info.get("isOnline"))
        status_emoji = "🟢" if is_online else "⚪️"
        status_text = "Онлайн" if is_online else "Офлайн"

        online_at = user_info.get("onlineAt")
        if online_at:
            online_at_str = online_at[:19].replace("T", " ")

        first_connected_at = user_info.get("firstConnectedAt")
        if first_connected_at:
            first_connected_str = first_connected_at[:19].replace("T", " ")

        last_node_uuid_val = user_info.get("lastConnectedNodeUuid")
        if last_node_uuid_val:
            last_node_uuid = last_node_uuid_val

    total = len(devices)
    header = section(
        f"{status_emoji} {status_text}",
        f"Онлайн: {html.escape(online_at_str)}",
        f"Первый вход: {html.escape(first_connected_str)}",
        f"Нода: {html.escape(last_node_uuid)}",
        f"Устройств: {total}",
    )

    total_pages = (total + DEVICES_PER_PAGE - 1) // DEVICES_PER_PAGE
    page = max(0, min(page, total_pages - 1))
    start = page * DEVICES_PER_PAGE
    page_devices = devices[start : start + DEVICES_PER_PAGE]

    blocks = [_format_device_block(i, device) for i, device in enumerate(page_devices, start + 1)]
    text = card(header, *(blocks or [quote("Привязанных устройств нет")]))

    await callback_query.message.edit_text(
        menu_text("Устройства", text),
        reply_markup=build_hwid_menu_kb(
            key_ref,
            user_id,
            page=page,
            total_pages=total_pages,
            devices_on_page=len(page_devices),
            devices_per_page=DEVICES_PER_PAGE,
        ),
    )


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_hwid_menu"),
    IsAdminFilter(),
)
async def handle_hwid_menu(
    callback_query: CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
):
    await _render_admin_devices(callback_query, session, str(callback_data.data), callback_data.user_id, 0)


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_hwid_page"),
    IsAdminFilter(),
)
async def handle_hwid_page(
    callback_query: CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
):
    parts = str(callback_data.data or "").split("|")
    key_ref = parts[0]
    try:
        page = int(parts[1]) if len(parts) > 1 else 0
    except ValueError:
        page = 0
    await _render_admin_devices(callback_query, session, key_ref, callback_data.user_id, page)


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_hwid_unbind"),
    IsAdminFilter(),
    flags={"popup": True},
)
async def handle_hwid_unbind(
    callback_query: CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
):
    parts = str(callback_data.data or "").split("|")
    key_ref = parts[0]
    try:
        page = int(parts[1]) if len(parts) > 1 else 0
        idx = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        page = 0
        idx = 0

    user_id = callback_data.user_id
    key_obj = await resolve_admin_key(session, user_id, key_ref)
    if not key_obj:
        await callback_query.answer("❌ Подписка не найдена.", show_alert=True)
        return
    client_id = key_obj.client_id
    key_email = key_obj.email
    server_id = str(key_obj.server_id or "")

    async def _delete(api):
        devices = await api.get_user_hwid_devices(client_id, username=key_email)
        if devices is None:
            return False
        target_idx = page * DEVICES_PER_PAGE + idx
        if target_idx >= len(devices):
            return None
        target_hwid = devices[target_idx].get("hwid")
        if not target_hwid:
            return False
        return await api.delete_user_hwid_device(client_id, target_hwid, username=key_email)

    _, _, api_url = await key_panel_placement(session, key_obj)
    result = None
    if api_url:
        result = await with_remnawave_api(
            session,
            server_id,
            _delete,
            api_url=api_url,
            timeout_sec=10.0,
            client_id=client_id,
            username=key_email,
            subscription_url=key_panel_subscription_url(key_obj, key_email),
        )
    if result is None:
        await callback_query.answer("Устройство не найдено", show_alert=True)
    elif result is False:
        await callback_query.answer("Не удалось отвязать устройство", show_alert=True)
    else:
        await invalidate_key_devices_cache(key_obj, api_url)
        await callback_query.answer(menu_text("Устройства", "✅ Устройство отвязано."))

    await _render_admin_devices(callback_query, session, key_ref, user_id, page)
