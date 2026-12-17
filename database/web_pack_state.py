import hashlib
import json
import uuid

from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import WebPackState


@dataclass(frozen=True)
class StateDocument:
    identity_id: str
    pack_id: str
    model: str
    schema_hash: str
    nonce: str
    snapshots: list[dict]

    @property
    def revision(self) -> str:
        """Привязывает ревизию к владельцу и схеме даже до первой записи."""
        key = [self.identity_id, self.pack_id, self.model, self.schema_hash, self.nonce]
        return hashlib.sha256(json.dumps(key).encode()).hexdigest()

    def value(self, default: object) -> object:
        """Возвращает только значение для текущей версии схемы."""
        return next((row["value"] for row in self.snapshots if row["hash"] == self.schema_hash), default)

    async def save(self, session: AsyncSession, value: object | None) -> "StateDocument | None":
        """Сохраняет одну версию для отката, при сбросе стирает обе и меняет ревизию."""
        keys = {"identity_id": self.identity_id, "pack_id": self.pack_id, "model": self.model}
        if self.nonce:
            write = update(WebPackState).filter_by(**keys, revision=self.nonce)
        else:
            write = insert(WebPackState).values(**keys).on_conflict_do_nothing()
        snapshots = []
        if value is not None:
            previous = [row for row in self.snapshots if row["hash"] != self.schema_hash]
            snapshots = [{"hash": self.schema_hash, "value": value}, *previous[:1]]
        nonce = uuid.uuid4().hex
        result = await session.execute(
            write.values(revision=nonce, snapshots=snapshots).returning(WebPackState.revision)
        )
        if result.scalar_one_or_none() is None:
            return None
        return StateDocument(self.identity_id, self.pack_id, self.model, self.schema_hash, nonce, snapshots)


async def read_state(
    session: AsyncSession, identity_id: str, pack_id: str, model: str, schema_hash: str
) -> StateDocument:
    """Читает данные текущего владельца без блокировки его учётной записи."""
    row = (
        await session.execute(
            select(WebPackState.revision, WebPackState.snapshots).filter_by(
                identity_id=identity_id, pack_id=pack_id, model=model
            )
        )
    ).one_or_none()
    return StateDocument(
        identity_id, pack_id, model, schema_hash, row.revision if row else "", row.snapshots if row else []
    )
