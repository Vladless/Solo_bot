from aiogram import F, Router, types
from aiogram.types import CallbackQuery, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.ext.asyncio import AsyncSession

from core.bootstrap import BUTTONS_CONFIG
from handlers.keys.utils import build_device_import_url, build_key_callback, resolve_callback_key, resolve_key
from handlers.utils import edit_or_send_message, send_qr_code
from hooks.hook_buttons import insert_hook_buttons
from hooks.processors import process_connect_device_menu
from logger import logger
from settings.buttons import (
    ANDROID,
    BACK,
    DOWNLOAD_ANDROID_BUTTON,
    DOWNLOAD_IOS_BUTTON,
    IMPORT_ANDROID,
    IMPORT_IOS,
    IPHONE,
    MAIN_MENU,
    MANUAL_INSTRUCTIONS,
    PC,
    TV,
)
from settings.config import (
    APP_URL,
    CONNECT_ANDROID,
    CONNECT_IOS,
    DOWNLOAD_ANDROID,
    DOWNLOAD_IOS,
    INSTRUCTIONS_BUTTON,
)
from settings.texts import (
    ANDROID_DESCRIPTION_TEMPLATE,
    CHOOSE_DEVICE_TEXT,
    IOS_DESCRIPTION_TEMPLATE,
    SUBSCRIPTION_DESCRIPTION,
)


router = Router()


@router.callback_query(F.data.startswith("connect_device|"), flags={"popup": True})
async def handle_connect_device(callback_query: CallbackQuery, session: AsyncSession):
    try:
        key = await resolve_callback_key(callback_query, session)
        if key is None:
            return

        builder = InlineKeyboardBuilder()
        client_id, key_name = key.client_id, key.email
        builder.row(
            InlineKeyboardButton(text=IPHONE, callback_data=build_key_callback("connect_ios", client_id, key_name))
        )
        builder.row(
            InlineKeyboardButton(text=ANDROID, callback_data=build_key_callback("connect_android", client_id, key_name))
        )
        builder.row(InlineKeyboardButton(text=PC, callback_data=build_key_callback("connect_pc", client_id, key_name)))
        builder.row(InlineKeyboardButton(text=TV, callback_data=build_key_callback("connect_tv", client_id, key_name)))
        builder.row(InlineKeyboardButton(text=BACK, callback_data=build_key_callback("view_key", client_id, key_name)))

        hook_commands = await process_connect_device_menu(
            chat_id=callback_query.from_user.id, admin=False, session=session
        )
        if hook_commands:
            builder = insert_hook_buttons(builder, hook_commands)

        await edit_or_send_message(
            target_message=callback_query.message,
            text=CHOOSE_DEVICE_TEXT,
            reply_markup=builder.as_markup(),
            media_path=None,
        )
    except Exception as e:
        await callback_query.message.answer("❌ Ошибка при показе меню подключения.")
        logger.error(f"Ошибка в handle_connect_device: {e}")


@router.callback_query(F.data.startswith(("connect_phone|", "connect_ios|", "connect_android|")), flags={"popup": True})
async def process_callback_connect_phone(callback_query: CallbackQuery, session: AsyncSession):
    """Показывает инструкции для выбранной мобильной платформы."""
    action = callback_query.data.partition("|")[0]
    try:
        key = await resolve_callback_key(callback_query, session)
        if key is None:
            return
        link = key.subscription_link
        if not link:
            await callback_query.message.answer("❌ Ошибка: ключ не найден.")
            return
    except Exception as error:
        logger.error("Ошибка при получении ссылки подписки для {}: {}", action, error)
        await callback_query.message.answer("❌ Произошла ошибка. Попробуйте позже.")
        return

    ios = (DOWNLOAD_IOS_BUTTON, DOWNLOAD_IOS, IMPORT_IOS, CONNECT_IOS)
    android = (DOWNLOAD_ANDROID_BUTTON, DOWNLOAD_ANDROID, IMPORT_ANDROID, CONNECT_ANDROID)
    if action == "connect_ios":
        platforms, template = (ios,), IOS_DESCRIPTION_TEMPLATE
    elif action == "connect_android":
        platforms, template = (android,), ANDROID_DESCRIPTION_TEMPLATE
    else:
        platforms, template = (ios, android), SUBSCRIPTION_DESCRIPTION

    downloads = []
    imports = []
    for download_label, download_url, import_label, prefix in platforms:
        downloads.append(InlineKeyboardButton(text=download_label, url=download_url))
        imports.append(InlineKeyboardButton(text=import_label, url=build_device_import_url(link, prefix, APP_URL)))
    builder = InlineKeyboardBuilder()
    builder.row(*downloads)
    builder.row(*imports)
    if BUTTONS_CONFIG.get("INSTRUCTIONS_BUTTON_ENABLE", INSTRUCTIONS_BUTTON):
        builder.row(InlineKeyboardButton(text=MANUAL_INSTRUCTIONS, callback_data="instructions"))
    back = "view_key" if action == "connect_phone" else "connect_device"
    builder.row(InlineKeyboardButton(text=BACK, callback_data=build_key_callback(back, key.client_id, key.email)))
    if action != "connect_phone":
        builder.row(InlineKeyboardButton(text=MAIN_MENU, callback_data="profile"))

    await edit_or_send_message(
        target_message=callback_query.message,
        text=template.format(key_link=link),
        reply_markup=builder.as_markup(),
        media_path=None,
    )


@router.callback_query(F.data.startswith("show_qr|"), flags={"popup": True})
async def show_qr_code(callback_query: types.CallbackQuery, session: AsyncSession):
    try:
        key_ref = callback_query.data.split("|", 1)[1]
        record = await resolve_key(session, callback_query.from_user.id, key_ref)

        if not record:
            await callback_query.message.answer("❌ Подписка не найдена.")
            return
        if record.tg_id != callback_query.from_user.id:
            await callback_query.answer("Доступ запрещён.", show_alert=True)
            return

        qr_data = record.key or record.remnawave_link
        if not qr_data:
            await callback_query.message.answer("❌ У этой подписки отсутствует ссылка для подключения.")
            return

        builder = InlineKeyboardBuilder()
        builder.row(
            InlineKeyboardButton(
                text=BACK,
                callback_data=build_key_callback("view_key", record.client_id, record.email),
            )
        )
        builder.row(InlineKeyboardButton(text=MAIN_MENU, callback_data="profile"))

        await send_qr_code(
            target_message=callback_query.message,
            qr_data=qr_data,
            text="🔲 <b>Ваш QR-код для подключения</b>",
            reply_markup=builder.as_markup(),
        )

    except Exception as e:
        logger.error(f"Ошибка при генерации QR: {e}", exc_info=True)
        await callback_query.message.answer("❌ Произошла ошибка при создании QR-кода.")
