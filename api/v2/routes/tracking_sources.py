from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.admin_permissions import admin_action_capabilities, require_admin_action
from api.depends import get_session, verify_identity_admin
from api.v2.schemas import TrackingSourceResponse
from core.client_origin import TRACKING_SUFFIX_PATTERN, UTM_FIELDS
from database.models import Identity, TrackingSource, User
from database.tracking_journeys import get_source_journey, get_source_journeys
from database.tracking_sources import create_tracking_source, get_tracking_source_stats
from database.users import exclude_shadow_placeholders, set_source_if_empty
from filters.permissions import PERM_ADS, PERM_KEY_VIEW, PERM_USERS
from services.user_audit import record_admin_user_event


router = APIRouter()
AdminIdentity = Annotated[Identity, Depends(verify_identity_admin)]
DatabaseSession = Annotated[AsyncSession, Depends(get_session)]
SourceName = Annotated[str, StringConstraints(min_length=1, max_length=128)]
UtmValue = Annotated[str, StringConstraints(max_length=64)]
JourneyLimit = Annotated[int, Query(ge=1, le=50)]
JourneyOffset = Annotated[int, Query(ge=0, le=2**63 - 1)]


class JourneyEvent(BaseModel):
    at: datetime
    kind: str
    channel: str | None
    result: str
    label: str
    destination: str | None
    amount: float | None


class JourneyClient(BaseModel):
    user_id: int
    username: str | None
    first_name: str | None
    assigned_at: datetime | None
    assigned_at_estimated: bool
    source_on_signup: bool | None
    trial_used: bool
    trial_at: datetime | None
    first_paid_at: datetime | None
    payment_count: int
    paid_amount: float
    last_action: JourneyEvent | None


class JourneyEventPage(BaseModel):
    items: list[JourneyEvent]
    has_more: bool


class JourneyClientPage(BaseModel):
    items: list[JourneyClient]
    has_more: bool
    can_open_profile: bool


class SourceParameters(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    new_only: bool = False
    inviter_user_id: int | None = Field(default=None, ge=1, le=2**63 - 1)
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


@router.get("/{code}/journeys", response_model=JourneyClientPage)
async def source_journeys(
    code: str,
    identity: AdminIdentity,
    session: DatabaseSession,
    limit: JourneyLimit = 20,
    offset: JourneyOffset = 0,
    q: Annotated[str | None, Query(max_length=128)] = None,
):
    """Показывает привлечённых клиентов и события после назначения метки."""
    await require_admin_action(session, identity, PERM_ADS, PERM_USERS)
    page = await get_source_journeys(session, code, limit=limit, offset=offset, q=q)
    if page is None:
        raise HTTPException(404, "Рекламная ссылка не найдена")
    permissions = await admin_action_capabilities(session, identity, {"can_open_profile": (PERM_KEY_VIEW,)})
    return {**page, **permissions}


@router.get("/{code}/journeys/{user_id}", response_model=JourneyEventPage)
async def source_journey(
    code: str,
    user_id: Annotated[int, Path(gt=0, le=2**63 - 1)],
    identity: AdminIdentity,
    session: DatabaseSession,
    limit: JourneyLimit = 20,
    offset: JourneyOffset = 0,
):
    """Показывает путь одного клиента по закреплённому источнику."""
    await require_admin_action(session, identity, PERM_ADS, PERM_USERS)
    journey = await get_source_journey(session, code, user_id, limit=limit, offset=offset)
    if journey is None:
        raise HTTPException(404, "Клиент с таким источником не найден")
    return journey


async def validate_inviter(session: AsyncSession, identity: Identity, inviter_id: int | None) -> None:
    """Проверяет право назначать участника и существование клиента."""
    await require_admin_action(session, identity, PERM_ADS, PERM_USERS)
    if inviter_id is not None and not await session.scalar(
        select(User.id)
        .where(User.id == inviter_id, User.is_bot.is_not(True), exclude_shadow_placeholders())
        .with_for_update(read=True, key_share=True)
    ):
        raise HTTPException(422, "Клиент с таким ID не найден")


@router.post("", response_model=TrackingSourceResponse, status_code=201)
async def create_source(body: SourceCreate, identity: AdminIdentity, session: DatabaseSession):
    """Создаёт рекламную ссылку с параметрами кампании."""
    await require_admin_action(session, identity, PERM_ADS)
    if body.inviter_user_id is not None:
        await validate_inviter(session, identity, body.inviter_user_id)
    source = await create_tracking_source(
        session,
        body.name,
        f"utm_{body.code}",
        "utm",
        identity.tg_id,
        **body.model_dump(include={*UTM_FIELDS, "new_only", "inviter_user_id"}),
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
    if "inviter_user_id" in body.model_fields_set and body.inviter_user_id != source.inviter_user_id:
        await validate_inviter(session, identity, body.inviter_user_id)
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
        if await set_source_if_empty(session, user_id, source):
            await record_admin_user_event(
                session,
                identity=identity,
                user_id=user_id,
                event_type="admin_user_source_assigned",
                path="/tracking-sources/assign",
                metadata={"campaign": source},
            )
    elif user.source_code != source:
        raise HTTPException(409, "За клиентом уже закреплён другой источник")
    return Response(status_code=204)
