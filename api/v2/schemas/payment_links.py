from typing import Any, Literal

from pydantic import BaseModel, Field

from database.models.gifts import GiftCashbackRule

from .cashback import CheckoutCashbackPreview
from .web_public import SubscriptionOperationState, WebPaymentInput


class PaymentLinkCreateRequest(WebPaymentInput):
    tg_id: int | None = Field(None, description="Telegram ID пользователя (если не задан identity_id)")
    identity_id: str | None = Field(None, description="ID идентичности; tg_id будет взят из привязки")
    amount: int | float = Field(..., gt=0, description="Сумма оплаты")
    currency: str = Field(default="RUB", description="Валюта (например RUB)")
    provider_id: str | None = Field(
        default=None,
        description="Идентификатор кассы: ROBOKASSA, FREEKASSA, YOOKASSA, YOOMONEY, KASSAI_CARDS, KASSAI_SBP, HELEKET и др. Если не задан — берётся первый доступный.",
    )
    payhot_customer_phone: str | None = Field(None, max_length=32)
    payhot_method: Literal["card", "sbp"] | None = None
    success_url: str | None = Field(None, description="URL перенаправления после успешной оплаты")
    failure_url: str | None = Field(None, description="URL перенаправления после неуспешной оплаты")
    metadata: dict[str, Any] | None = Field(None, description="Дополнительные данные")
    accepted_gross_amount: float | None = Field(None, gt=0)
    quote_token: str | None = Field(None, pattern=r"^[a-f0-9]{64}$")


class PaymentAmountQuote(BaseModel):
    cashback: CheckoutCashbackPreview | None = None
    provider_id: str
    currency: str
    net_amount: str
    fee_amount: str
    gross_amount: str
    fee_percent: str
    message: str = ""


class PaymentLinkCreateResponse(BaseModel):
    success: bool
    payment_id: str | None = None
    payment_url: str | None = None
    error: str | None = None
    amount_quote: PaymentAmountQuote | None = None


class BalanceTopUpQuote(PaymentAmountQuote):
    quote_token: str | None
    payment_providers: list[str]
    payment_required: Literal[True] = True
    required_amount_rub: float


class BalanceTopUpResult(PaymentLinkCreateResponse):
    operation_id: str
    ok: bool
    message: str
    quote_token: str
    amount_quote: BalanceTopUpQuote
    amount_rub: float
    currency: Literal["RUB"] = "RUB"
    provider_id: str
    payment_required: bool
    required_amount_rub: float
    credited_rub: float | None = None
    balance_rub: float | None = None


class BalanceTopUpOperationStatus(BaseModel):
    operation_id: str
    amount_rub: float
    status: SubscriptionOperationState
    payment_status: str | None = None
    message: str
    result: BalanceTopUpResult | None = None


class GiftCashbackReceipt(BaseModel):
    gift_id: str
    amount_rub: int
    pending_cashback_rub: int = 0
    gift_rule: GiftCashbackRule | None = None


class PaymentLinkStatusResponse(BaseModel):
    success: bool
    payment_id: str
    status: str | None = None
    completed: bool = False
    paid: bool = False
    gift_cashback: GiftCashbackReceipt | None = None
