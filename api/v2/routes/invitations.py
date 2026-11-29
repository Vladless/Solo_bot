from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from api.admin_permissions import require_admin_action
from api.depends import get_session, verify_identity_admin
from database.invitations import (
    InvitationAudience,
    InvitationFilters,
    InvitationKind,
    invitation_events,
    invitation_participants,
)
from database.models import Identity
from filters.permissions import PERM_ADS, PERM_USERS


Session = Annotated[AsyncSession, Depends(get_session)]


async def report_access(session: Session, identity: Annotated[Identity, Depends(verify_identity_admin)]) -> None:
    """Проверяет доступ к персональным данным источников."""
    await require_admin_action(session, identity, PERM_ADS, PERM_USERS)


router = APIRouter(dependencies=[Depends(report_access)])


def report_filters(
    kind: InvitationKind | None = None,
    audience: InvitationAudience = "new",
    source_code: Annotated[str | None, Query(max_length=64)] = None,
    since: date | None = None,
    until: date | None = None,
) -> InvitationFilters:
    """Проверяет параметры выборки для экрана и выгрузки."""
    if since and until and since > until:
        raise HTTPException(422, "Начало периода должно быть не позже окончания")
    return InvitationFilters(kind, audience, (source_code or "").strip() or None, since, until)


Filters = Annotated[InvitationFilters, Depends(report_filters)]


@router.get("")
async def invitation_report(
    session: Session,
    filters: Filters,
    view: Literal["participants", "events"] = "participants",
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
):
    """Возвращает страницу участников розыгрыша или подтверждённых приглашений."""
    query = invitation_participants(filters) if view == "participants" else invitation_events(filters)
    rows = (await session.execute(query.offset(offset).limit(limit + 1))).mappings().all()
    return {"items": [dict(row) for row in rows[:limit]], "has_more": len(rows) > limit}


@router.get("/export")
async def export_invitation_tickets(session: Session, filters: Filters):
    """Выгружает весь тираж по одному снимку выбранных приглашений."""
    result = await session.stream(invitation_participants(filters))

    async def content():
        try:
            yield "\ufeffinviter_user_id;unique_invitees;first_ticket;last_ticket;total_tickets\r\n"
            async for rows in result.mappings().partitions(500):
                yield "".join(
                    f"{row.inviter_id};{row.weight};{row.first_ticket};{row.last_ticket};{row.total_tickets}\r\n"
                    for row in rows
                )
        finally:
            await result.close()

    return StreamingResponse(
        content(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="invitation-tickets.csv"', "Cache-Control": "no-store"},
    )
