import hashlib
import json

from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import WebOperation


def operation_digest(value: dict) -> str:
    """Фиксирует условия без сохранения телефона, купона и параметров платёжной формы."""
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(data.encode()).hexdigest()


async def get_operation(session: AsyncSession, identity_id: str, operation_id: str) -> WebOperation | None:
    """Читает последнее состояние команды текущей сессии без блокировки владельца."""
    return await session.scalar(
        select(WebOperation)
        .where(WebOperation.identity_id == identity_id, WebOperation.operation_id == operation_id)
        .execution_options(populate_existing=True)
    )


async def reserve_operation(
    session: AsyncSession, identity_id: str, operation_id: str, user_id: int, kind: str, target: str, request_hash: str
) -> bool:
    """Фиксирует право на единственное выполнение до обращения к внешней системе."""
    result = await session.execute(
        insert(WebOperation)
        .values(
            identity_id=identity_id,
            operation_id=operation_id,
            user_id=user_id,
            kind=kind,
            target=target,
            request_hash=request_hash,
            status="processing",
        )
        .on_conflict_do_nothing(index_elements=[WebOperation.identity_id, WebOperation.operation_id])
        .returning(WebOperation.operation_id)
    )
    acquired = result.scalar_one_or_none() is not None
    if acquired:
        await session.commit()
    return acquired


async def transition_operation(
    session: AsyncSession,
    identity_id: str,
    operation_id: str,
    previous: str,
    status: str,
    *,
    payment_status: str | None = None,
    result: dict | None = None,
    error_status: int | None = None,
    error_detail: str | dict | None = None,
) -> None:
    """Сохраняет переход в транзакции результата и не даёт опоздавшему опросу вернуть прежнее состояние."""
    values = {"status": status, "updated_at": datetime.now(UTC), "payment_status": payment_status}
    if result is not None:
        values["result"] = result
    if error_status is not None:
        values.update(error_status=error_status, error_detail=error_detail)
    await session.execute(
        update(WebOperation)
        .where(
            WebOperation.identity_id == identity_id,
            WebOperation.operation_id == operation_id,
            WebOperation.status == previous,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
