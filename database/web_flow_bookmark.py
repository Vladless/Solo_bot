import hashlib
import json
import uuid

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, case, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import Identity, WebFlow, WebFlowBookmark


BOOKMARK_LIFETIME = timedelta(hours=24)


@dataclass(frozen=True)
class BookmarkDocument:
    identity_id: str
    pack_id: str
    flow_id: str
    fingerprint: str
    nonce: str
    value: dict | None = field(repr=False)
    expires_at: datetime | None

    @property
    def revision(self) -> str:
        """Различает публикации, а также пустую, действующую и истёкшую закладки."""
        key = [self.identity_id, self.pack_id, self.flow_id, self.fingerprint, self.nonce, self.value is not None]
        return hashlib.sha256(json.dumps(key).encode()).hexdigest()

    async def save(self, session: AsyncSession, value: dict | None) -> "BookmarkDocument | None":
        """Заменяет или однократно снимает закладку, пока действует прочитанная ревизия."""
        if value is None and self.value is None:
            return None
        keys = {"identity_id": self.identity_id, "pack_id": self.pack_id, "flow_id": self.flow_id}
        if self.nonce:
            lock = select(WebFlowBookmark.revision).filter_by(**keys, revision=self.nonce).with_for_update()
            if await session.scalar(lock) is None:
                return None
            write = update(WebFlowBookmark).filter_by(**keys, revision=self.nonce)
            if self.value is not None:
                write = write.where(WebFlowBookmark.expires_at > datetime.now(UTC))
        else:
            owner = (
                select(Identity.id)
                .join(WebFlow, WebFlow.id == self.flow_id)
                .where(Identity.id == self.identity_id)
                .with_for_update(read=True, key_share=True)
            )
            if await session.scalar(owner) is None:
                return None
            write = insert(WebFlowBookmark).values(**keys).on_conflict_do_nothing()

        nonce = uuid.uuid4().hex
        expires_at = datetime.now(UTC) + BOOKMARK_LIFETIME if value is not None else None
        result = await session.execute(
            write.values(fingerprint=self.fingerprint, revision=nonce, value=value, expires_at=expires_at)
            .returning(WebFlowBookmark.revision)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            return None
        await cleanup_expired_bookmarks(session)
        return BookmarkDocument(**keys, fingerprint=self.fingerprint, nonce=nonce, value=value, expires_at=expires_at)


async def read_bookmark(
    session: AsyncSession, identity_id: str, pack_id: str, flow_id: str, fingerprint: str
) -> BookmarkDocument:
    """Читает только действующий шаг текущей публикации, не продлевая его срок."""
    keys = {"identity_id": identity_id, "pack_id": pack_id, "flow_id": flow_id}
    live = and_(WebFlowBookmark.fingerprint == fingerprint, WebFlowBookmark.expires_at > datetime.now(UTC))
    result = await session.execute(
        select(
            WebFlowBookmark.revision,
            case((live, WebFlowBookmark.value)),
            case((live, WebFlowBookmark.expires_at)),
        ).filter_by(**keys)
    )
    nonce, value, expires_at = result.one_or_none() or ("", None, None)
    if expires_at is not None and expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return BookmarkDocument(**keys, fingerprint=fingerprint, nonce=nonce, value=value, expires_at=expires_at)


async def cleanup_expired_bookmarks(session: AsyncSession, limit: int = 32) -> int:
    """Стирает истёкшие данные небольшой партией, сохраняя ревизии для защиты от повторов."""
    key = (WebFlowBookmark.identity_id, WebFlowBookmark.pack_id, WebFlowBookmark.flow_id)
    expired = (
        select(*key)
        .where(WebFlowBookmark.expires_at <= datetime.now(UTC))
        .order_by(WebFlowBookmark.expires_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    result = await session.execute(
        update(WebFlowBookmark)
        .where(tuple_(*key).in_(expired))
        .values(value=None, expires_at=None)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount
