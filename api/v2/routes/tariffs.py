import time

from datetime import datetime, timedelta
from math import ceil
from types import SimpleNamespace
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pytz import timezone as tz_moscow
from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import (
    get_session,
    validate_redirect_url,
    verify_identity_admin,
    verify_identity_token,
    verify_session_identity,
)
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
from api.v2.base_crud import generate_crud_router
from api.v2.routes.purchase_operations import purchase_operation
from api.v2.routes.trial_operations import trial_operation, trial_provider, trial_quote
from api.v2.schemas import TariffBase, TariffResponse, TariffUpdate
from api.v2.schemas.cashback import CheckoutCashbackPreview
from api.v2.schemas.tariffs import TariffGroup, TariffPublic
from api.v2.schemas.web_public import (
    CheckoutPaymentRequest,
    PurchaseOperationStatus,
    TariffConfigPriceResponse,
    TariffPurchaseRequest,
    TariffPurchaseResponse,
    TrialActivationResponse,
    TrialOperationStatus,
)
from core.bootstrap import MODES_CONFIG, NOTIFICATIONS_CONFIG, PAYMENTS_CONFIG
from core.redis_cache import cache_get, cache_key, cache_set
from database import identities as idb
from database.access.resolution import UserId
from database.models import Identity, Key, Server, Tariff, TariffSubgroupSetting
from database.tariffs import get_tariff_by_id
from database.users import get_checkout_balance
from database.web_operations import operation_digest
from logger import logger
from services.addons import get_pack_flags
from services.clusters import select_cluster
from services.coupons import resolve_percent_coupon_soft
from services.errors import InsufficientFundsError, ServiceError
from services.keys import create_vpn_key_headless
from services.payments.checkout_intent import autopay_terms_for_tariff
from services.payments.payment_links import PaymentLinkRequest, create_payment_link, store_provider_checkout
from services.payments.providers import get_web_link_provider_ids
from services.tariffs import (
    ConfigOptionRejected,
    calculate_config_price,
    ensure_allowed_config,
    filter_config_options,
)
from services.tariffs.cooldown import format_cooldown_left, get_tariff_cooldown_remaining
from services.tariffs.purchase import resolve_purchase_tariffs
from services.tariffs.trial import select_trial_tariff
from services.tariffs.visibility import is_tariff_visible_for
from settings.config import NOTIFY_EXTRA_DAYS, TRIAL_TIME_DISABLE
from settings.texts import TARIFF_COOLDOWN_MESSAGE


def _full_config_options(raw: object) -> list[int] | None:
    """Все настроенные варианты для докупки в вебе."""
    if not isinstance(raw, list):
        return None
    out: list[int] = []
    for value in raw:
        try:
            out.append(int(value))
        except (TypeError, ValueError):
            continue
    out = sorted(set(out), key=lambda val: (int(val == 0), val))
    return out or None


def _tariff_to_public(t: Tariff | dict) -> TariffPublic:
    filtered_devices, filtered_traffic = filter_config_options(t)
    if isinstance(t, dict):
        t = SimpleNamespace(**t)
    dev_opts = getattr(t, "device_options", None)
    tr_opts = getattr(t, "traffic_options_gb", None)
    device_options = filtered_devices if isinstance(dev_opts, list) and filtered_devices else None
    traffic_options_gb = filtered_traffic if isinstance(tr_opts, list) and filtered_traffic else None
    addon_device_options = _full_config_options(dev_opts)
    addon_traffic_options = _full_config_options(tr_opts)
    packs = getattr(t, "traffic_addon_options_gb", None)
    active_packs = None
    if packs is not None:
        _, traffic_enabled, mode = get_pack_flags()
        if mode:
            active_packs = (_full_config_options(packs) or []) if traffic_enabled and t.configurable else []
            addon_traffic_options = active_packs
    return TariffPublic(
        id=t.id,
        name=t.name or "",
        group_code=t.group_code or "",
        duration_days=t.duration_days or 0,
        price_rub=t.price_rub or 0,
        traffic_limit=t.traffic_limit,
        monthly_traffic_reset=bool(getattr(t, "monthly_traffic_reset", False)),
        device_limit=t.device_limit,
        subgroup_title=t.subgroup_title,
        sort_order=t.sort_order,
        vless=bool(getattr(t, "vless", False)),
        configurable=bool(getattr(t, "configurable", False)),
        device_options=device_options,
        traffic_options_gb=traffic_options_gb,
        addon_device_options=addon_device_options,
        addon_traffic_options=addon_traffic_options,
        traffic_addon_options_gb=active_packs,
        cooldown_days=int(getattr(t, "cooldown_days", 0) or 0),
    )


async def _public_tariffs(session: AsyncSession, rows) -> list[TariffPublic]:
    """Дополняет доступные тарифы описаниями подгрупп одним запросом."""
    tariffs = [_tariff_to_public(row) for row in rows]
    pairs = {(item.group_code, item.subgroup_title) for item in tariffs if item.subgroup_title}
    if not pairs:
        return tariffs
    subgroup = TariffSubgroupSetting
    result = await session.execute(
        select(subgroup.group_code, subgroup.subgroup_title, subgroup.description).where(
            tuple_(subgroup.group_code, subgroup.subgroup_title).in_(pairs)
        )
    )
    descriptions = {(group, title): (description or "").strip() or None for group, title, description in result}
    for item in tariffs:
        item.subgroup_description = descriptions.get((item.group_code, item.subgroup_title))
    return tariffs


public_router = APIRouter()


def _public_tariffs_cache_key(
    group_code: str | None,
    tariff_ids: str | None,
    filter_vless: str | None,
    site_trial_disabled: bool,
) -> str:
    normalized_group = (group_code or "").strip().lower()
    normalized_ids = ",".join(part.strip() for part in (tariff_ids or "").split(",") if part.strip())
    normalized_vless = (filter_vless or "").strip().lower()
    return cache_key(
        "tariffs_public",
        normalized_group or "-",
        normalized_ids or "-",
        normalized_vless or "-",
        "notrial" if site_trial_disabled else "-",
        get_pack_flags()[2] or "config",
    )


@public_router.get("/groups", response_model=list[TariffGroup])
async def get_tariff_groups(session: AsyncSession = Depends(get_session)):
    """Публичный список групп тарифов — уникальные значения колонки group_code."""
    q = (
        select(Tariff.group_code)
        .where(Tariff.is_active.is_(True), Tariff.group_code.isnot(None), Tariff.group_code != "")
        .distinct()
        .order_by(Tariff.group_code)
    )
    result = await session.execute(q)
    values = result.scalars().all()
    return [TariffGroup(group_code=v or "") for v in values]


@public_router.get("/public", response_model=list[TariffPublic])
async def get_tariffs_public(
    group_code: str | None = Query(None, description="Фильтр по группе тарифов"),
    tariff_ids: str | None = Query(None, description="ID тарифов через запятую (приоритет над группой)"),
    filter_vless: str | None = Query(
        None,
        description="vless: только для роутера (vless=True), app: только для приложения (vless=False), иначе все",
    ),
    session: AsyncSession = Depends(get_session),
):
    """Публичный список активных тарифов (без авторизации)."""
    site_trial_disabled = bool(MODES_CONFIG.get("TRIAL_TIME_DISABLED", TRIAL_TIME_DISABLE)) or bool(
        MODES_CONFIG.get("WEB_TRIAL_DISABLED", False)
    )
    cache_token = _public_tariffs_cache_key(group_code, tariff_ids, filter_vless, site_trial_disabled)
    cached = await cache_get(cache_token)
    if isinstance(cached, list):
        return cached

    q = (
        select(Tariff)
        .where(Tariff.is_active.is_(True))
        .order_by(Tariff.sort_order.asc().nulls_last(), Tariff.price_rub.asc())
    )
    if tariff_ids:
        try:
            ids = [int(x.strip()) for x in tariff_ids.split(",") if x.strip()]
            if not ids:
                return []
            q = q.where(Tariff.id.in_(ids))
        except ValueError:
            raise HTTPException(status_code=422, detail="Некорректный параметр tariff_ids") from None
    elif group_code:
        q = q.where(Tariff.group_code == group_code)
    else:
        allowed_groups_subq = (
            select(Server.tariff_group).where(Server.enabled.is_(True), Server.tariff_group.isnot(None)).distinct()
        )
        q = q.where(Tariff.group_code.in_(allowed_groups_subq))
    if filter_vless == "router":
        q = q.where(Tariff.vless.is_(True))
    elif filter_vless == "app":
        q = q.where(Tariff.vless.is_(False))
    if site_trial_disabled:
        q = q.where((Tariff.group_code.is_(None)) | (Tariff.group_code != "trial"))
    result = await session.execute(q)
    rows = result.scalars().all()
    payload = [item.model_dump() for item in await _public_tariffs(session, rows)]
    await cache_set(cache_token, payload, 30)
    return payload


@public_router.get("/config-price", response_model=TariffConfigPriceResponse)
async def get_tariff_config_price(
    tariff_id: int = Query(..., ge=1),
    selected_device_limit: int | None = Query(None),
    selected_traffic_gb: int | None = Query(None),
    session: AsyncSession = Depends(get_session),
):
    tariff = await get_tariff_by_id(session, tariff_id)
    if not tariff or not tariff.get("is_active", True):
        raise HTTPException(status_code=404, detail="Тариф не найден")
    try:
        device_limit, traffic_gb = ensure_allowed_config(tariff, selected_device_limit, selected_traffic_gb)
    except ConfigOptionRejected as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    price = int(calculate_config_price(tariff, device_limit, traffic_gb))
    return TariffConfigPriceResponse(price_rub=price)


user_tariff_router = APIRouter()


@user_tariff_router.get("/purchase-options", response_model=list[TariffPublic])
async def get_purchase_options(
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_identity_token)],
):
    """Возвращает персональные тарифы стандартного экрана покупки."""
    response.headers["Cache-Control"] = "private, no-store"
    user_ref = await idb.ensure_billing_user_for_identity(session, identity)
    try:
        selection = await resolve_purchase_tariffs(session, user_ref)
    except ServiceError:
        return []
    return await _public_tariffs(session, selection.tariffs)


@user_tariff_router.post("/purchase", response_model=TariffPurchaseResponse, name="purchase_tariff_with_balance")
async def submit_tariff_purchase(
    body: TariffPurchaseRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_submission_identity)],
    preview: bool = Query(False),
    idempotency_key: IdempotencyKey = None,
):
    """Подтверждает покупку один раз или принимает прежний запрос."""
    if preview or not idempotency_key:
        return await purchase_tariff_with_balance(body, request, preview, session, identity)
    owner = await submission_owner(request, identity, session)
    return await purchase_operation.run(
        session,
        request,
        identity.id,
        owner,
        idempotency_key,
        str(body.tariff_id),
        operation_digest(body.payment_payload()),
        lambda: purchase_tariff_with_balance(
            body,
            request,
            False,
            session,
            identity,
            reserved_owner=owner,
            operation_id=idempotency_key,
        ),
    )


@user_tariff_router.get("/purchase/operations/{operation_id}", response_model=PurchaseOperationStatus)
async def get_purchase_operation(
    operation_id: str,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
):
    """Возвращает владельцу состояние покупки и выданную подписку."""
    response.headers["Cache-Control"] = "private, no-store"
    target, fields = await purchase_operation.read(session, identity, operation_id)
    return PurchaseOperationStatus(tariff_id=int(target), **fields)


def _changed_purchase_quote() -> HTTPException:
    return HTTPException(
        409,
        detail={
            "code": "quote_changed",
            "message": "Условия покупки изменились. Проверьте новый расчёт перед подтверждением.",
        },
    )


async def purchase_tariff_with_balance(
    body: TariffPurchaseRequest,
    request: Request,
    preview: bool = Query(False),
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_token),
    *,
    reserved_owner: int | None = None,
    operation_id: str | None = None,
):
    tg_id = reserved_owner
    if tg_id is None:
        tg_id = (
            await resolve_billing_user_id(request, identity, session)
            if preview
            else await idb.ensure_billing_user_for_identity(session, identity)
        )
    tariff = await get_tariff_by_id(session, body.tariff_id)
    if not tariff or not tariff.get("is_active", True):
        raise HTTPException(status_code=404, detail="Тариф не найден")
    tariff_group_code = (tariff.get("group_code") or "").strip()
    if not tariff_group_code:
        raise HTTPException(status_code=404, detail="Тариф не найден")
    if tariff_group_code.lower() == "trial":
        raise HTTPException(status_code=403, detail="Пробный тариф доступен только через активацию пробного периода")
    try:
        await select_cluster(session, tariff_id=body.tariff_id)
    except ServiceError:
        raise HTTPException(status_code=404, detail="Тариф недоступен") from None
    if not await is_tariff_visible_for(session, tg_id, tariff):
        raise HTTPException(status_code=404, detail="Тариф недоступен")
    if not preview:
        cooldown_left = await get_tariff_cooldown_remaining(
            session, tg_id, int(body.tariff_id), int(tariff.get("cooldown_days") or 0)
        )
        if cooldown_left > 0:
            raise HTTPException(
                status_code=429,
                detail=TARIFF_COOLDOWN_MESSAGE.format(
                    days=int(tariff.get("cooldown_days") or 0),
                    left=format_cooldown_left(cooldown_left),
                ),
            )
    try:
        ensure_allowed_config(tariff, body.selected_device_limit, body.selected_traffic_gb)
    except ConfigOptionRejected as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    price = int(calculate_config_price(tariff, body.selected_device_limit, body.selected_traffic_gb))
    if price <= 0:
        raise HTTPException(status_code=400, detail="Некорректная цена тарифа")
    final_price, discount_rub, coupon_id, applied_coupon_code = await resolve_percent_coupon_soft(
        session=session,
        billing_user_id=tg_id,
        base_price_rub=int(price),
        tariff_id=int(body.tariff_id),
        coupon_code=body.coupon_code,
        cleanup_invalid_hold=not preview,
    )
    balance = await get_checkout_balance(session, tg_id, lock=bool(operation_id))
    if balance is None:
        raise HTTPException(404, detail="Пользователь не найден")
    duration = int(tariff.get("duration_days") or 0)
    if duration <= 0:
        raise HTTPException(status_code=400, detail="Некорректная длительность тарифа")
    required_amount = int(max(0, ceil(float(final_price) - balance)))
    checkout_data = {
        "tariff_id": body.tariff_id,
        "required_amount": required_amount,
        "selected_price_rub": int(final_price),
        "selected_device_limit": body.selected_device_limit,
        "selected_traffic_limit_gb": body.selected_traffic_gb,
        "selected_duration_days": duration,
        "base_price_rub": price,
        "discount_rub": int(discount_rub),
        "applied_coupon_code": applied_coupon_code,
        "coupon_id": int(coupon_id) if coupon_id is not None else None,
    }
    quote_token = operation_digest({
        "owner": int(tg_id),
        "purchase": checkout_data,
        "tariff": {
            field: tariff.get(field)
            for field in ("group_code", "subgroup_title", "device_limit", "traffic_limit", "monthly_traffic_reset")
        },
    })
    if not preview and body.quote_token is not None and body.quote_token != quote_token:
        raise _changed_purchase_quote()
    if preview:
        providers = (
            await web_payment_providers(
                PAYMENTS_CONFIG, get_web_link_provider_ids(), flow="tariff_purchase", amount_rub=required_amount
            )
            if required_amount
            else []
        )
        autopay_terms = autopay_terms_for_tariff(tariff, body.selected_device_limit, body.selected_traffic_gb)
        kassai_autopay_terms = autopay_terms_for_tariff(
            tariff, body.selected_device_limit, body.selected_traffic_gb, provider_id="KASSAI_AUTOPAY"
        )
        overpay_autopay_terms = autopay_terms_for_tariff(
            tariff, body.selected_device_limit, body.selected_traffic_gb, provider_id="OVERPAY_AUTOPAY"
        )
        payhot_autopay_terms = autopay_terms_for_tariff(
            tariff, body.selected_device_limit, body.selected_traffic_gb, provider_id="PAYHOT_AUTOPAY"
        )
        return TariffPurchaseResponse(
            cashback=CheckoutCashbackPreview.for_checkout("tariff_purchase", final_price, required_amount),
            tariff_id=body.tariff_id,
            quote_token=quote_token,
            payment_providers=providers,
            balance_rub=balance,
            ok=True,
            message="Расчет обновлен",
            key_email=None,
            charged_rub=0,
            base_price_rub=int(price),
            autopay_price_rub=autopay_terms["amount"] if autopay_terms else None,
            autopay_period_days=autopay_terms["period_days"] if autopay_terms else None,
            kassai_autopay_price_rub=kassai_autopay_terms["amount"] if kassai_autopay_terms else None,
            kassai_autopay_period_days=kassai_autopay_terms["period_days"] if kassai_autopay_terms else None,
            overpay_autopay_price_rub=overpay_autopay_terms["amount"] if overpay_autopay_terms else None,
            overpay_autopay_period_days=overpay_autopay_terms["period_days"] if overpay_autopay_terms else None,
            payhot_autopay_price_rub=payhot_autopay_terms["amount"] if payhot_autopay_terms else None,
            payhot_autopay_period_days=payhot_autopay_terms["period_days"] if payhot_autopay_terms else None,
            discount_rub=int(discount_rub),
            final_price_rub=int(final_price),
            applied_coupon_code=applied_coupon_code,
            payment_required=required_amount > 0,
            required_amount_rub=int(required_amount),
            payment_id=None,
            payment_url=None,
        )
    check_provider_selection(body, required_amount)
    if required_amount > 0:
        if operation_id:
            checkout_data["purchase_operation_id"] = operation_id
        provider_id = (
            str(body.provider_id or resolve_default_web_payment_provider(required_amount) or "").strip().upper()
        )
        if not provider_id:
            raise HTTPException(status_code=503, detail="Нет доступных провайдеров оплаты")
        base_url = resolve_public_base_url(request)
        success_url = validate_redirect_url(str(body.success_url or ""), f"{base_url}/payment-success")
        failure_url = validate_redirect_url(str(body.failure_url or ""), f"{base_url}/payment-failure")
        payment_request = PaymentLinkRequest(
            legacy_user_ref=tg_id,
            amount=required_amount,
            currency="RUB",
            provider_id=provider_id,
            provider_input=body.provider_input,
            success_url=success_url,
            failure_url=failure_url,
            accepted_gross_amount=body.accepted_gross_amount,
            expected_checkout={"state": "waiting_for_payment", "data": checkout_data},
            metadata={
                "payment_flow": "tariff_purchase",
                "payhot_customer_phone": body.payhot_customer_phone,
                "payhot_method": body.payhot_method,
                "autopay_consent": body.autopay_consent,
                "autopay_accepted_amount": body.autopay_accepted_amount,
                "autopay_accepted_gross_amount": body.autopay_accepted_gross_amount,
                "autopay_accepted_period_days": body.autopay_accepted_period_days,
                "tariff_id": int(body.tariff_id),
                "selected_device_limit": body.selected_device_limit,
                "selected_traffic_gb": body.selected_traffic_gb,
                "selected_duration_days": int(duration),
                "selected_price_rub": int(final_price),
                "base_price_rub": int(price),
                "discount_rub": int(discount_rub),
                "applied_coupon_code": applied_coupon_code,
                "coupon_id": int(coupon_id) if coupon_id is not None else None,
            },
        )
        await check_invoice_input(payment_request)
        await store_provider_checkout(
            session,
            tg_id,
            "waiting_for_payment",
            checkout_data,
            provider_id=provider_id,
        )
        payment_result = await create_payment_link(session, payment_request)
        if operation_id:
            check_invoice_confirmation(payment_result)
        if not payment_result.success or not payment_result.payment_url or not payment_result.payment_id:
            raise HTTPException(status_code=400, detail=payment_result.error or "Не удалось создать ссылку оплаты")
        return TariffPurchaseResponse(
            ok=True,
            message="Требуется оплата для оформления подписки",
            tariff_id=body.tariff_id,
            balance_rub=balance,
            quote_token=quote_token,
            key_email=None,
            charged_rub=0,
            base_price_rub=int(price),
            discount_rub=int(discount_rub),
            final_price_rub=int(final_price),
            applied_coupon_code=applied_coupon_code,
            payment_required=True,
            required_amount_rub=required_amount,
            payment_id=payment_result.payment_id,
            payment_url=payment_result.payment_url,
        )
    if coupon_id is not None:
        from services.coupons import reserve_percent_coupon

        if not operation_id:
            balance = await get_checkout_balance(session, tg_id, lock=True)
            if balance is None or balance < final_price:
                raise HTTPException(402, detail="Недостаточно средств на балансе")
        try:
            await reserve_percent_coupon(session, int(coupon_id), UserId(tg_id), tariff_id=int(body.tariff_id))
        except ServiceError:
            raise _changed_purchase_quote() from None
    moscow_tz = tz_moscow("Europe/Moscow")
    expiry = datetime.now(moscow_tz) + timedelta(days=duration)
    try:
        created = await create_vpn_key_headless(
            session=session,
            tg_id=tg_id,
            expiry_time=expiry,
            plan=body.tariff_id,
            selected_device_limit=body.selected_device_limit,
            selected_traffic_gb=body.selected_traffic_gb,
            selected_price_rub=final_price,
        )
    except InsufficientFundsError:
        raise HTTPException(status_code=402, detail="Недостаточно средств на балансе") from None
    except Exception:
        logger.exception("[Site:Pay] Покупка тарифа с сайта сорвалась")
        raise HTTPException(status_code=500, detail="Не удалось оформить подписку") from None
    logger.info(
        "[Site:Pay] Клиент {} купил тариф {} с баланса: списано {} ₽ (цена {} ₽, скидка {} ₽, купон {})",
        tg_id,
        body.tariff_id,
        int(final_price),
        int(price),
        int(discount_rub),
        applied_coupon_code or "нет",
    )
    return TariffPurchaseResponse(
        ok=True,
        message="Подписка оформлена. Ключ в разделе «Мои ключи».",
        tariff_id=body.tariff_id,
        client_id=created.client_id if operation_id else None,
        new_expiry_time=int(expiry.timestamp() * 1000) if operation_id else None,
        balance_rub=await get_checkout_balance(session, tg_id) if operation_id else None,
        key_email=None,
        charged_rub=final_price,
        base_price_rub=int(price),
        discount_rub=int(discount_rub),
        final_price_rub=int(final_price),
        applied_coupon_code=applied_coupon_code,
    )


@user_tariff_router.post("/purchase/preview", response_model=TariffPurchaseResponse)
async def preview_tariff_purchase(
    body: TariffPurchaseRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_token),
):
    return await purchase_tariff_with_balance(body, request, preview=True, session=session, identity=identity)


@user_tariff_router.post(
    "/trial", response_model=TrialActivationResponse | TariffPurchaseResponse, name="activate_trial"
)
async def submit_trial(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_submission_identity)],
    body: CheckoutPaymentRequest | None = None,
    preview: bool = False,
    idempotency_key: IdempotencyKey = None,
):
    """Принимает прежний запрос без тела или подтверждение операции."""
    owner = await submission_owner(request, identity, session)
    body = body or CheckoutPaymentRequest()
    if preview or not idempotency_key:
        return await activate_trial(request, session, identity, owner=owner, body=body, preview=preview)
    return await trial_operation.run(
        session,
        request,
        identity.id,
        owner,
        idempotency_key,
        "trial",
        operation_digest(body.payment_payload()),
        lambda: activate_trial(request, session, identity, owner=owner, body=body, operation_id=idempotency_key),
    )


@user_tariff_router.post("/trial/preview", response_model=TrialActivationResponse)
async def preview_trial(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
):
    """Проверяет право и условия пробного периода без выдачи и выставления счёта."""
    owner = await submission_owner(request, identity, session)
    return await activate_trial(request, session, identity, owner=owner, preview=True)


@user_tariff_router.get("/trial/operations/{operation_id}", response_model=TrialOperationStatus)
async def get_trial_operation(
    operation_id: str,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
):
    """Возвращает владельцу состояние активации и идентификатор выданной подписки."""
    response.headers["Cache-Control"] = "private, no-store"
    target, fields = await trial_operation.read(session, identity, operation_id, target="trial")
    return TrialOperationStatus(target=target, **fields)


async def activate_trial(
    request: Request,
    session: AsyncSession,
    identity: Identity,
    *,
    owner: UserId | None = None,
    body: CheckoutPaymentRequest | None = None,
    preview: bool = False,
    operation_id: str | None = None,
):
    """Сверяет условия и оформляет бесплатную или платную пробную подписку."""
    from database import get_trial
    from database.tariffs import get_tariffs

    if MODES_CONFIG.get("TRIAL_TIME_DISABLED", TRIAL_TIME_DISABLE) or MODES_CONFIG.get("WEB_TRIAL_DISABLED", False):
        raise HTTPException(403, detail="Пробный период на сайте недоступен")

    tg_id = owner if owner is not None else await idb.ensure_billing_user_for_identity(session, identity)
    if owner is not None:
        balance = await get_checkout_balance(session, owner, lock=not preview)
        if balance is None:
            raise HTTPException(404, detail="Пользователь не найден")
    trial_status = await get_trial(session, tg_id)
    if trial_status not in (0, -1):
        message = "Пробная подписка уже использована"
        if operation_id or preview:
            raise HTTPException(409, detail={"code": "trial_used", "message": message})
        raise HTTPException(409, detail=message)

    tariff = select_trial_tariff(await get_tariffs(session, group_code="trial"))
    if tariff is None:
        raise HTTPException(404, detail="Пробный тариф не найден")
    price = max(0, int(tariff.get("price_rub") or 0))
    duration = int(tariff.get("duration_days") or 0)
    if duration <= 0:
        raise HTTPException(400, detail="Некорректная длительность триала")
    extra_days = 0
    if trial_status == -1:
        extra_days = max(0, int(NOTIFICATIONS_CONFIG.get("EXTRA_DAYS_AFTER_EXPIRY", NOTIFY_EXTRA_DAYS)))
        duration += extra_days

    if owner is None:
        balance = await get_checkout_balance(session, UserId(tg_id)) if price else 0
        if balance is None:
            raise HTTPException(404, detail="Пользователь не найден")
    required_amount = max(0, ceil(price - balance)) if price else 0
    quote = None
    if preview or operation_id or (body and (body.quote_token or body.provider_id)):
        quote = await trial_quote(
            tg_id,
            tariff,
            price,
            balance,
            required_amount,
            extra_days,
            trial_status,
            body.quote_token if body and not preview else None,
        )
        if preview:
            return quote

    check_provider_selection(body, required_amount)
    if not required_amount:
        expiry = datetime.now(tz_moscow("Europe/Moscow")) + timedelta(days=duration)
        try:
            created = await create_vpn_key_headless(
                session=session,
                tg_id=tg_id,
                expiry_time=expiry,
                plan=int(tariff["id"]),
                selected_price_rub=price,
                is_trial=True,
                **({"skip_balance_charge": True} if not price else {}),
            )
        except InsufficientFundsError:
            raise HTTPException(402, detail="Недостаточно средств на балансе") from None
        except Exception:
            logger.exception("[Site:Pay] Выдача пробного периода сорвалась")
            raise HTTPException(500, detail="Ошибка активации триала") from None
        logger.info(
            "[Site:Pay] Клиент {} получил пробный период по тарифу {}, списано {} ₽", tg_id, tariff["id"], price
        )
        message = "Пробная подписка активирована!"
        if operation_id:
            if not created.client_id:
                raise HTTPException(500, detail=trial_operation.messages["review"])
            return quote.model_copy(
                update={
                    "message": message,
                    "client_id": created.client_id,
                    "new_expiry_time": int(expiry.timestamp() * 1000),
                    "balance_rub": await get_checkout_balance(session, tg_id),
                    "charged_rub": price,
                }
            )
        return TariffPurchaseResponse(
            ok=True, message=message, charged_rub=price, base_price_rub=price, final_price_rub=price
        )

    provider_id = str(resolve_default_web_payment_provider(required_amount) or "").strip().upper()
    if quote is not None:
        provider_id = trial_provider(body.provider_id if body else None, quote, provider_id)
    if not provider_id:
        raise HTTPException(503, detail="Нет доступных провайдеров оплаты")
    base_url = resolve_public_base_url(request)
    success_url = f"{base_url}/payment-success"
    failure_url = f"{base_url}/payment-failure"
    metadata = {
        "payment_flow": "trial_purchase",
        "tariff_id": int(tariff["id"]),
        "selected_price_rub": price,
        "selected_duration_days": duration,
    }
    if operation_id:
        metadata.update(trial_operation_id=operation_id, required_amount=required_amount)
    data = {**metadata, "required_amount": required_amount}
    if body:
        success_url = validate_redirect_url(body.success_url or "", success_url)
        failure_url = validate_redirect_url(body.failure_url or "", failure_url)
        metadata.update(
            body.model_dump(
                exclude={"quote_token", "provider_id", "success_url", "failure_url", "accepted_gross_amount"},
                exclude_defaults=True,
            )
        )
    payment_request = PaymentLinkRequest(
        legacy_user_ref=tg_id,
        amount=required_amount,
        currency="RUB",
        provider_id=provider_id,
        provider_input=body.provider_input if body else None,
        success_url=success_url,
        failure_url=failure_url,
        metadata=metadata,
        accepted_gross_amount=body.accepted_gross_amount if body else None,
        expected_checkout={"state": "waiting_for_payment", "data": data} if operation_id else None,
    )
    await check_invoice_input(payment_request)
    await store_provider_checkout(session, tg_id, "waiting_for_payment", data, provider_id=provider_id)
    payment_result = await create_payment_link(session, payment_request)
    if operation_id:
        check_invoice_confirmation(payment_result, trial_operation.messages["review"])
    if not payment_result.success or not payment_result.payment_url or not payment_result.payment_id:
        raise HTTPException(400, detail=payment_result.error or "Не удалось создать ссылку оплаты")
    invoice = {
        "message": "Требуется оплата для активации пробной подписки",
        "payment_required": True,
        "required_amount_rub": required_amount,
        "payment_id": payment_result.payment_id,
        "payment_url": payment_result.payment_url,
    }
    if operation_id:
        return quote.model_copy(update=invoice)
    return TariffPurchaseResponse(ok=True, charged_rub=0, base_price_rub=price, final_price_rub=price, **invoice)


stats_router = APIRouter()


@stats_router.get("/stats")
async def tariff_stats(
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Метрики тарифов: активных клиентов на каждый тариф и топ по популярности."""
    now_ms = int(time.time() * 1000)
    client_rows = (
        await session.execute(
            select(Key.tariff_id, func.count())
            .where(Key.tariff_id.is_not(None), Key.expiry_time > now_ms)
            .group_by(Key.tariff_id)
        )
    ).all()
    top_rows = (
        await session.execute(
            select(Tariff.name, func.count(Key.client_id))
            .join(Key, Key.tariff_id == Tariff.id)
            .where(Key.expiry_time > now_ms, Key.is_frozen.is_(False))
            .group_by(Tariff.id, Tariff.name)
            .order_by(func.count(Key.client_id).desc())
            .limit(10)
        )
    ).all()
    return {
        "tariff_clients": {str(tid): int(c) for tid, c in client_rows if tid is not None},
        "top": [{"name": (n or "—"), "clients": int(c or 0)} for n, c in top_rows],
    }


router = generate_crud_router(
    model=Tariff,
    schema_response=TariffResponse,
    schema_create=TariffBase,
    schema_update=TariffUpdate,
    identifier_field="id",
    parameter_name="id",
    enabled_methods=["get_all", "get_one", "create", "update", "delete"],
)
