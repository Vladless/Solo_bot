import asyncio
import re

from itertools import chain

from sqlalchemy import event, inspect
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from core.executor import spawn
from core.redis_cache import cache_publish
from logger import logger


_TOPIC = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_-]*)+(?:@([1-9][0-9]{0,15}))?")
_PENDING = "resource_events"


def valid_resource_topic(topic: object) -> bool:
    """Пропускает только имена ресурсов и версии."""
    match = _TOPIC.fullmatch(topic) if isinstance(topic, str) else None
    return bool(match and (not match[1] or int(match[1]) <= 2**53 - 1))


def resource_channel(*, user_id: int | None = None, identity_id: str | None = None) -> str:
    """Разделяет каналы клиента и учётной записи."""
    if user_id is not None and identity_id is None:
        from database.access.resolution import UserId

        if type(user_id) in (int, UserId) and user_id > 0:
            return f"resources:user:{user_id}"
    if user_id is None and isinstance(identity_id, str) and identity_id:
        return f"resources:identity:{identity_id}"
    raise ValueError("Нужен один владелец события")


async def _publish(batch: dict[str, set[str]]) -> None:
    """Отправляет имена изменённых ресурсов после фиксации данных."""
    for channel, topics in batch.items():
        try:
            await cache_publish(channel, {"topics": sorted(topics)})
        except Exception as exc:
            logger.debug("[Resources] Ошибка отправки события ({})", type(exc).__name__)


def _schedule(batch: dict[str, set[str]]) -> bool:
    """Публикует в текущем цикле без ожидания Redis в транзакции."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    spawn(_publish(batch), name="notify-resource-changes")
    return True


def _committed(session: Session) -> None:
    """Переносит результат SAVEPOINT родителю, публикует только внешний COMMIT."""
    pending = session.info.get(_PENDING, {})
    tx = session.get_nested_transaction() or session.get_transaction()
    changes = pending.pop(tx, None)
    if not changes:
        return
    if tx.parent is not None:
        parent = pending.setdefault(tx.parent, {})
        for channel, topics in changes.items():
            parent.setdefault(channel, set()).update(topics)
        return
    _schedule(changes)


def _finished(session: Session, transaction: SessionTransaction) -> None:
    """Убирает несохранённые события при откате и закрытии сессии."""
    session.info.get(_PENDING, {}).pop(transaction, None)


def defer_resource_change(
    session: AsyncSession | Session,
    *topics: str,
    user_id: int | None = None,
    identity_id: str | None = None,
) -> bool:
    """Откладывает уведомление владельца до успешного коммита текущей записи."""
    if not topics or not all(map(valid_resource_topic, topics)):
        return False
    try:
        channel = resource_channel(user_id=user_id, identity_id=identity_id)
    except ValueError:
        return False
    if getattr(session, "commits_each_call", False) is True:
        return _schedule({channel: set(topics)})
    sync = getattr(session, "sync_session", session)
    if not isinstance(sync, Session):
        return False
    tx = sync.get_nested_transaction() or sync.get_transaction()
    if tx is None:
        return False
    if _PENDING not in sync.info:
        event.listen(sync, "after_commit", _committed)
        event.listen(sync, "after_transaction_end", _finished)
        sync.info[_PENDING] = {}
    pending = sync.info[_PENDING]
    pending.setdefault(tx, {}).setdefault(channel, set()).update(topics)
    return True


class ResourceSession(Session):
    """Отслеживает записи ORM только в сессиях приложения."""


async def write_resource_rows(session: AsyncSession, statement, user_column, topic: str) -> int:
    """Получает владельцев из RETURNING, если транзакция поддерживает события."""
    if (
        not isinstance(getattr(session, "sync_session", None), Session)
        and getattr(session, "commits_each_call", False) is not True
    ):
        result = await session.execute(statement)
        return getattr(result, "rowcount", 0) or 0
    owners = (await session.execute(statement.returning(user_column))).scalars().all()
    for uid in set(owners):
        defer_resource_change(session, topic, user_id=uid)
    return len(owners)


def _owners(row, field: str) -> tuple:
    """Возвращает загруженных владельцев до и после переноса записи."""
    return (vars(row).get(field), *inspect(row).attrs[field].history.deleted)


@event.listens_for(ResourceSession, "after_flush")
def _record_flush(session: Session, flush_context) -> None:
    """Берёт владельца из уже загруженных полей без дополнительных запросов."""
    from database.models import Gift, Key, Payment, User, WebNotification

    modified = (row for row in session.dirty if session.is_modified(row, include_collections=False))
    for row in chain(session.new, modified, session.deleted):
        fields = vars(row)
        if isinstance(row, User):
            if inspect(row).attrs.balance.history.has_changes():
                defer_resource_change(session, "core.balance", user_id=fields.get("id"))
            if inspect(row).attrs.trial.history.has_changes():
                defer_resource_change(session, "core.summary", user_id=fields.get("id"))
        elif isinstance(row, Key | Payment):
            topic = "core.subscriptions" if isinstance(row, Key) else "core.payments"
            for owner in _owners(row, "user_id"):
                defer_resource_change(session, topic, user_id=owner)
        elif isinstance(row, Gift):
            for owner in _owners(row, "sender_user_id"):
                defer_resource_change(session, "core.gifts", user_id=owner)
        elif isinstance(row, WebNotification):
            for owner in _owners(row, "identity_id"):
                defer_resource_change(session, "core.notifications", identity_id=owner)
