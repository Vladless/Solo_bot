from base64 import b64encode
from datetime import timedelta
from io import BytesIO
from math import ceil
from typing import Annotated

import qrcode

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from sqlalchemy import Text, cast, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import (
    get_request_actor,
    get_session,
    validate_redirect_url,
    verify_identity_admin,
    verify_identity_token,
    verify_session_identity,
)
from api.shared.http import resolve_default_web_payment_provider, resolve_public_base_url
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
from api.v2.base_crud import generate_crud_router
from api.v2.routes.gift_operations import check_gift_quote, gift_create, gift_hash, gift_redeem, redemption_quote
from api.v2.schemas import GiftBase, GiftResponse, GiftUpdate, GiftUsageResponse
from api.v2.schemas.cashback import CheckoutCashbackPreview
from api.v2.schemas.web_public import (
    GiftCreateOperationResult,
    GiftCreateOperationStatus,
    GiftCreatePreviewResponse,
    GiftCreateRequest,
    GiftCreateResponse,
    GiftQrResponse,
    GiftRedeemOperationResult,
    GiftRedeemOperationStatus,
    GiftRedeemPreviewResponse,
    GiftRedeemRequest,
    GiftRedeemResponse,
    GiftUsageEntry,
    MyGiftItem,
    MyGiftsResponse,
)
from core.bootstrap import BUTTONS_CONFIG
from core.settings.payments_config import PAYMENTS_CONFIG
from database import (
    get_balance,
    identities as idb,
)
from database.access.resolution import TelegramId, UserId, public_tg_id, resolve_user_optional
from database.models import Gift, GiftUsage, Identity, Payment, Tariff
from database.tariffs import get_tariff_by_id
from database.timestamps import utc_now_naive
from database.users import get_checkout_balance
from database.web_operations import operation_digest
from logger import logger
from services.errors import InsufficientFundsError, NotFoundError, ValidationError
from services.formatting import get_site_gift_link
from services.gifts import (
    create_gift as service_create_gift,
    gift_cashback_status,
    redeem_gift as service_redeem_gift,
    resolve_gift_claim,
)
from services.payments.payment_links import PaymentLinkRequest, create_payment_link, store_provider_checkout
from services.payments.providers import get_web_link_provider_ids
from services.tariffs import ConfigOptionRejected, calculate_config_price, ensure_allowed_config
from services.tariffs.visibility import is_tariff_visible_for
from settings import texts
from settings.config import GIFT_BUTTON


router = APIRouter()


@router.get("/admin-list", tags=["Gifts"])
async def list_gifts_admin(
    q: str = Query(""),
    state: str = Query("all"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Постраничный список подарков с поиском (код подарка, tg отправителя/получателя)."""
    stmt = select(Gift)
    term = q.strip().lstrip("#@")
    if term:
        like = f"%{term}%"
        stmt = stmt.where(
            or_(
                func.lower(Gift.gift_id).like(f"%{term.lower()}%"),
                cast(Gift.sender_tg_id, Text).like(like),
                cast(Gift.recipient_tg_id, Text).like(like),
                cast(Gift.selected_price_rub, Text).like(like),
                cast(Gift.selected_months, Text).like(like),
            )
        )
    if state == "used":
        stmt = stmt.where(Gift.is_used.is_(True))
    elif state == "active":
        stmt = stmt.where(Gift.is_used.is_(False))
    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
    rows = (await session.execute(stmt.order_by(Gift.created_at.desc()).limit(limit).offset(offset))).scalars().all()
    items = [
        {
            "gift_id": g.gift_id,
            "sender_tg_id": public_tg_id(g.sender_tg_id),
            "recipient_tg_id": public_tg_id(g.recipient_tg_id),
            "selected_months": g.selected_months,
            "selected_price_rub": g.selected_price_rub,
            "is_used": bool(g.is_used),
            "is_unlimited": bool(g.is_unlimited),
            "max_usages": g.max_usages,
            "created_at": g.created_at.isoformat() if g.created_at else None,
            "expiry_time": g.expiry_time.isoformat() if g.expiry_time else None,
        }
        for g in rows
    ]
    return {"total": int(total), "items": items}


stats_router = APIRouter()


@stats_router.get("/stats")
async def gift_stats(
    days: int = Query(30, ge=1, le=365),
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Метрики подарков: создано / погашено / конверсия / выручка / активаций за период."""
    since = utc_now_naive() - timedelta(days=days)
    total = int((await session.execute(select(func.count()).select_from(Gift))).scalar() or 0)
    redeemed = int(
        (await session.execute(select(func.count()).select_from(Gift).where(Gift.is_used.is_(True)))).scalar() or 0
    )
    activated_period = int(
        (await session.execute(select(func.count()).select_from(GiftUsage).where(GiftUsage.used_at >= since))).scalar()
        or 0
    )
    revenue = float(
        (
            await session.execute(
                select(func.coalesce(func.sum(Gift.selected_price_rub), 0)).where(Gift.is_used.is_(True))
            )
        ).scalar()
        or 0
    )
    return {
        "total": total,
        "redeemed": redeemed,
        "redemption_rate_pct": round(100.0 * redeemed / total, 1) if total else 0.0,
        "activated_in_period": activated_period,
        "revenue_rub": revenue,
    }


def _check_gifts_enabled():
    if not bool(BUTTONS_CONFIG.get("GIFT_BUTTON_ENABLE", GIFT_BUTTON)):
        raise HTTPException(status_code=403, detail="Подарки отключены")


@router.post(
    "/create",
    tags=["Gifts"],
    name="create_gift_for_user",
    response_model=GiftCreatePreviewResponse | GiftCreateOperationResult | GiftCreateResponse,
)
async def submit_gift_create(
    body: GiftCreateRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_submission_identity)],
    preview: bool = Query(False),
    idempotency_key: IdempotencyKey = None,
):
    """Рассчитывает подарок или выполняет одно подтверждение покупки."""
    if not preview and not idempotency_key and not body.quote_token:
        return await create_gift_for_user(body, request, False, session, identity)
    owner = await submission_owner(request, identity, session)
    if preview or not idempotency_key:
        return await create_gift_for_user(body, request, preview, session, identity, owner)
    return await gift_create.run(
        session,
        request,
        identity.id,
        owner,
        idempotency_key,
        str(body.tariff_id),
        operation_digest(body.payment_payload()),
        lambda: create_gift_for_user(body, request, False, session, identity, owner, idempotency_key),
    )


@router.get("/create/operations/{operation_id}", tags=["Gifts"], response_model=GiftCreateOperationStatus)
async def get_gift_create_operation(
    operation_id: str,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
):
    """Возвращает покупателю состояние оплаты и выдачи подарка."""
    response.headers["Cache-Control"] = "private, no-store"
    target, fields = await gift_create.read(session, identity, operation_id)
    return GiftCreateOperationStatus(tariff_id=int(target), **fields)


async def create_gift_for_user(
    body: GiftCreateRequest,
    request: Request,
    preview: bool = Query(False),
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_token),
    reserved_owner: UserId | None = None,
    operation_id: str | None = None,
):
    from api.ratelimit import enforce_rate_limit

    if not preview and not operation_id:
        await enforce_rate_limit(request, session, bucket="gift_create", max_per_window=10, window_sec=60)
    _check_gifts_enabled()
    billing_user_id = reserved_owner
    if billing_user_id is None:
        actor = get_request_actor(request)
        billing_user_id = actor.billing_user_id if actor else None
    if billing_user_id is None:
        billing_user_id = await idb.ensure_billing_user_for_identity(session, identity)

    tariff = await get_tariff_by_id(session, body.tariff_id)
    if not tariff or tariff.get("group_code") != "gifts" or not tariff.get("is_active", True):
        raise HTTPException(status_code=404, detail="Тариф не найден")
    if not await is_tariff_visible_for(session, billing_user_id, tariff):
        raise HTTPException(status_code=404, detail="Тариф недоступен")

    try:
        devices, traffic = ensure_allowed_config(tariff, body.selected_device_limit, body.selected_traffic_gb)
    except ConfigOptionRejected as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    price = int(calculate_config_price(tariff, devices, traffic))
    duration = int(tariff.get("duration_days") or 0)
    if duration <= 0 or price < 0:
        raise HTTPException(400, detail="Некорректные условия подарка")
    if reserved_owner is None:
        balance = float(await get_balance(session, billing_user_id))
    else:
        balance = await get_checkout_balance(session, reserved_owner, lock=not preview)
        if balance is None:
            raise HTTPException(404, detail="Пользователь не найден")
    required_amount = int(max(0, ceil(float(price) - balance)))
    data = {
        "payment_flow": "gift_create",
        "tariff_id": body.tariff_id,
        "required_amount": required_amount,
        "selected_price_rub": price,
        "selected_device_limit": devices,
        "selected_traffic_gb": traffic,
    }
    cashback = CheckoutCashbackPreview.for_checkout("gift_create", price, required_amount)
    token = operation_digest({
        "owner": int(billing_user_id),
        "gift": data,
        "duration": duration,
        "name": tariff.get("name"),
        "devices": tariff.get("device_limit"),
        "traffic": tariff.get("traffic_limit"),
        "cashback": cashback.model_dump(mode="json", exclude={"refresh_after_ms"}) if cashback else None,
    })
    if not preview:
        check_gift_quote(body.quote_token, token)
    providers = (
        await web_payment_providers(
            PAYMENTS_CONFIG, get_web_link_provider_ids(), flow="gift_create", amount_rub=required_amount
        )
        if required_amount and (preview or operation_id or body.quote_token)
        else []
    )
    providers = [provider for provider in providers if provider != "PAYHOT_AUTOPAY"]
    if preview:
        return GiftCreatePreviewResponse(
            quote_token=token,
            tariff_id=body.tariff_id,
            selected_device_limit=devices,
            selected_traffic_gb=traffic,
            payment_required=required_amount > 0,
            required_amount_rub=required_amount,
            payment_providers=providers,
            cashback=cashback,
            ok=True,
            price_rub=price,
            balance_rub=balance,
            sufficient_funds=balance >= price,
            tariff_name=str(tariff.get("name", "")),
            duration_days=duration,
        )

    def result_for_user(result: GiftCreateResponse) -> GiftCreateResponse:
        if not operation_id:
            return result
        return GiftCreateOperationResult(
            **result.model_dump(),
            operation_id=operation_id,
            quote_token=token,
            price_rub=price,
            tariff_id=body.tariff_id,
            selected_device_limit=devices,
            selected_traffic_gb=traffic,
        )

    check_provider_selection(body, required_amount)
    if required_amount > 0:
        provider_id = (
            str(body.provider_id or resolve_default_web_payment_provider(required_amount) or "").strip().upper()
        )
        if operation_id or body.quote_token:
            if not body.provider_id:
                provider_id = default_quoted_provider(provider_id, providers, get_web_link_provider_ids())
            enabled_id = "YOOKASSA_AUTOPAY" if provider_id == "YOOKASSA_AUTOPAY_WEB" else provider_id
            if enabled_id not in providers:
                raise HTTPException(400, detail="Способ оплаты недоступен")
        if not provider_id:
            raise HTTPException(status_code=503, detail="Нет доступных провайдеров оплаты")
        if operation_id:
            data.update(gift_create_operation_id=operation_id, selected_duration_days=duration)
        base_url = resolve_public_base_url(request)
        success_url = validate_redirect_url(str(body.success_url or ""), f"{base_url}/payment-success")
        failure_url = validate_redirect_url(str(body.failure_url or ""), f"{base_url}/payment-failure")
        payment_request = PaymentLinkRequest(
            legacy_user_ref=billing_user_id,
            amount=required_amount,
            currency="RUB",
            provider_id=provider_id,
            provider_input=body.provider_input,
            success_url=success_url,
            failure_url=failure_url,
            accepted_gross_amount=body.accepted_gross_amount,
            expected_checkout={"state": "waiting_for_payment", "data": data} if operation_id else None,
            metadata={
                **data,
                "payhot_customer_phone": body.payhot_customer_phone,
                "payhot_method": body.payhot_method,
                "autopay_consent": body.autopay_consent,
                "autopay_accepted_amount": body.autopay_accepted_amount,
                "autopay_accepted_gross_amount": body.autopay_accepted_gross_amount,
                "autopay_accepted_period_days": body.autopay_accepted_period_days,
            },
        )
        await check_invoice_input(payment_request)
        await store_provider_checkout(
            session,
            billing_user_id,
            "waiting_for_payment",
            data,
            provider_id=provider_id,
        )
        payment_result = await create_payment_link(session, payment_request)
        if operation_id:
            check_invoice_confirmation(payment_result, gift_create.messages["review"])
        if not payment_result.success or not payment_result.payment_url or not payment_result.payment_id:
            raise HTTPException(status_code=400, detail=payment_result.error or "Не удалось создать ссылку оплаты")
        return result_for_user(
            GiftCreateResponse(
                ok=True,
                message="Требуется оплата для создания подарка",
                tariff_name=str(tariff.get("name") or ""),
                duration_days=duration,
                balance_rub=balance,
                payment_required=True,
                required_amount_rub=required_amount,
                payment_id=payment_result.payment_id,
                payment_url=payment_result.payment_url,
            )
        )

    try:
        result = await service_create_gift(
            session=session,
            sender_user_ref=billing_user_id,
            tariff_id=body.tariff_id,
            selected_device_limit=devices,
            selected_traffic_gb=traffic,
            selected_price_rub=price,
        )
    except InsufficientFundsError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    except NotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from None

    new_balance = (
        await get_checkout_balance(session, reserved_owner)
        if reserved_owner is not None
        else float(await get_balance(session, billing_user_id))
    )
    message = f"Подарок создан — {result.tariff_name} на {result.duration_text}"
    if result.cashback_rub:
        message += ". " + texts.CASHBACK_GIFT_CREDITED_PLAIN.format(reward=result.cashback_rub)
    if result.pending_cashback_rub:
        pending_text = (
            texts.CASHBACK_GIFT_ACTIVATION_PENDING_PLAIN
            if result.gift_rule == "activation"
            else texts.CASHBACK_GIFT_PENDING_PLAIN
        )
        message += ". " + pending_text.format(reward=result.pending_cashback_rub)
    return result_for_user(
        GiftCreateResponse(
            ok=True,
            message=message,
            gift_id=result.gift_id,
            site_gift_link=result.site_gift_link,
            tariff_name=result.tariff_name,
            duration_days=result.duration_days,
            price_charged=result.price_charged,
            cashback_rub=result.cashback_rub,
            pending_cashback_rub=result.pending_cashback_rub,
            gift_rule=result.gift_rule,
            balance_rub=new_balance,
        )
    )


@router.get("/my", response_model=MyGiftsResponse, tags=["Gifts"])
async def get_my_gifts(
    request: Request,
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_token),
):
    _check_gifts_enabled()
    actor = get_request_actor(request)
    billing_user_id = actor.billing_user_id if actor and actor.billing_user_id is not None else None
    if billing_user_id is None:
        billing_user_id = await idb.ensure_billing_user_for_identity(session, identity)

    base_filter = Gift.sender_user_id == billing_user_id
    total = (await session.execute(select(func.count()).select_from(Gift).where(base_filter))).scalar_one()

    result = await session.execute(
        select(Gift).where(base_filter).order_by(Gift.created_at.desc()).limit(limit).offset(offset)
    )
    gifts = result.scalars().all()

    tariff_ids = {g.tariff_id for g in gifts if g.tariff_id}
    tariff_map: dict[int, str] = {}
    duration_map: dict[int, int] = {}
    if tariff_ids:
        tariff_rows = await session.execute(select(Tariff).where(Tariff.id.in_(tariff_ids)))
        for t in tariff_rows.scalars().all():
            tariff_map[t.id] = t.name or ""
            duration_map[t.id] = int(t.duration_days or 0)

    gift_ids = [g.gift_id for g in gifts]
    usages_map: dict[str, list[GiftUsageEntry]] = {gid: [] for gid in gift_ids}
    gift_rewards: dict[str, float] = {}
    if gift_ids:
        reference = Payment.metadata_["reference"].as_string()
        rewards = await session.execute(
            select(reference, func.sum(Payment.amount))
            .where(
                Payment.user_id == billing_user_id,
                Payment.payment_system == "cashback",
                Payment.status == "success",
                Payment.metadata_["operation"].as_string() == "gift_create",
                reference.in_(gift_ids),
            )
            .group_by(reference)
        )
        gift_rewards = dict(rewards.all())
        usage_rows = await session.execute(select(GiftUsage).where(GiftUsage.gift_id.in_(gift_ids)))
        for u in usage_rows.scalars().all():
            usages_map.setdefault(u.gift_id, []).append(
                GiftUsageEntry(
                    user_id=int(u.user_id),
                    used_at=u.used_at.isoformat() if u.used_at else None,
                )
            )

    items = []
    for g in gifts:
        items.append(
            MyGiftItem(
                gift_id=g.gift_id,
                tariff_name=tariff_map.get(g.tariff_id, ""),
                duration_days=duration_map.get(g.tariff_id, 0),
                price_rub=int(g.selected_price_rub or 0),
                cashback_rub=int(gift_rewards.get(g.gift_id, 0)),
                cashback_offer_rub=(g.cashback_offer or {}).get("reward_rub", 0),
                cashback_status=gift_cashback_status(g),
                gift_rule=g.gift_rule,
                created_at=g.created_at.isoformat() if g.created_at else None,
                expiry_time=g.expiry_time.isoformat() if g.expiry_time else None,
                is_used=bool(g.is_used),
                is_unlimited=bool(g.is_unlimited),
                max_usages=g.max_usages,
                site_gift_link=get_site_gift_link(g.gift_id),
                usages=usages_map.get(g.gift_id, []),
            )
        )

    return MyGiftsResponse(ok=True, gifts=items, total=total, limit=limit, offset=offset)


@router.get("/my/{gift_id}/qr", response_model=GiftQrResponse, tags=["Gifts"])
async def get_my_gift_qr(
    gift_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_token),
):
    _check_gifts_enabled()
    actor = get_request_actor(request)
    billing_user_id = actor.billing_user_id if actor and actor.billing_user_id is not None else None
    if billing_user_id is None:
        billing_user_id = await idb.ensure_billing_user_for_identity(session, identity)
    gift = (
        await session.execute(
            select(Gift).where(Gift.gift_id == gift_id, Gift.sender_user_id == billing_user_id).limit(1)
        )
    ).scalar_one_or_none()
    if gift is None:
        raise HTTPException(status_code=404, detail="Подарок не найден")
    link = get_site_gift_link(gift.gift_id)
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(link)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buffer = BytesIO()
    img.save(buffer, format="PNG")
    image_data = b64encode(buffer.getvalue()).decode("ascii")
    return GiftQrResponse(ok=True, link=link, image_data_url=f"data:image/png;base64,{image_data}")


@router.delete("/my/{gift_id}", response_model=dict, tags=["Gifts"])
async def delete_my_gift(
    request: Request,
    gift_id: str = Path(...),
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_token),
):
    """Удаляет свой подарок."""
    actor = get_request_actor(request)
    billing_user_id = actor.billing_user_id if actor and actor.billing_user_id is not None else None
    if billing_user_id is None:
        billing_user_id = await idb.ensure_billing_user_for_identity(session, identity)

    result = await session.execute(select(Gift).where(Gift.gift_id == gift_id))
    gift = result.scalar_one_or_none()
    if not gift or gift.sender_user_id != billing_user_id:
        raise HTTPException(status_code=404, detail="Подарок не найден")
    await session.execute(delete(GiftUsage).where(GiftUsage.gift_id == gift_id))
    await session.delete(gift)
    return {"ok": True, "message": "Подарок удалён"}


gift_router = generate_crud_router(
    model=Gift,
    schema_response=GiftResponse,
    schema_create=GiftBase,
    schema_update=GiftUpdate,
    identifier_field="gift_id",
    parameter_name="gift_id",
    enabled_methods=["get_all", "get_one", "create", "update"],
)


@router.post("/redeem/preview", tags=["Gifts"], response_model=GiftRedeemPreviewResponse)
async def preview_gift_redemption(
    body: GiftRedeemRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
):
    """Проверяет условия по ссылке без активации и блокировки подарка."""
    from api.ratelimit import enforce_rate_limit

    await enforce_rate_limit(request, session, bucket="gift_redeem_preview", max_per_window=10, window_sec=60)
    _check_gifts_enabled()
    owner = await submission_owner(request, identity, session)
    try:
        gift, _, tariff = await resolve_gift_claim(session, body.gift_code, owner, lock=False)
    except ValidationError as exc:
        raise HTTPException(400, detail=str(exc)) from None
    except NotFoundError as exc:
        raise HTTPException(404, detail=str(exc)) from None
    return redemption_quote(owner, gift_hash(body.gift_code), gift, tariff)


@router.post(
    "/redeem",
    tags=["Gifts"],
    response_model=GiftRedeemPreviewResponse | GiftRedeemOperationResult | GiftRedeemResponse,
)
async def redeem_gift(
    body: GiftRedeemRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_submission_identity)],
    preview: bool = False,
    idempotency_key: IdempotencyKey = None,
):
    """Проверяет подарок или активирует его по подтверждённым условиям."""
    from api.ratelimit import enforce_rate_limit

    if preview:
        return await preview_gift_redemption(body, request, session, identity)
    owner = await submission_owner(request, identity, session)
    target = gift_hash(body.gift_code)

    async def execute():
        _check_gifts_enabled()
        quote = None

        def verify(gift: Gift, tariff: dict) -> None:
            nonlocal quote
            quote = redemption_quote(owner, target, gift, tariff)
            check_gift_quote(body.quote_token, quote.quote_token)

        try:
            result = await service_redeem_gift(session, body.gift_code, owner, check_claim=verify)
        except ValidationError as exc:
            raise HTTPException(400, detail=str(exc)) from None
        except NotFoundError as exc:
            raise HTTPException(404, detail=str(exc)) from None
        except HTTPException:
            raise
        except Exception:
            logger.exception("[Site:Pay] Активация подарка для клиента {} сорвалась", owner)
            raise HTTPException(500, detail="Не удалось активировать подарок") from None

        logger.info("[Site:Pay] Клиент {} активировал подарок на {} дн.", owner, result.duration_days)
        response = GiftRedeemResponse(
            ok=True,
            message=result.message,
            gift_id=result.gift_id,
            tariff_id=result.tariff_id,
            duration_days=result.duration_days,
        )
        if not idempotency_key:
            return response
        if not result.client_id or quote is None:
            raise HTTPException(500, detail=gift_redeem.messages["review"])
        return GiftRedeemOperationResult(
            **response.model_dump(),
            operation_id=idempotency_key,
            gift_hash=target,
            quote_token=quote.quote_token,
            tariff_name=quote.tariff_name,
            client_id=result.client_id,
        )

    if not idempotency_key:
        await enforce_rate_limit(request, session, bucket="gift_redeem", max_per_window=10, window_sec=60)
        return await execute()
    return await gift_redeem.run(
        session,
        request,
        identity.id,
        owner,
        idempotency_key,
        target,
        operation_digest({"gift_hash": target, "quote_token": body.quote_token}),
        execute,
    )


@router.get("/redeem/operations/{operation_id}", tags=["Gifts"], response_model=GiftRedeemOperationStatus)
async def get_gift_redeem_operation(
    operation_id: str,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
):
    """Возвращает получателю результат активации без передачи кода в URL."""
    response.headers["Cache-Control"] = "private, no-store"
    target, fields = await gift_redeem.read(session, identity, operation_id)
    return GiftRedeemOperationStatus(gift_hash=target, **fields)


@router.get("/by_tg_id/{tg_id}", response_model=list[GiftResponse], tags=["Gifts"])
async def get_gifts_by_tg_id(
    tg_id: int = Path(...),
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Список подарков по tg_id отправителя."""
    u = await resolve_user_optional(session, TelegramId(tg_id))
    if u is None:
        raise HTTPException(status_code=404, detail="Gifts not found")
    result = await session.execute(select(Gift).where(Gift.sender_user_id == u.id))
    gifts = result.scalars().all()
    if not gifts:
        raise HTTPException(status_code=404, detail="Gifts not found")
    return gifts


gift_usage_router = generate_crud_router(
    model=GiftUsage,
    schema_response=GiftUsageResponse,
    schema_create=None,
    schema_update=None,
    identifier_field="gift_id",
    enabled_methods=["get_all", "get_one", "delete"],
)
router.include_router(gift_usage_router, prefix="/usages", tags=["Gifts", "GiftUsages"])


@router.delete("/{gift_id}", response_model=dict, tags=["Gifts"])
async def delete_gift_with_usages(
    gift_id: str = Path(..., description="ID подарка"),
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Удаляет подарок и все его использования."""
    result = await session.execute(select(Gift).where(Gift.gift_id == gift_id))
    gift = result.scalar_one_or_none()
    if not gift:
        raise HTTPException(status_code=404, detail="Gift not found")
    await session.execute(delete(GiftUsage).where(GiftUsage.gift_id == gift_id))
    await session.delete(gift)
    return {"message": "Подарок и связанные использования удалены"}
