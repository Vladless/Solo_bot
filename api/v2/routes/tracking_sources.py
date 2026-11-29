from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.admin_permissions import require_admin_action
from api.depends import get_session, verify_identity_admin
from api.v2.schemas import TrackingSourceResponse
from core.client_origin import TRACKING_SUFFIX_PATTERN, UTM_FIELDS
from database.models import Identity, TrackingSource, User
from database.tracking_sources import create_tracking_source, get_tracking_source_stats
from database.users import exclude_shadow_placeholders, set_source_if_empty
from filters.permissions import PERM_ADS, PERM_USERS


router = APIRouter()
AdminIdentity = Annotated[Identity, Depends(verify_identity_admin)]
DatabaseSession = Annotated[AsyncSession, Depends(get_session)]
SourceName = Annotated[str, StringConstraints(min_length=1, max_length=128)]
UtmValue = Annotated[str, StringConstraints(max_length=64)]


class SourceParameters(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    utm_source: UtmValue | None = None
    utm_medium: UtmValue | None = None
    utm_campaign: UtmValue | None = None
    utm_content: UtmValue | None = None
    utm_term: UtmValue | None = None

    @field_validator(*UTM_FIELDS)
    @classmethod
    def empty_to_none(cls, value: str | None) -> str | None:
        return value or None


class SourceCreate(SourceParameters):
    name: SourceName
    code: str = Field(pattern=TRACKING_SUFFIX_PATTERN)


class SourceUpdate(SourceParameters):
    name: SourceName | None = None

    @field_validator("name")
    @classmethod
    def require_name(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("Введите название ссылки")
        return value


@router.post("", response_model=TrackingSourceResponse, status_code=201)
async def create_source(body: SourceCreate, identity: AdminIdentity, session: DatabaseSession):
    """Создаёт рекламную ссылку с параметрами кампании."""
    await require_admin_action(session, identity, PERM_ADS)
    source = await create_tracking_source(
        session,
        body.name,
        f"utm_{body.code}",
        "utm",
        identity.tg_id,
        **body.model_dump(include=set(UTM_FIELDS)),
    )
    if source is None:
        raise HTTPException(409, "Этот код ссылки уже занят")
    return source


@router.patch("/{code}", response_model=TrackingSourceResponse)
async def update_source(code: str, body: SourceUpdate, identity: AdminIdentity, session: DatabaseSession):
    """Обновляет параметры кампании, сохраняя код ссылки."""
    await require_admin_action(session, identity, PERM_ADS)
    source = await session.scalar(select(TrackingSource).where(TrackingSource.code == code).with_for_update())
    if source is None:
        raise HTTPException(404, "Рекламная ссылка не найдена")
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(source, field, value)
    await session.flush()
    return await get_tracking_source_stats(session, code)


@router.put("/{code}/users/{user_id}", status_code=204)
async def assign_source(
    code: str, user_id: Annotated[int, Path(gt=0, le=2**63 - 1)], identity: AdminIdentity, session: DatabaseSession
):
    """Закрепляет источник за существующим клиентом без метки."""
    await require_admin_action(session, identity, PERM_ADS, PERM_USERS)
    source = await session.scalar(
        select(TrackingSource.code).where(TrackingSource.code == code).with_for_update(read=True, key_share=True)
    )
    if source is None:
        raise HTTPException(404, "Рекламная ссылка не найдена")
    user = await session.scalar(
        select(User)
        .where(User.id == user_id, User.is_bot.is_not(True), exclude_shadow_placeholders())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if user is None:
        raise HTTPException(404, "Клиент с таким ID не найден")
    if user.source_code is None:
        await set_source_if_empty(session, user_id, source)
    elif user.source_code != source:
        raise HTTPException(409, "За клиентом уже закреплён другой источник")
    return Response(status_code=204)
