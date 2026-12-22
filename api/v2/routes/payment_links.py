import asyncio
import json

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import get_session, verify_identity_token, verify_session_identity
from api.shared.http import resolve_default_web_payment_provider, resolve_public_base_url
from api.shared.redis_stream import redis_subscription
from api.shared.subscription_operations import (
    IdempotencyKey,
    check_invoice_confirmation,
    check_invoice_input,
    check_provider_selection,
    default_quoted_provider,
    submission_owner,
    verify_submission_identity,
    web_payment_providers,
)
from api.v2.routes.balance_topup_operations import (
    accept_topup_quote,
    balance_topup_operation,
    topup_quote,
)
from api.v2.schemas.payment_links import (
    BalanceTopUpOperationStatus,
    BalanceTopUpQuote,
    BalanceTopUpResult,
    PaymentAmountQuote,
    PaymentLinkCreateRequest,
    PaymentLinkCreateResponse,
    PaymentLinkStatusResponse,
)
from core.settings.payments_config import PAYMENTS_CONFIG
from database import (
    async_session_maker,
    get_payment_from_db_by_payment_id,
    identities as idb,
)
from database.access.resolution import TelegramId, resolve_user_optional
from database.models import Identity
from database.payments import (
    PROVIDERS_WITH_OWN_EXPIRY,
    WEB_PAYMENT_METHOD,
    get_cached_payment_by_payment_id,
    get_platega_payment_by_order_id,
    gift_cashback_for_invoice,
)
from database.tariffs import get_tariff_by_id
from database.temporary_data import create_temporary_data
from database.users import get_billing_user_id_for_identity
from database.web_operations import operation_digest
from logger import logger
from services.errors import ServiceError
from services.payments.checkout_intent import freeze_checkout_intent
from services.payments.payment_events import payment_events_channel
from services.payments.payment_links import PaymentLinkRequest, create_payment_link, quote_payment_amount
from services.payments.providers import get_web_link_provider_ids
from services.payments.web_methods import is_web_method_payment
from services.payments.yookassa.amounts import YOOKASSA_PROVIDERS, payment_money
from services.tariffs.cooldown import get_tariff_cooldown_remaining
from services.tariffs.visibility import is_tariff_visible_for
from settings import texts
from settings.config import REDIS_URL


_PAYMENT_LINK_TTL_MIN = 60


def _payment_link_expired(created_at) -> bool:
    if created_at is None:
        return False
    try:
        tz = getattr(created_at, "tzinfo", None)
        now = datetime.now(tz) if tz is not None else datetime.now()
        age = (now - created_at).total_seconds()
        return age > _PAYMENT_LINK_TTL_MIN * 60
    except Exception:
        return False


router = APIRouter(tags=["PaymentLinks"])


@router.post("/quote", response_model=BalanceTopUpQuote | PaymentAmountQuote)
async def quote_link(body: PaymentLinkCreateRequest, identity: Annotated[Identity, Depends(verify_identity_token)]):
    """Показывает итоговую сумму без создания платежа."""
    rub = body.currency.upper() == "RUB"
    legacy_ids = get_web_link_provider_ids()
    providers = (
        await web_payment_providers(PAYMENTS_CONFIG, legacy_ids, flow="balance_topup", amount_rub=body.amount)
        if rub
        else []
    )
    provider = body.provider_id or resolve_default_web_payment_provider() or ""
    if not body.provider_id and providers:
        provider = default_quoted_provider(provider, providers, legacy_ids)
        if not provider:
            raise HTTPException(400, detail="Выберите способ оплаты")
    provider = provider.strip().upper()
    enabled_id = "YOOKASSA_AUTOPAY" if provider == "YOOKASSA_AUTOPAY_WEB" else provider
    if provider == "KASSAI_AUTOPAY" and not PAYMENTS_CONFIG.get(provider):
        raise HTTPException(status_code=400, detail=texts.KASSAI_AUTOPAY_DISABLED)
    if provider == "OVERPAY_AUTOPAY" and not PAYMENTS_CONFIG.get(provider):
        raise HTTPException(status_code=400, detail=texts.OVERPAY_AUTOPAY_DISABLED)
    if provider == "PAYHOT_AUTOPAY":
        from core.settings.payhot_autopay_config import is_payhot_autopay_enabled

        if not is_payhot_autopay_enabled():
            raise HTTPException(status_code=400, detail=texts.PAYHOT_AUTOPAY_DISABLED)
    if provider in YOOKASSA_PROVIDERS and not PAYMENTS_CONFIG.get(enabled_id):
        raise HTTPException(status_code=400, detail=texts.YOOKASSA_PROVIDER_DISABLED)
    try:
        if provider == "PAYRED":
            from services.payments.payred.service import order_amount

            order_amount(body.amount, body.currency)
        quote = quote_payment_amount(provider, body.amount, body.currency)
        if rub:
            return topup_quote(identity.id, quote, providers)
        return quote
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _check_link_metadata(body: PaymentLinkCreateRequest) -> None:
    """Защищает форму кассы и назначение счёта от подмены в метаданных."""
    metadata = body.metadata or {}
    if body.provider_input is not None:
        if (
            metadata.keys() - {"payment_flow", "purpose", "autopay_consent"}
            or any(metadata.get(key, "balance_topup") != "balance_topup" for key in ("payment_flow", "purpose"))
            or metadata.get("autopay_consent") not in (False, None)
        ):
            raise HTTPException(400, detail="Для оплаты заказа используйте подтверждение операции")
        return
    pending: list[object] = [metadata]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if "provider_input" in value or WEB_PAYMENT_METHOD in value:
                raise HTTPException(400, detail="Данные кассы недопустимы в метаданных")
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)


async def _validate_payment_intent(
    session: AsyncSession,
    billing_user_ref: int,
    metadata: dict | None,
) -> None:
    if not isinstance(metadata, dict):
        return
    sources = [metadata]
    for field in ("checkout_intent", "payment_checkout_snapshot"):
        nested = metadata.get(field)
        if isinstance(nested, dict) and isinstance(nested.get("data"), dict):
            sources.append(nested["data"])
    if any("addons_operation_id" in data or "addons_key_snapshot" in data for data in sources):
        raise HTTPException(status_code=400, detail="Параметры операции докупки назначает сервер")
    if any("gift_create_operation_id" in data for data in sources):
        raise HTTPException(status_code=400, detail="Параметры покупки подарка назначает сервер")
    if any("trial_operation_id" in data for data in sources):
        raise HTTPException(status_code=400, detail="Параметры пробного периода назначает сервер")
    if any("balance_topup_operation_id" in data or "balance_topup_provider_id" in data for data in sources):
        raise HTTPException(status_code=400, detail="Параметры операции пополнения назначает сервер")
    payment_flow = str(metadata.get("payment_flow") or "").strip().lower()
    if any(str(data.get("payment_flow") or "").strip().lower() == "trial_purchase" for data in sources):
        raise HTTPException(status_code=403, detail="Пробный тариф доступен только через активацию пробного периода")
    if payment_flow != "tariff_purchase":
        return
    tariff_id = metadata.get("tariff_id")
    if tariff_id in (None, ""):
        return
    try:
        tariff_id_int = int(tariff_id)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Некорректный тариф") from exc
    tariff = await get_tariff_by_id(session, tariff_id_int)
    if not tariff or not await is_tariff_visible_for(session, billing_user_ref, tariff):
        raise HTTPException(status_code=404, detail="Тариф недоступен")
    cooldown_left = await get_tariff_cooldown_remaining(
        session, billing_user_ref, tariff_id_int, int(tariff.get("cooldown_days") or 0)
    )
    if cooldown_left > 0:
        raise HTTPException(status_code=429, detail="Тариф временно недоступен для повторной покупки")


async def _store_payment_intent(
    session: AsyncSession,
    billing_user_ref: int,
    metadata: dict | None,
    amount: int | float,
) -> dict | None:
    if not isinstance(metadata, dict):
        return
    payment_flow = str(metadata.get("payment_flow") or "").strip().lower()
    if payment_flow not in {"tariff_purchase", "key_renewal", "key_addons"}:
        return
    intent = await freeze_checkout_intent(session, int(billing_user_ref), metadata, float(amount))
    metadata = intent["data"]
    required_amount = int(round(float(amount)))
    if payment_flow == "tariff_purchase":
        tariff_id = metadata.get("tariff_id")
        if tariff_id in (None, ""):
            return
        payload: dict[str, int | str] = {
            "tariff_id": int(tariff_id),
            "required_amount": required_amount,
            "selected_price_rub": int(metadata["selected_price_rub"])
            if metadata.get("selected_price_rub") is not None
            else required_amount,
        }
        selected_device_limit = metadata.get("selected_device_limit")
        if selected_device_limit not in (None, ""):
            payload["selected_device_limit"] = int(selected_device_limit)
        selected_traffic_gb = metadata.get("selected_traffic_limit_gb")
        if selected_traffic_gb not in (None, ""):
            payload["selected_traffic_limit_gb"] = int(selected_traffic_gb)
        selected_duration_days = metadata.get("selected_duration_days")
        if selected_duration_days not in (None, ""):
            payload["selected_duration_days"] = int(selected_duration_days)
        coupon_id = metadata.get("coupon_id")
        if coupon_id not in (None, ""):
            payload["coupon_id"] = int(coupon_id)
        discount_rub = metadata.get("discount_rub")
        if discount_rub not in (None, ""):
            payload["discount_rub"] = int(discount_rub)
        base_price_rub = metadata.get("base_price_rub")
        if base_price_rub not in (None, ""):
            payload["base_price_rub"] = int(base_price_rub)
        applied_coupon_code = metadata.get("applied_coupon_code")
        if applied_coupon_code not in (None, ""):
            payload["applied_coupon_code"] = str(applied_coupon_code)
        await create_temporary_data(session, billing_user_ref, "waiting_for_payment", payload)
        return {"state": "waiting_for_payment", "data": payload}
    if payment_flow == "key_renewal":
        required_fields = ("tariff_id", "client_id", "email", "cost")
        if any(metadata.get(field) in (None, "") for field in required_fields):
            return
        payload: dict[str, int | str] = {
            "tariff_id": int(metadata["tariff_id"]),
            "client_id": str(metadata["client_id"]),
            "email": str(metadata["email"]),
            "cost": int(metadata["cost"]),
            "required_amount": required_amount,
            "selected_price_rub": int(metadata["selected_price_rub"])
            if metadata.get("selected_price_rub") is not None
            else int(metadata["cost"]),
        }
        selected_duration_days = metadata.get("renewal_duration_days")
        if selected_duration_days not in (None, ""):
            payload["selected_duration_days"] = int(selected_duration_days)
        selected_device_limit = metadata.get("selected_device_limit")
        if selected_device_limit not in (None, ""):
            payload["selected_device_limit"] = int(selected_device_limit)
        selected_traffic_limit = metadata.get("selected_traffic_limit")
        if selected_traffic_limit not in (None, ""):
            payload["selected_traffic_limit"] = int(selected_traffic_limit)
        total_gb = metadata.get("total_gb")
        if total_gb not in (None, ""):
            payload["total_gb"] = int(total_gb)
        coupon_id = metadata.get("coupon_id")
        if coupon_id not in (None, ""):
            payload["coupon_id"] = int(coupon_id)
        discount_rub = metadata.get("discount_rub")
        if discount_rub not in (None, ""):
            payload["discount_rub"] = int(discount_rub)
        base_price_rub = metadata.get("base_price_rub")
        if base_price_rub not in (None, ""):
            payload["base_price_rub"] = int(base_price_rub)
        applied_coupon_code = metadata.get("applied_coupon_code")
        if applied_coupon_code not in (None, ""):
            payload["applied_coupon_code"] = str(applied_coupon_code)
        await create_temporary_data(session, billing_user_ref, "waiting_for_renewal_payment", payload)
        return {"state": "waiting_for_renewal_payment", "data": payload}
    if payment_flow == "key_addons":
        required_fields = ("tariff_id", "email", "original_price")
        if any(metadata.get(field) in (None, "") for field in required_fields):
            return
        payload: dict[str, int | str] = {
            "tariff_id": int(metadata["tariff_id"]),
            "email": str(metadata["email"]),
            "original_price": int(metadata["original_price"]),
            "agreed_extra_price": int(metadata["cost"]),
            "required_amount": required_amount,
        }
        selected_device_limit = metadata.get("selected_device_limit")
        if selected_device_limit not in (None, ""):
            payload["selected_device_limit"] = int(selected_device_limit)
        selected_traffic_gb = metadata.get("selected_traffic_limit_gb")
        if selected_traffic_gb not in (None, ""):
            payload["selected_traffic_gb"] = int(selected_traffic_gb)
        if metadata.get("include_traffic") is False:
            payload["include_traffic"] = False
        current_device_limit = metadata.get("current_device_limit")
        if current_device_limit not in (None, ""):
            payload["current_device_limit"] = int(current_device_limit)
        current_traffic_gb = metadata.get("current_traffic_gb")
        if current_traffic_gb not in (None, ""):
            payload["current_traffic_gb"] = int(current_traffic_gb)
        coupon_id = metadata.get("coupon_id")
        if coupon_id not in (None, ""):
            payload["coupon_id"] = int(coupon_id)
        discount_rub = metadata.get("discount_rub")
        if discount_rub not in (None, ""):
            payload["discount_rub"] = int(discount_rub)
        base_price_rub = metadata.get("base_price_rub")
        if base_price_rub not in (None, ""):
            payload["base_price_rub"] = int(base_price_rub)
        applied_coupon_code = metadata.get("applied_coupon_code")
        if applied_coupon_code not in (None, ""):
            payload["applied_coupon_code"] = str(applied_coupon_code)
        await create_temporary_data(session, billing_user_ref, "waiting_for_addons_payment", payload)
        return {"state": "waiting_for_addons_payment", "data": payload}


@router.post("", name="create_link", response_model=BalanceTopUpResult | PaymentLinkCreateResponse)
async def submit_link(
    body: PaymentLinkCreateRequest,
    http_request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_submission_identity)],
    idempotency_key: IdempotencyKey = None,
):
    """Регистрирует пополнение по ключу, сохраняя прежний способ создания ссылок."""
    metadata = body.metadata or {}
    flow = str(metadata.get("payment_flow") or metadata.get("purpose") or "balance_topup").strip().lower()
    if flow != "balance_topup" or not (idempotency_key or body.quote_token):
        return await create_link(body, http_request, session, identity)
    if body.currency.upper() != "RUB":
        raise HTTPException(400, detail="Для пополнения укажите сумму в рублях")
    if not idempotency_key:
        accepted = accept_topup_quote(body, await quote_link(body, identity))
        return await create_link(accepted, http_request, session, identity)
    try:
        target = str(payment_money(body.amount))
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    owner = await submission_owner(http_request, identity, session)
    digest = operation_digest({**body.payment_payload(), "amount": target})

    async def issue() -> BalanceTopUpResult:
        quote = await quote_link(body, identity)
        accepted = accept_topup_quote(body, quote)
        response = await create_link(
            accepted, http_request, session, identity, billing_user_ref=owner, topup_id=idempotency_key
        )
        return BalanceTopUpResult(
            **response.model_dump(exclude={"amount_quote"}),
            operation_id=idempotency_key,
            ok=response.success,
            message=response.error
            or balance_topup_operation.messages["payment_required" if response.success else "failed"],
            amount_rub=quote.required_amount_rub,
            amount_quote=quote,
            provider_id=quote.provider_id,
            quote_token=quote.quote_token,
            payment_required=response.success,
            required_amount_rub=quote.required_amount_rub if response.success else 0,
        )

    return await balance_topup_operation.run(
        session, http_request, identity.id, owner, idempotency_key, target, digest, issue
    )


@router.get("/operations/{operation_id}", response_model=BalanceTopUpOperationStatus)
async def get_topup_operation(
    operation_id: str,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
):
    """Проверяет поступление денег на баланс владельца счёта."""
    response.headers["Cache-Control"] = "private, no-store"
    target, fields = await balance_topup_operation.read(session, identity, operation_id)
    return BalanceTopUpOperationStatus(amount_rub=float(target), **fields)


async def create_link(
    body: PaymentLinkCreateRequest,
    http_request: Request,
    session: AsyncSession,
    identity: Identity,
    *,
    billing_user_ref: int | None = None,
    topup_id: str | None = None,
):
    """Создаёт платёжную ссылку для текущего авторизованного пользователя."""
    check_provider_selection(body, body.amount)
    _check_link_metadata(body)
    if billing_user_ref is None:
        billing_user_ref = await idb.ensure_billing_user_for_identity(session, identity)
    web_metadata = dict(body.metadata or {})
    web_metadata.setdefault("payment_flow", "balance_topup")
    if body.payhot_customer_phone is not None:
        web_metadata["payhot_customer_phone"] = body.payhot_customer_phone
    if body.payhot_method is not None:
        web_metadata["payhot_method"] = body.payhot_method
    await _validate_payment_intent(session, billing_user_ref, web_metadata)
    if topup_id:
        web_metadata.update(
            payment_flow="balance_topup",
            balance_topup_operation_id=topup_id,
            balance_topup_provider_id=body.provider_id,
        )
    base_url = resolve_public_base_url(http_request)
    payment_request = PaymentLinkRequest(
        legacy_user_ref=billing_user_ref,
        amount=body.amount,
        currency=body.currency or "RUB",
        provider_id=body.provider_id or resolve_default_web_payment_provider(body.amount) or "",
        provider_input=body.provider_input,
        success_url=str(body.success_url or "").strip() or f"{base_url}/payment-success",
        failure_url=str(body.failure_url or "").strip() or f"{base_url}/payment-failure",
        metadata=web_metadata,
        accepted_gross_amount=body.accepted_gross_amount,
    )
    await check_invoice_input(payment_request)
    provider = payment_request.provider_id.strip().upper()
    if provider == "PAYRED":
        from services.payments.payred.service import order_amount

        try:
            order_amount(body.amount, body.currency)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
    if provider not in {
        "YOOKASSA_AUTOPAY",
        "YOOKASSA_AUTOPAY_WEB",
        "KASSAI_AUTOPAY",
        "OVERPAY_AUTOPAY",
        "PAYHOT_AUTOPAY",
        "KASSA2328",
    }:
        try:
            expected = await _store_payment_intent(
                session=session,
                billing_user_ref=billing_user_ref,
                metadata=web_metadata,
                amount=body.amount,
            )
            if provider == "PAYRED" and web_metadata["payment_flow"] != "balance_topup":
                if expected is None:
                    raise ValueError
                session.info["payred_expected_checkout"] = expected
        except ServiceError as exc:
            raise HTTPException(status_code=400, detail=exc.message) from None
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Некорректные данные платежа") from None
    await session.commit()
    result = await create_payment_link(session, payment_request)
    if topup_id:
        check_invoice_confirmation(result, balance_topup_operation.messages["review"])
    return PaymentLinkCreateResponse(
        success=result.success,
        payment_id=result.payment_id,
        payment_url=result.payment_url,
        error=result.error,
        amount_quote=getattr(result, "amount_quote", None),
    )


@router.get("/stream")
async def payment_events_stream(request: Request):
    async with async_session_maker() as session:
        identity = await verify_session_identity(request, session)
        billing_user_ref = await get_billing_user_id_for_identity(session, identity.id, identity.tg_id)
        if billing_user_ref is None:
            raise HTTPException(status_code=404, detail="Payment not found")
        await session.commit()

    async def event_generator():
        channel = payment_events_channel(int(billing_user_ref))
        async with redis_subscription(REDIS_URL, channel, max_connections=8) as pubsub:
            logger.info(f"[Site:Pay] Клиент {billing_user_ref} ждёт ответа кассы (канал {channel})")
            yield "retry: 1500\n\n"
            while True:
                if await request.is_disconnected():
                    logger.info(f"[Site:Pay] Клиент {billing_user_ref} закрыл ожидание платежа")
                    break
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=15.0)
                if message and message.get("type") == "message":
                    raw_data = message.get("data")
                    payload = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
                    if isinstance(payload, dict):
                        logger.info(
                            f"[Site:Pay] Клиенту {billing_user_ref} ушёл статус платежа: "
                            f"{payload.get('status')}, сценарий {payload.get('flow')}"
                        )
                        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                        continue
                yield ": keepalive\n\n"
                await asyncio.sleep(0.1)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def _require_payment_owner(session: AsyncSession, payment: dict, billing_user_ref: int) -> None:
    """Проверяет владельца счёта до и после сверки с кассой."""
    owner_ref = payment.get("user_id")
    if owner_ref is None and payment.get("tg_id") is not None:
        owner = await resolve_user_optional(session, TelegramId(payment["tg_id"]))
        owner_ref = owner.id if owner is not None else None
    if owner_ref is None or int(owner_ref) != int(billing_user_ref):
        raise HTTPException(status_code=404, detail="Payment not found")


@router.get("/{payment_id}", response_model=PaymentLinkStatusResponse)
async def get_link_status(
    payment_id: str,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
    gift_receipt: bool = False,
):
    billing_user_ref = await get_billing_user_id_for_identity(session, identity.id, identity.tg_id)
    if billing_user_ref is None:
        raise HTTPException(status_code=404, detail="Payment not found")
    payment = await get_payment_from_db_by_payment_id(session, payment_id)
    if payment is None:
        payment = await get_cached_payment_by_payment_id(payment_id)
    if payment is None and payment_id.startswith("plg_"):
        payment = await get_platega_payment_by_order_id(session, billing_user_ref, payment_id)
    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")
    await _require_payment_owner(session, payment, billing_user_ref)
    invoice_id = payment.get("payment_id") or payment_id
    status = str(payment.get("status") or "").lower() or None
    provider = str(payment.get("payment_system") or "").upper()
    payhot_provider = provider in {"PAYHOT", "PAYHOT_CARDS", "PAYHOT_SBP", "PAYHOT_SBERPAY"}
    provider_manages_expiry = provider in PROVIDERS_WITH_OWN_EXPIRY or is_web_method_payment(payment)
    can_reconcile = status not in {"success", "failed", "cancelled", "refunded", "chargebacked"} or (
        payhot_provider and status in {"failed", "cancelled"}
    )
    if can_reconcile and (provider_manages_expiry or not _payment_link_expired(payment.get("created_at"))):
        from services.payments.reconcile import reconcile_pending_payment

        try:
            await session.commit()
            await reconcile_pending_payment(payment)
        except Exception as e:
            logger.warning(f"[Site:Pay] Не удалось сверить платёж {payment_id} с кассой: {e}")
        current = await get_payment_from_db_by_payment_id(session, invoice_id)
        if payment.get("id") is not None and (current or {}).get("id") != payment["id"]:
            raise HTTPException(status_code=404, detail="Payment not found")
        if current:
            await _require_payment_owner(session, current, billing_user_ref)
            status = str(current.get("status") or "").lower() or status
    receipt = (
        await gift_cashback_for_invoice(session, int(billing_user_ref), invoice_id)
        if gift_receipt and status == "success"
        else None
    )
    return PaymentLinkStatusResponse(
        success=True,
        payment_id=payment_id,
        status=status,
        completed=status in {"success", "failed", "cancelled", "refunded", "chargebacked"},
        paid=status == "success",
        gift_cashback=receipt,
    )
