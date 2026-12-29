import hashlib
import json
import time

from decimal import Decimal
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.client_origin import client_origin
from core.settings import payred_config as config
from core.settings.payments_config import PAYMENTS_CONFIG
from database.cache_purge import flush_purges
from database.db import async_session_maker
from database.models import Payment, User
from database.payments import (
    PAYMENT_CHECKOUT_OPERATION,
    PAYMENT_CHECKOUT_SNAPSHOT,
    _checkout_snapshot,
    add_payment,
    get_payment_from_db_by_payment_id,
    gift_order_metadata,
    invalidate_payment_cache,
    lock_payment_for_processing,
    require_payment_provider,
    resolve_payment_creation_owner,
    trial_order_metadata,
)
from logger import logger
from middlewares.session import operation_session
from services.payments.balance_topup_receipt import balance_topup_metadata
from services.payments.checkout_snapshot import capture_payment_checkout
from services.payments.payred import client
from services.payments.pipeline import ParsedPayment, process_cancelled_payment, process_success_payment
from settings import texts


def available() -> bool:
    """Проверяет доступность создания новых счетов."""
    return bool(PAYMENTS_CONFIG.get("PAYRED") and config.configured())


def order_amount(amount, currency: str) -> Decimal:
    """Проверяет доступность кассы, валюту и точность суммы заказа."""
    if not available():
        raise ValueError(texts.PAYRED_UNAVAILABLE)
    if currency.upper() != "RUB":
        raise ValueError(texts.PAYRED_RUB_REQUIRED)
    try:
        return client.rub_amount(amount)
    except client.PayredAPIError as exc:
        raise ValueError(texts.PAYRED_INVALID_AMOUNT) from exc


def _invoice_payload(value: Decimal, success_url: str | None, failure_url: str | None) -> dict:
    """Собирает неизменяемые условия рублёвого счёта."""
    payload = {
        "amount": format(value, ".2f"),
        "currency": "RUB",
        "paymentMode": "choice",
        "environment": config.PAYRED_ENVIRONMENT,
    }
    if config.PAYRED_WEBHOOK_URL:
        payload["webhookUrl"] = config.PAYRED_WEBHOOK_URL
    for field, url in (("returnUrl", success_url), ("cancelUrl", failure_url)):
        if url:
            parts = urlsplit(url)
            if (
                parts.scheme != "https"
                or not parts.hostname
                or parts.username is not None
                or parts.password is not None
            ):
                raise ValueError(texts.PAYRED_INVALID_RETURN_URL)
            payload[field] = url
    return payload


async def _prepare_order(
    session, user_ref: int, value: Decimal, payload: dict, metadata: dict | None, expected_checkout: dict | None
) -> tuple[dict, bool]:
    """Сохраняет заказ или находит незавершённую попытку с теми же условиями."""
    owner = await resolve_payment_creation_owner(session, user_ref)
    if await session.scalar(select(User.id).where(User.id == owner).with_for_update()) is None:
        raise ValueError(texts.PAYRED_UNAVAILABLE)
    flow = (metadata or {}).get("payment_flow")
    checkout_meta = {"payment_flow": flow} if flow else {}
    if metadata and "gift_create_operation_id" in metadata:
        checkout_meta = gift_order_metadata(metadata)
    if metadata and "trial_operation_id" in metadata:
        checkout_meta = trial_order_metadata(metadata)
    meta = await capture_payment_checkout(session, owner, checkout_meta)
    if expected_checkout is not None and meta[PAYMENT_CHECKOUT_SNAPSHOT] != _checkout_snapshot(expected_checkout):
        raise ValueError(texts.RESUME_CHECKOUT_EXPIRED)
    origin = client_origin()
    key_snapshot = (meta.get(PAYMENT_CHECKOUT_OPERATION) or {}).get("key_snapshot")
    if (metadata or {}).get("addons_operation_id") and key_snapshot != metadata.get("addons_key_snapshot"):
        raise ValueError(texts.RESUME_CHECKOUT_EXPIRED)
    fingerprint_data = [config.PAYRED_PROJECT_ID, payload, origin, flow, meta[PAYMENT_CHECKOUT_SNAPSHOT], key_snapshot]
    topup = balance_topup_metadata(metadata)
    if topup:
        meta.update(topup)
        fingerprint_data.append(topup)
    fingerprint = hashlib.sha256(
        json.dumps(
            fingerprint_data,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    ).hexdigest()
    order_id = await session.scalar(
        select(Payment.payment_id)
        .where(
            Payment.user_id == owner,
            Payment.payment_system == "PAYRED",
            Payment.status == "pending",
            Payment.metadata_["payred_fingerprint"].as_string() == fingerprint,
        )
        .order_by(Payment.id.desc())
        .limit(1)
    )
    existing = order_id is not None
    if not existing:
        order_id = "payred_" + uuid4().hex
        meta.update(
            provider="PAYRED",
            origin=origin,
            payred_project_id=config.PAYRED_PROJECT_ID,
            payred_environment=config.PAYRED_ENVIRONMENT,
            payred_request={**payload, "orderId": order_id},
            payred_fingerprint=fingerprint,
            payred_next_check=int(time.time()) + 60,
        )
        await add_payment(
            session,
            user_id=int(owner),
            amount=float(value),
            payment_system="PAYRED",
            status="pending",
            currency="RUB",
            payment_id=order_id,
            metadata=meta,
        )
    payment = await get_payment_from_db_by_payment_id(session, order_id)
    await session.commit()
    await flush_purges(session)
    if payment is None:
        raise ValueError(texts.PAYRED_CREATE_ERROR)
    return payment, existing


async def _bind_invoice(order_id: str, invoice_id: str) -> None:
    """Связывает заказ с подтверждённым номером счёта под блокировкой."""
    async with async_session_maker() as session:
        row = await lock_payment_for_processing(session, order_id)
        if row is None:
            raise ValueError(texts.PAYRED_INVOICE_MISMATCH)
        require_payment_provider(row, "PAYRED")
        meta = row.metadata_ or {}
        hint = (meta.get("payred_event") or {}).get("invoiceId")
        if (
            meta.get("payred_invoice_id") not in {None, invoice_id}
            or (hint is not None and str(hint) != invoice_id)
            or meta.get("payred_project_id") != config.PAYRED_PROJECT_ID
            or meta.get("payred_environment") != config.PAYRED_ENVIRONMENT
            or row.user_id is None
            or meta.get("owner_deleted")
        ):
            raise ValueError(texts.PAYRED_INVOICE_MISMATCH)
        row.metadata_ = {**meta, "payred_invoice_id": invoice_id}
        await session.commit()
    await invalidate_payment_cache(order_id)


async def _sync_invoice(payment: dict) -> tuple[dict, str]:
    """Получает счёт проекта и проводит подтверждённый итог через общий обработчик."""
    order_id = payment["payment_id"]
    meta = payment.get("metadata") or {}
    payload = meta.get("payred_request") or {}
    if (
        payment.get("payment_system") != "PAYRED"
        or payment.get("currency") != "RUB"
        or payment.get("user_id") is None
        or meta.get("owner_deleted")
        or meta.get("payred_project_id") != config.PAYRED_PROJECT_ID
        or meta.get("payred_environment") != config.PAYRED_ENVIRONMENT
        or payload.get("orderId") != order_id
    ):
        raise ValueError(texts.PAYRED_INVOICE_MISMATCH)
    value = client.rub_amount(payment["amount"])
    known_id = meta.get("payred_invoice_id")
    invoice_id = known_id or (meta.get("payred_event") or {}).get("invoiceId")
    if invoice_id is None:
        try:
            response = await client.create_remote_invoice(payload)
        except client.PayredAPIError as exc:
            if exc.status in {400, 409, 413, 415, 422}:
                await _close_rejected_order(order_id)
            raise
        invoice_id, status = client.validate_invoice(response, order_id=order_id, amount=value)
        await _bind_invoice(order_id, invoice_id)
        known_id = invoice_id
        if status == "pending":
            return response, status
    response = await client.get_remote_invoice(str(invoice_id))
    invoice_id, status = client.validate_invoice(response, order_id=order_id, amount=value, invoice_id=str(invoice_id))
    if not known_id:
        await _bind_invoice(order_id, invoice_id)
    parsed = ParsedPayment(order_id, None, float(value), currency="RUB")
    if status == "paid":
        result = await process_success_payment("PAYRED", parsed)
    elif status in {"expired", "cancelled"}:
        result = await process_cancelled_payment("PAYRED", parsed)
    else:
        return response, status
    if not result.ok:
        raise ValueError(texts.PAYRED_PROCESSING_ERROR)
    return response, status


async def _close_rejected_order(order_id: str) -> None:
    """Закрывает отклонённую попытку, если счёт ещё не обнаружен."""
    async with async_session_maker() as session:
        row = await lock_payment_for_processing(session, order_id)
        if row is None or row.payment_system != "PAYRED" or row.status != "pending":
            return
        meta = row.metadata_ or {}
        if meta.get("payred_invoice_id") or meta.get("payred_event"):
            return
        row.status = "failed"
        await session.commit()
    await invalidate_payment_cache(order_id)


async def reconcile_payment(payment: dict) -> str:
    """Сверяет ранее созданный заказ даже после выключения способа оплаты."""
    _, status = await _sync_invoice(payment)
    return {"paid": "success", "expired": "cancelled"}.get(status, status)


async def create_link(
    session: AsyncSession,
    user_ref: int,
    amount: float,
    currency: str,
    success_url: str | None,
    failure_url: str | None,
    metadata: dict | None,
    *,
    expected_checkout: dict | None = None,
) -> tuple[str, str]:
    """Возвращает платёжную страницу нового или ранее выставленного счёта."""
    value = order_amount(amount, currency)
    payload = _invoice_payload(value, success_url, failure_url)
    for _ in range(2):
        async with operation_session(session) as order_session:
            if expected_checkout is None:
                expected_checkout = order_session.info.pop("payred_expected_checkout", None)
            payment, existing = await _prepare_order(
                order_session, user_ref, value, payload, metadata, expected_checkout
            )
        try:
            response, status = await _sync_invoice(payment)
            if status in {"pending", "paid"}:
                return client.checkout_url(response), payment["payment_id"]
        except client.PayredAPIError as exc:
            logger.warning("[PayRed] Не удалось получить ссылку заказа {}: {}", payment["payment_id"], exc)
            raise ValueError(texts.PAYRED_CREATE_ERROR) from exc
        if not existing:
            break
    raise ValueError(texts.PAYRED_CREATE_ERROR)
