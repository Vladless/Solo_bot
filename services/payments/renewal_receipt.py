from sqlalchemy.ext.asyncio import AsyncSession

from services.errors import ValidationError
from services.payments.subscription_receipt import paid_invoice, receipt_result


async def renewal_receipt(session: AsyncSession, user_id: int, client_id: str, payment_id: str) -> dict | None:
    """Возвращает только фактически продлённую по счёту подписку владельца."""
    if not payment_id or not client_id:
        return None
    invoice = await paid_invoice(session, user_id, payment_id, allow_order=True)
    receipt = invoice.RenewalReceipt if invoice else None
    if receipt is None or receipt.user_id != user_id or receipt.original_client_id != client_id:
        return None
    return receipt_result(receipt)


async def renewal_invoice(
    session: AsyncSession, user_id: int, client_id: str, tariff_id: int, cost: float
) -> tuple[int | None, dict | None]:
    """Проверяет заблокированный обработчиком счёт до списания и вызова панели."""
    payment_id = getattr(session, "info", {}).get("cashback_invoice_id")
    if not isinstance(payment_id, str) or not payment_id:
        return None, None
    invoice = await paid_invoice(session, user_id, payment_id)
    if invoice is None:
        raise ValidationError("Оплаченный счёт продления не найден")
    if invoice.PurchaseReceipt is not None:
        raise ValidationError("По этому счёту уже оформлена новая подписка")
    if invoice.AddonsReceipt is not None:
        raise ValidationError("По этому счёту уже применены дополнения")
    receipt = invoice.RenewalReceipt
    if receipt is None:
        return invoice.id, None
    if (
        receipt.user_id != user_id
        or receipt.original_client_id != client_id
        or receipt.tariff_id != tariff_id
        or receipt.charged_rub != cost
    ):
        raise ValidationError("По этому счёту уже выполнено другое продление")
    return invoice.id, {
        **receipt_result(receipt),
        "base_price_rub": receipt.base_price_rub,
        "final_price_rub": receipt.charged_rub,
    }
