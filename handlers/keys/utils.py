import hashlib

from typing import Any
from urllib.parse import quote

from aiogram.types import CallbackQuery, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.access.resolution import UserId
from database.models import Key, User
from handlers.utils import render_text
from services.payments.currency_rates import format_for_user
from settings.texts import (
    SUBGROUP_DESCRIPTION_TEXT,
    TARIFF_DESCRIPTIONS_HIDDEN,
    TARIFF_DESCRIPTIONS_ROW,
    TARIFF_DESCRIPTIONS_TEXT,
)


def key_owned_by_user(record: dict | None, user_id: int) -> bool:
    """Проверяет принадлежность ключа клиенту."""
    return record is not None and record.get("tg_id") == user_id


def build_key_ref(client_id: str | None, email: str | None = None) -> str:
    source = str(client_id or email or "")
    return hashlib.blake2s(source.encode(), digest_size=6).hexdigest()


def build_key_callback(prefix: str, client_id: str | None, email: str | None = None) -> str:
    return f"{prefix}|{build_key_ref(client_id, email)}"


async def resolve_key(session: AsyncSession, tg_id: int, key_ref: str | int | None) -> Key | None:
    """Находит актуальную подписку владельца по кнопке, email или ID клиента."""
    if key_ref is None:
        return None
    owner_id = tg_id
    if not isinstance(tg_id, UserId):
        owner_id = select(User.id).where(User.tg_id == int(tg_id)).scalar_subquery()
    owned = select(Key).where(Key.user_id == owner_id).execution_options(populate_existing=True)
    ref = str(key_ref)
    if len(ref) == 12 and all(char in "0123456789abcdef" for char in ref):
        candidates = await session.execute(owned.with_only_columns(Key.client_id, Key.email))
        for client_id, email in candidates:
            if build_key_ref(client_id, email) == ref:
                return await session.scalar(owned.where(Key.client_id == client_id))
    return await session.scalar(
        owned.where(or_(Key.email == ref, Key.client_id == ref))
        .order_by((Key.email == ref).desc().nulls_last())
        .limit(1)
    )


async def resolve_callback_key(callback: CallbackQuery, session: AsyncSession) -> Key | None:
    """Открывает подписку отправителя кнопки или сообщает об отказе."""
    key = await resolve_key(session, callback.from_user.id, callback.data.split("|", 1)[1])
    if key is None:
        await callback.answer("Доступ запрещён.", show_alert=True)
    return key


def build_device_import_url(link: str, prefix: str, redirect_base: str) -> str:
    """Собирает ссылку импорта для выбранного приложения."""
    if "happ://crypt" in link:
        return f"{redirect_base}/?url={quote(link, safe='')}"
    return f"{prefix}{link}"


def _escape_html(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def order_tariff_items(grouped_tariffs: dict) -> list[tuple[str, Any]]:
    """Упорядочивает тарифы и подгруппы по заданному порядку."""
    items: list[tuple[int, str, Any]] = []
    for t in grouped_tariffs.get(None, []):
        items.append((int(t.get("sort_order") or 0), "tariff", t))
    for subgroup in sorted(s for s in grouped_tariffs if s):
        tlist = grouped_tariffs[subgroup]
        min_order = min((int(t.get("sort_order") or 0) for t in tlist), default=0)
        items.append((min_order, "subgroup", subgroup))
    items.sort(key=lambda x: x[0])
    return [(kind, payload) for _, kind, payload in items]


def format_subgroup_description(description: str | None, limit: int = 300) -> str:
    """Формирует краткое описание подгруппы."""
    text = (description or "").strip()
    if not text:
        return ""
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return render_text(SUBGROUP_DESCRIPTION_TEXT, description=_escape_html(text))


def format_tariff_descriptions(tariffs: list[dict[str, Any]], total_limit: int = 500) -> str:
    """Формирует краткие описания тарифов."""
    described = [
        (str(t.get("name", "")), " ".join((t.get("description") or "").split()))
        for t in tariffs
        if (t.get("description") or "").strip()
    ]
    if not described:
        return ""

    per_limit = max(60, total_limit // len(described))
    lines: list[str] = []
    used = 0
    hidden = 0
    for name, desc in described:
        if len(desc) > per_limit:
            desc = desc[: per_limit - 1].rstrip() + "…"
        line = TARIFF_DESCRIPTIONS_ROW.format(name=_escape_html(name), description=_escape_html(desc))
        if used + len(line) + 1 > total_limit:
            hidden += 1
            continue
        lines.append(line)
        used += len(line) + 1

    if hidden:
        lines.append(TARIFF_DESCRIPTIONS_HIDDEN.format(count=hidden))
    return render_text(TARIFF_DESCRIPTIONS_TEXT, items="\n".join(lines))


async def add_tariff_button_generic(
    builder: InlineKeyboardBuilder,
    tariff: dict[str, Any],
    session: AsyncSession,
    tg_id: int,
    language_code: str | None,
    callback_prefix: str,
):
    """Добавляет кнопку тарифа с учётом конфигуратора."""
    from core.settings.buttons_config import BUTTONS_CONFIG
    from handlers.payments.cashback_display import cashback_amount_label

    is_configurable = bool(tariff.get("configurable"))
    if is_configurable:
        button_text = tariff["name"]
    else:
        price_rub = float(tariff.get("price_rub") or 0)
        price_text = await format_for_user(session, tg_id, price_rub, language_code)
        button_text = f"{tariff['name']} — {price_text}"
        if callback_prefix == "select_tariff_plan" and not BUTTONS_CONFIG.get("COUPON_BUTTON_ENABLE", True):
            button_text = cashback_amount_label(button_text, "tariff_purchase", price_rub)

    builder.row(
        InlineKeyboardButton(
            text=button_text,
            callback_data=f"{callback_prefix}|{tariff['id']}",
        )
    )
