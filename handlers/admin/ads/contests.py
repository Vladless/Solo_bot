from datetime import datetime, timedelta
from html import escape
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.invitation_contests import (
    cancel_scheduled_contest,
    contest_filters,
    contest_status,
    create_contest,
    finish_contest,
    set_contest_visibility,
)
from database.invitations import invitation_participants
from database.models import InvitationContest
from filters.admin import HasPermission
from filters.permissions import PERM_ADS, PERM_USERS
from handlers.utils import edit_or_send_message
from middlewares.session import release_session_early

from ..panel.headers import menu_text
from ..panel.keyboard import build_admin_back_btn
from .keyboard import AdminAdsCallback


router = Router()
router.callback_query.filter(HasPermission(PERM_ADS, PERM_USERS, require_all=True))
router.message.filter(HasPermission(PERM_ADS, PERM_USERS, require_all=True))
_MOSCOW = ZoneInfo("Europe/Moscow")
_STATUSES = {"active": "Идёт", "scheduled": "Запланирован", "finished": "Завершён"}
_KINDS = {"gift": "Подарки", "referral": "Рефералы", "partner": "Партнёры", "utm": "UTM"}
_PAGE_SIZE = 6


class ContestAction(CallbackData, prefix="ads_contest"):
    action: str
    id: int = 0
    page: int = 0
    token: str = ""


class ContestDraft(StatesGroup):
    details = State()
    review = State()


def button(label: str, action: str, contest_id: int = 0, page: int = 0, *, token: str = "") -> InlineKeyboardButton:
    """Формирует кнопку управления конкурсом."""
    return InlineKeyboardButton(
        text=label, callback_data=ContestAction(action=action, id=contest_id, page=page, token=token).pack()
    )


def list_button() -> InlineKeyboardButton:
    return button("К розыгрышам", "list")


def moscow_time(value: datetime) -> str:
    return value.astimezone(_MOSCOW).strftime("%d.%m.%Y %H:%M:%S")


def parse_contest_details(raw: str) -> dict:
    """Разбирает название конкурса и его границы по Москве."""
    lines = [line.strip() for line in raw.strip().splitlines()]
    if not lines or not 1 <= len(lines[0]) <= 120 or len(lines) > 3:
        raise ValueError("Введите название до 120 символов и до двух строк с датами.")

    def boundary(value: str) -> str:
        for pattern in ("%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M"):
            try:
                return datetime.strptime(value, pattern).replace(tzinfo=_MOSCOW).isoformat()
            except ValueError:
                continue
        raise ValueError("Введите время по Москве в формате ДД.ММ.ГГГГ ЧЧ:ММ или ДД.ММ.ГГГГ ЧЧ:ММ:СС.")

    start = boundary(lines[1]) if len(lines) >= 2 and lines[1].lower() != "сейчас" else None
    end = boundary(lines[2]) if len(lines) == 3 and lines[2] != "-" else None
    if end and datetime.fromisoformat(end) <= (datetime.fromisoformat(start) if start else datetime.now(_MOSCOW)):
        raise ValueError("Окончание должно быть позже начала.")
    return {"name": lines[0], "starts_at": start, "ends_at": end}


@router.callback_query(AdminAdsCallback.filter(F.action == "contests"))
@router.callback_query(ContestAction.filter(F.action == "list"))
async def contests_menu(
    callback: CallbackQuery, state: FSMContext, session: AsyncSession, callback_data: ContestAction | AdminAdsCallback
):
    """Открывает список конкурсов в рекламной аналитике."""
    await state.clear()
    page = callback_data.page if isinstance(callback_data, ContestAction) else 0
    if not 0 <= page <= 2**31 - 1:
        await callback.answer("Страница не найдена")
        return
    rows = list(
        await session.scalars(
            select(InvitationContest)
            .where(InvitationContest.cancelled_at.is_(None))
            .order_by(InvitationContest.starts_at.desc(), InvitationContest.id.desc())
            .offset(page * _PAGE_SIZE)
            .limit(_PAGE_SIZE + 1)
        )
    )
    kb = InlineKeyboardBuilder()
    kb.row(button("Новый розыгрыш", "create"))
    for row in rows[:_PAGE_SIZE]:
        kb.row(button(f"{_STATUSES[contest_status(row)]} · {row.name}"[:64], "view", row.id))
    nav = []
    if page:
        nav.append(button("←", "list", page=page - 1))
    if len(rows) > _PAGE_SIZE:
        nav.append(button("→", "list", page=page + 1))
    if nav:
        kb.row(*nav)
    kb.row(build_admin_back_btn("ads"))
    await release_session_early(session)
    await edit_or_send_message(
        callback.message,
        menu_text(
            "Розыгрыши",
            "Пригласивший получает один билет за каждого нового клиента. "
            "И регистрация клиента, и подтверждение приглашения должны попасть в период розыгрыша.",
            "Для подсчёта за прошедшие даты откройте в веб-админке «Маркетинг» → «Приглашения и розыгрыш».",
        ),
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


@router.callback_query(ContestAction.filter(F.action == "create"))
async def ask_contest_details(callback: CallbackQuery, state: FSMContext):
    """Запрашивает условия нового конкурса."""
    await state.set_state(ContestDraft.details)
    tomorrow = datetime.now(_MOSCOW).date() + timedelta(days=1)
    kb = InlineKeyboardBuilder()
    kb.row(list_button())
    await edit_or_send_message(
        callback.message,
        menu_text(
            "Новый розыгрыш",
            "Чтобы начать после подтверждения и завершить вручную, пришлите только название.",
            "Чтобы задать период, отправьте условия одним сообщением. Порядок строк:\n"
            "1. Название розыгрыша\n"
            "2. Начало — «сейчас» или будущая дата и время (МСК)\n"
            "3. Окончание (МСК). Эту строку можно пропустить.",
            f"<pre>Розыгрыш недели\n{tomorrow:%d.%m.%Y} 00:00\n{tomorrow + timedelta(days=7):%d.%m.%Y} 00:00</pre>",
            "В примере розыгрыш длится семь полных дней и заканчивается ровно в указанную полночь.",
        ),
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


@router.message(ContestDraft.details)
async def review_contest(message: Message, state: FSMContext):
    """Показывает условия перед запуском конкурса."""
    try:
        draft = parse_contest_details(message.text or "")
    except ValueError as exc:
        await message.answer(str(exc))
        return
    token = uuid4().hex
    await state.set_data({**draft, "token": token})
    await state.set_state(ContestDraft.review)
    start = (
        moscow_time(datetime.fromisoformat(draft["starts_at"])) + " МСК"
        if draft["starts_at"]
        else "сразу после подтверждения"
    )
    end = (
        moscow_time(datetime.fromisoformat(draft["ends_at"])) + " МСК" if draft["ends_at"] else "до ручного завершения"
    )
    kb = InlineKeyboardBuilder()
    kb.row(
        button("Только личные счётчики", "private", token=token),
        button("Личные счётчики и общий рейтинг", "public", token=token),
        width=1,
    )
    kb.row(button("Изменить условия", "create"), list_button(), width=1)
    await message.answer(
        menu_text(
            "Подтвердить розыгрыш",
            escape(draft["name"]),
            f"Начало — {start}\nОкончание — {end}",
            "Все виды приглашений. Каждый новый клиент, который зарегистрируется и подтвердит приглашение "
            "в этот период, принесёт пригласившему один билет.",
            "Выберите, какую статистику увидят участники, чтобы подтвердить розыгрыш.",
        ),
        reply_markup=kb.as_markup(),
    )


@router.callback_query(ContestDraft.review, ContestAction.filter(F.action.in_({"private", "public"})))
async def confirm_contest(
    callback: CallbackQuery, state: FSMContext, session: AsyncSession, callback_data: ContestAction
):
    """Сохраняет подтверждённый конкурс."""
    draft = await state.get_data()
    if not callback_data.token or callback_data.token != draft.get("token"):
        await callback.answer("Откройте последнее подтверждение розыгрыша.", show_alert=True)
        return
    try:
        contest = await create_contest(
            session,
            name=draft["name"],
            starts_at=datetime.fromisoformat(draft["starts_at"]) if draft["starts_at"] else None,
            ends_at=datetime.fromisoformat(draft["ends_at"]) if draft["ends_at"] else None,
            show_leaderboard=callback_data.action == "public",
            creation_key=draft["token"],
        )
    except ValueError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    await show_contest(callback, session, contest)
    await state.clear()


async def show_contest(callback: CallbackQuery, session: AsyncSession, contest: InvitationContest):
    """Показывает границы, участников и счётчики конкурса."""
    rows = (await session.execute(invitation_participants(contest_filters(contest)).limit(5))).mappings().all()
    status = contest_status(contest)
    board = [f"Клиент #{row.inviter_id} — {row.weight}" for row in rows]
    kb = InlineKeyboardBuilder()
    kb.row(button("Обновить", "view", contest.id))
    kb.row(
        button(
            "Скрыть общий рейтинг" if contest.show_leaderboard else "Опубликовать общий рейтинг",
            "hide" if contest.show_leaderboard else "publish",
            contest.id,
        )
    )
    if status in ("scheduled", "active"):
        kb.row(
            button(
                "Снять с расписания" if status == "scheduled" else "Завершить розыгрыш",
                "cancel_prompt" if status == "scheduled" else "finish_prompt",
                contest.id,
            )
        )
    kb.row(list_button())
    await release_session_early(session)
    await edit_or_send_message(
        callback.message,
        menu_text(
            escape(contest.name),
            _STATUSES[status],
            f"Начало — {moscow_time(contest.starts_at)} МСК",
            f"Окончание — {moscow_time(contest.ends_at)} МСК" if contest.ends_at else "До ручного завершения",
            _KINDS.get(contest.kind, "Все виды приглашений")
            + (f" · {escape(contest.source_code)}" if contest.source_code else ""),
            "Участникам видны личные счётчики и общий рейтинг."
            if contest.show_leaderboard
            else "Участникам видны личные счётчики.",
            f"Всего билетов за период — {rows[0]['total_tickets'] if rows else 0}",
            "Лидеры по числу приглашённых\n" + "\n".join(board) if board else "",
        ),
        reply_markup=kb.as_markup(),
    )
    await callback.answer()


@router.callback_query(
    ContestAction.filter(
        F.action.in_({"view", "publish", "hide", "cancel_prompt", "finish_prompt", "cancel", "finish"})
    )
)
async def manage_contest(callback: CallbackQuery, callback_data: ContestAction, session: AsyncSession):
    """Меняет видимость рейтинга или завершает конкретный розыгрыш."""
    action, contest_id = callback_data.action, callback_data.id
    if not 0 < contest_id < 2**31:
        await callback.answer("Розыгрыш не найден", show_alert=True)
        return
    if action.endswith("_prompt"):
        contest = await session.get(InvitationContest, contest_id)
        if contest is None or contest.cancelled_at is not None:
            await callback.answer("Розыгрыш не найден", show_alert=True)
            return
        kb = InlineKeyboardBuilder()
        kb.row(button("Подтвердить", action.removesuffix("_prompt"), contest_id), button("Назад", "view", contest_id))
        question = (
            "Снять запланированный розыгрыш?"
            if action == "cancel_prompt"
            else "Завершить розыгрыш сейчас? Счётчики сохранят результаты за прошедший период."
        )
        await edit_or_send_message(
            callback.message, menu_text(escape(contest.name), question), reply_markup=kb.as_markup()
        )
        await callback.answer()
        return
    try:
        if action == "cancel":
            removed = await cancel_scheduled_contest(session, contest_id)
            await release_session_early(session)
            kb = InlineKeyboardBuilder()
            kb.row(list_button())
            await edit_or_send_message(
                callback.message,
                "Розыгрыш снят с расписания." if removed else "Розыгрыш не найден.",
                reply_markup=kb.as_markup(),
            )
            await callback.answer()
            return
        if action == "finish":
            contest = await finish_contest(session, contest_id)
        elif action in ("publish", "hide"):
            contest = await set_contest_visibility(session, contest_id, show_leaderboard=action == "publish")
        else:
            contest = await session.get(InvitationContest, contest_id)
    except ValueError as exc:
        await callback.answer(str(exc), show_alert=True)
        return
    if contest is None or contest.cancelled_at is not None:
        await callback.answer("Розыгрыш не найден", show_alert=True)
        return
    await show_contest(callback, session, contest)
