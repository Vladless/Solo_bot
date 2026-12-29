from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from aiogram import Router, html
from aiogram.enums import ChatType
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy.ext.asyncio import AsyncSession

from database.access.resolution import TelegramId, resolve_uid_cached
from database.invitation_contests import client_contest_page, client_contest_standings_page
from handlers.utils import edit_or_send_message, safe_answer_callback
from middlewares.session import release_session_early
from settings import texts
from settings.buttons import BACK


router = Router()
_MOSCOW = ZoneInfo("Europe/Moscow")
_STATUS = {"active": "Идёт", "scheduled": "Запланирован", "finished": "Завершён"}
_KINDS = {
    "referral": "Реферальные приглашения",
    "partner": "Партнёрские приглашения",
    "utm": "Приглашения по UTM-ссылке",
    "gift": "Подарки",
}


class ContestPageCallback(CallbackData, prefix="invite_contest"):
    page: int


class StandingsCallback(CallbackData, prefix="contest_rank"):
    contest_id: int
    page: int
    contest_page: int


def contest_title() -> str:
    """Возвращает название раздела розыгрышей."""
    return getattr(texts, "INVITATION_CONTESTS_TITLE", "Розыгрыши")


def _contest_time(value: datetime) -> str:
    """Показывает границу конкурса с точностью до секунды по Москве."""
    return value.astimezone(_MOSCOW).strftime("%d.%m.%Y %H:%M:%S")


def _rank_block(rows: list[dict]) -> str:
    """Оформляет рейтинг с замаскированными логинами."""
    lines = []
    for row in rows:
        prefix = row.get("username_prefix")
        login = f"@{escape(prefix[:3])}****" if prefix else "****"
        marker = " (вы)" if row["is_me"] else ""
        lines.append(f"Место {row['rank']} · {login}{marker} · {row['count']}")
    return html.blockquote("\n".join(lines) or "На этой странице пока нет участников.")


def contest_text(contest: dict | None) -> str:
    """Собирает личный результат и открытые условия конкурса."""
    if contest is None:
        return f"<b>{escape(contest_title())}</b>\n\nПока нет розыгрышей."
    period = [
        _STATUS[contest["status"]],
        f"Начало · {_contest_time(contest['starts_at'])} МСК",
    ]
    if contest["ends_at"] is not None:
        period.append(f"Окончание · {_contest_time(contest['ends_at'])} МСК")
    else:
        period.append("Окончание пока не назначено.")
    period.append(_KINDS.get(contest["kind"], "Все виды приглашений"))
    if contest["source_code"]:
        period.append(f"UTM · <code>{escape(contest['source_code'])}</code>")
    stats = [f"Вы пригласили новых людей · <b>{contest['my_count']}</b>"]
    board = contest["leaderboard"]
    if board is not None:
        stats.extend((
            f"Всего новых приглашённых · {board['total_invited']}",
            f"Участников с билетами · {board['participant_count']}",
        ))
        if board["my_rank"] is not None:
            stats.append(f"Ваше место · {board['my_rank']}")
    blocks = [
        f"<b>{escape(contest['name'])}</b>\n" + html.blockquote("\n".join(period)),
        html.blockquote("\n".join(stats)),
    ]
    if board and board["top"]:
        blocks.append("<b>Лидеры по приглашениям</b>\n" + _rank_block(board["top"]))
    rule = getattr(
        texts,
        "INVITATION_CONTESTS_RULE",
        "Каждый новый человек даёт один билет. Регистрация по приглашению и его подтверждение должны пройти "
        "во время конкурса. Для подарка подтверждение — это активация. Учёт начинается со старта автоматически.",
    )
    blocks.append(html.blockquote(rule))
    return "\n\n".join(blocks)


def _contest_keyboard(page: int, has_more: bool, contest: dict | None) -> InlineKeyboardMarkup:
    """Собирает переключатели конкурсов и возврат в профиль."""
    keyboard = InlineKeyboardBuilder()
    if contest and (board := contest["leaderboard"]) and board["participant_count"] > len(board["top"]):
        keyboard.row(
            InlineKeyboardButton(
                text="Все участники",
                callback_data=StandingsCallback(
                    contest_id=contest["id"],
                    page=0,
                    contest_page=page,
                ).pack(),
            )
        )
    controls = []
    if page:
        controls.append(
            InlineKeyboardButton(text="‹ Предыдущий", callback_data=ContestPageCallback(page=page - 1).pack())
        )
    if has_more:
        controls.append(
            InlineKeyboardButton(text="Следующий ›", callback_data=ContestPageCallback(page=page + 1).pack())
        )
    if controls:
        keyboard.row(*controls)
    keyboard.row(InlineKeyboardButton(text="Обновить", callback_data=ContestPageCallback(page=page).pack()))
    keyboard.row(InlineKeyboardButton(text=BACK, callback_data="profile"))
    return keyboard.as_markup()


async def _contest_user(callback: CallbackQuery, session: AsyncSession) -> int | None:
    """Проверяет владельца личного чата."""
    if not isinstance(callback.message, Message) or callback.message.chat.type != ChatType.PRIVATE:
        await safe_answer_callback(callback, "Откройте розыгрыши в личном чате с ботом.", show_alert=True)
        return None
    user_id = await resolve_uid_cached(session, TelegramId(callback.from_user.id))
    if user_id is None:
        await safe_answer_callback(callback, "Откройте /start, чтобы создать профиль.", show_alert=True)
        return None
    await safe_answer_callback(callback)
    return user_id


@router.callback_query(ContestPageCallback.filter())
async def show_contest(callback: CallbackQuery, callback_data: ContestPageCallback, session: AsyncSession) -> None:
    """Показывает счётчик владельцу личного чата."""
    user_id = await _contest_user(callback, session)
    if user_id is None:
        return
    page = max(0, min(callback_data.page, 2**31 - 1))
    result = await client_contest_page(session, user_id, limit=1, offset=page, include_username_prefix=True)
    if page and not result["items"]:
        page = 0
        result = await client_contest_page(session, user_id, limit=1, offset=page, include_username_prefix=True)
    contest = result["items"][0] if result["items"] else None
    await release_session_early(session)
    await edit_or_send_message(
        callback.message,
        contest_text(contest),
        reply_markup=_contest_keyboard(page, result["has_more"], contest),
        force_text=True,
    )


@router.callback_query(StandingsCallback.filter())
async def show_standings(callback: CallbackQuery, callback_data: StandingsCallback, session: AsyncSession) -> None:
    """Показывает одну страницу полного рейтинга по действующим правам."""
    user_id = await _contest_user(callback, session)
    if user_id is None:
        return
    page = max(0, min(callback_data.page, 2**31 - 1))
    contest_page = max(0, min(callback_data.contest_page, 2**31 - 1))
    standings = None
    if 0 < callback_data.contest_id < 2**31:
        standings = await client_contest_standings_page(
            session,
            callback_data.contest_id,
            user_id=user_id,
            limit=10,
            offset=page * 10,
            include_username_prefix=True,
        )
    await release_session_early(session)
    kb = InlineKeyboardBuilder()
    if standings is None:
        body = "Общий рейтинг недоступен."
    else:
        body = f"<b>{escape(standings['name'])}</b>\nУчастники · страница {page + 1}\n" + _rank_block(
            standings["items"]
        )
        controls = []
        for label, target, visible in (("‹ Назад", page - 1, page > 0), ("Далее ›", page + 1, standings["has_more"])):
            if visible:
                controls.append(
                    InlineKeyboardButton(
                        text=label,
                        callback_data=StandingsCallback(
                            contest_id=callback_data.contest_id,
                            page=target,
                            contest_page=contest_page,
                        ).pack(),
                    )
                )
        if controls:
            kb.row(*controls)
    kb.row(InlineKeyboardButton(text="К розыгрышу", callback_data=ContestPageCallback(page=contest_page).pack()))
    await edit_or_send_message(callback.message, body, reply_markup=kb.as_markup(), force_text=True)
