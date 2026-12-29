from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from database.models import BalanceTopUpReceipt, Payment
from database.payments import canonical_payment_provider
from services.payments.providers import WEB_LINK_PROVIDER_IDS
from services.payments.subscription_receipt import paid_invoice


def balance_topup_metadata(metadata: dict | None) -> dict:
    """Выбирает только привязку счёта к операции пополнения."""
    data = metadata or {}
    operation_id = data.get("balance_topup_operation_id")
    provider_id = data.get("balance_topup_provider_id")
    if (
        data.get("payment_flow") != "balance_topup"
        or not isinstance(operation_id, str)
        or not 0 < len(operation_id) <= 96
        or not isinstance(provider_id, str)
        or not provider_id
    ):
        return {}
    return {
        "payment_flow": "balance_topup",
        "balance_topup_operation_id": operation_id,
        "balance_topup_provider_id": provider_id,
    }


def record_balance_topup(
    session: AsyncSession, invoice: Payment, user_id: int, credited_rub: float, balance_rub: float
) -> None:
    """Сохраняет результат зачисления в одной транзакции с изменением баланса."""
    data = balance_topup_metadata(invoice.metadata_)
    if not data or invoice.user_id != user_id:
        return
    session.add(
        BalanceTopUpReceipt(
            invoice_payment_id=invoice.id,
            user_id=user_id,
            operation_id=data["balance_topup_operation_id"],
            provider_id=data["balance_topup_provider_id"],
            credited_rub=Decimal(str(credited_rub)),
            balance_rub=balance_rub,
        )
    )


async def balance_topup_receipt(
    session: AsyncSession, user_id: int, payment_id: str, *, operation_id: str, provider_id: str
) -> dict | None:
    """Проверяет зачисление владельцу по конкретному счёту и операции."""
    if not payment_id or not operation_id or not provider_id:
        return None
    invoice = await paid_invoice(session, user_id, payment_id, allow_order=True, topup=True)
    if invoice is None or invoice.BalanceTopUpReceipt is None:
        return None
    receipt = invoice.BalanceTopUpReceipt
    metadata = invoice.metadata_ or {}
    if (
        receipt.user_id != user_id
        or receipt.operation_id != operation_id
        or receipt.provider_id != provider_id
        or receipt.credited_rub <= 0
        or invoice.amount != float(receipt.credited_rub)
        or metadata.get("payment_flow") != "balance_topup"
        or metadata.get("balance_topup_operation_id") != operation_id
        or metadata.get("balance_topup_provider_id") != provider_id
        or metadata.get("owner_deleted")
        or metadata.get("yookassa_refunds")
        or metadata.get("payhot_status") in {"partially_refunded", "refunded"}
        or invoice.RenewalReceipt is not None
        or invoice.PurchaseReceipt is not None
        or invoice.AddonsReceipt is not None
    ):
        return None
    if provider_id in WEB_LINK_PROVIDER_IDS or provider_id in {"YOOKASSA_AUTOPAY_WEB", "STARS"}:
        expected = "payhot" if provider_id == "PAYHOT_AUTOPAY" else canonical_payment_provider(provider_id)
        if expected != canonical_payment_provider(invoice.payment_system):
            return None
    return {"credited_rub": float(receipt.credited_rub), "balance_rub": receipt.balance_rub}
