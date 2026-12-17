from sqlalchemy.ext.asyncio import AsyncSession

from database.access.resolution import UserId
from database.models import AddonsReceipt
from database.payments import (
    PAYMENT_CHECKOUT_OPERATION,
    PAYMENT_CHECKOUT_SNAPSHOT,
    _checkout_snapshot,
    matches_web_order,
)
from database.users import get_locked_balance
from services.errors import InsufficientFundsError, ValidationError
from services.payments.subscription_receipt import paid_invoice


async def addons_receipt(
    session: AsyncSession,
    user_id: int,
    client_id: str,
    payment_id: str,
    *,
    operation_id: str | None = None,
) -> dict | None:
    """Возвращает только фактически применённые по счёту лимиты подписки владельца."""
    if not client_id or not payment_id:
        return None
    invoice = await paid_invoice(session, user_id, payment_id, allow_order=True)
    receipt = invoice.AddonsReceipt if invoice else None
    if (
        receipt is None
        or receipt.user_id != user_id
        or receipt.client_id != client_id
        or (operation_id is not None and receipt.operation_id != operation_id)
    ):
        return None
    return {
        "client_id": receipt.client_id,
        "tariff_id": receipt.tariff_id,
        "charged_rub": receipt.charged_rub,
        "balance_rub": receipt.balance_rub,
        "new_device_limit": receipt.new_device_limit,
        "new_traffic_gb": receipt.new_traffic_gb,
    }


async def prepare_addons_receipt(session: AsyncSession, user_id: UserId, amount: float, intent: dict) -> AddonsReceipt:
    """Сверяет заказ с оплаченным счётом и проверяет остаток до обращения к панели."""
    data = intent["data"]
    expected = intent.get("key_snapshot")
    payment_id = session.info.get("cashback_invoice_id")
    if not isinstance(payment_id, str) or not payment_id or not isinstance(expected, dict):
        raise ValidationError("Для докупки требуется оплаченный счёт с параметрами подписки")
    balance = await get_locked_balance(session, user_id)
    invoice = await paid_invoice(session, user_id, payment_id)
    if invoice is None or invoice.PurchaseReceipt is not None or invoice.RenewalReceipt is not None:
        raise ValidationError("Оплаченный счёт докупки недоступен")
    fields = {
        "user_id": user_id,
        "operation_id": data.get("addons_operation_id"),
        "client_id": data.get("client_id"),
        "tariff_id": data.get("tariff_id"),
        "charged_rub": data.get("final_price_rub"),
        "new_device_limit": data.get("new_device_limit"),
        "new_traffic_gb": data.get("new_traffic_gb"),
    }
    receipt = invoice.AddonsReceipt
    if receipt is not None:
        if any(getattr(receipt, name) != value for name, value in fields.items()):
            raise ValidationError("По этому счёту уже применены другие дополнения")
        return receipt
    metadata = None
    if "addons_key_snapshot" in data:
        if data["addons_key_snapshot"] != expected:
            raise ValidationError("Подписка для докупки изменилась")
    else:
        metadata = {
            PAYMENT_CHECKOUT_SNAPSHOT: _checkout_snapshot(intent),
            PAYMENT_CHECKOUT_OPERATION: {"key_snapshot": expected},
        }
    if not await matches_web_order(session, user_id, amount, metadata, data, current=True, addons=True):
        raise ValidationError("Оплаченный счёт не соответствует заказу дополнений")
    if balance is None or balance < fields["charged_rub"]:
        raise InsufficientFundsError("Недостаточно средств на балансе")
    return AddonsReceipt(invoice_payment_id=invoice.id, **fields)
