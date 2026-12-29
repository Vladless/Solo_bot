import hashlib

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.ext.asyncio import AsyncSession

from api.shared.operation_catalog import AccountOperation
from api.shared.subscription_operations import PaymentOperation
from api.v2.schemas.web_public import CouponApplyRequest, CouponOperationResult, CouponPreviewResponse
from database.access.resolution import UserId
from database.coupons import get_coupon_by_code_ci, lock_coupon_for_usage
from database.models import Coupon, CouponHold, Key
from database.users import get_checkout_balance
from database.web_operations import operation_digest
from services.coupon_days import coupon_key_choices, get_coupon_key
from services.coupons import check_coupon_eligibility
from services.errors import NotFoundError, ValidationError
from services.keys import normalize_expiry_ms


CouponAction = Literal["apply", "drop"]
coupon_operation = PaymentOperation(
    kind=AccountOperation.COUPON,
    code="coupon",
    bucket="coupon_apply",
    result_type=CouponOperationResult,
    receipt=None,
    messages={
        "processing": "Проверяем купон",
        "succeeded": "Операция с купоном выполнена",
        "failed": "Не удалось применить действие к купону",
        "review": "Результат операции с купоном не подтверждён. Проверьте статус или обратитесь в поддержку.",
    },
)


@dataclass(frozen=True)
class CouponSelection:
    coupon: Coupon
    key: Key | None
    preview: CouponPreviewResponse


def coupon_hash(code: str) -> str:
    """Связывает попытку с кодом без его передачи в адресе статуса."""
    return hashlib.sha256(code.strip().lower().encode()).hexdigest()


def changed_coupon() -> HTTPException:
    return HTTPException(
        409, detail={"code": "quote_changed", "message": "Условия купона изменились. Проверьте их ещё раз."}
    )


def _kind(coupon: Coupon) -> Literal["percent", "days", "balance"]:
    if coupon.percent is not None:
        if not 0 < coupon.percent <= 100:
            raise ValidationError("Купон недействителен")
        return "percent"
    if (coupon.days or 0) > 0:
        return "days"
    if (coupon.amount or 0) > 0:
        return "balance"
    raise ValidationError("Купон недействителен")


async def prepare_coupon(
    session: AsyncSession, owner: UserId, body: CouponApplyRequest, action: CouponAction, *, lock: bool
) -> CouponSelection:
    """Блокирует владельца, подписку и купон в том же порядке, что при докупке."""
    code = body.code.strip()
    if not code:
        raise ValidationError("Введите код купона")
    try:
        coupon = await get_coupon_by_code_ci(session, code)
    except MultipleResultsFound:
        raise ValidationError("Не удалось однозначно определить купон") from None
    if coupon is None:
        raise NotFoundError("Купон не найден")

    balance = await get_checkout_balance(session, owner, lock=lock)
    if balance is None:
        raise NotFoundError("Пользователь не найден")
    key = None
    if body.client_id:
        if action != "apply" or _kind(coupon) != "days":
            if body.quote_token:
                raise changed_coupon()
            raise ValidationError("Выбор подписки доступен только для купона на дни")
        key = await get_coupon_key(session, owner, body.client_id, lock=lock)
    if lock:
        coupon = await lock_coupon_for_usage(session, coupon.id)
        if coupon is None or coupon.code.lower() != code.lower():
            raise changed_coupon()
    kind = _kind(coupon)
    if key is not None and kind != "days":
        raise changed_coupon()

    hold = None
    if kind == "percent":
        query = select(CouponHold).where(CouponHold.user_id == owner).execution_options(populate_existing=True)
        hold = await session.scalar(query.with_for_update() if lock else query)
    if action == "drop":
        if not hold or hold.coupon_id != coupon.id:
            if body.quote_token:
                raise changed_coupon()
            raise ValidationError("Этот купон не закреплён")
    elif not lock or kind == "days":
        await check_coupon_eligibility(session, coupon, owner)

    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    expiry = normalize_expiry_ms(key.expiry_time) if key else None
    needs_key = kind == "days" and key is None
    token = (
        None
        if needs_key
        else operation_digest({
            "action": action,
            "owner": int(owner),
            "code_hash": coupon_hash(code),
            "coupon": {
                field: getattr(coupon, field)
                for field in (
                    "id",
                    "amount",
                    "percent",
                    "days",
                    "new_users_only",
                    "usage_limit",
                    "min_order_amount",
                    "max_discount_amount",
                )
            },
            "hold": (hold.coupon_id, hold.created_at) if hold else None,
            "key": (key.client_id, key.email, key.server_id, key.location_revision, expiry, expiry <= now_ms)
            if key
            else None,
        })
    )
    if lock and body.quote_token is not None and token != body.quote_token:
        raise changed_coupon()

    preview = CouponPreviewResponse(
        action=action,
        kind=kind,
        message="Выберите подписку для продления" if needs_key else "Условия купона проверены",
        code_hash=coupon_hash(code),
        balance=balance,
        amount=coupon.amount if kind == "balance" else 0,
        percent=coupon.percent,
        min_order_amount=coupon.min_order_amount if kind == "percent" else None,
        max_discount_amount=coupon.max_discount_amount if kind == "percent" else None,
        held=action == "apply" and kind == "percent",
        replaces_held_coupon=bool(hold and hold.coupon_id != coupon.id),
        new_users_only=bool(coupon.new_users_only),
        days=coupon.days if kind == "days" else None,
        requires_key_selection=needs_key,
        keys=await coupon_key_choices(session, owner) if needs_key and not lock else [],
        client_id=key.client_id if key else None,
        current_expiry_time=expiry,
        new_expiry_time=max(expiry, now_ms) + coupon.days * 86_400_000 if expiry is not None else None,
        quote_token=token,
    )
    return CouponSelection(coupon, key, preview)
