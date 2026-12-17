from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.access.resolution import UserId
from database.models import Payment, PurchaseReceipt, WebOperation
from database.payments import PAYMENT_CHECKOUT_OPERATION, trial_order_metadata
from database.web_operations import operation_digest
from services.errors import ValidationError
from services.payments.subscription_receipt import paid_invoice, receipt_result


def _trial_terms(invoice) -> dict | None:
    """Извлекает условия оплаченного и невозвращённого пробного периода."""
    if invoice is None or invoice.RenewalReceipt is not None or invoice.AddonsReceipt is not None:
        return None
    data = invoice.metadata_ or {}
    if (
        data.get("payment_flow") != "trial_purchase"
        or not isinstance(data.get("trial_operation_id"), str)
        or not data.get("trial_operation_id")
        or data.get("required_amount") != invoice.amount
        or invoice.amount is None
        or invoice.amount <= 0
        or data.get("owner_deleted")
        or data.get("yookassa_refunds")
        or data.get("payhot_status") in {"partially_refunded", "refunded"}
        or any(
            type(data.get(key)) is not int or data[key] <= 0
            for key in ("tariff_id", "selected_price_rub", "selected_duration_days")
        )
    ):
        return None
    return trial_order_metadata(data)


async def trial_receipt(session: AsyncSession, user_id: int, payment_id: str, *, operation_id: str) -> dict | None:
    """Возвращает владельцу выданную по пробному счёту подписку."""
    if not payment_id or not operation_id:
        return None
    invoice = await paid_invoice(session, user_id, payment_id, allow_order=True, trial=True)
    terms = _trial_terms(invoice)
    if not terms or terms["trial_operation_id"] != operation_id:
        return None
    receipt = invoice.PurchaseReceipt
    if (
        receipt is None
        or receipt.user_id != user_id
        or receipt.tariff_id != terms["tariff_id"]
        or receipt.charged_rub != terms["selected_price_rub"]
        or receipt.request_hash != operation_digest(terms)
    ):
        return None
    return {**receipt_result(receipt), "duration_days": terms["selected_duration_days"]}


async def verify_trial_order(
    session: AsyncSession,
    user_id: UserId,
    payment_id: str,
    invoice,
    data: dict,
    tariff_id: int,
    cost: int,
    options: dict,
) -> str:
    """Сверяет заказ перед выдачей, пока счёт владельца заблокирован."""
    terms = _trial_terms(invoice)
    if (
        not terms
        or terms != trial_order_metadata(data)
        or tariff_id != terms["tariff_id"]
        or cost != terms["selected_price_rub"]
    ):
        raise ValidationError("Оплаченный счёт не соответствует пробному периоду")
    creation = invoice.metadata_.get(PAYMENT_CHECKOUT_OPERATION)
    if creation is not None and (
        not isinstance(creation, dict)
        or any(not creation.get(key) or creation[key] != options.get(key) for key in ("client_id", "email", "cluster"))
    ):
        raise ValidationError("Реквизиты пробной подписки изменились")
    if invoice.PurchaseReceipt is not None:
        return operation_digest(terms)

    operation_id = terms["trial_operation_id"]
    orders = await session.scalars(
        select(WebOperation)
        .where(
            WebOperation.user_id == user_id,
            WebOperation.operation_id == operation_id,
            WebOperation.kind == "tariffs.trial",
            WebOperation.target == "trial",
        )
        .limit(2)
    )
    matches = orders.all()
    if len(matches) != 1:
        raise ValidationError("Заказ пробной подписки не найден")
    operation = matches[0]
    if operation.status != "processing":
        result = operation.result or {}
        order_id = invoice.metadata_.get("platega_order_id") if invoice.payment_system == "platega" else None
        if (
            operation.status not in {"payment_required", "paid", "review"}
            or not result.get("payment_id")
            or result["payment_id"] not in (payment_id, order_id)
            or result.get("tariff_id") != tariff_id
            or result.get("final_price_rub") != cost
            or result.get("duration_days") != terms["selected_duration_days"]
            or result.get("required_amount_rub") != invoice.amount
        ):
            raise ValidationError("Пробная подписка не соответствует оплаченному заказу")
    issued = await session.scalar(
        select(PurchaseReceipt.invoice_payment_id)
        .join(Payment, Payment.id == PurchaseReceipt.invoice_payment_id)
        .where(
            PurchaseReceipt.user_id == user_id,
            Payment.metadata_["trial_operation_id"].as_string() == operation_id,
        )
        .limit(1)
    )
    if issued is not None:
        raise ValidationError("Пробный период уже активирован")
    return operation_digest(terms)
