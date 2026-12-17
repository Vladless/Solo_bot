import hashlib
import json

from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import (
    WebPageVariant,
    WebTheme as WebThemeModel,
)
from database.web_default_seed import active_page_variant_query
from services.web.pack_archive import MAX_ARCHIVE_BYTES
from services.web.pack_exchange import PackExchange, block_slugs, inspect_pack_exchange, screen_ids


def inspect_upload(upload: UploadFile) -> PackExchange:
    """Ограничивает размер загруженного архива до его проверки."""
    if upload.size is not None and upload.size > MAX_ARCHIVE_BYTES:
        raise HTTPException(413, "Размер архива превышает 128 МиБ")
    with TemporaryDirectory() as directory:
        archive = Path(directory) / "upload.zip"
        size = 0
        with archive.open("wb") as target:
            while chunk := upload.file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_ARCHIVE_BYTES:
                    raise HTTPException(413, "Размер архива превышает 128 МиБ")
                target.write(chunk)
        return inspect_pack_exchange(archive, upload.filename or "Набор")


def _matching(rows: object, key: str, selected: set[str]) -> dict:
    """Возвращает только замещаемые записи из текущих настроек."""
    if not isinstance(rows, list):
        return {}
    result = {}
    for row in rows:
        if isinstance(row, dict):
            name = str(row.get(key) or "").strip()
            if name in selected:
                result[name] = row
    return result


async def exchange_impact(session: AsyncSession, pack: PackExchange, *, lock: bool = False) -> dict:
    """Определяет замены в активном варианте без создания страниц при просмотре."""
    slugs = block_slugs(pack.blueprints)
    ids = screen_ids(pack.wiring)
    variant_id = None
    tokens = {}
    if pack.blueprints or pack.wiring:
        query = active_page_variant_query("landing").with_only_columns(WebPageVariant.id, WebPageVariant.theme_tokens)
        current = (await session.execute(query.with_for_update() if lock else query)).first()
        if current:
            variant_id, tokens = current.id, current.theme_tokens or {}
        else:
            legacy = select(WebThemeModel.tokens).where(WebThemeModel.page_slug == "landing")
            tokens = (await session.execute(legacy.with_for_update() if lock else legacy)).scalar_one_or_none() or {}
        if lock:
            active_id = (await session.execute(query.with_only_columns(WebPageVariant.id))).scalar_one_or_none()
            if active_id != variant_id:
                raise HTTPException(409, "Активный вариант страницы изменился. Проверьте архив ещё раз.")

    blocks = _matching(tokens.get("customElementBlueprints"), "slug", slugs)
    wiring = tokens.get("customPackWiring")
    screens = _matching(wiring.get("screens") if isinstance(wiring, dict) else None, "id", ids)
    state = [pack.report["fingerprint"], pack.report["name"], variant_id, blocks, screens]
    revision = hashlib.sha256(json.dumps(state, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {
        "addBlocks": len(slugs) - len(blocks),
        "replaceBlocks": len(blocks),
        "addScreens": len(ids) - len(screens),
        "replaceScreens": len(screens),
        "revision": revision,
    }
