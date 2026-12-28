from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import Message


async def remember_menu(message: Message, state: FSMContext, key: str = "admin_menu") -> None:
    """Запоминает сообщение бота перед запросом ввода."""
    chat_id = getattr(getattr(message, "chat", None), "id", None)
    mid = getattr(message, "message_id", None)
    if type(chat_id) is not int or type(mid) is not int or mid <= 0:
        return
    caption = getattr(message, "content_type", None) in {"photo", "video", "animation", "audio", "document", "voice"}
    await state.update_data({key: {"chat_id": chat_id, "message_id": mid, "has_caption": caption}})


async def menu_response(message: Message, state: FSMContext, key: str = "admin_menu"):
    """Сохраняет адрес меню до очистки состояния диалога."""
    data = await state.get_data()
    menu = data.get(key) if isinstance(data, dict) else None
    if not isinstance(menu, dict) or menu.get("chat_id") != message.chat.id or type(menu.get("message_id")) is not int:
        return message.answer

    async def respond(text: str, **kwargs):
        """Обновляет меню или восстанавливает его после удаления."""
        try:
            address = {"chat_id": menu["chat_id"], "message_id": menu["message_id"]}
            if menu.get("has_caption"):
                return await message.bot.edit_message_caption(caption=text, **address, **kwargs)
            return await message.bot.edit_message_text(text=text, **address, **kwargs)
        except TelegramBadRequest as exc:
            reason = str(exc).lower()
            if "message is not modified" in reason:
                return None
            if "message to edit not found" not in reason and "message can't be edited" not in reason:
                raise
        sent = await message.answer(text=text, **kwargs)
        if (await state.get_data()).get(key) == menu:
            await remember_menu(sent, state, key)
        return sent

    return respond
