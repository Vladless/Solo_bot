from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BeforeValidator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import get_session, verify_identity_admin, verify_session_identity
from api.shared.billing_actor import resolve_billing_actor
from api.shared.subscription_operations import IdempotencyKey, submission_owner, verify_submission_identity
from api.v2.base_crud import generate_crud_router
from api.v2.routes.coupon_operations import CouponAction, coupon_hash, coupon_operation, prepare_coupon
from api.v2.schemas import CouponBase, CouponResponse, CouponUpdate
from api.v2.schemas.web_public import (
    CouponApplyRequest,
    CouponApplyResponse,
    CouponOperationResult,
    CouponOperationStatus,
    CouponPreviewResponse,
    CouponTerms,
)
from database.access.resolution import UserId
from database.coupons import clear_coupon_hold
from database.models import Coupon, CouponUsage, Identity
from database.timestamps import utc_now_naive
from database.users import get_balance
from database.web_operations import operation_digest
from logger import logger
from services.coupon_days import apply_coupon_days
from services.coupons import apply_fixed_coupon, drop_percent_coupon, hold_percent_coupon
from services.errors import ServiceError, ValidationError


admin_list_router = APIRouter()


@admin_list_router.get("")
async def list_coupons_admin(
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
    q: str = Query(""),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """Постраничный список купонов с поиском по коду (показывает и битые купоны)."""
    stmt = select(Coupon)
    term = q.strip()
    if term:
        stmt = stmt.where(func.lower(Coupon.code).like(f"%{term.lower()}%"))
    total = (await session.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
    rows = (await session.execute(stmt.order_by(Coupon.id.desc()).limit(limit).offset(offset))).scalars().all()
    items = [
        {
            "id": c.id,
            "code": c.code,
            "amount": c.amount,
            "percent": c.percent,
            "tariff_ids": c.tariff_ids,
            "days": c.days,
            "usage_limit": c.usage_limit,
            "usage_count": c.usage_count,
            "is_used": c.is_used,
            "new_users_only": c.new_users_only,
        }
        for c in rows
    ]
    return {"total": int(total), "items": items}


@admin_list_router.get("/stats")
async def coupon_stats(
    days: int = Query(30, ge=1, le=365),
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Метрики купонов: использования за период и всего."""
    since = utc_now_naive() - timedelta(days=days)
    used_period = (
        await session.execute(select(func.count()).select_from(CouponUsage).where(CouponUsage.used_at >= since))
    ).scalar() or 0
    total_coupons = (await session.execute(select(func.count()).select_from(Coupon))).scalar() or 0
    total_redemptions = (await session.execute(select(func.coalesce(func.sum(Coupon.usage_count), 0)))).scalar() or 0
    return {
        "used_in_period": int(used_period),
        "total_coupons": int(total_coupons),
        "total_redemptions": int(total_redemptions),
    }


router = generate_crud_router(
    model=Coupon,
    schema_response=CouponResponse,
    schema_create=CouponBase,
    schema_update=CouponUpdate,
    identifier_field="code",
    parameter_name="code",
    enabled_methods=["get_all", "get_one", "create", "update", "delete"],
)


def _service_error_to_http(e: ServiceError) -> HTTPException:
    status_map = {
        "not_found": 404,
        "limit_exceeded": 409,
        "validation_error": 400,
        "forbidden": 403,
    }
    return HTTPException(status_code=status_map.get(e.code, 400), detail=e.message)


async def _preview(
    body: CouponApplyRequest, request: Request, session: AsyncSession, identity: Identity, action: CouponAction
) -> CouponPreviewResponse:
    from api.ratelimit import enforce_rate_limit

    await enforce_rate_limit(request, session, bucket="coupon_preview", max_per_window=10, window_sec=60)
    owner = await submission_owner(request, identity, session)
    try:
        selection = await prepare_coupon(session, owner, body, action, lock=False)
    except ServiceError as exc:
        raise _service_error_to_http(exc) from None
    return selection.preview


@router.post("/apply/preview", response_model=CouponPreviewResponse)
async def preview_coupon(
    body: CouponApplyRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
):
    """Проверяет условия без зачисления, закрепления скидки или продления."""
    return await _preview(body, request, session, identity, "apply")


@router.post("/drop/preview", response_model=CouponPreviewResponse)
async def preview_drop_coupon(
    body: CouponApplyRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
):
    """Проверяет, что клиент снимает именно закреплённую скидку."""
    return await _preview(body, request, session, identity, "drop")


async def _execute_coupon(
    session: AsyncSession,
    owner: UserId,
    identity: Identity,
    body: CouponApplyRequest,
    action: CouponAction,
    operation_id: str | None,
) -> CouponApplyResponse | CouponOperationResult:
    selection = await prepare_coupon(session, owner, body, action, lock=True)
    coupon, key, quote = selection.coupon, selection.key, selection.preview
    code = coupon.code
    balance = quote.balance
    expiry = None
    if action == "drop":
        await clear_coupon_hold(session, owner, coupon.id)
        message = "Скидка снята"
        code = ""
    elif quote.kind == "percent":
        held = await hold_percent_coupon(session=session, user_id=owner, code=code)
        message = f"Скидка {held.percent}% сохранена — применится при оплате"
        if held.tariff_ids:
            message += " выбранных тарифов (ID " + ", ".join(map(str, held.tariff_ids)) + ")"
    elif quote.kind == "days":
        if key is None:
            raise ValidationError("Купон на продление применяйте через Telegram-бота")
        if not operation_id or not body.quote_token:
            raise ValidationError("Проверьте условия и подтвердите продление выбранной подписки")
        expiry = await apply_coupon_days(session, owner, coupon, key)
        message = f"Подписка продлена на {coupon.days} дн."
    else:
        credit = await apply_fixed_coupon(session=session, user_id=owner, tg_id=identity.tg_id, code=code)
        balance = credit.balance
        message = "Купон успешно активирован"

    if not operation_id:
        return CouponApplyResponse(message=message, coupon_code=code, amount=quote.amount, balance=balance)
    return CouponOperationResult(
        **quote.model_dump(include=set(CouponTerms.model_fields) - {"message", "balance", "new_expiry_time"}),
        quote_token=quote.quote_token,
        operation_id=operation_id,
        coupon_code=code,
        message=message,
        balance=balance,
        new_expiry_time=expiry,
    )


async def _submit(
    body: CouponApplyRequest,
    request: Request,
    session: AsyncSession,
    identity: Identity,
    action: CouponAction,
    operation_id: str | None,
):
    from api.ratelimit import enforce_rate_limit

    owner = await submission_owner(request, identity, session)

    async def execute():
        try:
            return await _execute_coupon(session, owner, identity, body, action, operation_id)
        except ServiceError as exc:
            raise _service_error_to_http(exc) from None
        except HTTPException:
            raise
        except Exception as exc:
            logger.error("[Site:Pay] Не удалось обработать купон клиента {} ({})", owner, type(exc).__name__)
            raise HTTPException(500, detail="Ошибка активации купона") from None

    if not operation_id:
        await enforce_rate_limit(request, session, bucket="coupon_apply", max_per_window=10, window_sec=60)
        return await execute()

    target = coupon_hash(body.code)
    digest = operation_digest({
        "action": action,
        "code_hash": target,
        "client_id": body.client_id,
        "quote_token": body.quote_token,
    })
    return await coupon_operation.run(session, request, identity.id, owner, operation_id, target, digest, execute)


CouponResponseModel = CouponOperationResult | CouponPreviewResponse | CouponApplyResponse
DropBody = Annotated[CouponApplyRequest | None, BeforeValidator(lambda body: None if body == {} else body)]


@router.post("/drop", response_model=CouponResponseModel)
async def drop_coupon(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_submission_identity)],
    body: DropBody = None,
    preview: bool = False,
    idempotency_key: IdempotencyKey = None,
):
    """Снимает сохранённую скидку, поддерживая прежний вызов без тела."""
    if body is not None:
        if preview:
            return await _preview(body, request, session, identity, "drop")
        return await _submit(body, request, session, identity, "drop", idempotency_key)
    if preview or idempotency_key:
        raise HTTPException(400, detail="Для снятия скидки укажите код купона")
    user_id, _tg_id = await resolve_billing_actor(request, identity, session)
    await drop_percent_coupon(session, user_id)
    return CouponApplyResponse(message="Скидка снята", balance=float(await get_balance(session, user_id)))


@router.post("/apply", response_model=CouponResponseModel)
async def apply_coupon(
    body: CouponApplyRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_submission_identity)],
    preview: bool = False,
    idempotency_key: IdempotencyKey = None,
):
    """Активирует купон и сохраняет результат подтверждённой операции."""
    if preview:
        return await _preview(body, request, session, identity, "apply")
    return await _submit(body, request, session, identity, "apply", idempotency_key)


@router.get("/operations/{operation_id}", response_model=CouponOperationStatus)
async def get_coupon_operation(
    operation_id: str,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
):
    """Возвращает владельцу результат без передачи купона в адресе запроса."""
    response.headers["Cache-Control"] = "private, no-store"
    target, fields = await coupon_operation.read(session, identity, operation_id)
    return CouponOperationStatus(code_hash=target, **fields)
