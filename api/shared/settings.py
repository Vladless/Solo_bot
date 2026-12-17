from collections.abc import Awaitable, Callable

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from database.settings_cache import SettingsCache


async def read_setting(
    key: str,
    session: AsyncSession,
    cache: SettingsCache,
    refresh_web_config: Callable[[AsyncSession], Awaitable[dict]],
) -> dict:
    """Читает актуальное значение сайта с метаданными из кеша."""
    if key == "WEB_CONFIG":
        web_config = await refresh_web_config(session)
        return {**(cache.get(key) or {"key": key}), "value": web_config}
    item = cache.get(key)
    if not item:
        raise HTTPException(status_code=404, detail="Setting not found")
    return item
