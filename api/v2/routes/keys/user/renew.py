from datetime import UTC, datetime, timedelta, timezone
from math import ceil
from typing import Annotated

from fastapi import Depends, HTTPException, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import get_session, validate_redirect_url, verify_identity_token, verify_session_identity
from api.shared.billing_actor import resolve_billing_user_id
from api.shared.http import resolve_default_web_payment_provider, resolve_public_base_url
from api.shared.subscription_operations import (
    IdempotencyKey,
    check_invoice_confirmation,
    check_invoice_input,
    check_provider_selection,
    submission_owner,
    verify_submission_identity,
    web_payment_providers,
)
from api.v2.schemas.cashback import CheckoutCashbackPreview
from api.v2.schemas.web_public import AccountKeyRenewRequest, AccountKeyRenewResponse, RenewalOperationStatus
from core.bootstrap import PAYMENTS_CONFIG
from database.models import Identity, Key
from database.tariffs import get_tariff_by_id
from database.web_operations import operation_digest
from logger import logger
from services.errors import ValidationError
from services.keys import normalize_expiry_ms, renewal_key_snapshot
from services.payments.checkout_intent import autopay_terms_for_tariff, checkout_key_snapshot
from services.payments.payment_links import PaymentLinkRequest, create_payment_link, store_provider_checkout
from services.payments.providers import get_web_link_provider_ids
from services.renewal_access import (
    resolve_key_renewal_scope,
    resolve_key_renewal_tariff,
    resolve_key_server_scope,
    trial_renewal_tariff_ids,
)
from services.tariffs import ConfigOptionRejected, ensure_allowed_config
from services.tariffs.renewal_groups import DEFAULT_RENEWAL_FORBIDDEN_GROUPS, resolve_renewal_tariff_group
from services.tariffs.renewal_window import is_renewal_available, renewal_available_from_ms
from services.tariffs.visibility import is_tariff_visible_for
from settings.texts import RENEWAL_AVAILABLE_FROM, RENEWAL_FROZEN_UNAVAILABLE, RENEWAL_TARIFF_UNAVAILABLE

from .._common import _key_actions_config, user_router
from .renew_operations import read_renewal_status, run_renewal


@user_router.post("/{client_id}/renew", response_model=AccountKeyRenewResponse, name="user_key_renew")
async def submit_key_renewal(
    client_id: str,
    body: AccountKeyRenewRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_submission_identity)],
    force_web: bool = Query(False),
    preview: bool = Query(False),
    idempotency_key: IdempotencyKey = None,
):
    """Подтверждает продление по ключу операции или обрабатывает прежний запрос."""
    if preview or not idempotency_key:
        return await user_key_renew(client_id, body, request, force_web, preview, session, identity)
    owner = await submission_owner(request, identity, session)
    return await run_renewal(
        session,
        request,
        identity.id,
        owner,
        idempotency_key,
        client_id,
        force_web,
        body,
        lambda: user_key_renew(client_id, body, request, force_web, False, session, identity, owner),
    )


@user_router.get("/{client_id}/renew/operations/{operation_id}", response_model=RenewalOperationStatus)
async def get_renewal_operation(
    client_id: str,
    operation_id: str,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
):
    """Возвращает владельцу состояние ранее подтверждённого продления."""
    response.headers["Cache-Control"] = "private, no-store"
    return await read_renewal_status(session, identity, client_id, operation_id)


async def user_key_renew(
    client_id: str,
    body: AccountKeyRenewRequest,
    request: Request,
    force_web: bool = Query(False),
    preview: bool = Query(False),
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_token),
    reserved_owner: int | None = None,
):
    from api.ratelimit import enforce_rate_limit
    from services.errors import ServiceError
    from services.keys import calculate_renewal_pricing, execute_renewal

    if not preview and reserved_owner is None:
        await enforce_rate_limit(request, session, bucket="key_renew", max_per_window=10, window_sec=60)

    actions = _key_actions_config()
    if not force_web and not actions.renew_enabled:
        raise HTTPException(status_code=403, detail="Продление подписки отключено в настройках")
    billing_user_id = (
        reserved_owner if reserved_owner is not None else await resolve_billing_user_id(request, identity, session)
    )
    db_key = (
        await session.execute(select(Key).where(Key.user_id == billing_user_id, Key.client_id == client_id).limit(1))
    ).scalar_one_or_none()
    if db_key is None:
        raise HTTPException(status_code=404, detail="Подписка не найдена")
    if bool(getattr(db_key, "is_frozen", False)):
        raise HTTPException(status_code=400, detail=RENEWAL_FROZEN_UNAVAILABLE)
    tariff_id = getattr(db_key, "tariff_id", None)
    key_expiry_ms = normalize_expiry_ms(db_key.expiry_time)
    key_email = str(getattr(db_key, "email", "") or "")
    key_server_id = str(getattr(db_key, "server_id", "") or "").strip()
    quoted_key_snapshot = renewal_key_snapshot(db_key)

    key_tariff = await resolve_key_renewal_tariff(session, db_key)
    key_tariff_group = (key_tariff.get("group_code") or "").strip() if key_tariff else ""
    server_tariff_group = ""
    available_tariff_ids = None
    if not key_tariff_group or key_tariff_group in DEFAULT_RENEWAL_FORBIDDEN_GROUPS:
        try:
            scope = await resolve_key_server_scope(session, db_key)
        except ValidationError as e:
            raise HTTPException(status_code=400, detail=e.message) from None
        groups = {str(server.get("tariff_group") or "").strip() for server in scope.cluster_servers}
        groups.difference_update(DEFAULT_RENEWAL_FORBIDDEN_GROUPS | {""})
        if len(groups) == 1:
            server_tariff_group = groups.pop()
        if key_tariff_group == "trial" and (preview or not body.tariff_id):
            available_tariff_ids = await trial_renewal_tariff_ids(session, scope, billing_user_id)
    subscription_group = resolve_renewal_tariff_group(
        key_tariff_group,
        server_tariff_group,
        forbidden_groups=DEFAULT_RENEWAL_FORBIDDEN_GROUPS,
    )

    if body.tariff_id:
        effective_tariff_id = int(body.tariff_id)
        renew_tariff = await get_tariff_by_id(session, effective_tariff_id)
        if not renew_tariff or not renew_tariff.get("is_active", True):
            raise HTTPException(status_code=404, detail="Тариф не найден")
        chosen_group_code = (renew_tariff.get("group_code") or "").strip()
        if (
            not chosen_group_code
            or chosen_group_code in DEFAULT_RENEWAL_FORBIDDEN_GROUPS
            or (key_tariff_group != "trial" and chosen_group_code != subscription_group)
        ):
            raise HTTPException(status_code=400, detail=RENEWAL_TARIFF_UNAVAILABLE)
        if key_tariff_group == "trial":
            allowed = (
                effective_tariff_id in available_tariff_ids
                if available_tariff_ids is not None
                else await is_tariff_visible_for(session, billing_user_id, renew_tariff)
            )
            if not allowed:
                raise HTTPException(status_code=400, detail=RENEWAL_TARIFF_UNAVAILABLE)
    else:
        if not tariff_id or not key_tariff_group or key_tariff_group in DEFAULT_RENEWAL_FORBIDDEN_GROUPS:
            return AccountKeyRenewResponse(
                ok=True,
                message="Для продления выберите тариф",
                client_id=str(client_id),
                tariff_id=0,
                requires_tariff_selection=True,
                available_tariff_group=subscription_group or None,
                available_tariff_ids=available_tariff_ids,
                payment_required=False,
            )
        effective_tariff_id = int(tariff_id)
        renew_tariff = await get_tariff_by_id(session, effective_tariff_id)

    try:
        await resolve_key_renewal_scope(session, db_key, renew_tariff)
    except ValidationError as e:
        raise HTTPException(status_code=400, detail=e.message) from None
    if renew_tariff:
        try:
            ensure_allowed_config(renew_tariff, body.selected_device_limit, body.selected_traffic_limit)
        except ConfigOptionRejected as e:
            raise HTTPException(status_code=400, detail=str(e)) from None

    try:
        pricing = await calculate_renewal_pricing(
            session=session,
            billing_user_id=billing_user_id,
            key_email=key_email,
            tariff_id=effective_tariff_id,
            coupon_code=body.coupon_code,
            cleanup_invalid_hold=not preview,
            selected_device_limit=body.selected_device_limit,
            selected_traffic_limit=body.selected_traffic_limit,
        )
    except ServiceError as e:
        raise HTTPException(status_code=400, detail=e.message) from e

    from services.keys import compute_renewal_quote

    try:
        quote = await compute_renewal_quote(
            session,
            billing_user_id=billing_user_id,
            key_email=key_email,
            current_tariff_id=getattr(db_key, "tariff_id", None),
            current_selected_device=getattr(db_key, "selected_device_limit", None),
            current_selected_traffic=getattr(db_key, "selected_traffic_limit", None),
            current_device_limit=getattr(db_key, "current_device_limit", None),
            current_traffic_limit=getattr(db_key, "current_traffic_limit", None),
            current_expiry_ms=key_expiry_ms,
            now_ms=int(datetime.now(UTC).timestamp() * 1000),
            new_tariff_id=effective_tariff_id,
            new_selected_device=body.selected_device_limit,
            new_selected_traffic=body.selected_traffic_limit,
            coupon_code=body.coupon_code,
            cleanup_invalid_hold=not preview,
        )
    except ServiceError as e:
        raise HTTPException(status_code=400, detail=e.message) from None
    if not quote.is_switch and not is_renewal_available(key_expiry_ms):
        available_msk = datetime.fromtimestamp(
            renewal_available_from_ms(key_expiry_ms) / 1000, tz=timezone(timedelta(hours=3))
        )
        raise HTTPException(
            status_code=403,
            detail=RENEWAL_AVAILABLE_FROM.format(available_from=available_msk.strftime("%d.%m.%Y %H:%M")),
        )
    net_cost = quote.net_cost_rub
    cashback_withheld = getattr(quote, "cashback_withheld_rub", 0)
    required_amount = max(0, ceil(net_cost - pricing.balance))
    payment_required = required_amount > 0

    quote_token = operation_digest({
        "owner": int(billing_user_id),
        "key": quoted_key_snapshot,
        "tariff": effective_tariff_id,
        "price": net_cost,
        "due": required_amount,
        "base_price": pricing.base_price_rub,
        "discount": pricing.discount_rub,
        "coupon": pricing.applied_coupon_code,
        "terms": {
            field: getattr(quote, field, None)
            for field in (
                "is_switch",
                "keeps_period",
                "duration_days",
                "selected_device_limit",
                "selected_traffic_limit",
                "total_gb",
                "new_full_price_rub",
                "coupon_id",
                "credit_rub",
                "refund_to_balance_rub",
                "cashback_withheld_rub",
                "carried_device_limit",
                "carried_traffic_limit",
            )
        },
    })
    if not preview and body.quote_token is not None and body.quote_token != quote_token:
        raise HTTPException(
            409,
            detail={
                "code": "quote_changed",
                "message": "Условия продления изменились. Проверьте новый расчёт перед подтверждением.",
            },
        )

    if preview:
        payment_providers = (
            await web_payment_providers(
                PAYMENTS_CONFIG, get_web_link_provider_ids(), flow="key_renewal", amount_rub=required_amount
            )
            if payment_required
            else []
        )
        autopay_terms = autopay_terms_for_tariff(
            renew_tariff, quote.selected_device_limit, quote.selected_traffic_limit
        )
        kassai_autopay_terms = autopay_terms_for_tariff(
            renew_tariff, quote.selected_device_limit, quote.selected_traffic_limit, provider_id="KASSAI_AUTOPAY"
        )
        overpay_autopay_terms = autopay_terms_for_tariff(
            renew_tariff, quote.selected_device_limit, quote.selected_traffic_limit, provider_id="OVERPAY_AUTOPAY"
        )
        payhot_autopay_terms = autopay_terms_for_tariff(
            renew_tariff, quote.selected_device_limit, quote.selected_traffic_limit, provider_id="PAYHOT_AUTOPAY"
        )
        return AccountKeyRenewResponse(
            ok=True,
            message="Расчет обновлен",
            quote_token=quote_token,
            payment_providers=payment_providers,
            cashback=CheckoutCashbackPreview.for_checkout(quote.cashback_operation, net_cost, required_amount),
            client_id=str(client_id),
            tariff_id=effective_tariff_id,
            available_tariff_ids=available_tariff_ids,
            charged_rub=0,
            balance_rub=pricing.balance,
            base_price_rub=pricing.base_price_rub,
            autopay_price_rub=autopay_terms["amount"] if autopay_terms else None,
            autopay_period_days=autopay_terms["period_days"] if autopay_terms else None,
            kassai_autopay_price_rub=kassai_autopay_terms["amount"] if kassai_autopay_terms else None,
            kassai_autopay_period_days=kassai_autopay_terms["period_days"] if kassai_autopay_terms else None,
            overpay_autopay_price_rub=overpay_autopay_terms["amount"] if overpay_autopay_terms else None,
            overpay_autopay_period_days=overpay_autopay_terms["period_days"] if overpay_autopay_terms else None,
            payhot_autopay_price_rub=payhot_autopay_terms["amount"] if payhot_autopay_terms else None,
            payhot_autopay_period_days=payhot_autopay_terms["period_days"] if payhot_autopay_terms else None,
            discount_rub=pricing.discount_rub,
            final_price_rub=net_cost,
            applied_coupon_code=pricing.applied_coupon_code,
            payment_required=payment_required,
            required_amount_rub=required_amount,
            payment_id=None,
            payment_url=None,
            is_switch=quote.is_switch,
            keeps_period=quote.keeps_period,
            credit_to_balance_rub=quote.credit_rub,
            refund_to_balance_rub=quote.refund_to_balance_rub,
            cashback_withheld_rub=cashback_withheld,
            credit_days=quote.credit_days,
            credit_value_rub=quote.credit_value_rub,
            new_device_limit=quote.selected_device_limit,
            new_traffic_gb=quote.total_gb,
            carried_addons_rub=quote.carried_addons_rub,
            carried_device_limit=quote.carried_device_limit,
            carried_traffic_gb=quote.carried_traffic_limit,
        )

    check_provider_selection(body, required_amount)
    if payment_required:
        provider_id = (
            str(body.provider_id or resolve_default_web_payment_provider(required_amount) or "").strip().upper()
        )
        if not provider_id:
            raise HTTPException(status_code=503, detail="Нет доступных провайдеров оплаты")
        base_url = resolve_public_base_url(request)
        success_url = validate_redirect_url(str(body.success_url or ""), f"{base_url}/payment-success")
        failure_url = validate_redirect_url(str(body.failure_url or ""), f"{base_url}/payment-failure")
        renewal_data = {
            "tariff_id": effective_tariff_id,
            "client_id": str(client_id),
            "email": key_email,
            "cost": net_cost,
            "selected_duration_days": quote.duration_days,
            "selected_device_limit": quote.selected_device_limit,
            "selected_traffic_limit": quote.selected_traffic_limit,
            "selected_price_rub": quote.new_full_price_rub,
            "total_gb": quote.total_gb,
            "base_price_rub": pricing.base_price_rub,
            "discount_rub": pricing.discount_rub,
            "applied_coupon_code": quote.applied_coupon_code,
            "coupon_id": quote.coupon_id,
        }
        checkout_data = {
            **renewal_data,
            "required_amount": required_amount,
            "new_expiry_time": int(quote.new_expiry_ms),
        }
        payment_request = PaymentLinkRequest(
            legacy_user_ref=billing_user_id,
            amount=required_amount,
            currency="RUB",
            provider_id=provider_id,
            provider_input=body.provider_input,
            success_url=success_url,
            failure_url=failure_url,
            accepted_gross_amount=body.accepted_gross_amount,
            expected_checkout={"state": "waiting_for_renewal_payment", "data": checkout_data},
            expected_key_snapshot=checkout_key_snapshot(db_key),
            metadata={
                "payment_flow": "key_renewal",
                "payhot_customer_phone": body.payhot_customer_phone,
                "payhot_method": body.payhot_method,
                "autopay_consent": body.autopay_consent,
                "autopay_accepted_amount": body.autopay_accepted_amount,
                "autopay_accepted_gross_amount": body.autopay_accepted_gross_amount,
                "autopay_accepted_period_days": body.autopay_accepted_period_days,
                **renewal_data,
            },
        )
        await check_invoice_input(payment_request)
        await store_provider_checkout(
            session,
            billing_user_id,
            "waiting_for_renewal_payment",
            checkout_data,
            provider_id=provider_id,
        )
        payment_result = await create_payment_link(session, payment_request)
        if reserved_owner is not None:
            check_invoice_confirmation(payment_result)
        if not payment_result.success or not payment_result.payment_url or not payment_result.payment_id:
            raise HTTPException(status_code=400, detail=payment_result.error or "Не удалось создать ссылку оплаты")
        logger.info(
            "[Site:Subs] Клиенту {} выставлен счёт на продление подписки {}: к оплате {} ₽ из {} ₽ (тариф {})",
            billing_user_id,
            client_id,
            required_amount,
            int(net_cost),
            effective_tariff_id,
        )
        return AccountKeyRenewResponse(
            ok=True,
            message="Требуется оплата для продления подписки",
            quote_token=quote_token,
            client_id=str(client_id),
            tariff_id=effective_tariff_id,
            charged_rub=0,
            balance_rub=pricing.balance,
            base_price_rub=pricing.base_price_rub,
            discount_rub=pricing.discount_rub,
            final_price_rub=net_cost,
            applied_coupon_code=pricing.applied_coupon_code,
            payment_required=True,
            required_amount_rub=required_amount,
            payment_id=payment_result.payment_id,
            payment_url=payment_result.payment_url,
            is_switch=quote.is_switch,
            keeps_period=quote.keeps_period,
            credit_to_balance_rub=quote.credit_rub,
            refund_to_balance_rub=quote.refund_to_balance_rub,
            cashback_withheld_rub=cashback_withheld,
            credit_days=quote.credit_days,
            credit_value_rub=quote.credit_value_rub,
            new_device_limit=quote.selected_device_limit,
            new_traffic_gb=quote.total_gb,
        )
    if not key_email or not key_server_id:
        raise HTTPException(status_code=400, detail="Некорректные данные подписки")
    try:
        result = await execute_renewal(
            session=session,
            billing_user_id=billing_user_id,
            client_id=str(client_id),
            key_email=key_email,
            key_server_id=key_server_id,
            tariff_id=effective_tariff_id,
            new_expiry_time=int(quote.new_expiry_ms),
            total_gb=quote.total_gb,
            cost=float(net_cost),
            cashback_withheld_rub=cashback_withheld,
            selected_device_limit=quote.selected_device_limit,
            selected_traffic_limit=quote.selected_traffic_limit,
            selected_price_rub=quote.new_full_price_rub,
            renewal_duration_days=quote.duration_days,
            coupon_id=quote.coupon_id,
            expected_expiry_time=key_expiry_ms,
            expected_key_snapshot=quoted_key_snapshot,
        )
    except ServiceError as e:
        logger.warning(
            "[Site:Subs] Продление подписки {} не прошло: {}",
            client_id,
            e.message,
        )
        raise HTTPException(status_code=400, detail=e.message) from e
    logger.info(
        "[Site:Subs] Клиент {} продлил подписку {}: тариф {}, списано {} ₽, {}",
        billing_user_id,
        result.client_id,
        result.tariff_id,
        int(result.charged_rub),
        "смена тарифа" if quote.is_switch else "то же продление",
    )
    return AccountKeyRenewResponse(
        ok=True,
        message="Подписка продлена",
        new_expiry_time=getattr(result, "new_expiry_time", None),
        client_id=result.client_id,
        tariff_id=result.tariff_id,
        charged_rub=result.charged_rub,
        balance_rub=result.balance_rub,
        base_price_rub=pricing.base_price_rub,
        discount_rub=pricing.discount_rub,
        final_price_rub=net_cost,
        applied_coupon_code=pricing.applied_coupon_code,
        is_switch=quote.is_switch,
        keeps_period=quote.keeps_period,
        credit_to_balance_rub=quote.credit_rub,
        refund_to_balance_rub=quote.refund_to_balance_rub,
        cashback_withheld_rub=cashback_withheld,
        credit_days=quote.credit_days,
        credit_value_rub=quote.credit_value_rub,
        new_device_limit=quote.selected_device_limit,
        new_traffic_gb=quote.total_gb,
    )


@user_router.post("/{client_id}/renew/preview", response_model=AccountKeyRenewResponse)
async def preview_key_renewal(
    client_id: str,
    body: AccountKeyRenewRequest,
    request: Request,
    force_web: bool = Query(False),
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_token),
):
    return await user_key_renew(
        client_id, body, request, force_web=force_web, preview=True, session=session, identity=identity
    )
