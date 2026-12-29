from decimal import Decimal

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import select

from database.models import RefundOperation, YooKassaAutopayAttempt
from filters.permissions import PERM_USER_BALANCE

from .administration import ResourceID
from .tools import Arguments, Page, PaymentID, PositiveID, rows, tool


class RefundPage(PaymentID, Page):
    pass


class RefundID(Arguments):
    operation_id: ResourceID


class RefundQuote(PaymentID):
    amount_kopecks: int | None = Field(default=None, gt=0, le=10**18 - 1, description="По умолчанию весь остаток")


class AttemptPage(Page):
    user_id: PositiveID | None = None


def operations():
    """Исключает реквизиты кассы, ответы провайдера и данные чеков."""
    r = RefundOperation
    return select(
        r.id.label("operation_id"),
        r.payment_record_id,
        r.status,
        r.amount,
        r.balance_debit,
        r.created_at,
        r.updated_at,
        r.expires_at,
        r.attempt_count,
    )


async def payment_summary(session, key, *, eligible=False):
    """Проверяет локальный платёж без запросов к кассе."""
    from services.payments.yookassa import refunds

    try:
        payment = await refunds._load_payment(session, key)
        if eligible:
            refunds._eligible(payment)
        summary = refunds._summary(payment)
    except refunds.RefundError as exc:
        raise HTTPException(404 if exc.code == "not_found" else 409) from None
    return {
        k: summary[k]
        for k in ("id", "user_id", "status", "amount_net", "amount_gross", "refunded_gross", "remaining_gross")
    }


@tool("refund_review", RefundPage, PERM_USER_BALANCE, full=True)
async def list_refunds(session, args, actor):
    """Суммы платежа ЮKassa и локальные операции возврата без синхронизации с кассой."""
    payment = await payment_summary(session, args.payment_id)
    r = RefundOperation
    query = operations().where(r.payment_record_id == args.payment_id).order_by(r.created_at.desc(), r.id)
    return {"payment": payment, "items": await rows(session, query, args)}


@tool("refund_review", RefundID, PERM_USER_BALANCE, full=True)
async def get_refund_status(session, args, actor):
    """Проверить последний сохранённый статус возврата ЮKassa."""
    row = (await session.execute(operations().where(RefundOperation.id == args.operation_id))).mappings().first()
    if not row:
        raise HTTPException(404)
    return dict(row)


@tool("refund_review", RefundQuote, PERM_USER_BALANCE, full=True)
async def preview_refund(session, args, actor):
    """Оценить возврат ЮKassa по локальным данным без черновика и перевода денег."""
    from services.payments.yookassa import refunds

    payment = await payment_summary(session, args.payment_id, eligible=True)
    r = RefundOperation
    if await session.scalar(
        select(r.id).where(r.payment_record_id == args.payment_id, r.status.in_(refunds._LIVE)).limit(1)
    ):
        raise HTTPException(409)
    amount = None if args.amount_kopecks is None else Decimal(args.amount_kopecks) / 100
    try:
        value, debit = refunds.calculate_refund(payment, amount)
    except refunds.RefundError:
        raise HTTPException(409) from None
    return {
        "payment": payment,
        "refund_kopecks": int(value * 100),
        "balance_debit_kopecks": int(debit * 100),
        "remaining_kopecks": int((Decimal(payment["remaining_gross"]) - value) * 100),
        "estimate_only": True,
    }


@tool("autopay_review", AttemptPage, PERM_USER_BALANCE, full=True)
async def list_autopay_attempts(session, args, actor):
    """Незавершённые автоплатежи ЮKassa без повторной отправки и данных карты."""
    from database.yookassa_autopay import UNFINISHED_STATUSES

    a = YooKassaAutopayAttempt
    query = select(
        a.id.label("attempt_id"),
        a.user_id,
        a.subscription_id,
        a.status,
        a.payment_id.is_not(None).label("has_payment"),
        a.reservation_released,
        a.consent_canceled,
        a.created_at,
        a.updated_at,
        a.intent,
    ).where(a.status.in_(UNFINISHED_STATUSES))
    if args.user_id is not None:
        query = query.where(a.user_id == args.user_id)
    items = await rows(session, query.order_by(a.created_at, a.id), args)
    for item in items:
        intent = item.pop("intent")
        reserve = intent.get("reserved_balance", 0) if isinstance(intent, dict) else None
        item["reserved_balance"] = reserve if type(reserve) in (float, int) else None
    return items
