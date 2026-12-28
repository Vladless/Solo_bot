import html
import re

from datetime import datetime, timezone

import pytz

from aiogram import F, Router, types
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageOriginHiddenUser,
    MessageOriginUser,
    WebAppInfo,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.constants import PAYMENT_SYSTEMS_EXCLUDED
from database import (
    async_session_maker,
    update_trial,
)
from database.access.resolution import (
    TelegramId,
    UserId,
    chat_id_for_user,
    resolve_user_optional,
    user_id_from_legacy_ref,
)
from database.models import Admin, Identity, Key, ManualBan, Payment, Referral, Tariff, User
from database.subscription_events import get_user_subscription_history, resolve_user_ref_by_client_id
from database.web_notifications import notify_web
from filters.admin import HasPermission, IsAdminFilter
from filters.permissions import PERM_USERS
from logger import logger
from services.profile_transfer import can_transfer_profile
from services.trial_restore import queue_trial_restored, restore_trials_without_keys, trial_notifications_enabled
from settings.config import USERNAME_BOT
from utils.csv_export import export_referrals_csv

from ..panel.headers import card, menu_text, quote, section
from ..panel.keyboard import (
    AdminPanelCallback,
    build_admin_back_btn,
    build_admin_back_kb,
)
from .keyboard import (
    SITE_TAB_LABELS,
    AdminUserEditorCallback,
    build_editor_kb,
    build_user_edit_kb,
    build_user_site_send_kb,
    build_user_site_tabs_kb,
)
from .users_states import UserEditorState


MOSCOW_TZ = pytz.timezone("Europe/Moscow")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

router = Router()
quick_search_router = Router(name="admin_quick_user_search")

SEARCH_PAGE_SIZE = 8
SEARCH_LIMIT_PER_SOURCE = 60
TELEGRAM_PROFILE_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t|telegram)\.me/([a-zA-Z0-9_]{1,32})/?(?:[?#].*)?$", re.IGNORECASE
)
QUICK_SEARCH_IGNORED_WORDS = frozenset({
    "привет",
    "здравствуйте",
    "хай",
    "hello",
    "hi",
    "да",
    "нет",
    "yes",
    "no",
    "ok",
    "хорошо",
    "спасибо",
    "thanks",
    "пока",
    "bye",
    "готово",
    "done",
    "ясно",
    "понятно",
    "отлично",
    "плохо",
    "ок",
    "окей",
    "отмена",
    "cancel",
    "назад",
    "back",
    "старт",
    "начать",
    "начало",
    "меню",
    "menu",
    "start",
    "купить",
    "оформить",
    "подписаться",
    "подписка",
    "приобрести",
    "buy",
    "тариф",
    "тарифы",
})


def normalize_search_query(raw: str) -> str:
    """Преобразует ссылку Telegram в username."""
    raw = (raw or "").strip()
    match = TELEGRAM_PROFILE_RE.fullmatch(raw)
    return match.group(1) if match else raw


def is_quick_search_query(message: Message) -> bool:
    """Распознаёт данные клиента для поиска сообщением."""
    origin = message.forward_origin
    if (
        isinstance(origin, MessageOriginUser | MessageOriginHiddenUser)
        or message.forward_from
        or message.forward_sender_name
    ):
        return True
    if origin is not None or message.forward_from_chat:
        return False
    raw = (message.text or "").strip()
    if not raw or raw.startswith("/") or "\n" in raw or raw.casefold() in QUICK_SEARCH_IGNORED_WORDS:
        return False
    if raw.isascii() and raw.isdecimal():
        return len(raw) <= 19
    return 3 <= len(raw) <= 256 and any(char.isalnum() for char in raw)


async def _fetch_search_candidates(session: AsyncSession, uid_reasons: dict[int, set[str]]) -> list[dict]:
    if not uid_reasons:
        return []
    uids = list(uid_reasons.keys())
    rows = (
        await session.execute(
            select(User.id, User.tg_id, User.username, User.first_name, User.last_name, Identity.email)
            .join(Identity, User.identity_id == Identity.id, isouter=True)
            .where(User.id.in_(uids))
        )
    ).all()
    key_owners = {
        r[0] for r in (await session.execute(select(Key.user_id).where(Key.user_id.in_(uids)).distinct())).all()
    }
    results = []
    for uid, tg, username, first, last, email in rows:
        bits = []
        display_name = " ".join(p for p in (first, last) if p)
        if display_name:
            bits.append(display_name)
        if username:
            bits.append(f"@{username}")
        bits.append(f"tg {tg}" if tg is not None else f"id {uid}")
        if email:
            bits.append(email)
        prefix = "👤🔑" if uid in key_owners else "👤"
        label = (f"{prefix} " + " · ".join(bits))[:64]
        results.append({"ref": int(uid), "label": label})
    results.sort(key=lambda c: c["label"].lower())
    return results


async def smart_user_search(session: AsyncSession, raw: str) -> list[dict]:
    """Ищет клиента по идентификаторам и контактным данным."""
    raw = normalize_search_query(raw)
    if not raw:
        return []
    if raw.startswith("@") and len(raw) > 1:
        raw = raw[1:].strip()
    like = f"%{raw}%"
    lowered = raw.lower()
    numeric_id = int(raw) if raw.isascii() and raw.isdecimal() and len(raw) <= 19 else None
    if numeric_id is not None and numeric_id > 9_223_372_036_854_775_807:
        numeric_id = None
    is_uuid = bool(UUID_RE.match(raw))

    uid_reasons: dict[int, set[str]] = {}

    def note(uid, reason: str) -> None:
        if uid is None:
            return
        uid_reasons.setdefault(int(uid), set()).add(reason)

    exact_conds = [func.lower(User.username) == lowered]
    if numeric_id is not None:
        exact_conds += [User.tg_id == numeric_id, User.id == numeric_id]
    for (uid,) in (await session.execute(select(User.id).where(or_(*exact_conds)))).all():
        note(uid, "профиль")

    user_conds = [User.username.ilike(like), User.first_name.ilike(like), User.last_name.ilike(like)]
    full_name = func.coalesce(User.first_name, "") + " " + func.coalesce(User.last_name, "")
    user_conds.append(full_name.ilike(like))
    for (uid,) in (await session.execute(select(User.id).where(or_(*user_conds)).limit(SEARCH_LIMIT_PER_SOURCE))).all():
        note(uid, "профиль")

    key_conds = [
        Key.email.ilike(like),
        Key.alias.ilike(like),
        Key.remnawave_link.ilike(like),
        func.lower(Key.client_id) == lowered,
    ]
    for (uid,) in (
        await session.execute(select(Key.user_id).where(or_(*key_conds)).limit(SEARCH_LIMIT_PER_SOURCE))
    ).all():
        note(uid, "подписка")

    pay_conds = [Payment.payment_id == raw]
    if numeric_id is not None and numeric_id <= 2_147_483_647:
        pay_conds.append(Payment.id == numeric_id)
    pay_rows = (
        await session.execute(
            select(Payment.user_id, Payment.tg_id).where(or_(*pay_conds)).limit(SEARCH_LIMIT_PER_SOURCE)
        )
    ).all()
    pending_tg: set[int] = set()
    for u_id, tg in pay_rows:
        if u_id is not None:
            note(u_id, "платеж")
        elif tg is not None:
            pending_tg.add(int(tg))
    if pending_tg:
        for (uid,) in (await session.execute(select(User.id).where(User.tg_id.in_(pending_tg)))).all():
            note(uid, "платеж")

    id_conds = [Identity.email.ilike(like), Identity.google_sub == raw, Identity.yandex_sub == raw]
    if is_uuid:
        id_conds.append(func.lower(Identity.id) == lowered)
    ident_rows = (
        await session.execute(select(Identity.id, Identity.tg_id).where(or_(*id_conds)).limit(SEARCH_LIMIT_PER_SOURCE))
    ).all()
    ident_ids = [iid for iid, _ in ident_rows]
    ident_tgs = {int(tg) for _, tg in ident_rows if tg is not None}
    if ident_ids:
        for (uid,) in (await session.execute(select(User.id).where(User.identity_id.in_(ident_ids)))).all():
            note(uid, "веб-аккаунт")
    if ident_tgs:
        for (uid,) in (await session.execute(select(User.id).where(User.tg_id.in_(ident_tgs)))).all():
            note(uid, "веб-аккаунт")

    if is_uuid:
        ref, _src = await resolve_user_ref_by_client_id(session, raw)
        if ref is not None:
            u = await resolve_user_optional(session, ref)
            if u is not None:
                note(u.id, "история")

    return await _fetch_search_candidates(session, uid_reasons)


async def search_from_forward(session: AsyncSession, fwd) -> list[dict]:
    """Ищет клиента по пересланному сообщению."""
    rows = (await session.execute(select(User.id).where(User.tg_id == int(fwd.id)))).all()
    uid_reasons = {int(uid): {"профиль"} for (uid,) in rows}
    return await _fetch_search_candidates(session, uid_reasons)


async def _render_search_results(target: types.Message, results: list[dict], query: str, page: int, edit: bool) -> None:
    pages = max(1, (len(results) + SEARCH_PAGE_SIZE - 1) // SEARCH_PAGE_SIZE)
    page = max(1, min(page, pages))
    start = (page - 1) * SEARCH_PAGE_SIZE
    chunk = results[start : start + SEARCH_PAGE_SIZE]

    text = menu_text(
        "Результаты поиска",
        "Выберите нужного клиента.",
        section("🔍 Поиск", f"Запрос: {html.escape(query)}", f"Найдено: {len(results)}"),
    )
    builder = InlineKeyboardBuilder()
    for c in chunk:
        builder.row(
            InlineKeyboardButton(
                text=c["label"],
                callback_data=AdminUserEditorCallback(action="users_editor", user_id=int(c["ref"]), edit=True).pack(),
            )
        )
    nav: list[InlineKeyboardButton] = []
    if page > 1:
        nav.append(
            InlineKeyboardButton(text="◀️", callback_data=AdminPanelCallback(action="search_page", page=page - 1).pack())
        )
    if pages > 1:
        nav.append(
            InlineKeyboardButton(
                text=f"{page}/{pages}", callback_data=AdminPanelCallback(action="search_page", page=page).pack()
            )
        )
    if page < pages:
        nav.append(
            InlineKeyboardButton(text="▶️", callback_data=AdminPanelCallback(action="search_page", page=page + 1).pack())
        )
    if nav:
        builder.row(*nav)
    builder.row(build_admin_back_btn())

    markup = builder.as_markup()
    if edit:
        await target.edit_text(text=text, reply_markup=markup)
    else:
        await target.answer(text=text, reply_markup=markup)


@router.callback_query(
    AdminPanelCallback.filter(F.action == "search_user"),
    IsAdminFilter(),
)
async def handle_search_user(callback_query: CallbackQuery, state: FSMContext):
    text = menu_text(
        "Поиск клиента",
        "Пришлите любые данные — бот найдёт карточку.",
        card(
            section(
                "🔎 Что подойдёт",
                "ID, username или имя",
                "почта веб-кабинета",
                "UUID веб-аккаунта",
                "ID, ссылка или имя подписки",
                "ID платежа",
            ),
            section("✉️ Или так", "перешлите сообщение клиента"),
        ),
    )

    await state.set_state(UserEditorState.waiting_for_user_data)
    await callback_query.message.edit_text(text=text, reply_markup=build_admin_back_kb())


@router.message(UserEditorState.waiting_for_user_data, IsAdminFilter())
async def handle_user_data_input(
    message: Message, state: FSMContext, session: AsyncSession, *, automatic: bool = False
):
    """Показывает результаты поиска по сообщению администратора."""
    kb = build_admin_back_kb()
    origin = message.forward_origin
    fwd = origin.sender_user if isinstance(origin, MessageOriginUser) else message.forward_from
    hidden_name = (
        origin.sender_user_name if isinstance(origin, MessageOriginHiddenUser) else message.forward_sender_name
    )

    if fwd:
        raw = (
            (f"@{fwd.username}" if fwd.username else None)
            or " ".join(p for p in (fwd.first_name, fwd.last_name) if p)
            or str(fwd.id)
        )
        results = await search_from_forward(session, fwd)
    elif hidden_name:
        raw = hidden_name.strip()
        results = await smart_user_search(session, raw)
    elif message.text:
        raw = message.text.strip()
        results = await smart_user_search(session, raw)
    else:
        if automatic:
            raise SkipHandler
        await message.answer(
            text=menu_text("Клиент", "Пришлите текст или перешлите сообщение клиента."),
            reply_markup=kb,
        )
        return

    if not results:
        explicit_query = (
            fwd or hidden_name or raw.isdecimal() or raw.startswith("@") or TELEGRAM_PROFILE_RE.fullmatch(raw)
        )
        if automatic and not explicit_query:
            raise SkipHandler
        await message.answer(text=menu_text("Клиент", "Ничего не найдено."), reply_markup=kb)
        return

    if len(results) == 1:
        await process_user_search(message, state, session, results[0]["ref"], actor_tg_id=message.from_user.id)
        return

    await state.update_data(search_results=results, search_query=raw)
    await _render_search_results(message, results, raw, page=1, edit=False)


@quick_search_router.message(StateFilter(None), is_quick_search_query, HasPermission(PERM_USERS))
async def handle_quick_user_search(message: Message, state: FSMContext, session: AsyncSession) -> None:
    """Ищет клиента без открытия экрана поиска."""
    await handle_user_data_input(message, state, session, automatic=True)


@router.callback_query(
    AdminPanelCallback.filter(F.action == "search_page"),
    IsAdminFilter(),
    flags={"popup": True},
)
async def handle_search_page(
    callback_query: CallbackQuery,
    callback_data: AdminPanelCallback,
    state: FSMContext,
):
    data = await state.get_data()
    results = data.get("search_results")
    query = data.get("search_query", "")
    if not results:
        await callback_query.answer("Список устарел, повторите поиск", show_alert=True)
        return
    await _render_search_results(callback_query.message, results, query, page=callback_data.page, edit=True)
    await callback_query.answer()


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_send_message"),
    IsAdminFilter(),
)
async def handle_send_message(
    callback_query: types.CallbackQuery,
    callback_data: AdminUserEditorCallback,
    state: FSMContext,
):
    user_id = callback_data.user_id

    await callback_query.message.edit_text(
        text=(
            menu_text(
                "Сообщение клиенту",
                "Пришлите то, что нужно отправить.",
                section("📨 Подойдёт", "текст", "картинка", "текст с картинкой"),
                quote("Форматирование штатное телеграмное: жирный, курсив и прочее."),
            )
        ),
        reply_markup=build_editor_kb(user_id),
    )

    await state.update_data(user_id=user_id)
    await state.set_state(UserEditorState.waiting_for_message_text)


@router.message(UserEditorState.waiting_for_message_text, IsAdminFilter())
async def handle_message_text_input(message: Message, state: FSMContext):
    data = await state.get_data()
    user_id = data.get("user_id")
    text_message = message.html_text or message.text or message.caption or ""
    photo = message.photo[-1].file_id if message.photo else None

    max_len = 1024 if photo else 4096
    if len(text_message) > max_len:
        await message.answer(
            menu_text(
                "Сообщение клиенту",
                "⚠️ Сообщение слишком длинное.",
                section("📏 Длина", f"Максимум: {max_len}", f"Сейчас: {len(text_message)}"),
            ),
            reply_markup=build_editor_kb(user_id),
        )
        await state.clear()
        return

    await state.update_data(text=text_message, photo=photo)
    await state.set_state(UserEditorState.preview_message)

    if photo:
        await message.answer_photo(photo=photo, caption=text_message, parse_mode="HTML")
    else:
        await message.answer(text=text_message, parse_mode="HTML")

    await message.answer(
        menu_text("Клиент", "👀 Это предпросмотр сообщения. Отправить?"),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="📤 Отправить", callback_data="send_user_message"),
                    InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_user_message"),
                ]
            ]
        ),
    )


@router.callback_query(
    F.data == "send_user_message",
    IsAdminFilter(),
    UserEditorState.preview_message,
)
async def handle_send_user_message(callback_query: CallbackQuery, state: FSMContext, session: AsyncSession):
    data = await state.get_data()
    user_id = UserId(data["user_id"]) if data.get("user_id") is not None else None
    text_message = data.get("text")
    photo = data.get("photo")
    chat_id = await chat_id_for_user(session, user_id)

    delivered: list[str] = []
    failures: list[str] = []

    if chat_id is not None:
        try:
            if photo:
                await callback_query.bot.send_photo(
                    chat_id=chat_id,
                    photo=photo,
                    caption=text_message,
                    parse_mode="HTML",
                )
            else:
                await callback_query.bot.send_message(
                    chat_id=chat_id,
                    text=text_message,
                    parse_mode="HTML",
                )
            delivered.append("Telegram")
        except Exception as e:
            failures.append(f"Telegram: {e}")

    try:
        clean = re.sub(r"<[^>]+>", "", text_message or "").strip()
        lines = clean.split("\n", 1)
        title = lines[0][:120]
        body = lines[1].strip()[:300] if len(lines) > 1 else ""
        async with async_session_maker() as notify_session:
            await notify_web(notify_session, user_ref=user_id, type="message", title=title, message=body)
            await notify_session.commit()
        delivered.append("кабинет")
    except Exception as e:
        logger.warning("[UserManage] Ошибка web-уведомления для user_id={}: {}", user_id, e)
        failures.append(f"кабинет: {e}")

    if delivered:
        body = section("📬 Доставлено", *delivered)
        if failures:
            body = card(body, section("⚠️ Не дошло", *failures))
        screen = menu_text("Клиент", "✅ Сообщение отправлено.", body)
    else:
        screen = menu_text(
            "Клиент",
            "❌ Сообщение никуда не доставлено.",
            section("⚠️ Причины", *failures) if failures else quote("У клиента нет ни Telegram, ни кабинета."),
        )

    await callback_query.message.edit_text(text=screen, reply_markup=build_editor_kb(user_id))
    await state.clear()


@router.callback_query(
    F.data == "cancel_user_message",
    IsAdminFilter(),
    UserEditorState.preview_message,
)
async def handle_cancel_user_message(callback_query: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    user_id = data.get("user_id")
    await callback_query.message.edit_text(
        text=menu_text("Клиент", "Отправка отменена."),
        reply_markup=build_editor_kb(user_id),
    )
    await state.clear()


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_trial_restore"),
    IsAdminFilter(),
)
async def handle_trial_restore(
    callback_query: types.CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
):
    user_id = callback_data.user_id

    restored = await update_trial(session, user_id, 0)
    if restored:
        await queue_trial_restored(session, [restored])
    await callback_query.message.edit_text(
        text=menu_text("Клиент", "✅ Триал восстановлен." if restored else "Пробный период уже доступен."),
        reply_markup=build_editor_kb(user_id),
    )


@router.callback_query(
    AdminPanelCallback.filter(F.action == "restore_trials"),
    IsAdminFilter(),
)
async def confirm_restore_trials(callback_query: types.CallbackQuery):
    builder = InlineKeyboardBuilder()
    builder.button(
        text="✅ Подтвердить",
        callback_data=AdminPanelCallback(action="confirm_restore_trials").pack(),
    )
    builder.row(build_admin_back_btn())

    await callback_query.message.edit_text(
        text=(
            menu_text(
                "Клиент",
                "⚠️ Вернуть клиентам пробный период?",
                quote("Только тем, у кого нет подписок — ни активных, ни истёкших."),
                "Бот отправит уведомления в Telegram при наличии пробного тарифа."
                if trial_notifications_enabled()
                else "Уведомления отключены.",
            )
        ),
        reply_markup=builder.as_markup(),
    )


@router.callback_query(
    AdminPanelCallback.filter(F.action == "confirm_restore_trials"),
    IsAdminFilter(),
)
async def restore_trials(callback_query: types.CallbackQuery, session: AsyncSession):
    restored = await restore_trials_without_keys(session)

    builder = InlineKeyboardBuilder()
    builder.row(build_admin_back_btn())

    await callback_query.message.edit_text(
        text=menu_text("Клиент", f"✅ Пробный период вернули {restored} клиентам без подписок."),
        reply_markup=builder.as_markup(),
    )


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_export_referrals"),
    IsAdminFilter(),
)
async def handle_users_export_referrals(
    callback_query: types.CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
):
    referrer_tg_id = callback_data.user_id

    csv_file = await export_referrals_csv(referrer_tg_id, session)

    if csv_file is None:
        await callback_query.message.answer(menu_text("Клиент", "У клиента нет рефералов."))
        return

    await callback_query.message.answer_document(
        document=csv_file,
        caption=f"Список рефералов для пользователя {referrer_tg_id}.",
    )


async def process_user_search(
    message: types.Message,
    state: FSMContext,
    session: AsyncSession,
    user_id: int | None = None,
    edit: bool = False,
    actor_tg_id: int | None = None,
    *,
    tg_id: int | None = None,
) -> None:
    """Показывает клиента по внутреннему или Telegram ID."""
    user_id = UserId(user_id) if user_id is not None else TelegramId(tg_id)
    await state.clear()

    resolved_id = await user_id_from_legacy_ref(session, user_id)
    u = await session.scalar(select(User).where(User.id == resolved_id)) if resolved_id is not None else None
    if u is None:
        await message.answer(
            text=menu_text("Клиент", "❌ Клиент с таким ID не найден."),
            reply_markup=build_admin_back_kb(),
        )
        return
    uid = UserId(u.id)
    real_tg_id = u.tg_id
    identity_email = None
    if u.identity_id:
        identity_email = await session.scalar(select(Identity.email).where(Identity.id == u.identity_id))

    stmt_user = select(User.username, User.balance, User.created_at, User.updated_at, User.trial).where(User.id == uid)
    result_user = await session.execute(stmt_user)
    user_data = result_user.first()

    if not user_data:
        await message.answer(
            text=menu_text("Клиент", "❌ Клиент с таким ID не найден."),
            reply_markup=build_admin_back_kb(),
        )
        return

    username, balance, created_at, updated_at, trial = user_data
    balance = int(balance or 0)
    created_at_str = created_at.replace(tzinfo=pytz.UTC).astimezone(MOSCOW_TZ).strftime("%d.%m.%y")
    updated_at_str = updated_at.replace(tzinfo=pytz.UTC).astimezone(MOSCOW_TZ).strftime("%d.%m.%y %H:%M")

    trial_status = "использован" if trial == 1 else "доступен"

    stmt_ref_count = select(func.count()).select_from(Referral).where(Referral.referrer_user_id == uid)
    result_ref = await session.execute(stmt_ref_count)
    referral_count = result_ref.scalar_one()

    stmt_ref_by = select(Referral.referrer_user_id).where(Referral.referred_user_id == uid).limit(1)
    result_ref_by = await session.execute(stmt_ref_by)
    referrer_uid = result_ref_by.scalar_one_or_none()

    referrer_text = None
    if referrer_uid:
        stmt_referrer = select(User.username, User.tg_id).where(User.id == referrer_uid)
        result_referrer = await session.execute(stmt_referrer)
        ref_row = result_referrer.first()
        ref_username = ref_row[0] if ref_row else None
        ref_tg = ref_row[1] if ref_row else None
        ref_label = int(ref_tg) if ref_tg is not None else int(referrer_uid)
        if ref_username:
            referrer_text = f"Пригласил: <code>@{html.escape(ref_username)}</code> (<code>{ref_label}</code>)"
        else:
            referrer_text = f"Пригласил: {ref_label}"

    stmt = select(
        func.count(Payment.id),
        func.coalesce(func.sum(Payment.amount), 0),
    ).where(
        Payment.status == "success",
        Payment.user_id == uid,
        Payment.payment_system.notin_(PAYMENT_SYSTEMS_EXCLUDED),
    )
    result = await session.execute(stmt)
    topups_amount, topups_sum = result.one_or_none() or (0, 0)

    stmt_keys = select(Key).where(Key.user_id == uid)
    result_keys = await session.execute(stmt_keys)
    key_records = result_keys.scalars().all()

    stmt_ban = select(ManualBan).where(ManualBan.user_id == uid).limit(1)
    result_ban = await session.execute(stmt_ban)
    ban_record = result_ban.scalar_one_or_none()

    ban_info = None
    ban_reason = None
    is_banned = ban_record is not None
    if ban_record:
        if ban_record.reason == "shadow":
            ban_info = "Теневой бан"
        elif ban_record.until:
            until_str = ban_record.until.replace(tzinfo=pytz.UTC).astimezone(MOSCOW_TZ).strftime("%d.%m.%Y %H:%M")
            ban_info = f"До {until_str}"
            if ban_record.reason:
                ban_reason = ban_record.reason
        else:
            ban_info = "Навсегда"
            if ban_record.reason:
                ban_reason = ban_record.reason

    from core.settings.web_config import get_site_url, is_web_enabled

    who = [
        f"TG ID: {real_tg_id if real_tg_id is not None else '—'}",
        f"Логин: @{username}" if username else "Логин: —",
        f"Почта: {identity_email if identity_email else '—'}",
    ]

    money = [f"Баланс: {balance} ₽"]
    if topups_amount:
        money.append(f"Пополнил: <code>{topups_sum} ₽</code> (<code>{topups_amount}</code>)")

    activity = [f"Пришёл: {created_at_str}", f"Активен: {updated_at_str}"]
    if referral_count:
        activity.append(f"Привёл: {referral_count}")
    if referrer_text:
        activity.append(referrer_text)
    activity.append(f"Пробный: {trial_status}")

    blocks = [section("👤 Данные", *who), section("💰 Деньги", *money), section("📈 Активность", *activity)]
    if ban_info:
        blocks.append(section("🚫 Блокировка", ban_info, f"Причина: {ban_reason}" if ban_reason else ""))
    if is_web_enabled() and get_site_url():
        blocks.append(section("🌐 Кабинет", f"<code>https://telegram.me/{USERNAME_BOT}?start=tab_keys</code>"))

    text = card(*blocks)

    effective_actor_tg_id = actor_tg_id or (message.from_user.id if message.from_user else None)
    admin_role = None
    if effective_actor_tg_id is not None:
        admin_role = await session.scalar(select(Admin.role).where(Admin.tg_id == effective_actor_tg_id))

    has_email = identity_email is not None and str(identity_email).strip() != ""
    has_tg = real_tg_id is not None
    kb = await build_user_edit_kb(
        uid,
        key_records,
        is_banned=is_banned,
        admin_role=admin_role,
        has_email=has_email,
        has_tg=has_tg,
        legacy_tg_id=real_tg_id,
        can_transfer=bool(effective_actor_tg_id and await can_transfer_profile(session, effective_actor_tg_id)),
    )

    screen = menu_text(
        "Клиент", f"@{username}" if username else f"<code>{real_tg_id if real_tg_id is not None else uid}</code>", text
    )

    if edit:
        try:
            await message.edit_text(text=screen, reply_markup=kb, disable_web_page_preview=True)
        except TelegramBadRequest:
            pass
    else:
        await message.answer(text=screen, reply_markup=kb, disable_web_page_preview=True)


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_editor"),
    IsAdminFilter(),
)
async def handle_users_editor(
    callback: CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
    state: FSMContext,
):
    await process_user_search(
        callback.message,
        state=state,
        session=session,
        user_id=callback_data.user_id,
        edit=callback_data.edit,
        actor_tg_id=callback.from_user.id,
    )


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_site"),
    IsAdminFilter(),
)
async def handle_users_site(callback: CallbackQuery, callback_data: AdminUserEditorCallback):
    text = menu_text(
        "Ссылки на кабинет",
        "Выберите вкладку.",
        quote("Бот покажет ссылку для клиента — она откроет его кабинет сразу на этой вкладке."),
    )
    try:
        await callback.message.edit_text(
            text=text,
            reply_markup=build_user_site_tabs_kb(callback_data.user_id),
            disable_web_page_preview=True,
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_site_tab"),
    IsAdminFilter(),
    flags={"popup": True},
)
async def handle_users_site_tab(callback: CallbackQuery, callback_data: AdminUserEditorCallback):
    tab = str(callback_data.data or "")
    label = SITE_TAB_LABELS.get(tab)
    if not label:
        await callback.answer("Неизвестная вкладка", show_alert=True)
        return
    text = menu_text(
        "Ссылка на кабинет",
        f"Вкладка: <b>{label}</b>",
        quote("Нажмите «Отправить» — клиент получит в чате кнопку, открывающую эту вкладку кабинета."),
    )
    try:
        await callback.message.edit_text(
            text=text,
            reply_markup=build_user_site_send_kb(callback_data.user_id, tab),
            disable_web_page_preview=True,
        )
    except TelegramBadRequest:
        pass
    await callback.answer()


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_site_send"),
    IsAdminFilter(),
    flags={"popup": True},
)
async def handle_users_site_send(
    callback: CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
):
    tab = str(callback_data.data or "")
    label = SITE_TAB_LABELS.get(tab)
    if not label:
        await callback.answer("Неизвестная вкладка", show_alert=True)
        return

    from core.settings.web_config import get_site_url, is_web_enabled, is_web_open_in_browser

    if not is_web_enabled():
        await callback.answer("Веб-кабинет выключен", show_alert=True)
        return
    site_url = get_site_url()
    if not site_url:
        await callback.answer("Не задан адрес сайта", show_alert=True)
        return

    chat_id = await chat_id_for_user(session, callback_data.user_id)
    if chat_id is None:
        await callback.answer("У клиента нет Telegram", show_alert=True)
        return

    builder = InlineKeyboardBuilder()
    if is_web_open_in_browser():
        button = InlineKeyboardButton(text=f"🌐 {label}", url=f"{site_url}/dashboard?tab={tab}")
    else:
        button = InlineKeyboardButton(
            text=f"🌐 {label}",
            web_app=WebAppInfo(url=f"{site_url}/dashboard?tab={tab}&webapp=1"),
        )
    builder.row(button)

    try:
        await callback.bot.send_message(
            chat_id,
            "Откройте раздел в личном кабинете 👇",
            reply_markup=builder.as_markup(),
        )
    except Exception as e:
        logger.warning(f"[users_site_send] send to {callback_data.user_id} failed: {e}")
        await callback.answer("Клиент не запускал бота", show_alert=True)
        return
    await callback.answer(f"✅ Отправлено клиенту: {label}", show_alert=True)


SUB_HISTORY_LIMIT = 20


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_sub_history"),
    IsAdminFilter(),
    flags={"popup": True},
)
async def handle_user_sub_history(
    callback: CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
):
    u = await resolve_user_optional(session, callback_data.user_id)
    if u is None:
        await callback.answer("Клиент не найден", show_alert=True)
        return

    history = await get_user_subscription_history(session, user_id=u.id, tg_id=u.tg_id)

    back_kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="◀️ Назад",
                    callback_data=AdminUserEditorCallback(
                        action="users_editor", user_id=callback_data.user_id, edit=True
                    ).pack(),
                )
            ]
        ]
    )

    if not history:
        await callback.message.edit_text(
            menu_text("История подписок", "Все подписки клиента, от свежих к старым.", quote("Подписок пока не было")),
            reply_markup=back_kb,
        )
        return

    tariff_ids = {g["tariff_id"] for g in history if g["tariff_id"] is not None}
    tariff_names: dict[int, str] = {}
    if tariff_ids:
        rows = (await session.execute(select(Tariff.id, Tariff.name).where(Tariff.id.in_(tariff_ids)))).all()
        tariff_names = {r.id: r.name for r in rows}

    client_ids = [g["client_id"] for g in history]
    active_expiry: dict[str, int] = {}
    if client_ids:
        rows = (
            await session.execute(select(Key.client_id, Key.expiry_time).where(Key.client_id.in_(client_ids)))
        ).all()
        active_expiry = {r.client_id: r.expiry_time for r in rows}

    active_count = sum(1 for g in history if g["client_id"] in active_expiry)
    shown = history[:SUB_HISTORY_LIMIT]

    blocks = [section("🧾 Итого", f"Всего: {len(history)}", f"Активных: {active_count}")]

    for i, g in enumerate(shown, 1):
        cid = g["client_id"]
        short = f"{cid[:8]}…" if cid and len(cid) > 8 else (cid or "—")
        tariff = tariff_names.get(g["tariff_id"]) or (f"тариф #{g['tariff_id']}" if g["tariff_id"] else "—")
        created_str = g["first_at"].replace(tzinfo=pytz.UTC).astimezone(MOSCOW_TZ).strftime("%d.%m.%y")

        if cid in active_expiry:
            status = "🟢 Активна"
            exp_ms = active_expiry[cid]
        else:
            exp_ms = g["max_expiry"]
            if g["last_event"] == "deleted":
                status = "⚪️ Удалена"
            elif g["last_event"] == "expired":
                status = "🔴 Истекла"
            else:
                status = "⚪️ Завершена"

        if exp_ms:
            exp_str = datetime.fromtimestamp(exp_ms / 1000, tz=timezone.utc).astimezone(MOSCOW_TZ).strftime("%d.%m.%y")
        else:
            exp_str = "—"

        blocks.append(
            section(
                f"{status} · {i}",
                f"Тариф: {tariff}",
                f"Начало: {created_str}",
                f"Конец: {exp_str}",
                f"Продлений: {g['renewals'] or 0}",
                f"ID: {short}",
            )
        )

    if len(history) > len(shown):
        blocks.append(quote(f"Показаны последние {len(shown)} из {len(history)}"))

    try:
        await callback.message.edit_text(menu_text("История подписок", card(*blocks)), reply_markup=back_kb)
    except TelegramBadRequest:
        pass


async def _resolve_identity_for_user(session: AsyncSession, legacy_ref: int) -> Identity | None:
    u = await resolve_user_optional(session, legacy_ref)
    if u is None or not u.identity_id:
        return None
    return await session.scalar(select(Identity).where(Identity.id == u.identity_id))


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_unlink_email"),
    IsAdminFilter(),
    flags={"popup": True},
)
async def handle_unlink_email(
    callback: CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
    state: FSMContext,
):
    from database.identities import detach_email

    identity = await _resolve_identity_for_user(session, callback_data.user_id)
    if identity is None:
        await callback.answer("Веб-аккаунт не привязан", show_alert=True)
        return
    if identity.email is None:
        await callback.answer("Email уже не привязан", show_alert=True)
        return
    if identity.tg_id is None:
        await callback.answer("Нельзя отвязать email — это единственный способ входа", show_alert=True)
        return
    result = await detach_email(session, identity.id)
    if result is None:
        await callback.answer("Не удалось отвязать email", show_alert=True)
        return
    await callback.answer("Email отвязан", show_alert=False)
    await process_user_search(
        callback.message,
        state=state,
        session=session,
        user_id=callback_data.user_id,
        edit=True,
        actor_tg_id=callback.from_user.id,
    )


@router.callback_query(
    AdminUserEditorCallback.filter(F.action == "users_unlink_tg"),
    IsAdminFilter(),
    flags={"popup": True},
)
async def handle_unlink_tg(
    callback: CallbackQuery,
    callback_data: AdminUserEditorCallback,
    session: AsyncSession,
    state: FSMContext,
):
    from database.identities import detach_telegram

    identity = await _resolve_identity_for_user(session, callback_data.user_id)
    if identity is None:
        await callback.answer("Веб-аккаунт не привязан", show_alert=True)
        return
    if identity.tg_id is None:
        await callback.answer("Telegram уже не привязан", show_alert=True)
        return
    if identity.email is None:
        await callback.answer("Нельзя отвязать TG — нет email для входа", show_alert=True)
        return
    result = await detach_telegram(session, identity.id)
    if result is None:
        await callback.answer("Не удалось отвязать Telegram", show_alert=True)
        return
    await callback.answer("Telegram отвязан", show_alert=False)
    await process_user_search(
        callback.message,
        state=state,
        session=session,
        user_id=callback_data.user_id,
        edit=True,
        actor_tg_id=callback.from_user.id,
    )
