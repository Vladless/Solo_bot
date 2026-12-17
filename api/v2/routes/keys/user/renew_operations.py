from collections.abc import Awaitable, Callable

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from api.shared.operation_catalog import AccountOperation
from api.shared.subscription_operations import SubscriptionOperation
from api.v2.schemas.web_public import AccountKeyRenewRequest, AccountKeyRenewResponse, RenewalOperationStatus
from database.models import WebOperation
from database.web_operations import operation_digest
from services.payments.renewal_receipt import renewal_receipt


async def _receipt(session: AsyncSession, record: WebOperation, payment_id: str) -> dict | None:
    return await renewal_receipt(session, record.user_id, record.target, payment_id)


_renewal = SubscriptionOperation(
    kind=AccountOperation.RENEW,
    code="renewal",
    bucket="key_renew",
    result_type=AccountKeyRenewResponse,
    receipt=_receipt,
    messages={
        "processing": "Продление выполняется",
        "payment_required": "Ожидаем оплату",
        "paid": "Оплата получена, проверяем продление",
        "succeeded": "Подписка продлена",
        "failed": "Продление не выполнено",
        "cancelled": "Оплата отменена",
        "review": "Продление не подтверждено. Не повторяйте оплату, обратитесь в поддержку.",
    },
)


async def run_renewal(
    session: AsyncSession,
    request: Request,
    identity_id: str,
    user_id: int,
    operation_id: str,
    client_id: str,
    force_web: bool,
    body: AccountKeyRenewRequest,
    execute: Callable[[], Awaitable[AccountKeyRenewResponse]],
) -> AccountKeyRenewResponse:
    """Выдаёт одному запросу право на списание или создание счёта."""

    digest = operation_digest({"key": client_id, "force_web": force_web, "data": body.payment_payload()})
    return await _renewal.run(session, request, identity_id, user_id, operation_id, client_id, digest, execute)


async def read_renewal_status(
    session: AsyncSession, identity, client_id: str, operation_id: str
) -> RenewalOperationStatus:
    """Возвращает владельцу состояние продления исходной подписки."""
    _, fields = await _renewal.read(session, identity, operation_id, target=client_id)
    return RenewalOperationStatus(client_id=client_id, **fields)
