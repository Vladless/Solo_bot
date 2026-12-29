from hashlib import sha256
from html import escape

from aiogram import Router
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import select

from database import async_session_maker
from database.cache_purge import flush_purges
from database.models.web import WebDomain
from database.web_domains import lock_domain, normalize_domain, persist_domain, primary_domain
from filters.admin import get_admin_context

from ..panel.headers import menu_text, quote
from ..panel.keyboard import build_admin_back_btn


router = Router(name="admin_settings_domains")
_PAGE_SIZE = 8


class DomainState(StatesGroup):
    waiting_for_domain = State()


class DomainCallback(CallbackData, prefix="web_domain"):
    action: str
    key: str = ""
    page: int = 0


async def full_admin(event: CallbackQuery | Message) -> bool:
    if not getattr(event, "from_user", None):
        return False
    _, is_super, _ = await get_admin_context(event.from_user.id, fresh=True)
    return is_super


def _key(host: str) -> str:
    return sha256(host.encode()).hexdigest()[:24]


def domain_button(label: str, action: str, key: str = "", page: int = 0) -> InlineKeyboardButton:
    data = DomainCallback(action=action, key=key, page=page)
    return InlineKeyboardButton(text=label, callback_data=data.pack())


async def _domains():
    async with async_session_maker() as session:
        rows = await session.execute(select(WebDomain.host, WebDomain.enabled).order_by(WebDomain.host))
        primary = primary_domain()
        return [(host, enabled) for host, enabled in rows if host != primary]


async def _save(host: str, action: str) -> None:
    async with async_session_maker() as session:
        domain = await lock_domain(session, host)
        if host == primary_domain():
            raise ValueError("Это основной домен. Его адрес меняется в настройках сайта.")
        if action == "add":
            if domain is not None:
                raise ValueError("Домен уже добавлен. Выберите его в списке.")
            domain = WebDomain(host=host, pack_id="")
        elif domain is None or action not in ("on", "off"):
            raise ValueError("Обновите список доменов.")
        await persist_domain(session, domain, action != "off")
        await session.commit()
        await flush_purges(session)


async def _list_screen(page: int = 0, added: str = ""):
    domains = await _domains()
    if added:
        page = next((i // _PAGE_SIZE for i, (host, _) in enumerate(domains) if host == added), 0)
    last = max(0, (len(domains) - 1) // _PAGE_SIZE)
    page = min(max(0, page), last)
    builder = InlineKeyboardBuilder()
    for host, enabled in domains[page * _PAGE_SIZE : (page + 1) * _PAGE_SIZE]:
        builder.row(domain_button(f"{'🟢' if enabled else '🔴'} {host}", "view", _key(host), page))
    arrows = []
    if page:
        arrows.append(domain_button("←", "list", page=page - 1))
    if page < last:
        arrows.append(domain_button("→", "list", page=page + 1))
    if arrows:
        builder.row(*arrows)
    builder.row(domain_button("➕ Добавить домен", "add", page=page))
    builder.row(build_admin_back_btn("settings_web"))
    text = menu_text(
        "Домены",
        f"Основной домен · <code>{escape(primary_domain() or 'не указан')}</code>",
        f"Добавлен домен <code>{escape(added)}</code>" if added else "",
        quote("У всех сайтов общие пользователи, подписки и партнёрская программа."),
        "Выберите домен, чтобы включить или отключить сайт." if domains else "Дополнительных доменов пока нет.",
    )
    return text, builder.as_markup()


def _back(page: int = 0):
    return InlineKeyboardBuilder().row(domain_button("⬅️ Назад", "list", page=page)).as_markup()


@router.callback_query(DomainCallback.filter(), full_admin)
async def manage_domains(callback: CallbackQuery, callback_data: DomainCallback, state: FSMContext) -> None:
    await state.clear()
    action, page = callback_data.action, callback_data.page
    if action == "add":
        await state.set_state(DomainState.waiting_for_domain)
        text = menu_text(
            "Добавить домен",
            "Отправьте домен без протокола и пути, например <code>backup.example.com</code>.",
            quote("Направьте DNS на сервер сайта. Настройте HTTPS и передачу исходного Host на тот же бэкенд."),
        )
        markup = _back(page)
    elif action == "list":
        text, markup = await _list_screen(page)
    else:
        matches = [(host, enabled) for host, enabled in await _domains() if _key(host) == callback_data.key]
        if len(matches) != 1:
            await callback.answer("Обновите список доменов.", show_alert=True)
            return
        host, enabled = matches[0]
        if action == "view":
            text = menu_text(
                "Домен", f"<code>{escape(host)}</code>", "Отключить сайт?" if enabled else "Включить сайт?"
            )
            builder = InlineKeyboardBuilder()
            builder.row(
                domain_button("Отключить" if enabled else "Включить", "off" if enabled else "on", _key(host), page)
            )
            builder.row(domain_button("⬅️ Назад", "list", page=page))
            markup = builder.as_markup()
        else:
            try:
                await _save(host, action)
            except ValueError as exc:
                await callback.answer(str(exc), show_alert=True)
                return
            text, markup = await _list_screen(page)
    await callback.message.edit_text(text, reply_markup=markup)
    await callback.answer()


@router.message(DomainState.waiting_for_domain, full_admin)
async def add_domain(message: Message, state: FSMContext) -> None:
    try:
        host = normalize_domain(message.text or "")
        await _save(host, "add")
    except ValueError as exc:
        await message.answer(menu_text("Добавить домен", escape(str(exc))), reply_markup=_back())
        return
    await state.clear()
    text, markup = await _list_screen(added=host)
    await message.answer(text, reply_markup=markup)
