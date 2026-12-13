import html
import os
import re
import secrets
import string

from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory

import aiofiles

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InputMediaAnimation,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot import bot
from core.client_origin import ORIGIN_BOT, ORIGIN_WEBAPP, client_origin
from database.access.resolution import TelegramId, resolve_user_optional
from database.models import Key, Notification
from logger import logger
from services.formatting import format_days, format_hours, format_minutes
from settings.config import ADMIN_ID
from utils.media import get_media_type


ALLOWED_GROUP_CODES = ["trial", "discounts", "discounts_max", "cold_discounts", "cold_discounts_max", "gifts"]


_CALLBACK_ANSWER_IGNORE = (
    "query is too old",
    "response timeout expired",
    "query id is invalid",
)

_MESSAGE_NOT_MODIFIED = "message is not modified"


def _is_message_not_modified(exc: BaseException) -> bool:
    return isinstance(exc, TelegramBadRequest) and _MESSAGE_NOT_MODIFIED in str(exc).lower()


async def safe_answer_callback(
    callback_query: CallbackQuery, text: str | None = None, show_alert: bool = False, **kwargs
) -> None:
    """Отвечает на нажатие кнопки, игнорируя устаревший запрос."""
    try:
        await callback_query.answer(text=text, show_alert=show_alert, **kwargs)
    except TelegramBadRequest as e:
        msg = str(e).lower()
        if not any(phrase in msg for phrase in _CALLBACK_ANSWER_IGNORE):
            raise


async def safe_answer_inline_query(inline_query: InlineQuery, *args: object, **kwargs: object) -> None:
    """Отвечает на инлайн-запрос, игнорируя устаревший запрос."""
    try:
        await inline_query.answer(*args, **kwargs)
    except TelegramBadRequest as e:
        msg = str(e).lower()
        if not any(phrase in msg for phrase in _CALLBACK_ANSWER_IGNORE):
            raise


async def generate_random_email(
    length: int = 16,
    session: AsyncSession | None = None,
    max_attempts: int = 20,
) -> str:
    """Создаёт уникальное имя подписки с префиксом канала."""
    if length <= 0:
        raise ValueError("Длина номера подписки должна быть положительной")
    prefix = {ORIGIN_BOT: "bot", ORIGIN_WEBAPP: "wapp"}.get(client_origin(), "site")
    for _ in range(max_attempts):
        candidate = prefix + "-" + "".join(secrets.choice(string.digits) for _ in range(length))
        if not session:
            return candidate
        exists = await session.execute(select(Key.email).where(Key.email == candidate).limit(1))
        if not exists.scalar_one_or_none():
            return candidate
    raise RuntimeError("Не удалось сгенерировать уникальный email после нескольких попыток")


async def get_least_loaded_cluster(
    session: AsyncSession, *, tariff_id: int | None = None, is_trial: bool = False
) -> str:
    """Выбирает кластер для нового ключа."""
    from services.clusters import select_cluster

    result = await select_cluster(session, tariff_id=tariff_id, is_trial=is_trial)
    return result.cluster_name


async def check_server_key_limit(server_info: dict, session: AsyncSession) -> bool:
    """Проверяет лимит ключей сервера и уведомляет админа."""
    from services.clusters import check_server_key_limit as _svc_check

    async def _notify_admin_capacity(server_name: str, total_keys: int, max_keys: int) -> None:
        notif_key = f"server_warn_{server_name}"
        anchor_uid = None
        if ADMIN_ID:
            au = await resolve_user_optional(session, TelegramId(ADMIN_ID[0]))
            if au is not None:
                anchor_uid = au.id
        already_sent = None
        if anchor_uid is not None:
            result = await session.execute(
                select(Notification).where(
                    Notification.user_id == anchor_uid,
                    Notification.notification_type == notif_key,
                )
            )
            already_sent = result.scalar_one_or_none()
        if not already_sent:
            for admin_id in ADMIN_ID:
                try:
                    await bot.send_message(
                        admin_id,
                        f"⚠️ Сервер <b>{server_name}</b> почти заполнен ({int(total_keys / max_keys * 100)}%)."
                        f"\nРекомендуется создать новый для балансировки.",
                    )
                except Exception:
                    pass
            if anchor_uid is not None:
                session.add(Notification(user_id=anchor_uid, notification_type=notif_key))

    return await _svc_check(server_info, session, on_capacity_warning=_notify_admin_capacity)


async def handle_error(tg_id: int, callback_query: object | None = None, message: str = "") -> None:
    """Отправляет пользователю сообщение об ошибке."""
    try:
        if callback_query and hasattr(callback_query, "message"):
            try:
                await bot.delete_message(chat_id=tg_id, message_id=callback_query.message.message_id)
            except Exception as delete_error:
                logger.warning(f"Не удалось удалить сообщение: {delete_error}")

        await bot.send_message(tg_id, message, parse_mode=None)

    except Exception as e:
        logger.error(f"Ошибка при обработке ошибки: {e}")


class _TemplateValues(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


_CODE_BLOCK_RE = re.compile(r"<code>(.*?)</code>", re.S)
_EMPTY_SECTION_RE = re.compile(r"(?:<b>[^<]*</b>\n)?<blockquote><code></code></blockquote>\n?")


def _row_is_filled(row: str) -> bool:
    """Проверяет, заполнено ли значение строки таблицы."""
    _label, sep, value = row.partition(": ")
    return bool(value.strip()) if sep else bool(row.strip())


def _drop_empty_rows(text: str) -> str:
    """Убирает из таблиц строки, у которых не оказалось значения."""

    def replace(match: re.Match) -> str:
        rows = [row for row in match.group(1).split("\n") if _row_is_filled(row)]
        return "<code>" + "\n".join(rows) + "</code>"

    return _CODE_BLOCK_RE.sub(replace, text)


def _drop_empty_sections(text: str) -> str:
    """Убирает блок вместе с его заголовком, если внутри не осталось строк."""
    first_line_end = text.find("\n")
    head, tail = (text[: first_line_end + 1], text[first_line_end + 1 :]) if first_line_end > 0 else (text, "")
    return head + _EMPTY_SECTION_RE.sub("", tail)


_TAG_RE = re.compile(r"<[^>]+>")
_EMPTY_ANCHOR_RE = re.compile(r"<a\s+href=['\"]\s*['\"][^>]*>.*?</a>", re.S | re.I)
_DANGLING_SEPARATOR_RE = re.compile(r"(?m)^\s*[·|]\s*|\s*[·|]\s*$")


def _markup_of(line: str) -> str:
    """Извлекает HTML-теги из строки."""
    return "".join(_TAG_RE.findall(line))


def _drop_empty_links(text: str) -> str:
    """Удаляет ссылки без адреса и пустые подписи."""
    lines = []
    for line in _EMPTY_ANCHOR_RE.sub("", text).split("\n"):
        cleaned = _DANGLING_SEPARATOR_RE.sub("", line)
        bare = _TAG_RE.sub("", cleaned).strip()
        drop = False
        if bare.endswith(":") and ": " in cleaned + " ":
            _label, sep, value = cleaned.rpartition(":")
            drop = bool(sep) and not _TAG_RE.sub("", value).strip()
        if not drop and not bare and _TAG_RE.sub("", line).strip():
            drop = True
        if drop:
            markup = _markup_of(cleaned)
            if markup:
                lines.append(markup)
            continue
        lines.append(cleaned)
    return "\n".join(lines)


def fill_text(template: str, **values: object) -> str:
    """Подставляет значения в шаблон и удаляет пустые блоки."""
    try:
        text = template.format_map(_TemplateValues(values))
    except (IndexError, ValueError) as error:
        logger.warning(f"Некорректный шаблон в файле текстов: {error}")
        return template
    return _drop_empty_sections(_drop_empty_rows(_drop_empty_links(text))).strip("\n")


def render_screen(*parts: str) -> str:
    """Объединяет части экрана и выравнивает таблицы."""
    from handlers.admin.panel.headers import align_screen

    return align_screen(join_blocks(*parts))


def render_text(template: str, **values: object) -> str:
    """Собирает экран из одного шаблона."""
    return render_screen(fill_text(template, **values))


def join_blocks(*blocks: str) -> str:
    """Склеивает блоки экрана, пропуская пустые."""
    return "\n".join(block for block in blocks if block)


def find_media_file(original_path: str) -> str | None:
    """Находит медиафайл с учётом доступного расширения."""
    if not original_path:
        return None

    if os.path.isfile(original_path):
        return original_path

    base_name = os.path.splitext(original_path)[0]
    supported_extensions = [".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4", ".mov", ".avi"]

    for ext in supported_extensions:
        fallback_path = base_name + ext
        if os.path.isfile(fallback_path):
            return fallback_path

    return None


async def send_qr_code(target_message: Message, qr_data: str, text: str, reply_markup: InlineKeyboardMarkup) -> None:
    """Генерирует и отправляет QR-код в рамках одного запроса."""
    from core.executor import run_cpu
    from utils.cpu_tasks import generate_qr_file

    with TemporaryDirectory() as directory:
        path = await run_cpu(generate_qr_file, qr_data, os.path.join(directory, "qr.png"))
        await edit_or_send_message(
            target_message=target_message, text=text, reply_markup=reply_markup, media_path=path, disable_cache=True
        )


async def edit_or_send_message(
    target_message: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    media_path: str = None,
    disable_web_page_preview: bool = False,
    force_text: bool = False,
    disable_cache: bool = False,
    edit_only: bool = False,
):
    if not hasattr(edit_or_send_message, "cache"):
        import asyncio

        from collections import OrderedDict

        edit_or_send_message.cache = OrderedDict()
        edit_or_send_message.lock = asyncio.Lock()
        edit_or_send_message.max = 256

    if media_path:
        actual_media_path = find_media_file(media_path)
        if actual_media_path:
            media_type = get_media_type(actual_media_path)

            cached_id = None
            if not disable_cache:
                async with edit_or_send_message.lock:
                    cached_id = edit_or_send_message.cache.get(actual_media_path)
                    if cached_id:
                        edit_or_send_message.cache.move_to_end(actual_media_path)

            if cached_id:
                try:
                    if media_type == "photo":
                        await target_message.edit_media(
                            InputMediaPhoto(media=cached_id, caption=text), reply_markup=reply_markup
                        )
                    elif media_type == "video":
                        await target_message.edit_media(
                            InputMediaVideo(media=cached_id, caption=text), reply_markup=reply_markup
                        )
                    elif media_type == "animation":
                        await target_message.edit_media(
                            InputMediaAnimation(media=cached_id, caption=text), reply_markup=reply_markup
                        )
                    return
                except Exception as e:
                    if _is_message_not_modified(e):
                        return
                    if not edit_only:
                        try:
                            if media_type == "photo":
                                await target_message.answer_photo(
                                    photo=cached_id,
                                    caption=text,
                                    reply_markup=reply_markup,
                                    disable_web_page_preview=disable_web_page_preview,
                                )
                            elif media_type == "video":
                                await target_message.answer_video(
                                    video=cached_id,
                                    caption=text,
                                    reply_markup=reply_markup,
                                    disable_web_page_preview=disable_web_page_preview,
                                )
                            elif media_type == "animation":
                                await target_message.answer_animation(
                                    animation=cached_id,
                                    caption=text,
                                    reply_markup=reply_markup,
                                    disable_web_page_preview=disable_web_page_preview,
                                )
                            return
                        except Exception:
                            pass

            async with aiofiles.open(actual_media_path, "rb") as f:
                data = await f.read()
            upload = BufferedInputFile(data, filename=os.path.basename(actual_media_path))

            try:
                if media_type == "photo":
                    msg = await target_message.edit_media(
                        InputMediaPhoto(media=upload, caption=text), reply_markup=reply_markup
                    )
                elif media_type == "video":
                    msg = await target_message.edit_media(
                        InputMediaVideo(media=upload, caption=text), reply_markup=reply_markup
                    )
                elif media_type == "animation":
                    msg = await target_message.edit_media(
                        InputMediaAnimation(media=upload, caption=text), reply_markup=reply_markup
                    )
            except Exception as e:
                if _is_message_not_modified(e):
                    return
                if edit_only:
                    raise
                if media_type == "photo":
                    msg = await target_message.answer_photo(
                        photo=upload,
                        caption=text,
                        reply_markup=reply_markup,
                        disable_web_page_preview=disable_web_page_preview,
                    )
                elif media_type == "video":
                    msg = await target_message.answer_video(
                        video=upload,
                        caption=text,
                        reply_markup=reply_markup,
                        disable_web_page_preview=disable_web_page_preview,
                    )
                elif media_type == "animation":
                    msg = await target_message.answer_animation(
                        animation=upload,
                        caption=text,
                        reply_markup=reply_markup,
                        disable_web_page_preview=disable_web_page_preview,
                    )

            file_id = None
            if hasattr(msg, "photo") and msg.photo:
                file_id = msg.photo[-1].file_id
            elif hasattr(msg, "video") and msg.video:
                file_id = msg.video.file_id
            elif hasattr(msg, "animation") and msg.animation:
                file_id = msg.animation.file_id

            if file_id and not disable_cache:
                async with edit_or_send_message.lock:
                    if actual_media_path not in edit_or_send_message.cache:
                        edit_or_send_message.cache[actual_media_path] = file_id
                        if len(edit_or_send_message.cache) > edit_or_send_message.max:
                            edit_or_send_message.cache.popitem(last=False)
            return

    caption = getattr(target_message, "caption", None)
    if not force_text and (
        caption is not None
        or getattr(target_message, "content_type", None)
        in {"photo", "video", "animation", "audio", "document", "voice"}
    ):
        try:
            await target_message.edit_caption(caption=text, reply_markup=reply_markup)
            return
        except Exception as e:
            if _is_message_not_modified(e):
                return
            if edit_only:
                raise
    try:
        await target_message.edit_text(
            text=text,
            reply_markup=reply_markup,
            disable_web_page_preview=disable_web_page_preview,
        )
        return
    except Exception as e:
        if _is_message_not_modified(e):
            return
        if edit_only:
            raise
        await target_message.answer(
            text=text,
            reply_markup=reply_markup,
            disable_web_page_preview=disable_web_page_preview,
        )


def convert_to_bytes(value: float, unit: str) -> int:
    """Переводит величину в байты."""
    KB = 1024
    MB = KB * 1024
    GB = MB * 1024
    TB = GB * 1024
    units = {"KB": KB, "MB": MB, "GB": GB, "TB": TB}
    return int(value * units.get(unit.upper(), 1))


async def is_full_remnawave_cluster(cluster_id: str, session: AsyncSession) -> bool:
    from services.clusters import is_full_remnawave_cluster as _svc

    return await _svc(cluster_id, session)


RUSSIAN_MONTHS = {
    "January": "января",
    "February": "февраля",
    "March": "марта",
    "April": "апреля",
    "May": "мая",
    "June": "июня",
    "July": "июля",
    "August": "августа",
    "September": "сентября",
    "October": "октября",
    "November": "ноября",
    "December": "декабря",
}


def get_russian_month(date: datetime) -> str:
    """Возвращает название месяца на русском языке."""
    english_month = date.strftime("%B")
    return RUSSIAN_MONTHS.get(english_month, english_month)


def get_username(user) -> str:
    if getattr(user, "full_name", None):
        return html.escape(user.full_name)
    if getattr(user, "first_name", None):
        return html.escape(user.first_name)
    if getattr(user, "username", None):
        return "@" + html.escape(user.username)
    return "Пользователь"


def format_discount_time_left(last_time: datetime, discount_hours: int) -> str:
    expires_at = last_time + timedelta(hours=discount_hours)
    current_time = datetime.now(timezone.utc)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    time_left = expires_at - current_time

    if time_left.total_seconds() <= 0:
        return "⏳ Время истекло"

    total_seconds = int(time_left.total_seconds())
    days = total_seconds // 86400
    hours = (total_seconds % 86400) // 3600
    minutes = (total_seconds % 3600) // 60

    if days > 0:
        return format_days(days)
    elif hours > 0:
        return format_hours(hours)
    else:
        return format_minutes(minutes)


def extract_user_data(user) -> dict:
    return {
        "tg_id": TelegramId(user.id) if user.id is not None else None,
        "username": user.username,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "language_code": user.language_code,
        "is_bot": user.is_bot,
    }


def resolve_actor_data(message, *, actor=None, saved: dict | None = None) -> dict:
    """Определяет клиента по актору, сохранённым данным или сообщению."""
    if actor is not None and not getattr(actor, "is_bot", False):
        return extract_user_data(actor)
    if saved and saved.get("tg_id") and not saved.get("is_bot"):
        restored = dict(saved)
        restored["tg_id"] = TelegramId(saved["tg_id"])
        return restored
    author = getattr(message, "from_user", None)
    if author is not None and not getattr(author, "is_bot", False):
        return extract_user_data(author)
    chat = getattr(message, "chat", None)
    chat_id = getattr(chat, "id", None)
    return {
        "tg_id": TelegramId(chat_id) if chat_id is not None else None,
        "username": getattr(chat, "username", None),
        "first_name": getattr(chat, "first_name", None),
        "last_name": getattr(chat, "last_name", None),
        "language_code": None,
        "is_bot": False,
    }


async def build_support_button(text: str | None = None) -> "InlineKeyboardButton | None":
    from settings.buttons import SUPPORT
    from settings.config import SUPPORT_CHAT_URL

    label = text or SUPPORT
    url = (SUPPORT_CHAT_URL or "").strip()
    if url.startswith(("http://", "https://", "tg://")):
        return InlineKeyboardButton(text=label, url=url)

    from core.settings.modes_config import MODES_CONFIG

    if MODES_CONFIG.get("SUPPORT_TICKETS_ENABLED"):
        try:
            from support_bot import support_deeplink

            deeplink = await support_deeplink()
        except Exception:
            deeplink = None
        if deeplink:
            return InlineKeyboardButton(text=label, url=deeplink)
    return None
