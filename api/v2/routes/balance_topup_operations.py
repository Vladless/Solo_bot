from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from api.shared.operation_catalog import AccountOperation
from api.shared.subscription_operations import PaymentOperation, check_provider_selection
from api.v2.schemas.cashback import CheckoutCashbackPreview
from api.v2.schemas.payment_links import BalanceTopUpQuote, BalanceTopUpResult, PaymentLinkCreateRequest
from database.models import WebOperation
from database.web_operations import operation_digest
from services.payments.balance_topup_receipt import balance_topup_receipt
from services.payments.yookassa.amounts import payment_money


async def _receipt(session: AsyncSession, record: WebOperation, payment_id: str) -> dict | None:
    return await balance_topup_receipt(
        session, record.user_id, payment_id, operation_id=record.operation_id, provider_id=record.result["provider_id"]
    )


def _matches_amount(invoice: BalanceTopUpResult, receipt: dict) -> bool:
    try:
        return payment_money(receipt.get("credited_rub")) == payment_money(invoice.amount_rub)
    except ValueError:
        return False


balance_topup_operation = PaymentOperation(
    kind=AccountOperation.TOP_UP,
    code="balance_topup",
    bucket="balance_topup",
    result_type=BalanceTopUpResult,
    receipt=_receipt,
    receipt_matches=_matches_amount,
    messages={
        "processing": "Создаём счёт",
        "payment_required": "Ожидаем оплату",
        "paid": "Оплата получена, проверяем зачисление",
        "succeeded": "Баланс пополнен",
        "failed": "Пополнение не выполнено",
        "cancelled": "Оплата отменена",
        "review": "Зачисление не подтверждено. Не повторяйте оплату, обратитесь в поддержку.",
    },
)


def topup_quote(identity_id: str, amounts: dict, providers: list[str]) -> BalanceTopUpQuote:
    """Привязывает расчёт к владельцу, кассе, комиссии и условиям кешбэка."""
    amount = float(amounts["net_amount"])
    cashback = CheckoutCashbackPreview.for_checkout("balance_topup", amount, amount)
    provider = amounts["provider_id"]
    if provider == "YOOKASSA_AUTOPAY_WEB" and "YOOKASSA_AUTOPAY" in providers:
        providers = [provider if name == "YOOKASSA_AUTOPAY" else name for name in providers]
    token = None
    if provider in providers:
        token = operation_digest({
            "kind": balance_topup_operation.kind,
            "identity": identity_id,
            "amounts": {key: value for key, value in amounts.items() if key != "message"},
            "cashback": cashback.model_dump(mode="json", exclude={"refresh_after_ms"}) if cashback else None,
        })
    return BalanceTopUpQuote(
        **amounts, cashback=cashback, quote_token=token, payment_providers=providers, required_amount_rub=amount
    )


def accept_topup_quote(body: PaymentLinkCreateRequest, quote: BalanceTopUpQuote) -> PaymentLinkCreateRequest:
    """Сверяет условия перед передачей суммы в кассу."""
    check_provider_selection(body, body.amount)
    if (body.quote_token and body.quote_token != quote.quote_token) or (
        body.accepted_gross_amount is not None
        and Decimal(str(body.accepted_gross_amount)) != Decimal(quote.gross_amount)
    ):
        raise HTTPException(
            409, detail={"code": "quote_changed", "message": "Условия пополнения изменились. Повторите расчёт."}
        )
    if not quote.quote_token:
        raise HTTPException(400, detail="Выбранный способ оплаты недоступен для этой суммы")
    return body.model_copy(
        update={"currency": "RUB", "provider_id": quote.provider_id, "accepted_gross_amount": float(quote.gross_amount)}
    )
