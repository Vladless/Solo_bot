import asyncio
import hmac
import json
import re
import time

from decimal import Decimal, InvalidOperation
from uuid import UUID

from aiohttp import web
from sqlalchemy import select

from core.settings import payred_config as config
from database.models import Payment
from logger import logger


_REVISIONS = {"invoice.created": 1, "invoice.expired": 2, "invoice.paid": 3, "invoice.cancelled": 3}


def _signature_valid(headers, body: bytes) -> bool:
    """Проверяет подпись исходного тела и срок её действия."""
    timestamp = headers.get("X-Payred-Timestamp", "")
    signature = headers.get("X-Payred-Signature", "")
    if not config.PAYRED_WEBHOOK_SECRET or not re.fullmatch(r"[0-9]{1,12}", timestamp):
        return False
    if abs(time.time() - int(timestamp)) > 300 or not re.fullmatch(r"v1=[a-f0-9]{64}", signature):
        return False
    digest = hmac.new(config.PAYRED_WEBHOOK_SECRET.encode(), timestamp.encode() + b"." + body, "sha256").hexdigest()
    return hmac.compare_digest(signature, "v1=" + digest)


async def _store_event(sessionmaker, event: dict) -> None:
    """Сохраняет новую версию события и назначает сверку счёта."""
    event_type = event.get("type")
    revision = event.get("revision")
    if not isinstance(event_type, str) or type(revision) is not int or _REVISIONS.get(event_type) != revision:
        raise ValueError("Некорректная версия события")
    order_id = event.get("orderId")
    if not isinstance(order_id, str) or not re.fullmatch(r"payred_[0-9a-f]{32}", order_id):
        return
    invoice_id = str(event.get("invoiceId", ""))
    if not re.fullmatch(r"[0-9]+", invoice_id):
        raise ValueError("Некорректный счёт")
    async with sessionmaker() as session:
        row = await session.scalar(
            select(Payment).where(Payment.payment_system == "PAYRED", Payment.payment_id == order_id).with_for_update()
        )
        if row is None:
            return
        meta = row.metadata_ or {}
        previous = meta.get("payred_event") or {}
        known_invoice = meta.get("payred_invoice_id") or previous.get("invoiceId")
        if (
            meta.get("payred_project_id") != str(event["projectId"])
            or meta.get("payred_environment") != event["environment"]
            or (known_invoice is not None and str(known_invoice) != invoice_id)
            or row.currency != event.get("currency")
            or Decimal(str(row.amount)) != Decimal(str(event.get("amount")))
        ):
            raise ValueError("Событие не соответствует заказу")
        if previous.get("eventId") == event["eventId"] or previous.get("revision", 0) >= revision:
            return
        row.metadata_ = {
            **meta,
            "payred_event": {
                "eventId": event["eventId"],
                "type": event_type,
                "revision": revision,
                "invoiceId": invoice_id,
            },
            "payred_next_check": 0,
        }
        await session.commit()


async def payred_webhook(request: web.Request) -> web.Response:
    """Принимает подписанное уведомление PayRed для фоновой сверки."""
    if not config.PAYRED_WEBHOOK_SECRET or not config.PAYRED_PROJECT_ID:
        return web.Response(status=503)
    if request.content_type != "application/json":
        return web.Response(status=415)
    body = bytearray()
    async for chunk in request.content.iter_chunked(8192):
        body.extend(chunk)
        if len(body) > 65536:
            return web.Response(status=413)
    if not _signature_valid(request.headers, body):
        return web.Response(status=401)
    try:
        event = json.loads(body)
        event_id = request.headers.get("X-Payred-Event-Id", "")
        if not isinstance(event, dict) or event.get("eventId") != event_id:
            return web.Response(status=400)
        UUID(event_id)
        if (
            str(event.get("projectId")) != config.PAYRED_PROJECT_ID
            or event.get("environment") != config.PAYRED_ENVIRONMENT
        ):
            return web.Response(status=403)
        async with asyncio.timeout(4):
            await _store_event(request.app["sessionmaker"], event)
    except (ValueError, InvalidOperation, RecursionError):
        return web.Response(status=400)
    except Exception as exc:
        logger.warning("[PayRed] Не удалось сохранить уведомление ({})", type(exc).__name__)
        return web.Response(status=503)
    return web.Response(status=204)
