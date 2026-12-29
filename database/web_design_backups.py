from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from database.models.web import WebDesignBackup
from database.web_pack_release import capture_release, lock_release, restore_release


MANUAL_LIMIT = 10


def _site(session: AsyncSession) -> str:
    """Разделяет историю по схемам оформления сайта."""
    return session.info.get("site_schema") or "default"


def _history(session: AsyncSession):
    """Выбирает только копии текущего сайта."""
    return (
        select(WebDesignBackup)
        .where(WebDesignBackup.site == _site(session))
        .order_by(WebDesignBackup.created_at.desc(), WebDesignBackup.id.desc())
    )


async def list_backups(session: AsyncSession) -> list[dict]:
    """Возвращает список без загрузки содержимого копий."""
    rows = await session.scalars(_history(session))
    return [
        {
            "id": row.id,
            "createdAt": row.created_at.isoformat(),
            "automatic": row.automatic,
            "pages": row.pages,
            "flows": row.flows,
        }
        for row in rows
    ]


async def _store(session: AsyncSession, snapshot: dict, *, automatic: bool) -> str:
    """Хранит точку отмены отдельно от ручных копий."""
    history = _history(session).where(WebDesignBackup.automatic == automatic)
    expired = history.with_only_columns(WebDesignBackup.id).offset(0 if automatic else MANUAL_LIMIT - 1)
    await session.execute(
        delete(WebDesignBackup).where(WebDesignBackup.id.in_(expired)).execution_options(synchronize_session=False)
    )
    row = WebDesignBackup(
        site=_site(session),
        automatic=automatic,
        pages=len(snapshot["pages"]),
        flows=len(snapshot["flows"]),
        snapshot=snapshot,
    )
    session.add(row)
    await session.flush()
    return row.id


async def create_backup(session: AsyncSession) -> str:
    """Сохраняет страницы, варианты, сценарии и общие настройки наборов."""
    await lock_release(session)
    return await _store(session, await capture_release(session, None), automatic=False)


async def restore_backup(session: AsyncSession, backup_id: str) -> None:
    """Меняет конфигурацию и точку отмены в одной транзакции."""
    await lock_release(session)
    row = await session.scalar(
        _history(session)
        .where(WebDesignBackup.id == backup_id)
        .options(undefer(WebDesignBackup.snapshot))
        .with_for_update()
    )
    if row is None:
        raise LookupError("Копия не найдена или уже заменена.")
    current = await capture_release(session, None)
    await restore_release(session, None, current, row.snapshot)
    await _store(session, current, automatic=True)
