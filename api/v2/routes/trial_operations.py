from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from api.shared.operation_catalog import AccountOperation
from api.shared.subscription_operations import SubscriptionOperation, default_quoted_provider, web_payment_providers
from api.v2.schemas.web_public import TrialActivationResponse
from core.bootstrap import PAYMENTS_CONFIG
from database.models import WebOperation
from database.web_operations import operation_digest
from services.payments.providers import get_web_link_provider_ids
from services.payments.trial_receipt import trial_receipt


async def _receipt(session: AsyncSession, record: WebOperation, payment_id: str) -> dict | None:
    return await trial_receipt(session, record.user_id, payment_id, operation_id=record.operation_id)


trial_operation = SubscriptionOperation(
    kind=AccountOperation.TRIAL,
    code="trial",
    bucket="trial_activation",
    result_type=TrialActivationResponse,
    receipt=_receipt,
    receipt_matches=lambda invoice, receipt: receipt.get("duration_days") == invoice.duration_days,
    messages={
        "processing": "Активируем пробную подписку",
        "payment_required": "Ожидаем оплату пробной подписки",
        "paid": "Оплата получена, проверяем выдачу пробной подписки",
        "succeeded": "Пробная подписка активирована!",
        "failed": "Пробная подписка не активирована",
        "cancelled": "Оплата отменена",
        "review": "Выдача пробной подписки не подтверждена. Не повторяйте оплату, обратитесь в поддержку.",
    },
)


async def trial_quote(
    owner: int,
    tariff: dict,
    price: int,
    balance: float,
    required: int,
    extra_days: int,
    trial_status: int,
    expected_token: str | None,
) -> TrialActivationResponse:
    """Фиксирует условия активации и проверяет подтверждённый расчёт."""
    fields = {
        "tariff_id": int(tariff["id"]),
        "tariff_name": str(tariff.get("name") or ""),
        "duration_days": int(tariff["duration_days"]) + extra_days,
        "extra_days": extra_days,
        "device_limit": tariff.get("device_limit"),
        "traffic_limit": tariff.get("traffic_limit"),
        "base_price_rub": price,
        "final_price_rub": price,
        "required_amount_rub": required,
    }
    token = operation_digest({"owner": int(owner), "trial_status": trial_status, "trial": fields})
    if expected_token is not None and token != expected_token:
        raise HTTPException(
            409,
            detail={"code": "quote_changed", "message": "Условия пробной подписки изменились. Проверьте их ещё раз."},
        )
    providers = (
        await web_payment_providers(
            PAYMENTS_CONFIG, get_web_link_provider_ids(), flow="trial_purchase", amount_rub=required
        )
        if required
        else []
    )
    return TrialActivationResponse(
        **fields,
        message="Расчёт обновлён",
        balance_rub=balance,
        charged_rub=0,
        payment_required=required > 0,
        payment_providers=[p for p in providers if p != "PAYHOT_AUTOPAY"],
        quote_token=token,
    )


def trial_provider(selected: str | None, quote: TrialActivationResponse, default: str) -> str:
    """Проверяет доступность кассы при подтверждении доплаты."""
    providers = quote.payment_providers
    provider = (selected or default).strip().upper()
    if not selected:
        provider = default_quoted_provider(provider, providers, get_web_link_provider_ids())
    if provider and ("YOOKASSA_AUTOPAY" if provider == "YOOKASSA_AUTOPAY_WEB" else provider) not in providers:
        raise HTTPException(400, detail="Способ оплаты недоступен")
    return provider
