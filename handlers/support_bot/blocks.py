from typing import Any

from aiogram import BaseMiddleware
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert

from database import async_session_maker
from database.models.tickets import SupportBotBlock
from database.tickets import get_ticket_delivery_identity
from services.tickets.forum import header_controls
from services.tickets.service import get_ticket, get_ticket_by_topic


class SupportBlockMiddleware(BaseMiddleware):
    """Отсекает заблокированные личные обращения до загрузки файлов и создания тикетов."""

    async def __call__(self, handler, event, data) -> Any:
        target = event.message if isinstance(event, CallbackQuery) else event
        if not target or target.chat.type != "private" or not event.from_user:
            return await handler(event, data)
        async with async_session_maker() as session:
            block = await session.get(SupportBotBlock, (event.bot.id, event.from_user.id))
        if block is None:
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            await event.answer()
        return None


async def change_block(session, bot_id: int, tg_id: int, agent_id: int, blocked: bool) -> bool:
    """Изменяет блокировку Telegram-клиента только в текущем боте поддержки."""
    if blocked:
        stmt = insert(SupportBotBlock).values(bot_id=bot_id, tg_id=tg_id, agent_tg_id=agent_id).on_conflict_do_nothing()
    else:
        stmt = delete(SupportBotBlock).where(SupportBotBlock.bot_id == bot_id, SupportBotBlock.tg_id == tg_id)
    result = await session.execute(stmt)
    return bool(result.rowcount)


async def moderation_error(bot, chat_id: int, agent_id: int) -> str | None:
    """Проверяет права администратора группы для кнопок и команд."""
    try:
        member = await bot.get_chat_member(chat_id, agent_id)
    except TelegramAPIError:
        return "Не удалось проверить права администратора группы."
    if member.status not in (ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR):
        return "Блокировка доступна только администраторам группы."
    return None


async def refresh_header(bot, chat_id: int, ticket_id: str) -> bool:
    """Обновляет кнопки действующей шапки после сохранения блокировки."""
    async with async_session_maker() as session:
        ticket = await get_ticket(session, ticket_id)
        if (
            not ticket
            or not ticket.topic_header_message_id
            or ticket.topic_chat_id != chat_id
            or ticket.topic_bot_id != bot.id
        ):
            return False
        client = await get_ticket_delivery_identity(session, ticket_id)
        markup = await header_controls(session, ticket, client, bot.id)
        message_id = ticket.topic_header_message_id
    try:
        await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=markup)
    except TelegramAPIError as error:
        return "message is not modified" in str(error).lower()
    return True


async def moderate_button(callback: CallbackQuery) -> None:
    """Проверяет принадлежность шапки и выполняет указанное на кнопке действие."""
    message = callback.message
    parts = callback.data.split(":")
    topic_id = getattr(message, "message_thread_id", None)
    if not topic_id or len(parts) != 3 or parts[1] not in ("ban", "unban"):
        await callback.answer("Кнопка устарела.", show_alert=True)
        return
    chat_id = message.chat.id
    error = await moderation_error(callback.bot, chat_id, callback.from_user.id)
    if error:
        await callback.answer(error, show_alert=True)
        return
    blocked = parts[1] == "ban"
    async with async_session_maker() as session:
        ticket = await get_ticket_by_topic(session, topic_id, chat_id=chat_id, bot_id=callback.bot.id)
        if not ticket or ticket.topic_header_message_id != message.message_id:
            await callback.answer("Кнопка не относится к текущей шапке.", show_alert=True)
            return
        ticket_id = ticket.id
        client = await get_ticket_delivery_identity(session, ticket_id)
        if not client or not client.tg_id or client.tg_id <= 0 or str(client.tg_id) != parts[2]:
            await callback.answer("Профиль клиента изменился. Обновите шапку.", show_alert=True)
            return
        await change_block(session, callback.bot.id, client.tg_id, callback.from_user.id, blocked)
        await session.commit()
    status = "Клиент заблокирован в поддержке." if blocked else "Клиент разблокирован в поддержке."
    if not await refresh_header(callback.bot, chat_id, ticket_id):
        await callback.answer(status + " Не удалось обновить кнопки.", show_alert=True)
        return
    await callback.answer(status)


async def moderate_client(message: Message, ticket_id: str | None, *, blocked: bool, argument: str) -> None:
    """Разрешает администратору форума блокировать клиента и снимать блокировку."""
    if not message.from_user or message.sender_chat:
        await message.reply("Выполните команду от своего имени.")
        return
    error = await moderation_error(message.bot, message.chat.id, message.from_user.id)
    if error:
        await message.reply(error)
        return
    async with async_session_maker() as session:
        if not blocked and argument.isascii() and argument.isdigit() and len(argument) <= 16:
            tg_id = int(argument)
        elif ticket_id and not argument:
            client = await get_ticket_delivery_identity(session, ticket_id)
            tg_id = client.tg_id if client else None
        else:
            await message.reply("Используйте /ban или /unban в теме клиента. Вне темы доступна /unban с Telegram ID.")
            return
        if not tg_id or tg_id <= 0:
            await message.reply("У клиента нет привязанного Telegram.")
            return
        changed = await change_block(session, message.bot.id, tg_id, message.from_user.id, blocked)
        await session.commit()
    if ticket_id:
        await refresh_header(message.bot, message.chat.id, ticket_id)
    if blocked:
        status = "заблокирован" if changed else "уже заблокирован"
    else:
        status = "разблокирован" if changed else "не был заблокирован"
    await message.reply(f"Клиент <code>{tg_id}</code> {status} в боте поддержки.")
