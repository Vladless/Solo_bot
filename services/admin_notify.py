from datetime import datetime
from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from pytz import timezone
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.client_origin import (
    INVITE_PARTNER,
    INVITE_REFERRAL,
    INVITE_UTM,
    ORIGIN_API,
    ORIGIN_BOT,
    ORIGIN_PWA,
    ORIGIN_WEB,
    ORIGIN_WEBAPP,
    client_invite,
    client_origin,
)
from core.executor import spawn
from database.access.resolution import TelegramId, UserId, public_tg_id, resolve_user_optional
from database.models import Identity, Referral, User
from handlers.admin.panel.headers import copy_fields, menu_text, section
from handlers.admin.users.keyboard import AdminUserEditorCallback
from logger import logger
from services.admin_payment_purpose import payment_purpose
from utils.referral_codes import decode_referral_code


MOSCOW_TZ = timezone("Europe/Moscow")


def _now_label() -> str:
    """Момент события по московскому времени: дата и время до секунд."""
    return datetime.now(MOSCOW_TZ).strftime("%d.%m.%y %H:%M:%S")


ORIGIN_LABELS = {
    ORIGIN_BOT: "бот",
    ORIGIN_WEB: "сайт",
    ORIGIN_WEBAPP: "WebApp",
    ORIGIN_PWA: "PWA",
    ORIGIN_API: "неизвестно",
}


def origin_label(origin: object) -> str:
    """Название канала для админа: бот, сайт, WebApp или PWA."""
    return ORIGIN_LABELS.get(str(origin or "").strip().lower(), "неизвестно")


INVITE_LABELS = {
    INVITE_REFERRAL: "реферал",
    INVITE_PARTNER: "партнёр",
    INVITE_UTM: "метка",
}

INVITE_DIRECT = "прямой запуск"


def _who(username: object, tg_id: object, user_id: object) -> str:
    """Как назвать пригласившего: ник, иначе telegram, иначе номер клиента."""
    nick = str(username or "").strip().lstrip("@")
    if nick:
        return f"@{nick}"
    telegram_id = public_tg_id(tg_id)
    if telegram_id:
        return f"tg {telegram_id}"
    return f"id {user_id}"


async def _partner_referrer(session: AsyncSession, tg_id: int) -> object | None:
    try:
        from modules.partner_program.models import Partner
    except Exception:
        return None
    return await session.scalar(select(Partner.partner_tg_id).where(Partner.joined_tg_id == int(tg_id)).limit(1))


async def resolve_attribution(session: AsyncSession, card: dict[str, object]) -> dict[str, object]:
    """Определяет источник привлечения клиента."""
    user_id = int(card["id"])
    tg_id = card.get("tg_id")

    referrer = (
        await session.execute(
            select(User.id, User.tg_id, User.username)
            .join(Referral, Referral.referrer_user_id == User.id)
            .where(Referral.referred_user_id == user_id)
            .limit(1)
        )
    ).first()
    if referrer is not None:
        return {"kind": INVITE_REFERRAL, "who": _who(referrer.username, referrer.tg_id, referrer.id)}

    if tg_id:
        partner_tg = await _partner_referrer(session, int(tg_id))
        if partner_tg:
            partner = (
                await session.execute(
                    select(User.id, User.tg_id, User.username).where(User.tg_id == int(partner_tg)).limit(1)
                )
            ).first()
            who = _who(partner.username, partner.tg_id, partner.id) if partner else f"tg {partner_tg}"
            return {"kind": INVITE_PARTNER, "who": who}

    invite = client_invite()
    if invite is not None:
        kind, ref = invite
        if kind == INVITE_UTM:
            return {"kind": INVITE_UTM, "who": None}
        if kind == INVITE_REFERRAL:
            referrer_ref = decode_referral_code(ref)
            inviter = await resolve_user_optional(session, referrer_ref) if referrer_ref is not None else None
            if inviter is not None:
                who = _who(inviter.username, inviter.tg_id, inviter.id)
            elif referrer_ref is not None:
                fallback_tg = referrer_ref if isinstance(referrer_ref, TelegramId) else None
                who = _who(None, fallback_tg, referrer_ref)
            else:
                who = None
            return {"kind": kind, "who": who}
        inviter = (
            (
                await session.execute(select(User.id, User.tg_id, User.username).where(User.tg_id == int(ref)).limit(1))
            ).first()
            if ref.lstrip("-").isdigit()
            else None
        )
        who = _who(inviter.username, inviter.tg_id, inviter.id) if inviter else f"tg {ref}"
        return {"kind": kind, "who": who}

    if card.get("source_code"):
        return {"kind": INVITE_UTM, "who": None}

    return {"kind": None, "who": None}


def _notifications_enabled(key: str) -> bool:
    from core.bootstrap import NOTIFICATIONS_CONFIG

    return bool((NOTIFICATIONS_CONFIG or {}).get(key, False))


def _site() -> tuple[bool, str]:
    from core.bootstrap import WEB_CONFIG

    config = WEB_CONFIG or {}
    url = str(config.get("SITE_URL") or "").strip().rstrip("/")
    return bool(config.get("WEB_ENABLED", False)) and bool(url), url


def build_client_keyboard(user_id: int, client_ref: int | None) -> InlineKeyboardMarkup:
    """Создаёт кнопки перехода к карточке клиента."""
    rows = [
        [
            InlineKeyboardButton(
                text="Открыть в боте",
                callback_data=AdminUserEditorCallback(action="users_editor", user_id=UserId(user_id)).pack(),
            )
        ]
    ]
    site_enabled, site_url = _site()
    if site_enabled:
        rows.append([InlineKeyboardButton(text="Открыть на сайте", url=f"{site_url}/admin/users?ref={user_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def load_client_card(session: AsyncSession, user_id: int) -> dict[str, object]:
    """Данные клиента для уведомления: ник, почта, telegram и рекламная метка."""
    row = (
        await session.execute(
            select(User.id, User.tg_id, User.username, User.source_code, Identity.email, Identity.signup_origin)
            .outerjoin(Identity, Identity.id == User.identity_id)
            .where(User.id == int(user_id))
            .limit(1)
        )
    ).first()
    if row is None:
        return {
            "id": int(user_id),
            "tg_id": None,
            "username": None,
            "source_code": None,
            "email": None,
            "signup_origin": None,
        }
    return {
        "id": int(row.id),
        "tg_id": int(row.tg_id) if row.tg_id is not None and row.tg_id > 0 else None,
        "username": row.username,
        "source_code": row.source_code,
        "email": row.email,
        "signup_origin": row.signup_origin,
    }


def _money(amount: float) -> str:
    """Сумма без лишних нулей: 609 ₽, 609.50 ₽."""
    value = float(amount)
    return f"{value:.0f} ₽" if value == int(value) else f"{value:.2f} ₽"


def _contact(card: dict[str, object], *, site_enabled: bool) -> str:
    """Форматирует ссылку на контакт клиента."""
    username = escape(str(card.get("username") or "").strip().lstrip("@"))
    if username:
        return f'<a href="https://t.me/{username}">@{username}</a>'
    email = escape(str(card.get("email") or "").strip())
    if site_enabled and email:
        return f'<a href="mailto:{email}">{email}</a>'
    tg_id = card.get("tg_id")
    return f'<a href="tg://user?id={tg_id}">Открыть в Telegram</a>' if tg_id else ""


def _client_lines(card: dict[str, object], *, site_enabled: bool) -> list[str]:
    """Формирует строки с номером и контактами клиента."""
    lines = [f"номер: {card.get('id')}"]
    tg_id = card.get("tg_id")
    lines.append(f"telegram: {tg_id if tg_id else '—'}")
    if site_enabled:
        lines.append(f"почта: {escape(str(card.get('email') or '').strip()) or '—'}")
    return lines


async def _group_keyboard(bot, user_id: int, markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup | None:
    """Открывает карточку в личном чате, чтобы данные не выводились в группу."""
    rows = [row for row in markup.inline_keyboard if all(button.url for button in row)]
    try:
        username = (await bot.me()).username
        if username:
            url = f"https://t.me/{username}?start=suser_u{user_id}"
            rows.insert(0, [InlineKeyboardButton(text="Открыть в боте", url=url)])
    except Exception:
        logger.warning("[AdminNotify] Не удалось получить имя бота")
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def _send_to_admins(text: str, markup: InlineKeyboardMarkup, *, topic_key: str, user_id: int) -> None:
    """Отправляет событие в выбранную тему с резервной доставкой лично."""
    from core.bootstrap import NOTIFICATIONS_CONFIG
    from core.settings.notifications_config import validate_admin_route
    from settings.config import ADMIN_ID

    try:
        from bot import bot
    except Exception:
        logger.debug("[AdminNotify] bot недоступен")
        return
    config = dict(NOTIFICATIONS_CONFIG or {})
    if config.get("ADMIN_GROUP_ID"):
        try:
            validate_admin_route(config)
            group = config["ADMIN_GROUP_ID"]
            topic = config.get(topic_key) or None
            await bot.send_message(
                group,
                text,
                message_thread_id=topic,
                reply_markup=await _group_keyboard(bot, user_id, markup),
                disable_web_page_preview=True,
            )
            if not config.get("ADMIN_GROUP_COPY_ENABLED"):
                return
        except Exception as exc:
            logger.warning("[AdminNotify] Ошибка доставки в группу ({}), отправляем лично", type(exc).__name__)
    for admin_id in (ADMIN_ID,) if isinstance(ADMIN_ID, int) else ADMIN_ID or []:
        try:
            await bot.send_message(admin_id, text, reply_markup=markup, disable_web_page_preview=True)
        except Exception as exc:
            logger.warning("[AdminNotify] не отправлено админу {}: {}", admin_id, exc)


def _origin_lines(card: dict[str, object], *, origin: object, attribution: dict[str, object] | None) -> list[str]:
    """Формирует строки об источнике привлечения клиента."""
    kind = str((attribution or {}).get("kind") or "")
    who = str((attribution or {}).get("who") or "")
    lines = [f"привлечение: {INVITE_LABELS.get(kind, INVITE_DIRECT)}"]
    if who:
        lines.append(f"пригласил: {escape(who)}")
    lines.append(f"канал: {origin_label(origin)}")
    lines.append(f"метка: {escape(str(card.get('source_code') or '').strip()) or '—'}")
    return lines


def build_new_client_text(
    card: dict[str, object],
    *,
    origin: object,
    site_enabled: bool,
    attribution: dict[str, object] | None = None,
) -> str:
    """Экран уведомления о новом клиенте по дизайн-коду админки."""
    return menu_text(
        "Новый пользователь",
        _contact(card, site_enabled=site_enabled),
        section("👤 Клиент", *_client_lines(card, site_enabled=site_enabled)),
        section("🧭 Откуда", *_origin_lines(card, origin=origin, attribution=attribution)),
        f"🕐 {_now_label()}",
    )


def build_payment_text(
    card: dict[str, object],
    *,
    amount: float,
    payment_system: str,
    origin: object,
    site_enabled: bool,
    payment_id: str | None = None,
    internal_id: int | None = None,
    purpose: str = "Не указано",
) -> str:
    """Формирует уведомление об оплате."""
    return menu_text(
        "Успешная оплата",
        _contact(card, site_enabled=site_enabled),
        section("💳 Платёж", f"сумма: {_money(amount)}", f"касса: {escape(payment_system or '—')}"),
        section("📦 Назначение", escape(purpose)),
        section(
            "🧭 Откуда",
            f"канал: {origin_label(origin)}",
            f"номер: {internal_id if internal_id is not None else '—'}",
        ),
        section("👤 Клиент", *_client_lines(card, site_enabled=site_enabled)),
        section("🧾 Счёт кассы", f"ID: {copy_fields([str(payment_id or '').strip() or '—'])}"),
        f"🕐 {_now_label()}",
    )


async def notify_new_client(session: AsyncSession, user_id: int) -> None:
    """Уведомление админам о новом клиенте с каналом, откуда он пришёл."""
    if not _notifications_enabled("ADMIN_NEW_USER_ENABLED"):
        return
    card = await load_client_card(session, user_id)
    site_enabled, _ = _site()
    markup = build_client_keyboard(int(card["id"]), card.get("tg_id"))
    text = build_new_client_text(
        card,
        origin=card.get("signup_origin") or client_origin(),
        site_enabled=site_enabled,
        attribution=await resolve_attribution(session, card),
    )
    spawn(_send_to_admins(text, markup, topic_key="ADMIN_NEW_USER_TOPIC_ID", user_id=user_id))


async def notify_payment(
    session: AsyncSession,
    user_id: int,
    *,
    amount: float,
    payment_system: str,
    origin: object = None,
    payment_id: str | None = None,
    internal_id: int | None = None,
    metadata: dict | None = None,
) -> None:
    """Уведомление админам об успешной оплате с каналом, откуда платили."""
    if not _notifications_enabled("ADMIN_PAYMENT_ENABLED"):
        return
    card = await load_client_card(session, user_id)
    site_enabled, _ = _site()
    markup = build_client_keyboard(int(card["id"]), card.get("tg_id"))
    try:
        purpose = await payment_purpose(session, user_id, payment_system, metadata)
    except Exception as exc:
        logger.warning("[AdminNotify] Не удалось определить назначение ({})", type(exc).__name__)
        purpose = "Не указано"
    text = build_payment_text(
        card,
        purpose=purpose,
        amount=amount,
        payment_system=payment_system,
        origin=origin or client_origin(),
        site_enabled=site_enabled,
        payment_id=payment_id,
        internal_id=internal_id,
    )
    spawn(_send_to_admins(text, markup, topic_key="ADMIN_PAYMENT_TOPIC_ID", user_id=user_id))
