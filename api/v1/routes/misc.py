from fastapi import APIRouter, Depends, HTTPException, Path, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import get_session, verify_admin_token
from api.v1.routes.base_crud import generate_crud_router
from api.v1.schemas import (
    BlockedUserResponse,
    ManualBanResponse,
    NotificationResponse,
    PaymentResponse,
    TemporaryDataResponse,
    TrackingSourceResponse,
)
from database import get_all_tracking_sources, get_tracking_source_stats
from database.access.resolution import TelegramId, resolve_user_optional
from database.models import (
    Admin,
    BlockedUser,
    ManualBan,
    Notification,
    Payment,
    TemporaryData,
    TrackingSource,
)


router = APIRouter()

router.include_router(
    generate_crud_router(
        model=Payment,
        schema_response=PaymentResponse,
        schema_create=None,
        schema_update=None,
        identifier_field="id",
        enabled_methods=["get_all", "get_one", "delete"],
    ),
    prefix="/payments",
    tags=["Payments"],
    dependencies=[Depends(verify_admin_token)],
)


@router.get("/payments/by_tg_id/{tg_id}", response_model=list[PaymentResponse], tags=["Payments"])
async def get_payments_by_tg_id(
    tg_id: int = Path(...),
    admin: Admin = Depends(verify_admin_token),
    session: AsyncSession = Depends(get_session),
):
    u = await resolve_user_optional(session, TelegramId(tg_id))
    if u is None:
        raise HTTPException(status_code=404, detail="Payments not found")
    result = await session.execute(select(Payment).where(Payment.user_id == u.id))
    payments = result.scalars().all()
    if not payments:
        raise HTTPException(status_code=404, detail="Payments not found")
    return payments


router.include_router(
    generate_crud_router(
        model=Notification,
        schema_response=NotificationResponse,
        schema_create=None,
        schema_update=None,
        identifier_field="user_id",
        telegram_path_to_user_id=True,
        enabled_methods=["get_all", "get_one", "delete"],
    ),
    prefix="/notifications",
    tags=["Notifications"],
    dependencies=[Depends(verify_admin_token)],
)


router.include_router(
    generate_crud_router(
        model=ManualBan,
        schema_response=ManualBanResponse,
        schema_create=None,
        schema_update=None,
        identifier_field="user_id",
        parameter_name="tg_id",
        telegram_path_to_user_id=True,
        enabled_methods=["get_all", "get_one", "delete"],
    ),
    prefix="/manual-bans",
    tags=["Bans"],
    dependencies=[Depends(verify_admin_token)],
)

router.include_router(
    generate_crud_router(
        model=BlockedUser,
        schema_response=BlockedUserResponse,
        schema_create=None,
        schema_update=None,
        identifier_field="user_id",
        parameter_name="tg_id",
        telegram_path_to_user_id=True,
        enabled_methods=["get_all", "get_one", "delete"],
    ),
    prefix="/blocked-users",
    tags=["Bans"],
    dependencies=[Depends(verify_admin_token)],
)

router.include_router(
    generate_crud_router(
        model=TemporaryData,
        schema_response=TemporaryDataResponse,
        schema_create=None,
        schema_update=None,
        identifier_field="user_id",
        parameter_name="tg_id",
        telegram_path_to_user_id=True,
        enabled_methods=["get_all", "get_one", "delete"],
    ),
    prefix="/temporary-data",
    tags=["TemporaryData"],
    dependencies=[Depends(verify_admin_token)],
)

router.include_router(
    generate_crud_router(
        model=TrackingSource,
        schema_response=TrackingSourceResponse,
        schema_create=None,
        schema_update=None,
        identifier_field="id",
        enabled_methods=["delete"],
    ),
    prefix="/tracking-sources",
    tags=["TrackingSources"],
    dependencies=[Depends(verify_admin_token)],
)


@router.get(
    "/tracking-sources/", response_model=list[TrackingSourceResponse], dependencies=[Depends(verify_admin_token)]
)
async def list_tracking_sources(
    limit: int | None = Query(None, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
):
    """Возвращает рекламные источники с итоговыми показателями."""
    return await get_all_tracking_sources(session, limit=limit, offset=offset)


@router.get(
    "/tracking-sources/{code}", response_model=TrackingSourceResponse, dependencies=[Depends(verify_admin_token)]
)
async def get_tracking_source_with_stats(
    code: str,
    session: AsyncSession = Depends(get_session),
):
    """Возвращает подробную статистику рекламного источника."""
    stats = await get_tracking_source_stats(session, code)
    if stats is None:
        raise HTTPException(status_code=404, detail="Tracking source not found")
    return stats
