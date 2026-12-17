from sqlalchemy.ext.asyncio import AsyncSession

from api.shared.operation_catalog import AccountOperation
from api.shared.subscription_operations import SubscriptionOperation
from api.v2.schemas.web_public import TariffPurchaseResponse
from database.models import WebOperation
from services.payments.purchase_receipt import purchase_receipt


async def _receipt(session: AsyncSession, record: WebOperation, payment_id: str) -> dict | None:
    return await purchase_receipt(session, record.user_id, payment_id)


purchase_operation = SubscriptionOperation(
    kind=AccountOperation.PURCHASE,
    code="purchase",
    bucket="tariff_purchase",
    result_type=TariffPurchaseResponse,
    receipt=_receipt,
    messages={
        "processing": "Оформляем подписку",
        "payment_required": "Ожидаем оплату",
        "paid": "Оплата получена, проверяем выдачу подписки",
        "succeeded": "Подписка оформлена. Ключ в разделе «Мои ключи».",
        "failed": "Подписка не оформлена",
        "cancelled": "Оплата отменена",
        "review": "Выдача подписки не подтверждена. Не повторяйте оплату, обратитесь в поддержку.",
    },
)
