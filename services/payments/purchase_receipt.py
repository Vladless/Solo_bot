from sqlalchemy.ext.asyncio import AsyncSession

from database.access.resolution import UserId
from database.models import PurchaseReceipt
from database.users import get_locked_balance
from database.web_operations import operation_digest
from services.errors import InsufficientFundsError, ValidationError
from services.payments.subscription_receipt import paid_invoice, receipt_result
from services.payments.trial_receipt import verify_trial_order


async def purchase_receipt(session: AsyncSession, user_id: int, payment_id: str) -> dict | None:
    """Возвращает владельцу выдачу новой подписки по конкретному оплаченному счёту."""
    if not payment_id:
        return None
    invoice = await paid_invoice(session, user_id, payment_id, allow_order=True)
    receipt = invoice.PurchaseReceipt if invoice else None
    if receipt is None or receipt.user_id != user_id:
        return None
    return receipt_result(receipt)


async def prepare_purchase_receipt(
    session: AsyncSession,
    user_id: UserId,
    tariff_id: int,
    cost: int,
    *,
    trial_order: dict | None = None,
    **options: object,
) -> PurchaseReceipt | None:
    """Проверяет счёт, предыдущую выдачу и остаток до обращения к панели."""
    info = getattr(session, "info", None)
    payment_id = info.get("cashback_invoice_id") if isinstance(info, dict) else None
    if not isinstance(payment_id, str) or not payment_id:
        if trial_order is not None:
            raise ValidationError("Для активации пробного периода требуется оплаченный счёт")
        return None

    balance = await get_locked_balance(session, user_id)
    invoice = await paid_invoice(session, user_id, payment_id, trial=trial_order is not None)
    if invoice is None:
        raise ValidationError("Оплаченный счёт покупки не найден")
    if invoice.RenewalReceipt is not None:
        raise ValidationError("По этому счёту уже выполнено продление")
    if invoice.AddonsReceipt is not None:
        raise ValidationError("По этому счёту уже применены дополнения")

    request_hash = (
        await verify_trial_order(session, user_id, payment_id, invoice, trial_order, tariff_id, cost, options)
        if trial_order is not None
        else operation_digest(options)
    )
    receipt = invoice.PurchaseReceipt
    if receipt is not None:
        if (
            receipt.user_id != user_id
            or receipt.tariff_id != tariff_id
            or receipt.charged_rub != cost
            or receipt.request_hash != request_hash
        ):
            raise ValidationError("По этому счёту уже оформлена другая подписка")
        return receipt

    if balance is None or balance < cost:
        raise InsufficientFundsError("Недостаточно средств на балансе")
    return PurchaseReceipt(
        invoice_payment_id=invoice.id,
        user_id=user_id,
        tariff_id=tariff_id,
        charged_rub=cost,
        request_hash=request_hash,
    )
