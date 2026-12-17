from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import AddonsReceipt, BalanceTopUpReceipt, GiftReceipt, Payment, PurchaseReceipt, RenewalReceipt


async def paid_invoice(
    session: AsyncSession,
    user_id: int,
    payment_id: str,
    *,
    allow_order: bool = False,
    topup: bool = False,
    gift: bool = False,
    trial: bool = False,
):
    """Читает счёт из базы и исключает неоднозначное сопоставление."""
    statement = (
        select(Payment.id, Payment.status, RenewalReceipt, PurchaseReceipt, AddonsReceipt, BalanceTopUpReceipt)
        .outerjoin(RenewalReceipt, RenewalReceipt.invoice_payment_id == Payment.id)
        .outerjoin(PurchaseReceipt, PurchaseReceipt.invoice_payment_id == Payment.id)
        .outerjoin(AddonsReceipt, AddonsReceipt.invoice_payment_id == Payment.id)
        .outerjoin(BalanceTopUpReceipt, BalanceTopUpReceipt.invoice_payment_id == Payment.id)
        .outerjoin(GiftReceipt, GiftReceipt.invoice_payment_id == Payment.id)
        .where(Payment.user_id == user_id)
        .limit(2)
    )
    statement = statement.add_columns(GiftReceipt if gift else GiftReceipt.invoice_payment_id.label("gift_receipt_id"))
    statement = statement.add_columns(Payment.metadata_["trial_operation_id"].as_string().label("trial_operation_id"))
    if topup or gift or trial:
        statement = statement.add_columns(Payment.amount, Payment.payment_system, Payment.metadata_)
    rows = (await session.execute(statement.where(Payment.payment_id == payment_id))).all()
    if not rows and allow_order and payment_id.startswith("plg_"):
        rows = (
            await session.execute(
                statement.where(
                    Payment.payment_system == "platega",
                    Payment.metadata_["platega_order_id"].as_string() == payment_id,
                )
            )
        ).all()
    if (
        len(rows) == 1
        and rows[0].status == "success"
        and (rows[0].trial_operation_id is not None) == trial
        and (topup or rows[0].BalanceTopUpReceipt is None)
        and (gift or rows[0].gift_receipt_id is None)
    ):
        return rows[0]
    return None


def receipt_result(receipt: RenewalReceipt | PurchaseReceipt) -> dict:
    return {
        "client_id": receipt.client_id,
        "charged_rub": receipt.charged_rub,
        "balance_rub": receipt.balance_rub,
        "tariff_id": receipt.tariff_id,
        "new_expiry_time": receipt.new_expiry_time,
    }
