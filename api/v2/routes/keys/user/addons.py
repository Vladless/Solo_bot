from dataclasses import dataclass
from datetime import UTC, datetime
from math import ceil
from typing import Annotated

from fastapi import Depends, HTTPException, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import get_session, validate_redirect_url, verify_identity_token, verify_session_identity
from api.shared.billing_actor import resolve_billing_user_id
from api.shared.http import resolve_default_web_payment_provider, resolve_public_base_url
from api.shared.operation_catalog import AccountOperation
from api.shared.subscription_operations import (
    IdempotencyKey,
    SubscriptionOperation,
    check_invoice_confirmation,
    check_invoice_input,
    check_provider_selection,
    submission_owner,
    verify_submission_identity,
    web_payment_providers,
)
from api.v2.schemas.cashback import CheckoutCashbackPreview
from api.v2.schemas.web_public import (
    AccountKeyAddonOptionResponse,
    AccountKeyAddonsPreviewRequest,
    AccountKeyAddonsPreviewResponse,
    AccountKeyApplyAddonsResponse,
    AddonsOperationStatus,
)
from core.bootstrap import MODES_CONFIG, PAYMENTS_CONFIG, TARIFFS_CONFIG
from core.client_origin import client_origin
from core.settings.tariffs_config import get_override_value
from database.access.resolution import UserId
from database.keys import lock_owned_key_for_operation, resolve_key_operation_owner, save_key_config_with_mode
from database.models import Identity, Key, WebOperation
from database.tariffs import get_tariff_by_id
from database.users import get_checkout_balance, get_locked_balance, update_balance
from database.web_operations import operation_digest
from handlers.tariffs.addons.utils import calc_remaining_ratio_seconds, is_not_downgrade
from logger import logger
from services.addons import addon_tariff_config, calc_pack_full_price_rub, get_pack_flags
from services.coupons import reserve_percent_coupon, resolve_percent_coupon_soft
from services.errors import ServiceError
from services.keys import normalize_expiry_ms
from services.operations import renew_key_in_cluster
from services.payments import record_paid_purchase
from services.payments.addons_receipt import addons_receipt
from services.payments.checkout_intent import checkout_key_snapshot
from services.payments.payment_links import PaymentLinkRequest, create_payment_link, store_provider_checkout
from services.payments.providers import get_web_link_provider_ids
from services.tariffs import calculate_config_price
from services.tariffs.tariff_display import resolve_effective_limit, resolve_key_traffic_limit_gb

from .._common import _key_actions_config, user_router


async def _receipt(session: AsyncSession, record: WebOperation, payment_id: str) -> dict | None:
    return await addons_receipt(session, record.user_id, record.target, payment_id, operation_id=record.operation_id)


def _matches_limits(invoice: AccountKeyApplyAddonsResponse, receipt: dict) -> bool:
    return (
        receipt["client_id"] == invoice.client_id
        and receipt.get("new_device_limit") == invoice.new_device_limit
        and receipt.get("new_traffic_gb") == invoice.new_traffic_gb
    )


_addons = SubscriptionOperation(
    kind=AccountOperation.ADDONS,
    code="addons",
    bucket="key_addons",
    result_type=AccountKeyApplyAddonsResponse,
    receipt=_receipt,
    receipt_matches=_matches_limits,
    messages={
        "processing": "Применяем доп. опции",
        "payment_required": "Ожидаем оплату",
        "paid": "Оплата получена, проверяем лимиты",
        "succeeded": "Доп. опции применены",
        "failed": "Докупка не выполнена",
        "cancelled": "Оплата отменена",
        "review": "Изменение лимитов не подтверждено. Не повторяйте оплату, обратитесь в поддержку.",
    },
)


@dataclass(frozen=True)
class _AddonsQuote:
    key: Key
    tariff: dict
    preview: AccountKeyAddonsPreviewResponse
    original_price: int
    coupon_id: int | None
    include_device: bool
    include_traffic: bool


def _target_limit(current: int | None, selected: int | None, pack_mode: str) -> int:
    if selected is None:
        return int(current or 0)
    if not pack_mode or selected == 0:
        return selected
    return int(current or 0) + selected


def _changed_quote() -> HTTPException:
    return HTTPException(
        409, detail={"code": "quote_changed", "message": "Условия докупки изменились. Повторите расчёт."}
    )


async def _quote_addons(
    session: AsyncSession,
    billing_user_id: int,
    client_id: str,
    body: AccountKeyAddonsPreviewRequest,
    *,
    preview: bool,
) -> _AddonsQuote:
    """Рассчитывает стоимость и оба итоговых лимита для просмотра и подтверждения."""
    db_key = (
        await session.execute(select(Key).where(Key.user_id == billing_user_id, Key.client_id == client_id).limit(1))
    ).scalar_one_or_none()
    if db_key is None:
        raise HTTPException(status_code=404, detail="Подписка не найдена")
    tariff_id = db_key.tariff_id
    if not tariff_id:
        raise HTTPException(status_code=400, detail="Для подписки не назначен тариф")
    tariff = await get_tariff_by_id(session, int(tariff_id))
    if not tariff:
        raise HTTPException(status_code=404, detail="Тариф не найден")
    if not tariff.get("configurable"):
        raise HTTPException(status_code=400, detail="Тариф не поддерживает доп. опции")

    snapshot = checkout_key_snapshot(db_key)
    current_device = resolve_effective_limit(db_key.current_device_limit, db_key.selected_device_limit)
    if current_device is None:
        current_device = tariff.get("device_limit")
    current_traffic = resolve_key_traffic_limit_gb(snapshot, tariff)
    flags = get_pack_flags()
    pack_mode = flags[2]
    config = addon_tariff_config(
        tariff,
        pack_mode=bool(pack_mode),
        current_devices=current_device,
        current_traffic=current_traffic,
        pack_flags=flags,
    )
    device_options = config["device_options"] if current_device != 0 else []
    traffic_options = config["traffic_options_gb"] if current_traffic != 0 else []
    use_device = bool(device_options) and body.include_device is not False and body.selected_device_limit is not None
    use_traffic = bool(traffic_options) and body.include_traffic is not False and body.selected_traffic_gb is not None
    if pack_mode:
        if get_override_value(tariff.get("device_overrides"), 0) is None:
            device_options = [value for value in device_options if value != 0]
        if get_override_value(tariff.get("traffic_overrides"), 0) is None:
            traffic_options = [value for value in traffic_options if value != 0]
    if not device_options and not traffic_options:
        raise HTTPException(status_code=400, detail="Доп. опции для этой подписки недоступны")
    device = body.selected_device_limit if use_device else None
    traffic = body.selected_traffic_gb if use_traffic else None
    if use_device and device not in device_options:
        raise HTTPException(status_code=400, detail="Выбранный пакет устройств недоступен")
    if use_traffic and traffic not in traffic_options:
        raise HTTPException(status_code=400, detail="Выбранный пакет трафика недоступен")
    new_device = _target_limit(current_device, device, pack_mode)
    new_traffic = _target_limit(current_traffic, traffic, pack_mode)
    if not pack_mode and (
        (use_device and not is_not_downgrade(current_device, device))
        or (use_traffic and not is_not_downgrade(current_traffic, traffic))
    ):
        raise HTTPException(status_code=400, detail="Снижение параметров через сайт пока не поддерживается")
    original_price = calculate_config_price(
        tariff=tariff, selected_device_limit=current_device, selected_traffic_gb=current_traffic
    )
    if pack_mode:
        full_price = calc_pack_full_price_rub(
            tariff=tariff,
            has_device_option=use_device,
            has_traffic_option=use_traffic,
            selected_devices=device,
            selected_traffic_gb=traffic,
        )
        total_price = original_price + full_price
        extra_price = full_price
        if MODES_CONFIG.get("KEY_ADDONS_RECALC_PRICE", TARIFFS_CONFIG.get("KEY_ADDONS_RECALC_PRICE", False)):
            remaining, duration = calc_remaining_ratio_seconds(db_key.expiry_time, tariff)
            extra_price = (full_price * remaining + duration - 1) // duration
    else:
        total_price = calculate_config_price(
            tariff=tariff,
            selected_device_limit=device if use_device else current_device,
            selected_traffic_gb=traffic if use_traffic else current_traffic,
        )
        extra_price = max(0, total_price - original_price)
    final_price, discount, coupon_id, coupon_code = await resolve_percent_coupon_soft(
        session=session,
        billing_user_id=billing_user_id,
        base_price_rub=extra_price,
        coupon_code=body.coupon_code,
        cleanup_invalid_hold=not preview,
    )
    balance = await get_checkout_balance(session, UserId(billing_user_id))
    if balance is None:
        raise HTTPException(404, detail="Пользователь не найден")
    required = max(0, ceil(final_price - balance))
    token = operation_digest({
        "user": billing_user_id,
        "key": snapshot,
        "mode": pack_mode,
        "group": tariff.get("subgroup_title"),
        "device": device,
        "traffic": traffic,
        "new_device": new_device,
        "new_traffic": new_traffic,
        "original": original_price,
        "total": total_price,
        "extra": extra_price,
        "final": final_price,
        "discount": discount,
        "coupon": coupon_id,
        "code": coupon_code,
        "required": required,
    })
    if body.quote_token and body.quote_token != token:
        raise _changed_quote()
    providers = (
        await web_payment_providers(
            PAYMENTS_CONFIG, get_web_link_provider_ids(), flow="key_addons", amount_rub=required
        )
        if preview and required
        else []
    )
    if not pack_mode:
        if not use_device and device_options and body.include_device is not False:
            device = current_device
        if not use_traffic and traffic_options and body.include_traffic is not False:
            traffic = current_traffic
    result = AccountKeyAddonsPreviewResponse(
        cashback=CheckoutCashbackPreview.for_checkout("key_addons", final_price, required),
        client_id=client_id,
        tariff_id=tariff_id,
        addons_mode=pack_mode,
        current_device_limit=current_device,
        current_traffic_gb=current_traffic,
        has_device_option=bool(device_options),
        has_traffic_option=bool(traffic_options),
        selected_device_limit=device,
        selected_traffic_gb=traffic,
        new_device_limit=new_device,
        new_traffic_gb=new_traffic,
        payment_required=required > 0,
        required_amount_rub=required,
        payment_providers=[provider for provider in providers if provider != "PAYHOT_AUTOPAY"],
        quote_token=token,
        device_options=[
            AccountKeyAddonOptionResponse(
                value=int(val),
                label=(
                    "Безлимит устройств"
                    if int(val) <= 0
                    else (f"+{int(val)} устройств" if pack_mode else f"{int(val)} устройств")
                ),
            )
            for val in device_options
        ],
        traffic_options=[
            AccountKeyAddonOptionResponse(
                value=int(val),
                label=("Безлимит трафика" if int(val) <= 0 else (f"+{int(val)} ГБ" if pack_mode else f"{int(val)} ГБ")),
            )
            for val in traffic_options
        ],
        total_price_rub=total_price,
        extra_price_rub=extra_price,
        discount_rub=discount,
        final_price_rub=final_price,
        applied_coupon_code=coupon_code,
        balance_rub=balance,
    )
    return _AddonsQuote(db_key, tariff, result, original_price, coupon_id, use_device, use_traffic)


@user_router.get(
    "/{client_id}/addons/preview",
    response_model=AccountKeyAddonsPreviewResponse,
    operation_id="user_key_addons_preview_alias",
)
@user_router.get("/{client_id}/addons-preview", response_model=AccountKeyAddonsPreviewResponse)
async def user_key_addons_preview(
    client_id: str,
    request: Request,
    selected_device_limit: int | None = None,
    selected_traffic_gb: int | None = None,
    include_device: bool | None = None,
    include_traffic: bool | None = None,
    coupon_code: str | None = None,
    force_web: bool = False,
    session: Annotated[AsyncSession, Depends(get_session)] = None,
    identity: Annotated[Identity, Depends(verify_identity_token)] = None,
    response: Response = None,
):
    """Показывает доступные варианты и даёт расчёт для подтверждения."""
    if response is not None:
        response.headers["Cache-Control"] = "private, no-store"
    if not force_web and not _key_actions_config().addons_enabled:
        raise HTTPException(status_code=403, detail="Доп. опции отключены в настройках")
    owner = await resolve_billing_user_id(request, identity, session)
    body = AccountKeyAddonsPreviewRequest(
        selected_device_limit=selected_device_limit,
        selected_traffic_gb=selected_traffic_gb,
        include_device=include_device,
        include_traffic=include_traffic,
        coupon_code=coupon_code,
    )
    return (await _quote_addons(session, owner, client_id, body, preview=True)).preview


@user_router.post(
    "/{client_id}/apply-addons", response_model=AccountKeyApplyAddonsResponse, name="user_key_apply_addons"
)
async def submit_key_addons(
    client_id: str,
    body: AccountKeyAddonsPreviewRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_submission_identity)],
    force_web: bool = Query(False),
    idempotency_key: IdempotencyKey = None,
):
    """Подтверждает докупку с защитой от повторов или обрабатывает прежний запрос."""
    if not idempotency_key:
        return await user_key_apply_addons(client_id, body, request, force_web, session, identity)
    owner = await submission_owner(request, identity, session)
    digest = operation_digest({"key": client_id, "force_web": force_web, "data": body.payment_payload()})
    return await _addons.run(
        session,
        request,
        identity.id,
        owner,
        idempotency_key,
        client_id,
        digest,
        lambda: user_key_apply_addons(
            client_id, body, request, force_web, session, identity, reserved_owner=owner, operation_id=idempotency_key
        ),
    )


@user_router.get("/{client_id}/addons/operations/{operation_id}", response_model=AddonsOperationStatus)
async def get_addons_operation(
    client_id: str,
    operation_id: str,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
):
    """Возвращает владельцу состояние докупки на указанной подписке."""
    response.headers["Cache-Control"] = "private, no-store"
    _, fields = await _addons.read(session, identity, operation_id, target=client_id)
    return AddonsOperationStatus(client_id=client_id, **fields)


async def user_key_apply_addons(
    client_id: str,
    body: AccountKeyAddonsPreviewRequest,
    request: Request,
    force_web: bool = False,
    session: AsyncSession = None,
    identity: Identity = None,
    *,
    reserved_owner: int | None = None,
    operation_id: str | None = None,
):
    """Фиксирует условия счёта либо применяет изменение за счёт баланса."""
    if not force_web and not _key_actions_config().addons_enabled:
        raise HTTPException(status_code=403, detail="Доп. опции отключены в настройках")
    billing_user_id = (
        reserved_owner if reserved_owner is not None else await resolve_billing_user_id(request, identity, session)
    )
    quote = await _quote_addons(session, billing_user_id, client_id, body, preview=False)
    db_key = quote.key
    preview = quote.preview
    coupon_id = quote.coupon_id
    tariff_id = preview.tariff_id
    final_extra_price_rub = preview.final_price_rub
    required_amount = preview.required_amount_rub
    result = AccountKeyApplyAddonsResponse(
        client_id=client_id,
        tariff_id=tariff_id,
        total_price_rub=preview.total_price_rub,
        extra_price_rub=preview.extra_price_rub,
        discount_rub=preview.discount_rub,
        final_price_rub=final_extra_price_rub,
        applied_coupon_code=preview.applied_coupon_code,
        balance_rub=preview.balance_rub,
        quote_token=preview.quote_token,
        new_device_limit=preview.new_device_limit,
        new_traffic_gb=preview.new_traffic_gb,
    )
    check_provider_selection(body, required_amount)
    if preview.extra_price_rub <= 0:
        if operation_id:
            raise HTTPException(status_code=400, detail="Выберите доступные доп. опции")
        result.message = "Доплата не требуется"
        result.new_device_limit = preview.current_device_limit
        result.new_traffic_gb = preview.current_traffic_gb
        return result
    expiry_time = int(db_key.expiry_time or 0)
    if operation_id and (
        db_key.is_frozen or normalize_expiry_ms(expiry_time) <= int(datetime.now(UTC).timestamp() * 1000)
    ):
        raise HTTPException(409, detail="Подписка недоступна. Обновите страницу.")
    email = str(db_key.email or "")
    server_id = str(db_key.server_id or "")
    if not email or not server_id:
        raise HTTPException(status_code=400, detail="Некорректные данные подписки")
    if required_amount > 0:
        provider_id = (
            str(body.provider_id or resolve_default_web_payment_provider(required_amount) or "").strip().upper()
        )
        if not provider_id:
            raise HTTPException(status_code=503, detail="Нет доступных провайдеров оплаты")
        base_url = resolve_public_base_url(request)
        success_url = validate_redirect_url(str(body.success_url or ""), f"{base_url}/payment-success")
        failure_url = validate_redirect_url(str(body.failure_url or ""), f"{base_url}/payment-failure")
        checkout_data = {
            "tariff_id": tariff_id,
            "email": email,
            "required_amount": required_amount,
            "selected_device_limit": preview.selected_device_limit if quote.include_device else None,
            "selected_traffic_gb": preview.selected_traffic_gb if quote.include_traffic else None,
            "current_device_limit": preview.current_device_limit,
            "current_traffic_gb": preview.current_traffic_gb,
            "include_traffic": quote.include_traffic,
            "original_price": quote.original_price,
            "base_price_rub": preview.extra_price_rub,
            "discount_rub": preview.discount_rub,
            "applied_coupon_code": preview.applied_coupon_code,
            "coupon_id": coupon_id,
        }
        snapshot = checkout_key_snapshot(db_key)
        if operation_id:
            checkout_data.update(
                addons_operation_id=operation_id,
                client_id=client_id,
                include_device=quote.include_device,
                addons_mode=preview.addons_mode,
                final_price_rub=final_extra_price_rub,
                total_price_rub=preview.total_price_rub,
                new_device_limit=preview.new_device_limit,
                new_traffic_gb=preview.new_traffic_gb,
            )
        elif not preview.addons_mode and not quote.include_device:
            checkout_data["selected_device_limit"] = preview.current_device_limit
        state = "waiting_for_addons_payment"
        payment_request = PaymentLinkRequest(
            legacy_user_ref=billing_user_id,
            amount=required_amount,
            currency="RUB",
            provider_id=provider_id,
            provider_input=body.provider_input,
            success_url=success_url,
            failure_url=failure_url,
            accepted_gross_amount=body.accepted_gross_amount,
            metadata={
                "payment_flow": "key_addons",
                "payhot_customer_phone": body.payhot_customer_phone,
                "payhot_method": body.payhot_method,
                "autopay_consent": body.autopay_consent,
                "autopay_accepted_amount": body.autopay_accepted_amount,
                "autopay_accepted_gross_amount": body.autopay_accepted_gross_amount,
                "autopay_accepted_period_days": body.autopay_accepted_period_days,
                **checkout_data,
                **({"addons_key_snapshot": snapshot} if operation_id else {}),
            },
            expected_checkout={"state": state, "data": checkout_data} if operation_id else None,
            expected_key_snapshot=snapshot if operation_id else None,
        )
        await check_invoice_input(payment_request)
        await store_provider_checkout(session, billing_user_id, state, checkout_data, provider_id=provider_id)
        payment_result = await create_payment_link(session, payment_request)
        if operation_id:
            check_invoice_confirmation(payment_result)
        if not payment_result.success or not payment_result.payment_url or not payment_result.payment_id:
            raise HTTPException(status_code=400, detail=payment_result.error or "Не удалось создать ссылку оплаты")
        result.message = "Требуется оплата для применения доп. опций"
        result.payment_required = True
        result.required_amount_rub = required_amount
        result.payment_id = payment_result.payment_id
        result.payment_url = payment_result.payment_url
        return result
    expected_snapshot = checkout_key_snapshot(db_key)
    db_key = await lock_owned_key_for_operation(session, billing_user_id, client_id, email)
    if db_key is None or db_key.is_frozen:
        raise HTTPException(status_code=409, detail="Подписка недоступна. Обновите страницу.")
    if checkout_key_snapshot(db_key) != expected_snapshot:
        raise _changed_quote()
    fresh_balance = await get_locked_balance(session, UserId(billing_user_id))
    if fresh_balance is None or fresh_balance < final_extra_price_rub:
        raise HTTPException(status_code=402, detail="Недостаточно средств на балансе")
    if coupon_id is not None:
        try:
            await reserve_percent_coupon(session, int(coupon_id), UserId(billing_user_id))
        except ServiceError:
            raise _changed_quote() from None

    async def debit() -> None:
        if final_extra_price_rub > 0:
            debited = await update_balance(session, UserId(billing_user_id), -final_extra_price_rub)
            if debited is None:
                raise HTTPException(status_code=402, detail="Недостаточно средств на балансе")

    if operation_id:
        await debit()
    subgroup = quote.tariff.get("subgroup_title")
    applied = await renew_key_in_cluster(
        cluster_id=server_id,
        email=email,
        client_id=client_id,
        new_expiry_time=expiry_time,
        total_gb=preview.new_traffic_gb,
        session=session,
        hwid_device_limit=preview.new_device_limit,
        reset_traffic=False,
        addons_only=True,
        target_subgroup=subgroup,
        old_subgroup=subgroup,
        plan=tariff_id,
    )
    if not applied:
        raise HTTPException(status_code=503, detail="Не удалось применить доп. опции. Повторите попытку.")
    billing_user_id = await resolve_key_operation_owner(session, billing_user_id, client_id, email)
    if billing_user_id is None:
        raise HTTPException(status_code=409, detail="Владелец подписки изменился. Обновите страницу.")
    if not operation_id:
        await debit()
    await save_key_config_with_mode(
        session=session,
        email=email,
        selected_devices=preview.new_device_limit if quote.include_device else None,
        selected_traffic_gb=preview.new_traffic_gb if quote.include_traffic else None,
        total_price=preview.total_price_rub,
        has_device_choice=quote.include_device,
        has_traffic_choice=quote.include_traffic,
        config_mode="pack" if preview.addons_mode else "addon",
        user_id=billing_user_id,
        preserve_devices=not quote.include_device,
    )
    if int(final_extra_price_rub) > 0:
        await record_paid_purchase(session, billing_user_id, int(final_extra_price_rub), "key_addons", client_id)
        try:
            from database.subscription_events import record_subscription_event

            await record_subscription_event(
                session,
                event_type="addons",
                user_id=billing_user_id,
                client_id=str(getattr(db_key, "client_id", "") or ""),
                tariff_id=int(tariff_id),
                server_id=str(getattr(db_key, "server_id", "") or "") or None,
                price_rub=float(final_extra_price_rub),
                expiry_time=int(getattr(db_key, "expiry_time", 0) or 0) or None,
                source=client_origin(),
            )
        except Exception as error:
            logger.warning("[Site:Subs] Событие докупки не записано: {}", error)
    result.message = "Доп. опции применены"
    result.charged_rub = final_extra_price_rub
    result.balance_rub = await get_checkout_balance(session, UserId(billing_user_id))
    return result
