from __future__ import annotations

import re
import uuid

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from core.settings.money_config import cashback_quote
from database import (
    get_balance,
    store_gift_link,
    update_balance,
    update_trial,
)
from database.access.resolution import TelegramId, UserId, resolve_user_optional
from database.gifts import (
    count_gift_usages,
    get_gift_locked,
    get_gift_usage,
    mark_gift_fully_redeemed,
    record_gift_usage,
)
from database.models import Gift, GiftUsage, Identity, User
from database.models.gifts import GiftCashbackRule
from database.tariffs import get_tariff_by_id
from database.timestamps import utc_now_naive
from database.web_notifications import notify_web
from logger import logger
from services.formatting import format_duration_days, get_gift_link, get_plural_form, get_site_gift_link
from services.invitation_registration import register_invited_user
from services.payments import cashback_metadata, credit_cashback, record_paid_purchase
from services.resource_events import defer_resource_change

from .errors import InsufficientFundsError, NotFoundError, ValidationError


if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class GiftRedeemResult:
    message: str
    gift_id: str
    tariff_id: int
    duration_days: int
    client_id: str | None = None


@dataclass
class GiftCreateResult:
    gift_id: str
    gift_link: str
    site_gift_link: str
    tariff_name: str
    duration_days: int
    duration_text: str
    expiry_time: datetime
    price_charged: int
    cashback_rub: int = 0
    pending_cashback_rub: int = 0
    gift_rule: GiftCashbackRule = "purchase"


def normalize_gift_code(raw: str) -> str:
    s = raw.strip()
    if not s:
        return ""
    if "/gift/" in s:
        from_url = s.split("/gift/")[-1]
        s = from_url.split("?")[0].split("#")[0].strip()
    if s.startswith("gift_"):
        s = s[5:].strip()
    for prefix in ("start=gift_", "start="):
        idx = s.find(prefix)
        if idx >= 0:
            token = s[idx + len(prefix) :]
            return token.split("&")[0].split("?")[0].split("#")[0].strip()
    return s.split("?")[0].split("#")[0].strip()


def _format_devices_limit(value: int | None) -> str | None:
    if value is None:
        return None
    value_int = int(value)
    if value_int <= 0:
        return "безлимит устройств"
    return f"{value_int} {get_plural_form(value_int, 'устройство', 'устройства', 'устройств')}"


def _format_traffic_limit(value: int | None) -> str | None:
    if value is None:
        return None
    value_int = int(value)
    if value_int <= 0:
        return "безлимит трафика"
    return f"{value_int} ГБ"


async def _resolve_user_label(
    session: AsyncSession,
    user_id: int | None,
    tg_id: int | None = None,
    *,
    detailed: bool = False,
) -> str | None:
    user: User | None = None
    if user_id is not None:
        result = await session.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
    if user_id is None and tg_id is not None:
        user = await resolve_user_optional(session, TelegramId(tg_id))

    if user is None:
        if tg_id is not None:
            return f"TG <code>{tg_id}</code>" if detailed else str(tg_id)
        if user_id is not None:
            return f"Web #{user_id}" if detailed else f"#{user_id}"
        return None

    identity: Identity | None = None
    if user.identity_id:
        identity_result = await session.execute(select(Identity).where(Identity.id == user.identity_id))
        identity = identity_result.scalar_one_or_none()

    parts: list[str] = []
    if user.tg_id is not None:
        if user.username:
            parts.append(f"@{user.username}")
        parts.append(f"TG <code>{user.tg_id}</code>" if detailed else str(user.tg_id))
    elif identity and identity.email:
        parts.append(identity.email if not detailed else f"<code>{identity.email}</code>")
    elif identity and identity.tg_id is not None:
        parts.append(f"TG <code>{identity.tg_id}</code>" if detailed else str(identity.tg_id))
    else:
        parts.append(f"Web #{user.id}" if detailed else f"#{user.id}")

    if detailed and user.id:
        parts.append(f"id <code>{user.id}</code>")

    return " • ".join(parts)


async def format_gift_recipient_display(
    session: AsyncSession,
    gift: Gift,
    usages: Sequence[GiftUsage] | None = None,
    *,
    detailed: bool = False,
) -> str:
    if gift.recipient_tg_id or gift.recipient_user_id:
        label = await _resolve_user_label(
            session,
            gift.recipient_user_id,
            gift.recipient_tg_id,
            detailed=detailed,
        )
        if label:
            return label

    if usages:
        usage = usages[0]
        label = await _resolve_user_label(
            session,
            usage.user_id,
            usage.tg_id,
            detailed=detailed,
        )
        if label:
            return label

    if gift.is_used:
        return "Активирован (получатель не указан)" if detailed else "Активирован"

    return "Не активирован"


async def format_gift_limits_display(
    session: AsyncSession,
    gift: Gift | None = None,
    tariff: dict[str, Any] | None = None,
    *,
    tariff_id: int | None = None,
    selected_device_limit: int | None = None,
    selected_traffic_gb: int | None = None,
) -> str:
    if gift is not None:
        if tariff_id is None:
            tariff_id = gift.tariff_id
        if selected_device_limit is None:
            selected_device_limit = gift.selected_device_limit
        if selected_traffic_gb is None:
            selected_traffic_gb = gift.selected_traffic_gb

    if tariff is None and tariff_id:
        tariff = await get_tariff_by_id(session, int(tariff_id))

    device_value = selected_device_limit
    traffic_value = selected_traffic_gb

    if tariff:
        if device_value is None and tariff.get("device_limit") is not None:
            device_value = int(tariff["device_limit"])
        if traffic_value is None and tariff.get("traffic_limit") is not None:
            traffic_value = int(tariff["traffic_limit"])

    parts: list[str] = []
    devices_label = _format_devices_limit(device_value)
    traffic_label = _format_traffic_limit(traffic_value)
    if devices_label:
        parts.append(f"📱 {devices_label}")
    if traffic_label:
        parts.append(f"📡 {traffic_label}")

    return " • ".join(parts) if parts else "—"


def gift_cashback_status(gift: Gift) -> str | None:
    """Возвращает статус обещанного кэшбэка с учётом срока ссылки."""
    offer = gift.cashback_offer
    if not offer or not offer["reward_rub"]:
        return None
    if offer["status"] == "pending" and gift.expiry_time and gift.expiry_time <= utc_now_naive():
        return "expired"
    return offer["status"]


async def gift_claim_error(session: AsyncSession, gift: Gift, recipient_id: int) -> str | None:
    """Проверяет получателя, срок и число доступных активаций подарка."""
    if gift.expiry_time and gift.expiry_time <= utc_now_naive():
        return "Срок действия подарка истёк"
    if gift.sender_user_id == recipient_id:
        return "Нельзя активировать подарок, который вы создали сами"
    if await get_gift_usage(session, gift.gift_id, recipient_id) is not None:
        return "Вы уже активировали этот подарок"
    if not gift.is_unlimited:
        if gift.is_used or gift.recipient_user_id:
            return "Этот подарок уже был использован"
        if await count_gift_usages(session, gift.gift_id) >= (gift.max_usages or 1):
            return "Лимит активаций подарка исчерпан"
    return None


async def mark_gift_redeemed_if_complete(
    session: AsyncSession,
    gift: Gift,
    recipient_user_id: int,
    recipient_tg_id: int | None,
) -> None:
    """Закрывает использованный подарок и учитывает приглашение после выдачи подписки."""
    from database.invite_attribution import record_gift_invitation

    exhausted = False
    if not gift.is_unlimited:
        usage_count = await count_gift_usages(session, gift.gift_id)
        exhausted = usage_count >= (gift.max_usages or 1)
        if exhausted:
            await mark_gift_fully_redeemed(session, gift.gift_id, recipient_user_id, recipient_tg_id)

    if not gift.sender_user_id or gift.sender_user_id == recipient_user_id:
        return
    rule = gift.gift_rule
    is_new = await record_gift_invitation(
        session,
        gift_id=gift.gift_id,
        sender_user_id=gift.sender_user_id,
        recipient_user_id=recipient_user_id,
        new_only=rule == "new_activation",
    )
    if is_new:
        sender = await session.get(User, gift.sender_user_id)
        recipient = await session.get(User, recipient_user_id)
        if sender is not None and recipient is not None:
            await register_invited_user(session, sender, recipient, context="gift", gift_id=gift.gift_id)
    offer = gift.cashback_offer
    if not offer or offer["status"] != "pending":
        return
    if rule == "activation" or (rule == "new_activation" and is_new):
        metadata = {**offer["metadata"], "gift_rule": rule, "recipient_user_id": recipient_user_id}
        await credit_cashback(session, UserId(gift.sender_user_id), offer["reward_rub"], metadata)
        gift.cashback_offer = {**offer, "status": "credited"}
    elif exhausted:
        gift.cashback_offer = {**offer, "status": "ineligible"}


async def complete_gift_activation(session: AsyncSession, gift: Gift, user_id: int, tg_id: int | None) -> None:
    """Учитывает выданный подарок, получателя и награду в одной транзакции."""
    await update_trial(session, UserId(user_id), 1)
    await record_gift_usage(session, gift.gift_id, user_id, tg_id)
    await mark_gift_redeemed_if_complete(session, gift, user_id, tg_id)
    defer_resource_change(session, "core.gifts", user_id=gift.sender_user_id)


async def resolve_gift_claim(
    session: AsyncSession,
    gift_code: str,
    billing_user_ref: int,
    *,
    lock: bool,
) -> tuple[Gift, User, dict]:
    """Проверяет подарок и получателя, блокируя подарок только при активации."""
    code = normalize_gift_code(gift_code)
    if not code:
        raise ValidationError("Укажите ссылку или код подарка")

    async def find_gift(key: str) -> Gift | None:
        return await get_gift_locked(session, key) if lock else await session.get(Gift, key)

    gift_info = await find_gift(code)
    if gift_info is None:
        fallback = normalize_gift_code(gift_code.lower())
        if fallback != code and re.fullmatch(r"[a-f0-9]{32}", fallback):
            gift_info = await find_gift(fallback)
    if not gift_info:
        raise NotFoundError("Подарок не найден или срок ссылки истёк")

    wu = await resolve_user_optional(session, billing_user_ref)
    if wu is None:
        raise NotFoundError("Пользователь не найден")

    error = await gift_claim_error(session, gift_info, wu.id)
    if error:
        raise ValidationError(error)

    tariff = await get_tariff_by_id(session, int(gift_info.tariff_id)) if gift_info.tariff_id else None
    if not tariff:
        raise NotFoundError("Тариф, связанный с подарком, не найден")
    return gift_info, wu, tariff


async def redeem_gift(
    session: AsyncSession,
    gift_code: str,
    billing_user_ref: int,
    *,
    check_claim: Callable[[Gift, dict], None] | None = None,
) -> GiftRedeemResult:
    """Сверяет условия под блокировкой и выдаёт подписку получателю."""
    gift_info, wu, tariff = await resolve_gift_claim(session, gift_code, billing_user_ref, lock=True)
    if check_claim is not None:
        check_claim(gift_info, tariff)

    from services.keys import create_vpn_key_headless

    duration_days = int(tariff["duration_days"] or 0)
    expiry_time = datetime.now(timezone.utc) + timedelta(days=duration_days)

    selected_device_limit = getattr(gift_info, "selected_device_limit", None)
    selected_traffic_gb = getattr(gift_info, "selected_traffic_gb", None)
    selected_price_rub = getattr(gift_info, "selected_price_rub", None)

    created = await create_vpn_key_headless(
        session=session,
        tg_id=UserId(wu.id),
        expiry_time=expiry_time,
        plan=int(tariff["id"]),
        selected_device_limit=int(selected_device_limit) if selected_device_limit is not None else None,
        selected_traffic_gb=int(selected_traffic_gb) if selected_traffic_gb is not None else None,
        selected_price_rub=int(selected_price_rub) if selected_price_rub is not None else None,
        skip_balance_charge=True,
        gift_paid_rub=int(selected_price_rub or 0),
    )

    await complete_gift_activation(session, gift_info, wu.id, wu.tg_id)

    duration_text = format_duration_days(duration_days)

    try:
        await notify_web(
            session,
            user_ref=UserId(wu.id),
            type="gift_received",
            template_vars={"name": tariff["name"], "duration": duration_text},
            data={"gift_id": gift_info.gift_id, "tariff_id": int(tariff["id"])},
        )
        if gift_info.sender_user_id:
            sender = await resolve_user_optional(session, UserId(gift_info.sender_user_id))
            if sender:
                await notify_web(
                    session,
                    user_ref=UserId(sender.id),
                    type="gift_redeemed",
                    title="Ваш подарок активирован",
                    message=f"Получатель активировал подарок — подписка на {duration_text}.",
                    data={"gift_id": gift_info.gift_id, "tariff_id": int(tariff["id"])},
                )
    except Exception as e:
        logger.warning("[Gifts] Ошибка отправки уведомления о подарке: {}", e)

    return GiftRedeemResult(
        message=f"Подарок активирован — подписка на {duration_text}",
        gift_id=gift_info.gift_id,
        tariff_id=int(tariff["id"]),
        duration_days=duration_days,
        client_id=getattr(created, "client_id", None),
    )


async def create_gift(
    session: AsyncSession,
    sender_user_ref: int,
    tariff_id: int,
    selected_device_limit: int | None = None,
    selected_traffic_gb: int | None = None,
    selected_price_rub: int | None = None,
) -> GiftCreateResult:
    """Создаёт подарок со списанием средств с баланса."""
    tariff = await get_tariff_by_id(session, int(tariff_id))
    if not tariff or tariff.get("group_code") != "gifts":
        raise NotFoundError("Тариф не найден")

    price_to_charge = int(selected_price_rub) if selected_price_rub is not None else int(tariff["price_rub"])

    if price_to_charge > 0:
        debited = await update_balance(session, sender_user_ref, -price_to_charge)
        if debited is None:
            raise InsufficientFundsError(
                "Недостаточно средств для создания подарка",
                required=price_to_charge,
                balance=await get_balance(session, sender_user_ref),
            )

    duration_days = int(tariff["duration_days"] or 0)
    expiry_time = utc_now_naive() + timedelta(days=duration_days)
    gift_id = uuid.uuid4().hex
    gift_link = get_gift_link(sender_user_ref, gift_id)
    site_gift_link = get_site_gift_link(gift_id)

    quote = cashback_quote("gift_create", price_to_charge)
    offer = None
    if quote.gift_rule != "purchase" and quote.status == "active":
        offer = {
            "status": "pending" if quote.reward_rub else "zero",
            "reward_rub": quote.reward_rub,
            "gift_rule": quote.gift_rule,
            "metadata": cashback_metadata(session, "gift_create", gift_id, price_to_charge, quote),
        }

    await store_gift_link(
        session=session,
        gift_id=gift_id,
        sender_legacy_ref=sender_user_ref,
        selected_months=duration_days // 30,
        expiry_time=expiry_time,
        gift_link=gift_link,
        tariff_id=int(tariff["id"]),
        max_usages=1,
        selected_device_limit=selected_device_limit,
        selected_traffic_gb=selected_traffic_gb,
        selected_price_rub=price_to_charge,
        cashback_offer=offer,
    )

    cashback_rub = await record_paid_purchase(
        session, sender_user_ref, price_to_charge, "gift_create", gift_id, quote=quote
    )

    return GiftCreateResult(
        gift_id=gift_id,
        gift_link=gift_link,
        site_gift_link=site_gift_link,
        tariff_name=tariff["name"],
        duration_days=duration_days,
        duration_text=format_duration_days(duration_days),
        expiry_time=expiry_time,
        price_charged=price_to_charge,
        cashback_rub=cashback_rub,
        pending_cashback_rub=offer["reward_rub"] if offer else 0,
        gift_rule=quote.gift_rule,
    )
