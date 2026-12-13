import os

from typing import Any

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.bootstrap import MODES_CONFIG
from handlers.keys.utils import build_device_import_url, build_key_callback, resolve_callback_key
from handlers.utils import build_support_button, edit_or_send_message, is_full_remnawave_cluster
from hooks.processors import process_remnawave_webapp_override
from settings.buttons import (
    BACK,
    CONNECT_MACOS_BUTTON,
    CONNECT_WINDOWS_BUTTON,
    DOWNLOAD_MACOS_BUTTON,
    DOWNLOAD_PC_BUTTON,
    MAIN_MENU,
    PC_MACOS,
    PC_PC,
    TV_CONTINUE,
)
from settings.config import (
    CONNECT_MACOS,
    CONNECT_WINDOWS,
    DOWNLOAD_MACOS,
    DOWNLOAD_PC,
    HAPP_CRYPTOLINK,
    REMNAWAVE_WEBAPP,
    WEBHOOK_HOST,
)
from settings.texts import (
    CHOOSE_DEVICE_TEXT,
    CONNECT_TV_TEXT,
    INSTRUCTIONS,
    INSTRUCTION_MACOS,
    INSTRUCTION_PC,
    KEY_MESSAGE,
    ROUTER_MESSAGE,
    SUBSCRIPTION_DETAILS_TEXT,
)


router = Router()


@router.callback_query(F.data == "instructions")
@router.message(F.text == "/instructions")
async def send_instructions(callback_query_or_message: CallbackQuery | Message):
    instructions_message = INSTRUCTIONS
    image_path = os.path.join("img", "instructions.jpg")

    builder = InlineKeyboardBuilder()
    support_btn = await build_support_button()
    if support_btn:
        builder.row(support_btn)
    builder.row(InlineKeyboardButton(text=MAIN_MENU, callback_data="profile"))

    if isinstance(callback_query_or_message, CallbackQuery):
        target_message = callback_query_or_message.message
    else:
        target_message = callback_query_or_message

    await edit_or_send_message(
        target_message=target_message,
        text=instructions_message,
        reply_markup=builder.as_markup(),
        media_path=image_path,
    )


@router.callback_query(F.data.startswith("connect_pc|"), flags={"popup": True})
async def process_connect_pc(callback_query: CallbackQuery, session: Any):
    key = await resolve_callback_key(callback_query, session)
    if key is None:
        return
    key_link = key.subscription_link
    if not key_link:
        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(text=MAIN_MENU, callback_data="profile"))
        await edit_or_send_message(
            target_message=callback_query.message,
            text="❌ <b>Ключ не найден. Проверьте имя ключа.</b> 🔍",
            reply_markup=builder.as_markup(),
            media_path=None,
        )
        return

    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=PC_PC, callback_data=build_key_callback("windows_menu", key.client_id, key.email))
    )
    builder.row(
        InlineKeyboardButton(text=PC_MACOS, callback_data=build_key_callback("macos_menu", key.client_id, key.email))
    )
    builder.row(
        InlineKeyboardButton(text=BACK, callback_data=build_key_callback("connect_device", key.client_id, key.email))
    )

    await edit_or_send_message(
        target_message=callback_query.message,
        text=CHOOSE_DEVICE_TEXT,
        reply_markup=builder.as_markup(),
        media_path=None,
    )


@router.callback_query(F.data.startswith(("windows_menu|", "macos_menu|")), flags={"popup": True})
async def process_desktop_menu(callback_query: CallbackQuery, session: Any):
    """Показывает инструкции подключения Windows или macOS."""
    key = await resolve_callback_key(callback_query, session)
    if key is None:
        return
    link = key.subscription_link
    if not link:
        await callback_query.message.answer("❌ Ошибка: ключ не найден.")
        return
    if callback_query.data.startswith("windows_menu|"):
        download_label, download_url = DOWNLOAD_PC_BUTTON, DOWNLOAD_PC
        import_label, prefix = CONNECT_WINDOWS_BUTTON, CONNECT_WINDOWS
        instruction = INSTRUCTION_PC
    else:
        download_label, download_url = DOWNLOAD_MACOS_BUTTON, DOWNLOAD_MACOS
        import_label, prefix = CONNECT_MACOS_BUTTON, CONNECT_MACOS
        instruction = INSTRUCTION_MACOS

    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text=download_label, url=download_url))
    builder.row(InlineKeyboardButton(text=import_label, url=build_device_import_url(link, prefix, WEBHOOK_HOST)))
    support_btn = await build_support_button()
    if support_btn:
        builder.row(support_btn)
    builder.row(
        InlineKeyboardButton(text=BACK, callback_data=build_key_callback("connect_pc", key.client_id, key.email))
    )
    await edit_or_send_message(
        target_message=callback_query.message,
        text=f"{KEY_MESSAGE.format(link)}{instruction}",
        reply_markup=builder.as_markup(),
        media_path=None,
    )


@router.callback_query(F.data.startswith("connect_tv|"), flags={"popup": True})
async def process_connect_tv(callback_query: CallbackQuery, session: Any):
    key = await resolve_callback_key(callback_query, session)
    if key is None:
        return
    final_link = key.key or key.remnawave_link
    if not final_link:
        await callback_query.answer("❌ Ссылка подписки не найдена", show_alert=True)
        return
    use_webapp = False
    if (
        key.server_id
        and MODES_CONFIG.get("REMNAWAVE_WEBAPP_ENABLED", REMNAWAVE_WEBAPP)
        and not MODES_CONFIG.get("HAPP_CRYPTOLINK_ENABLED", HAPP_CRYPTOLINK)
        and await is_full_remnawave_cluster(key.server_id, session)
    ):
        use_webapp = await process_remnawave_webapp_override(
            remnawave_webapp=True, final_link=final_link, session=session
        )
    back_callback = build_key_callback("view_key" if use_webapp else "connect_device", key.client_id, key.email)

    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text=TV_CONTINUE, callback_data=build_key_callback("continue_tv", key.client_id, key.email)
        )
    )
    builder.row(InlineKeyboardButton(text=BACK, callback_data=back_callback))
    builder.row(InlineKeyboardButton(text=MAIN_MENU, callback_data="profile"))

    text = CONNECT_TV_TEXT.format(subscription_link=final_link)

    await edit_or_send_message(
        target_message=callback_query.message,
        text=text,
        reply_markup=builder.as_markup(),
        media_path=None,
        disable_web_page_preview=True,
    )


@router.callback_query(F.data.startswith("continue_tv|"), flags={"popup": True})
async def process_continue_tv(callback_query: CallbackQuery, session: Any):
    key = await resolve_callback_key(callback_query, session)
    if key is None:
        return
    key_link = key.key or key.remnawave_link
    if not key_link:
        await callback_query.answer("❌ Ссылка подписки не найдена", show_alert=True)
        return
    message_text = SUBSCRIPTION_DETAILS_TEXT.format(subscription_link=key_link)

    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=BACK, callback_data=build_key_callback("connect_tv", key.client_id, key.email))
    )
    builder.row(InlineKeyboardButton(text=MAIN_MENU, callback_data="profile"))

    await edit_or_send_message(
        target_message=callback_query.message,
        text=message_text,
        reply_markup=builder.as_markup(),
        media_path=None,
    )


@router.callback_query(F.data.startswith("connect_router|"), flags={"popup": True})
async def process_connect_router(callback_query: CallbackQuery, session: Any):
    key = await resolve_callback_key(callback_query, session)
    if key is None:
        return
    key_link = key.subscription_link
    if not key_link:
        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(text=MAIN_MENU, callback_data="profile"))
        await edit_or_send_message(
            target_message=callback_query.message,
            text="❌ Ключ не найден.",
            reply_markup=builder.as_markup(),
            media_path=None,
        )
        return

    message_text = ROUTER_MESSAGE.format(subscription_link=key_link)

    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text=BACK, callback_data=build_key_callback("view_key", key.client_id, key.email)))

    await edit_or_send_message(
        target_message=callback_query.message,
        text=message_text,
        reply_markup=builder.as_markup(),
        media_path=None,
    )
