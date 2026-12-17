import hashlib
import json

from typing import Annotated, Literal, Self

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import get_session, verify_identity_designer, verify_identity_token
from api.v2.routes.web import _audit_web_admin
from core.executor import run_io
from database.models import Identity
from database.site_revision import bump_site_revision
from database.web_pack_settings import (
    PackOverrides,
    read_pack_overrides,
    read_variant_overrides,
    write_pack_overrides,
)
from services.web.pack_settings import load_settings_manifest, migrate_overrides, validate_overrides


router = APIRouter(prefix="/api/web/packs/{pack}")
_CONFLICT = "Настройки или версия набора изменились. Обновите форму."


class OptionsQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: Literal["pack", "variant", "block"]
    slug: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    variant_key: str | None = Field(default=None, alias="variantKey", pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")
    block_id: str | None = Field(default=None, alias="blockId", pattern=r"^[^\x00]{1,128}$")

    @model_validator(mode="after")
    def check_target(self) -> Self:
        """Не позволяет по неполному адресу записать настройки на другом уровне."""
        needs_page = self.scope != "pack"
        if (
            bool(self.slug) != needs_page
            or bool(self.variant_key) != needs_page
            or bool(self.block_id) != (self.scope == "block")
        ):
            raise ValueError("Для варианта укажите slug и variantKey, для блока добавьте blockId")
        return self


class OverridesPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: int = Field(ge=1)
    revision: str = Field(min_length=1, max_length=128)
    values: dict = Field(max_length=64)
    reset: list[str] = Field(default_factory=list, max_length=64)


class OverridesResponse(BaseModel):
    pack_id: str = Field(serialization_alias="packId")
    version: int
    revision: str
    values: dict


def _patch(schema: dict, scope: str, values: dict, patch: OverridesPatch) -> dict:
    """Сбрасывает только указанные поля и проверяет результат целиком."""
    resets = set(patch.reset)
    if len(resets) != len(patch.reset) or resets.intersection(patch.values):
        raise ValueError("Поле нельзя одновременно изменять и сбрасывать")
    if any(scope not in schema["fields"].get(key, {}).get("scopes", ()) for key in resets):
        raise ValueError("Настройка недоступна на выбранном уровне")
    merged = {key: value for key, value in values.items() if key not in resets}
    return validate_overrides(schema, scope, {**merged, **patch.values})


async def _manifest(pack: str) -> dict | None:
    """Читает проверенную схему активной установки вне цикла событий."""
    try:
        return await run_io(load_settings_manifest, pack)
    except ValueError as exc:
        raise HTTPException(409, "Схема настроек недоступна") from exc


async def _settings(
    pack: str,
    request: Request,
    response: Response,
    session: AsyncSession,
    *,
    target: OptionsQuery | None = None,
    identity_id: str | None = None,
    patch: OverridesPatch | None = None,
) -> OverridesResponse:
    """Разрешает одну область по установленной схеме и текущей сессии."""
    query = request.query_params
    if (target is None and (query or not identity_id)) or len(query) != len(query.multi_items()):
        raise HTTPException(422, "Некорректный адрес настроек")
    response.headers["Cache-Control"] = "private, no-store"
    scope = target.scope if target else "user"
    block_id = target.block_id if target and target.block_id else ""
    manifest = await _manifest(pack)
    if manifest is None:
        raise HTTPException(404, "Настройки набора не найдены")
    schema = manifest["settingsSchema"]
    version = schema["version"]
    if patch and patch.version != version:
        raise HTTPException(409, _CONFLICT)
    if target and target.slug and target.variant_key:
        types = {
            item["type"].strip()
            for item in manifest.get("elements", [])
            if isinstance(item, dict) and isinstance(item.get("type"), str)
        }
        state = await read_variant_overrides(
            session, pack, version, target.slug, target.variant_key, block_id, types, for_update=patch is not None
        )
        if state is None:
            if patch:
                raise HTTPException(
                    404,
                    "Сохраните блок набора на странице перед изменением его настроек"
                    if block_id
                    else "Вариант страницы не найден",
                )
            state = PackOverrides(1, {})
    else:
        state = await read_pack_overrides(session, pack, version, identity_id, for_update=patch is not None)

    def revision(row: PackOverrides) -> str:
        context = [
            pack,
            schema,
            target.model_dump() if target else identity_id,
            row.version,
            row.revision or row.values,
        ]
        return hashlib.sha256(json.dumps(context, sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    try:
        values = migrate_overrides(
            schema, scope, state.values, state.version, legacy=scope == "pack" and not state.revision
        )
    except ValueError as exc:
        raise HTTPException(409, "Не удалось перенести настройки на новую схему") from exc
    if patch:
        if patch.revision != revision(state):
            raise HTTPException(409, _CONFLICT)
        try:
            values = _patch(schema, scope, values, patch)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        state = await write_pack_overrides(session, pack, identity_id, block_id, state, version, values)
        if state is None or manifest != await _manifest(pack):
            raise HTTPException(409, _CONFLICT)
    return OverridesResponse(pack_id=pack, version=version, revision=revision(state), values=values)


@router.get("/options")
async def get_pack_options(
    pack: str,
    target: Annotated[OptionsQuery, Query()],
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> OverridesResponse:
    """Публичные переопределения набора, варианта или блока."""
    return await _settings(pack, request, response, session, target=target)


@router.post("/options")
async def save_pack_options(
    pack: str,
    target: Annotated[OptionsQuery, Query()],
    patch: OverridesPatch,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    designer: Annotated[Identity, Depends(verify_identity_designer)],
) -> OverridesResponse:
    """Меняет публичное оформление без записи личных значений в журнал."""
    result = await _settings(pack, request, response, session, target=target, patch=patch)
    await bump_site_revision(session)
    await _audit_web_admin(
        session,
        designer,
        "design.pack_settings",
        entity_type="pack",
        entity_id=pack,
        metadata={"scope": target.scope, "version": result.version},
    )
    return result


@router.get("/preferences")
async def get_pack_preferences(
    pack: str,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_identity_token)],
) -> OverridesResponse:
    """Личные переопределения владельца текущей сессии."""
    return await _settings(pack, request, response, session, identity_id=identity.id)


@router.post("/preferences")
async def save_pack_preferences(
    pack: str,
    patch: OverridesPatch,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_identity_token)],
) -> OverridesResponse:
    """Изменяет личные настройки без обновления публичной ревизии сайта."""
    return await _settings(pack, request, response, session, identity_id=identity.id, patch=patch)
