import asyncio
import time

from sqlalchemy import BigInteger, and_, cast, func, or_, select

from core.settings import payred_config as config
from database.models import Payment
from database.payments import get_payment_from_db_by_payment_id
from logger import logger


async def _claim_payment(sessionmaker) -> dict | None:
    """Назначает следующую проверку и освобождает заказ перед запросом к API."""
    now = int(time.time())
    due = func.coalesce(cast(Payment.metadata_["payred_next_check"].astext, BigInteger), 0)
    late_payment = and_(
        Payment.status.in_(("cancelled", "failed")),
        Payment.metadata_["payred_event"]["type"].as_string() == "invoice.paid",
    )
    async with sessionmaker() as session:
        row = await session.scalar(
            select(Payment)
            .where(
                Payment.payment_system == "PAYRED",
                Payment.metadata_["payred_project_id"].as_string() == config.PAYRED_PROJECT_ID,
                Payment.metadata_["payred_environment"].as_string() == config.PAYRED_ENVIRONMENT,
                or_(Payment.status == "pending", late_payment),
                due <= now,
            )
            .order_by(due, Payment.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if row is None:
            return None
        row.metadata_ = {**row.metadata_, "payred_next_check": now + 180}
        payment = await get_payment_from_db_by_payment_id(session, row.payment_id)
        await session.commit()
        return payment


async def reconcile_loop(_bot, sessionmaker) -> None:
    """Сверяет платежи после уведомлений, пропущенных доставок и перезапуска."""
    from services.payments.payred.service import reconcile_payment

    if not config.credentials_ready():
        await asyncio.Event().wait()
    while True:
        try:
            payment = await _claim_payment(sessionmaker)
            if payment is not None:
                try:
                    await reconcile_payment(payment)
                except Exception as exc:
                    logger.warning("[PayRed] Сверка заказа {} отложена ({})", payment["payment_id"], type(exc).__name__)
                continue
        except Exception as exc:
            logger.warning("[PayRed] Очередь сверки временно недоступна ({})", type(exc).__name__)
        await asyncio.sleep(5)
