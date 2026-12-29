from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.settings.notifications_config import NOTIFICATIONS_CONFIG
from database.access.resolution import UserId, notify_telegram_chat_id
from database.models.admin import Setting
from database.models.payments import Payment
from database.models.subscription_events import SubscriptionEvent
from database.models.users import TemporaryData
from database.notifications import add_notification, check_notification_time
from database.payments import MOSCOW_TZ, PAYMENT_CHECKOUT_SNAPSHOT, _checkout_snapshot
from database.timestamps import utc_now_naive
from database.web_notifications import notify_web
from logger import logger
from settings.buttons import COMPLETE_PAYMENT
from settings.texts import (
    ABANDONED_CHECKOUT_ADDONS_BODY,
    ABANDONED_CHECKOUT_ADDONS_TITLE,
    ABANDONED_CHECKOUT_NEW_BODY,
    ABANDONED_CHECKOUT_NEW_TITLE,
    ABANDONED_CHECKOUT_RENEWAL_BODY,
    ABANDONED_CHECKOUT_RENEWAL_TITLE,
)


_WAITING_STATES = (
    "waiting_for_payment",
    "waiting_for_renewal_payment",
    "waiting_for_addons_payment",
)
_MIN_AGE_MINUTES = 30
_MAX_AGE_HOURS = 48
_DEDUP_HOURS = 24
_NOTIF_TYPE = "abandoned_checkout"


def _resume_href(state: str, data: dict | None) -> str:
    """Ссылка «докончить оплату» для web-уведомления: тот же тариф и те же опции."""
    payload = data if isinstance(data, dict) else {}
    client_id = str(payload.get("client_id") or "").strip()
    tariff_id = payload.get("tariff_id")
    params: dict[str, str] = {}

    if state == "waiting_for_renewal_payment" and client_id:
        params = {"flow": "renew", "subKey": client_id}
        if tariff_id:
            params["tariff_id"] = str(int(tariff_id))
    elif state == "waiting_for_addons_payment" and client_id:
        params = {"flow": "addons", "subKey": client_id}
        for key, param in (
            ("selected_device_limit", "selected_device_limit"),
            ("selected_traffic_gb", "selected_traffic_gb"),
        ):
            value = payload.get(key)
            if value is not None:
                params[param] = str(value)
    elif tariff_id:
        params = {"tariff_id": str(int(tariff_id))}
        for key, param in (
            ("selected_device_limit", "selected_device_limit"),
            ("selected_traffic_limit_gb", "selected_traffic_gb"),
        ):
            value = payload.get(key)
            if value is not None:
                params[param] = str(value)
    else:
        required_amount = payload.get("required_amount")
        if required_amount:
            params = {"flow": "topup", "amount": str(int(required_amount))}

    if not params:
        return "/dashboard?tab=keys"
    return "/checkout?" + urlencode(params)


def _compose(state: str) -> tuple[str, str]:
    if state == "waiting_for_renewal_payment":
        return (ABANDONED_CHECKOUT_RENEWAL_TITLE, ABANDONED_CHECKOUT_RENEWAL_BODY)
    if state == "waiting_for_addons_payment":
        return (ABANDONED_CHECKOUT_ADDONS_TITLE, ABANDONED_CHECKOUT_ADDONS_BODY)
    return (ABANDONED_CHECKOUT_NEW_TITLE, ABANDONED_CHECKOUT_NEW_BODY)


def _same_checkout(current: dict, paid: dict) -> bool:
    """Сопоставляет заказ без изменяемых полей интерфейса и пересчитанного срока."""
    if not isinstance(paid, dict) or paid.get("state") != current["state"]:
        return False
    data = current["data"]
    saved = paid.get("data")
    if not isinstance(saved, dict) or not data:
        return False
    for field in ("purchase_operation_id", "addons_operation_id", "trial_operation_id", "gift_create_operation_id"):
        if data.get(field) or saved.get(field):
            return bool(data.get(field)) and data[field] == saved.get(field)
    if current["state"] == "waiting_for_renewal_payment" and data.get("client_id"):
        return {**data, "new_expiry_time": None} == {**saved, "new_expiry_time": None}
    return data == saved


async def _still_waiting(session: AsyncSession, row: TemporaryData) -> bool:
    """Проверяет актуальность корзины и оплату перед напоминанием."""
    data = row.data if isinstance(row.data, dict) else {}
    if data.get("required_amount") is not None and float(data["required_amount"]) <= 0:
        return False
    checkout = _checkout_snapshot({"state": row.state, "data": data})
    snapshot = Payment.metadata_[PAYMENT_CHECKOUT_SNAPSHOT]
    payments = await session.execute(
        select(Payment.created_at, Payment.metadata_["status_changed_at"].as_string(), snapshot).where(
            Payment.user_id == row.user_id,
            Payment.status == "success",
            snapshot["state"].as_string() == row.state,
            Payment.metadata_["payment_flow"].as_string().is_distinct_from("balance_topup"),
        )
    )
    for created, changed, paid in payments:
        if not _same_checkout(checkout, paid):
            continue
        try:
            paid_at = datetime.fromisoformat(changed)
            if paid_at.tzinfo is not None:
                paid_at = paid_at.astimezone(UTC).replace(tzinfo=None)
        except (TypeError, ValueError):
            if created is None:
                continue
            paid_at = MOSCOW_TZ.localize(created).astimezone(UTC).replace(tzinfo=None)
        if paid_at >= row.updated_at:
            return False

    current = select(TemporaryData.user_id).where(
        TemporaryData.user_id == row.user_id,
        TemporaryData.state == row.state,
        TemporaryData.updated_at == row.updated_at,
    )
    if row.state == "waiting_for_renewal_payment" and data.get("client_id"):
        renewed = select(SubscriptionEvent.id).where(
            SubscriptionEvent.user_id == row.user_id,
            SubscriptionEvent.client_id == str(data["client_id"]),
            SubscriptionEvent.event_type == "renewed",
            SubscriptionEvent.created_at >= row.updated_at,
        )
        if data.get("tariff_id"):
            renewed = renewed.where(SubscriptionEvent.tariff_id == int(data["tariff_id"]))
        current = current.where(~renewed.exists())
    return await session.scalar(current) is not None


async def send_abandoned_checkout_reminders(session: AsyncSession) -> int:
    """Отправляет напоминания о незавершённых оплатах."""
    stored = await session.scalar(select(Setting.value).where(Setting.key == "NOTIFICATIONS_CONFIG"))
    config = stored if isinstance(stored, dict) else NOTIFICATIONS_CONFIG
    if not config.get("ABANDONED_CHECKOUT_ENABLED", True):
        return 0
    now = utc_now_naive()
    oldest = now - timedelta(hours=_MAX_AGE_HOURS)
    newest = now - timedelta(minutes=_MIN_AGE_MINUTES)
    rows = (
        (
            await session.execute(
                select(TemporaryData).where(
                    and_(
                        TemporaryData.state.in_(_WAITING_STATES),
                        TemporaryData.updated_at >= oldest,
                        TemporaryData.updated_at <= newest,
                    )
                )
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return 0

    sent = 0
    for row in rows:
        try:
            owner_ref = UserId(row.user_id)
            tg_id = await notify_telegram_chat_id(session, owner_ref)
        except (TypeError, ValueError):
            continue
        try:
            allowed = await check_notification_time(session, owner_ref, _NOTIF_TYPE, hours=_DEDUP_HOURS)
        except Exception:
            allowed = False
        if not allowed:
            continue
        try:
            if not await _still_waiting(session, row):
                continue
        except (ValueError, TypeError, OverflowError):
            logger.warning("[AbandonedCheckout] Некорректные данные заказа user_id={}", owner_ref)
            continue

        title, body = _compose(str(row.state or ""))

        try:
            from bot import bot

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text=COMPLETE_PAYMENT, callback_data="resume_checkout")]]
            )
            if tg_id is not None:
                await bot.send_message(tg_id, f"{title}\n\n{body}", parse_mode=None, reply_markup=keyboard)
        except Exception as exc:
            logger.warning("[AbandonedCheckout] tg-сообщение {} не отправлено: {}", tg_id, exc)

        try:
            await notify_web(
                session,
                user_ref=owner_ref,
                type="payment_pending",
                title=title,
                message=body,
                data={"href": _resume_href(str(row.state or ""), row.data)},
            )
        except Exception as exc:
            logger.warning("[AbandonedCheckout] Ошибка веб-уведомления user_id={}: {}", owner_ref, type(exc).__name__)

        try:
            await add_notification(session, owner_ref, _NOTIF_TYPE, commit=False)
        except Exception as exc:
            logger.warning(
                "[AbandonedCheckout] Ошибка записи напоминания user_id={}: {}", owner_ref, type(exc).__name__
            )

        sent += 1

    return sent
