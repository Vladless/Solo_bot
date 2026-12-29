import hashlib

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from api.shared.operation_catalog import AccountOperation
from api.shared.subscription_operations import PaymentOperation
from api.v2.schemas.web_public import GiftCreateOperationResult, GiftRedeemOperationResult, GiftRedeemPreviewResponse
from database.models import Gift, WebOperation
from database.web_operations import operation_digest


async def _gift_receipt(session: AsyncSession, record: WebOperation, payment_id: str) -> dict | None:
    from services.payments.gift_receipt import gift_receipt

    return await gift_receipt(session, record.user_id, payment_id, operation_id=record.operation_id)


def _matches_gift(invoice: GiftCreateOperationResult, receipt: dict) -> bool:
    return (
        bool(receipt.get("gift_id"))
        and receipt.get("tariff_id") == invoice.tariff_id
        and receipt.get("price_charged") == invoice.price_rub
        and receipt.get("duration_days") == invoice.duration_days
    )


gift_create = PaymentOperation(
    kind=AccountOperation.GIFT_CREATE,
    code="gift_create",
    bucket="gift_create",
    result_type=GiftCreateOperationResult,
    receipt=_gift_receipt,
    receipt_matches=_matches_gift,
    messages={
        "processing": "Оформляем подарок",
        "payment_required": "Ожидаем оплату подарка",
        "paid": "Оплата получена, проверяем создание подарка",
        "succeeded": "Подарок создан",
        "failed": "Подарок не создан",
        "cancelled": "Оплата отменена",
        "review": "Создание подарка не подтверждено. Не повторяйте оплату, обратитесь в поддержку.",
    },
)

gift_redeem = PaymentOperation(
    kind=AccountOperation.GIFT_REDEEM,
    code="gift_redeem",
    bucket="gift_redeem",
    result_type=GiftRedeemOperationResult,
    receipt=None,
    messages={
        "processing": "Активируем подарок",
        "succeeded": "Подарок активирован",
        "failed": "Подарок не активирован",
        "review": "Активация подарка не подтверждена. Проверьте подписки и обратитесь в поддержку.",
    },
)


def gift_hash(code: str) -> str:
    """Связывает попытку с введённым кодом без передачи ссылки в адресе статуса."""
    return hashlib.sha256(code.strip().encode()).hexdigest()


def check_gift_quote(expected: str | None, current: str) -> None:
    if expected is not None and current != expected:
        raise HTTPException(
            409, detail={"code": "quote_changed", "message": "Условия подарка изменились. Проверьте их ещё раз."}
        )


def redemption_quote(owner: int, target: str, gift: Gift, tariff: dict) -> GiftRedeemPreviewResponse:
    """Фиксирует условия выдачи получателю без раскрытия отправителя."""
    fields = {
        "gift_hash": target,
        "tariff_id": int(tariff["id"]),
        "tariff_name": str(tariff.get("name") or ""),
        "duration_days": int(tariff["duration_days"] or 0),
        "expiry_time": gift.expiry_time.isoformat() if gift.expiry_time else None,
        "selected_device_limit": gift.selected_device_limit,
        "selected_traffic_gb": gift.selected_traffic_gb,
    }
    token = operation_digest({
        "recipient": int(owner),
        "gift": fields,
        "created_at": gift.created_at,
        "sender": gift.sender_user_id,
        "price": gift.selected_price_rub,
        "devices": tariff.get("device_limit"),
        "traffic": tariff.get("traffic_limit"),
    })
    return GiftRedeemPreviewResponse(quote_token=token, **fields)
