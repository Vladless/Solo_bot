from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from math import isfinite
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from database.access.resolution import TelegramId, UserId
from database.payments import (
    PAYMENT_CHECKOUT_OPERATION,
    PAYMENT_CHECKOUT_SNAPSHOT,
    WEB_PAYMENT_METHOD,
    get_payment_from_db_by_payment_id,
    resolve_payment_creation_owner,
)
from database.temporary_data import create_temporary_data
from hooks.hooks import run_hooks
from logger import logger
from services.errors import ServiceError
from services.payments.checkout_snapshot import capture_payment_checkout
from services.payments.limits import payment_limit_error
from services.payments.web_methods import issue_web_payment, resolve_web_method
from services.payments.yookassa.amounts import (
    YOOKASSA_AMOUNTS,
    YOOKASSA_METHODS,
    YOOKASSA_PROVIDERS,
    quote_yookassa_amount,
    saved_yookassa_amounts,
)
from settings import texts


@dataclass(frozen=True)
class PaymentLinkRequest:
    legacy_user_ref: int
    amount: int | float
    currency: str
    provider_id: str
    success_url: str | None = None
    failure_url: str | None = None
    metadata: dict[str, Any] | None = None
    accepted_gross_amount: float | None = None
    expected_checkout: dict | None = None
    expected_key_snapshot: dict | None = None
    provider_input: dict | None = field(default=None, repr=False)


@dataclass
class PaymentLinkResult:
    success: bool
    payment_id: str | None = None
    payment_url: str | None = None
    error: str | None = None
    amount_quote: dict[str, str] | None = None
    uncertain: bool = False


def quote_payment_amount(provider_id: str, amount, currency: str = "RUB") -> dict[str, str]:
    """Возвращает зачисление, наценку и итог до оплаты."""
    provider = str(provider_id or "").upper()
    if provider in YOOKASSA_PROVIDERS and currency.upper() != "RUB":
        raise ValueError(texts.YOOKASSA_RUB_REQUIRED)
    quote = quote_yookassa_amount(
        amount,
        method=YOOKASSA_METHODS.get(provider, "ordinary"),
        percent=None if provider in YOOKASSA_PROVIDERS else 0,
    )
    return quote.public(provider, currency.upper())


PaymentLinkCreator = Callable[
    [AsyncSession, int, float, str, str | None, str | None, dict[str, Any] | None],
    Awaitable[tuple[str, str | None]],
]

_registry: dict[str, PaymentLinkCreator] = {}


async def store_provider_checkout(
    session: AsyncSession, user_ref: int, state: str, data: dict, *, provider_id: str
) -> None:
    """Сохраняет оформление оплаты для обычных платёжных касс."""
    if str(provider_id).strip().upper() not in {
        "YOOKASSA_AUTOPAY",
        "YOOKASSA_AUTOPAY_WEB",
        "KASSAI_AUTOPAY",
        "OVERPAY_AUTOPAY",
        "PAYHOT_AUTOPAY",
        "KASSA2328",
    }:
        await create_temporary_data(session, user_ref, state, data)
        if str(provider_id).strip().upper() == "PAYRED":
            session.info["payred_expected_checkout"] = {"state": state, "data": data}
    await session.commit()


def register_payment_creator(provider_id: str, creator: PaymentLinkCreator) -> None:
    """Регистрирует создателя платёжной ссылки для кассы."""
    key = provider_id.strip().upper()
    _registry[key] = creator


def registered_payment_ids() -> tuple[str, ...]:
    """Возвращает занятые идентификаторы без раскрытия обработчиков."""
    return tuple(_registry)


def log_registered_creators() -> None:
    """Печатает одной строкой список касс, умеющих платёжные ссылки."""
    if not _registry:
        logger.warning("[Payments] Ни одна касса не зарегистрировала создателя ссылки")
        return
    keys = sorted(_registry)
    logger.info("[Payments] Кассы со ссылками ({}): {}", len(keys), ", ".join(keys))


async def merge_creators_from_hooks() -> None:
    """Подтягивает создателей из хука payment_register_creators в реестр."""
    results = await run_hooks("payment_register_creators")
    for item in results:
        if isinstance(item, dict):
            for pid, creator in item.items():
                if pid and callable(creator):
                    key = str(pid).strip().upper()
                    _registry[key] = creator


async def create_payment_link(
    session: AsyncSession,
    request: PaymentLinkRequest,
) -> PaymentLinkResult:
    """Формирует платёжную ссылку через зарегистрированную кассу."""
    await merge_creators_from_hooks()
    provider_key = request.provider_id.strip().upper()
    if provider_key == "PAYRED":
        from services.payments.payred.service import create_link

        register_payment_creator("PAYRED", create_link)
    if provider_key == "KASSAI_AUTOPAY":
        from services.payments.kassai_autopay.service import create_link

        register_payment_creator("KASSAI_AUTOPAY", create_link)
    if provider_key == "OVERPAY_AUTOPAY":
        from services.payments.overpay_autopay.service import create_link

        register_payment_creator("OVERPAY_AUTOPAY", create_link)
    if provider_key == "PAYHOT_AUTOPAY":
        from services.payments.payhot.autopay import create_link

        register_payment_creator("PAYHOT_AUTOPAY", create_link)
    if provider_key in {"YOOKASSA_AUTOPAY", "YOOKASSA_AUTOPAY_WEB"}:
        from services.payments.yookassa_autopay.service import create_link

        register_payment_creator("YOOKASSA_AUTOPAY", create_link)
        register_payment_creator("YOOKASSA_AUTOPAY_WEB", create_link)
    creator = _registry.get(provider_key)
    if not creator and request.provider_input is None:
        return PaymentLinkResult(
            success=False,
            error=f"Провайдер не найден или не поддерживает ссылку: {provider_key}",
        )
    try:
        amount = float(request.amount)
    except (TypeError, ValueError):
        return PaymentLinkResult(success=False, error="Некорректная сумма")
    if not isfinite(amount) or amount <= 0:
        return PaymentLinkResult(success=False, error="Сумма должна быть больше нуля")
    currency = (request.currency or "RUB").strip().upper()
    error = payment_limit_error(provider_key, amount, currency=currency)
    if error:
        return PaymentLinkResult(success=False, error=error)
    try:
        metadata = dict(request.metadata or {})
        metadata.pop(WEB_PAYMENT_METHOD, None)
        owner = request.legacy_user_ref
        method = None
        if request.provider_input is not None:
            flow = str(metadata.get("payment_flow") or "balance_topup").strip().lower()
            method, provider_input = await resolve_web_method(
                provider_key, request.provider_input, flow=flow, amount_rub=amount, currency=currency
            )
            owner = (
                await resolve_payment_creation_owner(session, owner) if isinstance(owner, TelegramId) else UserId(owner)
            )
            metadata["payment_flow"] = flow
        metadata.pop(YOOKASSA_AMOUNTS, None)
        if provider_key in YOOKASSA_PROVIDERS:
            from core.settings.payments_config import PAYMENTS_CONFIG

            enabled_id = "YOOKASSA_AUTOPAY" if provider_key == "YOOKASSA_AUTOPAY_WEB" else provider_key
            if not PAYMENTS_CONFIG.get(enabled_id, False):
                return PaymentLinkResult(success=False, error=texts.YOOKASSA_PROVIDER_DISABLED)
            if request.accepted_gross_amount is not None:
                metadata["accepted_gross_amount"] = request.accepted_gross_amount
        metadata.pop(PAYMENT_CHECKOUT_SNAPSHOT, None)
        metadata.pop(PAYMENT_CHECKOUT_OPERATION, None)
        if provider_key not in {
            "YOOKASSA_AUTOPAY",
            "YOOKASSA_AUTOPAY_WEB",
            "KASSAI_AUTOPAY",
            "OVERPAY_AUTOPAY",
            "PAYHOT_AUTOPAY",
            "KASSA2328",
            "PAYRED",
        }:
            metadata = await capture_payment_checkout(session, owner, metadata)
            operation = metadata.get(PAYMENT_CHECKOUT_OPERATION) or {}
            if (
                request.expected_checkout is not None
                and metadata.get(PAYMENT_CHECKOUT_SNAPSHOT) != request.expected_checkout
            ) or (
                request.expected_key_snapshot is not None
                and operation.get("key_snapshot") != request.expected_key_snapshot
            ):
                return PaymentLinkResult(success=False, error="Условия заказа изменились. Повторите расчёт.")
        if method is not None:
            try:
                url, payment_id = await issue_web_payment(
                    method,
                    session,
                    owner,
                    amount,
                    currency,
                    request.success_url,
                    request.failure_url,
                    metadata,
                    provider_input,
                )
            except Exception as exc:
                logger.warning("[Payments] Ошибка создания счёта {} ({})", provider_key, type(exc).__name__)
                return PaymentLinkResult(success=False, error="Не удалось подтвердить создание счёта", uncertain=True)
            return PaymentLinkResult(success=True, payment_url=url, payment_id=payment_id)
        url, payment_id = await creator(
            session,
            request.legacy_user_ref,
            amount,
            currency,
            request.success_url,
            request.failure_url,
            metadata,
        )
        amount_quote = None
        if provider_key in YOOKASSA_PROVIDERS and payment_id:
            saved = await get_payment_from_db_by_payment_id(session, payment_id)
            frozen = saved_yookassa_amounts((saved or {}).get("metadata"))
            if frozen:
                amount_quote = frozen.public(provider_key)
        return PaymentLinkResult(success=True, payment_url=url, payment_id=payment_id, amount_quote=amount_quote)
    except (ValueError, ServiceError) as e:
        return PaymentLinkResult(success=False, error=str(e))
    except Exception as e:
        logger.exception(f"[Payments] Ошибка создания ссылки для {provider_key}: {e}")
        return PaymentLinkResult(success=False, error="Ошибка при создании платёжной ссылки", uncertain=True)
