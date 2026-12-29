from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.access.resolution import UserId
from database.models import GiftReceipt, Tariff, WebOperation
from database.payments import gift_order_metadata
from database.users import get_checkout_balance, get_locked_balance
from services.errors import InsufficientFundsError, ValidationError
from services.gifts import create_gift
from services.payments.subscription_receipt import paid_invoice


async def _gift_invoice(session: AsyncSession, user_id: int, payment_id: str, *, allow_order: bool = False):
    """Исключает отменённые, возвращённые и уже использованные для других целей счета."""
    invoice = await paid_invoice(session, user_id, payment_id, allow_order=allow_order, gift=True)
    if invoice is None:
        return None
    metadata = invoice.metadata_ or {}
    if (
        metadata.get("payment_flow") != "gift_create"
        or metadata.get("required_amount") != invoice.amount
        or metadata.get("owner_deleted")
        or metadata.get("yookassa_refunds")
        or metadata.get("payhot_status") in {"partially_refunded", "refunded"}
        or invoice.PurchaseReceipt is not None
        or invoice.RenewalReceipt is not None
        or invoice.AddonsReceipt is not None
    ):
        return None
    return invoice


async def gift_receipt(session: AsyncSession, user_id: int, payment_id: str, *, operation_id: str) -> dict | None:
    """Возвращает владельцу подтверждённую выдачу подарка по оплаченному счёту."""
    if not payment_id or not operation_id:
        return None
    invoice = await _gift_invoice(session, user_id, payment_id, allow_order=True)
    receipt = invoice.GiftReceipt if invoice else None
    if receipt is None or receipt.user_id != user_id or receipt.operation_id != operation_id:
        return None
    data = invoice.metadata_ or {}
    if (
        data.get("gift_create_operation_id") != operation_id
        or data.get("tariff_id") != receipt.tariff_id
        or data.get("selected_price_rub") != receipt.price_charged
        or data.get("selected_duration_days") != receipt.details["duration_days"]
    ):
        return None
    return {
        "gift_id": receipt.gift_id,
        "tariff_id": receipt.tariff_id,
        "price_charged": receipt.price_charged,
        "balance_rub": receipt.balance_rub,
        **{
            key: receipt.details[key]
            for key in (
                "site_gift_link",
                "tariff_name",
                "duration_days",
                "cashback_rub",
                "pending_cashback_rub",
                "gift_rule",
            )
        },
    }


async def _check_gift_order(session: AsyncSession, user_id: UserId, payment_id: str, invoice, data: dict) -> None:
    """Сверяет условия и владельца, в том числе при раннем вебхуке."""
    operation_id = data["gift_create_operation_id"]
    orders = await session.scalars(
        select(WebOperation)
        .where(
            WebOperation.user_id == user_id,
            WebOperation.operation_id == operation_id,
            WebOperation.kind == "gifts.create",
            WebOperation.target == str(data["tariff_id"]),
        )
        .limit(2)
    )
    matches = orders.all()
    if len(matches) != 1:
        raise ValidationError("Заказ подарка не найден")
    operation = matches[0]
    if operation.status != "processing":
        result = operation.result or {}
        order_id = (invoice.metadata_ or {}).get("platega_order_id") if invoice.payment_system == "platega" else None
        if (
            operation.status not in {"payment_required", "paid", "review"}
            or not result.get("payment_id")
            or result["payment_id"] not in (payment_id, order_id)
            or result.get("tariff_id") != data["tariff_id"]
            or result.get("price_rub") != data["selected_price_rub"]
            or result.get("duration_days") != data["selected_duration_days"]
            or result.get("required_amount_rub") != invoice.amount
            or result.get("selected_device_limit") != data.get("selected_device_limit")
            or result.get("selected_traffic_gb") != data.get("selected_traffic_gb")
        ):
            raise ValidationError("Оплаченный счёт не соответствует заказу подарка")
    issued = await session.scalar(
        select(GiftReceipt.invoice_payment_id).where(
            GiftReceipt.user_id == user_id, GiftReceipt.operation_id == operation_id
        )
    )
    if issued is not None:
        raise ValidationError("По этому заказу подарок уже выдан")


async def apply_paid_gift(session: AsyncSession, user_id: UserId, data: dict, amount: float) -> GiftReceipt:
    """Создаёт подарок и квитанцию одним списанием, сохраняя исходные условия."""
    payment_id = session.info.get("cashback_invoice_id")
    if not payment_id or not data.get("gift_create_operation_id") or data.get("payment_flow") != "gift_create":
        raise ValidationError("Для покупки подарка требуется оплаченный счёт")
    user_id = UserId(user_id)
    balance = await get_locked_balance(session, user_id)
    invoice = await _gift_invoice(session, user_id, payment_id)
    if (
        invoice is None
        or amount <= 0
        or invoice.amount != amount
        or gift_order_metadata(invoice.metadata_ or {}) != gift_order_metadata(data)
        or any(
            type(data.get(key)) is not int or data[key] <= 0
            for key in ("tariff_id", "selected_price_rub", "selected_duration_days")
        )
    ):
        raise ValidationError("Оплаченный счёт покупки подарка недоступен")
    previous = invoice.GiftReceipt
    if previous is not None:
        if previous.user_id != user_id or previous.operation_id != data["gift_create_operation_id"]:
            raise ValidationError("По этому счёту уже оформлен другой подарок")
        return previous

    await _check_gift_order(session, user_id, payment_id, invoice, data)
    price = data["selected_price_rub"]
    if balance is None or balance < price:
        raise InsufficientFundsError("Недостаточно средств на балансе")
    duration = await session.scalar(
        select(Tariff.duration_days)
        .where(Tariff.id == data["tariff_id"], Tariff.group_code == "gifts")
        .with_for_update(read=True)
    )
    if duration != data["selected_duration_days"]:
        raise ValidationError("Оплаченный тариф подарка изменился")

    async with session.begin_nested():
        gift = await create_gift(
            session,
            sender_user_ref=user_id,
            tariff_id=data["tariff_id"],
            selected_device_limit=data.get("selected_device_limit"),
            selected_traffic_gb=data.get("selected_traffic_gb"),
            selected_price_rub=price,
        )
        if gift.duration_days != duration or gift.price_charged != price:
            raise ValidationError("Условия созданного подарка не совпадают с заказом")
        receipt = GiftReceipt(
            invoice_payment_id=invoice.id,
            user_id=user_id,
            operation_id=data["gift_create_operation_id"],
            gift_id=gift.gift_id,
            tariff_id=data["tariff_id"],
            price_charged=gift.price_charged,
            balance_rub=await get_checkout_balance(session, user_id),
            details={
                "gift_link": gift.gift_link,
                "site_gift_link": gift.site_gift_link,
                "tariff_name": gift.tariff_name,
                "duration_days": gift.duration_days,
                "duration_text": gift.duration_text,
                "expiry_time": gift.expiry_time.isoformat(),
                "cashback_rub": gift.cashback_rub,
                "pending_cashback_rub": gift.pending_cashback_rub,
                "gift_rule": gift.gift_rule,
            },
        )
        session.add(receipt)
        await session.flush()
    return receipt
