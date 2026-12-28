from html import escape

from database.access.resolution import UserId
from database.keys import lock_owned_key_for_operation
from middlewares.session import operation_session
from services.hwid_limits import saved_device_limit
from services.users_utils import build_admin_key_ref

from ...panel.headers import menu_text, quote, section
from ._common import *
from .edit import handle_key_edit


TRAFFIC_RESET_FAILED = "Не удалось сбросить трафик: панели не подтвердили операцию. Попробуйте позже."
TRAFFIC_RESET_PARTIAL_TEXT = "Трафик сброшен на: {successful_servers}. Не удалось сбросить на: {failed_servers}."


TRAFFIC_PAGE_SIZE = 10


def _traffic_screen(data: dict, email: str, user_id: int, key_ref: str, page: int):
    """Показывает счётчики отдельно от статистики нод за период."""
    counters = data["traffic"]
    usage = data.get("node_usage")
    totals = [value for value in counters.values() if not isinstance(value, str)]
    summary = "Всего" if len(totals) == len(counters) else "По доступным счётчикам"
    heading = [f"<code>{escape(email)}</code>"]
    if totals:
        heading.append(f"{summary}: <b>{sum(totals):.2f} ГБ</b>")
    else:
        heading.append("Общий расход недоступен.")

    lines = []
    for server, value in counters.items():
        name = escape(" ".join(server.split())[:80])
        line = f"❌ {name} — данные недоступны" if isinstance(value, str) else f"{name} — <b>{value:.2f} ГБ</b>"
        if server == "Remnawave (общий)":
            if len(counters) > 1 or isinstance(value, str):
                heading.append(line)
        else:
            lines.append(line)

    xui_count = len(lines)
    if usage is not None:
        nodes = usage["nodes"]
        if nodes is None:
            heading.append("Разбивка Remnawave по серверам временно недоступна.")
        else:
            if not nodes:
                heading.append(f"Remnawave · {usage['period']}\nЗа этот период расхода по серверам нет.")
            for node in nodes:
                name = escape(" ".join(node["name"].split())[:80])
                gb = node["bytes"] / 1024**3
                amount = f"{gb:.2f}" if gb >= 0.01 else "&lt;0.01"
                lines.append(f"{name} — <b>{amount} ГБ</b>")

    pages = max(1, (len(lines) + TRAFFIC_PAGE_SIZE - 1) // TRAFFIC_PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    start = page * TRAFFIC_PAGE_SIZE
    end = start + TRAFFIC_PAGE_SIZE
    if start < xui_count:
        heading.append("<b>Серверы 3x-ui</b>")
        heading.append(quote("\n".join(lines[start : min(end, xui_count)]), wide=True))
    if end > xui_count and len(lines) > xui_count:
        heading.append(f"<b>Серверы Remnawave</b>\n{usage['period']}")
        heading.append(quote("\n".join(lines[max(start, xui_count) : end]), wide=True))
    kb = InlineKeyboardBuilder()
    if pages > 1:
        heading.append(f"Страница {page + 1} из {pages}")
        nav = []
        for label, target in (("◀️", page - 1), ("▶️", page + 1)):
            if 0 <= target < pages:
                action = AdminUserEditorCallback(action="users_traffic", user_id=user_id, data=f"{key_ref}|{target}")
                nav.append(InlineKeyboardButton(text=label, callback_data=action.pack()))
        kb.row(*nav)
    back = AdminUserEditorCallback(action="users_key_edit", user_id=user_id, data=key_ref)
    kb.row(InlineKeyboardButton(text=BACK, callback_data=back.pack()))
    return menu_text("Трафик подписки", *heading, wide=True), kb.as_markup()


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_traffic"),
    IsAdminFilter(),
)
async def handle_user_traffic(
    callback_query: types.CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
):
    user_id = callback_data.user_id
    ref, _, page_number = str(callback_data.data or "").partition("|")
    page = int(page_number) if page_number.isdecimal() else 0
    key_obj = await resolve_callback_key(session, user_id, ref)
    if not key_obj:
        await callback_query.message.edit_text(
            menu_text("Подписка", "❌ Ключ не найден."),
            reply_markup=build_editor_kb(user_id),
        )
        return
    email = key_obj.email
    key_ref = build_admin_key_ref(key_obj.client_id, email)

    await callback_query.message.edit_text(
        menu_text("Подписка", "⏳ Получаем данные о трафике, пожалуйста, подождите...")
    )

    traffic_data = await get_user_traffic(session, user_id, email, include_nodes=True)

    if traffic_data["status"] == "error":
        await callback_query.message.edit_text(
            menu_text("Трафик подписки", traffic_data["message"]),
            reply_markup=build_editor_kb(user_id, True),
        )
        return

    text, markup = _traffic_screen(traffic_data, email, user_id, key_ref, page)
    await callback_query.message.edit_text(text, reply_markup=markup)


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_reset_traffic"),
    IsAdminFilter(),
)
async def handle_reset_traffic(
    callback_query: CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
):
    user_id = callback_data.user_id
    key_obj = await resolve_callback_key(session, user_id, callback_data.data)
    if not key_obj:
        await callback_query.message.edit_text(
            menu_text("Подписка", "❌ Ключ не найден в базе данных."),
            reply_markup=build_editor_kb(user_id),
        )
        return

    email = key_obj.email
    cluster_id = key_obj.server_id

    try:
        result = await reset_traffic_in_cluster(
            cluster_id, email, session, expected_key=(key_obj.user_id, key_obj.client_id)
        )
        text = f"✅ Трафик для ключа <b>{email}</b> успешно сброшен."
        if isinstance(result, dict) and result.get("failed"):
            text = TRAFFIC_RESET_PARTIAL_TEXT.format(
                successful_servers=escape(", ".join(result.get("succeeded") or [])),
                failed_servers=escape(", ".join(result["failed"])),
            )
        await callback_query.message.edit_text(
            menu_text("Подписка", text),
            reply_markup=build_editor_kb(user_id),
        )
    except Exception as e:
        logger.error(f"Ошибка при сбросе трафика: {e}")
        await callback_query.message.edit_text(
            menu_text("Подписка", TRAFFIC_RESET_FAILED),
            reply_markup=build_editor_kb(user_id),
        )


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_freeze"),
    IsAdminFilter(),
)
async def handle_admin_freeze_subscription(
    callback_query: CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
):
    async with operation_session(session, keep_transaction=True) as session:
        user_id = callback_data.user_id
        key_obj = await resolve_callback_key(session, user_id, callback_data.data)
        if not key_obj:
            await callback_query.message.edit_text(
                text=menu_text("Подписка", "❌ Подписка не найдена."),
                reply_markup=build_editor_kb(user_id),
            )
            return
        email = key_obj.email

        try:
            locked_key = await lock_owned_key_for_operation(session, key_obj.user_id, key_obj.client_id, email)
            if locked_key is None:
                await callback_query.message.edit_text(
                    text=menu_text("Подписка", "❌ Подписка не найдена."),
                    reply_markup=build_editor_kb(user_id),
                )
                return

            email = locked_key.email
            record = {
                field: getattr(locked_key, field, None)
                for field in (
                    "user_id",
                    "client_id",
                    "server_id",
                    "expiry_time",
                    "tariff_id",
                    "current_traffic_limit",
                    "current_device_limit",
                )
            }
            client_id = record["client_id"]
            cluster_id = record["server_id"]

            result = await toggle_client_on_cluster(cluster_id, email, client_id, enable=False, session=session)
            if result["status"] != "success":
                text_error = menu_text(
                    "Подписка",
                    "❌ Отключить подписку не удалось.",
                    section("⚠️ Причина", str(result.get("error") or result.get("results"))),
                )
                await callback_query.message.edit_text(
                    text_error,
                    reply_markup=build_editor_kb(user_id, True),
                )
                return

            now_ms = int(time.time() * 1000)
            time_left = record["expiry_time"] - now_ms
            if time_left < 0:
                time_left = 0

            await mark_key_as_frozen(session, UserId(record["user_id"]), client_id, time_left)
            session.expire_all()

            await callback_query.answer(menu_text("Подписка", "✅ Подписка отключена"))

            await handle_key_edit(
                callback_query=callback_query,
                callback_data=callback_data,
                session=session,
                update=False,
            )
        except Exception as e:
            await handle_error(user_id, callback_query, f"Ошибка при отключении подписки: {e}")


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_unfreeze"),
    IsAdminFilter(),
)
async def handle_admin_unfreeze_subscription(
    callback_query: CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
):
    async with operation_session(session, keep_transaction=True) as session:
        user_id = callback_data.user_id
        key_obj = await resolve_callback_key(session, user_id, callback_data.data)
        if not key_obj:
            await callback_query.message.edit_text(
                text=menu_text("Подписка", "❌ Подписка не найдена."),
                reply_markup=build_editor_kb(user_id),
            )
            return
        email = key_obj.email

        try:
            locked_key = await lock_owned_key_for_operation(session, key_obj.user_id, key_obj.client_id, email)
            if locked_key is None:
                await callback_query.message.edit_text(
                    text=menu_text("Подписка", "❌ Подписка не найдена."),
                    reply_markup=build_editor_kb(user_id),
                )
                return

            email = locked_key.email
            record = {
                field: getattr(locked_key, field, None)
                for field in (
                    "user_id",
                    "client_id",
                    "server_id",
                    "expiry_time",
                    "tariff_id",
                    "current_traffic_limit",
                    "current_device_limit",
                    "selected_device_limit",
                )
            }
            client_id = record["client_id"]
            cluster_id = record["server_id"]

            result = await toggle_client_on_cluster(cluster_id, email, client_id, enable=True, session=session)
            if result["status"] != "success":
                text_error = menu_text(
                    "Подписка",
                    "❌ Включить подписку не удалось.",
                    section("⚠️ Причина", str(result.get("error") or result.get("results"))),
                )
                await callback_query.message.edit_text(
                    text_error,
                    reply_markup=build_editor_kb(user_id, True),
                )
                return

            tariff = await get_tariff_by_id(session, record["tariff_id"]) if record.get("tariff_id") else None
            total_gb = int((tariff or {}).get("traffic_limit") or 0)
            if record.get("current_traffic_limit") is not None:
                total_gb = record["current_traffic_limit"]
            hwid_limit = saved_device_limit(record, tariff)

            now_ms = int(time.time() * 1000)
            leftover = record["expiry_time"]
            if leftover < 0:
                leftover = 0
            new_expiry_time = leftover if leftover > now_ms else now_ms + leftover

            renewed = await renew_key_in_cluster(
                cluster_id=cluster_id,
                email=email,
                client_id=client_id,
                new_expiry_time=new_expiry_time,
                total_gb=total_gb,
                session=session,
                hwid_device_limit=hwid_limit,
                reset_traffic=False,
                plan=record.get("tariff_id"),
            )

            if not renewed:
                raise RuntimeError("Не удалось восстановить срок подписки на панели")

            await mark_key_as_unfrozen(session, UserId(record["user_id"]), client_id, new_expiry_time)
            session.expire_all()

            await callback_query.answer(menu_text("Подписка", "✅ Подписка включена"))

            await handle_key_edit(
                callback_query=callback_query,
                callback_data=callback_data,
                session=session,
                update=False,
            )
        except Exception as e:
            await handle_error(user_id, callback_query, f"Ошибка при включении подписки: {e}")
