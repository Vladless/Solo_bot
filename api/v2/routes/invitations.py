from datetime import UTC, date, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.admin_permissions import require_admin_action
from api.depends import get_session, verify_identity_admin, verify_identity_token
from api.v2.schemas.invitation_contests import (
    AdminContest,
    ClientContestPage,
    ContestCreate,
    ContestStandingsPage,
    ContestVisibility,
)
from database.invitation_contests import (
    cancel_scheduled_contest,
    client_contest_page,
    client_contest_standings_page,
    contest_filters,
    contest_status,
    create_contest,
    finish_contest,
    set_contest_visibility,
)
from database.invitations import (
    InvitationAudience,
    InvitationFilters,
    InvitationKind,
    invitation_events,
    invitation_participants,
)
from database.models import Identity, InvitationContest
from database.users import get_billing_user_id_for_identity
from filters.permissions import PERM_ADS, PERM_USERS


Session = Annotated[AsyncSession, Depends(get_session)]


async def report_access(session: Session, identity: Annotated[Identity, Depends(verify_identity_admin)]) -> None:
    """Проверяет доступ к персональным данным источников."""
    await require_admin_action(session, identity, PERM_ADS, PERM_USERS)


router = APIRouter(dependencies=[Depends(report_access)])


client_router = APIRouter()
ContestId = Annotated[int, Path(ge=1, le=2**31 - 1)]


def admin_contest(contest: InvitationContest, now: datetime) -> AdminContest:
    """Показывает сохранённые условия и текущее состояние конкурса."""
    return AdminContest(
        id=contest.id,
        name=contest.name,
        starts_at=contest.starts_at,
        ends_at=contest.ends_at,
        kind=contest.kind,
        source_code=contest.source_code,
        show_leaderboard=contest.show_leaderboard,
        status=contest_status(contest, now=now),
    )


@router.get("/contests", response_model=list[AdminContest])
async def list_contests(session: Session):
    """Перечисляет конкурсы и их условия в админке."""
    contests = await session.scalars(
        select(InvitationContest)
        .where(InvitationContest.cancelled_at.is_(None))
        .order_by(InvitationContest.starts_at.desc(), InvitationContest.id.desc())
    )
    now = datetime.now(UTC)
    return [admin_contest(contest, now) for contest in contests]


@router.post("/contests", response_model=AdminContest, status_code=201)
async def start_contest(body: ContestCreate, session: Session):
    """Начинает или планирует розыгрыш для новых приглашённых."""
    try:
        contest = await create_contest(
            session,
            **body.model_dump(exclude={"creation_key"}),
            creation_key=str(body.creation_key) if body.creation_key else None,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return admin_contest(contest, datetime.now(UTC))


@router.post("/contests/{contest_id}/finish", response_model=AdminContest)
async def end_contest(contest_id: ContestId, session: Session):
    """Останавливает приём новых приглашений в розыгрыш."""
    try:
        contest = await finish_contest(session, contest_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if contest is None:
        raise HTTPException(404, "Розыгрыш не найден")
    return admin_contest(contest, datetime.now(UTC))


@router.patch("/contests/{contest_id}", response_model=AdminContest)
async def update_visibility(contest_id: ContestId, body: ContestVisibility, session: Session):
    """Настраивает доступ участников к общему рейтингу."""
    contest = await set_contest_visibility(session, contest_id, show_leaderboard=body.show_leaderboard)
    if contest is None:
        raise HTTPException(404, "Розыгрыш не найден")
    return admin_contest(contest, datetime.now(UTC))


@router.delete("/contests/{contest_id}", status_code=204)
async def remove_scheduled_contest(contest_id: ContestId, session: Session):
    """Снимает со старта запланированный конкурс."""
    try:
        removed = await cancel_scheduled_contest(session, contest_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not removed:
        raise HTTPException(404, "Розыгрыш не найден")
    return Response(status_code=204)


@client_router.get("", response_model=ClientContestPage)
async def my_contests(
    session: Session,
    identity: Annotated[Identity, Depends(verify_identity_token)],
    response: Response,
    limit: Annotated[int, Query(ge=1, le=20)] = 5,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    """Показывает личные счётчики и опубликованные рейтинги."""
    response.headers["Cache-Control"] = "private, no-store"
    user_id = await get_billing_user_id_for_identity(session, identity.id, identity.tg_id)
    return await client_contest_page(session, user_id, limit=limit, offset=offset)


@client_router.get("/{contest_id}/standings", response_model=ContestStandingsPage)
async def public_standings(
    contest_id: ContestId,
    session: Session,
    identity: Annotated[Identity, Depends(verify_identity_token)],
    response: Response,
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
    offset: Annotated[int, Query(ge=0, le=2**31 - 1)] = 0,
):
    """Возвращает страницу опубликованного рейтинга без личных данных."""
    response.headers["Cache-Control"] = "private, no-store"
    user_id = await get_billing_user_id_for_identity(session, identity.id, identity.tg_id)
    page = await client_contest_standings_page(session, contest_id, user_id=user_id, limit=limit, offset=offset)
    if page is None:
        raise HTTPException(404, "Рейтинг недоступен", headers={"Cache-Control": "private, no-store"})
    return page


async def report_filters(
    session: Session,
    contest_id: Annotated[int | None, Query(ge=1, le=2**31 - 1)] = None,
    kind: InvitationKind | None = None,
    audience: InvitationAudience | None = None,
    source_code: Annotated[str | None, Query(max_length=64)] = None,
    since: date | None = None,
    until: date | None = None,
) -> InvitationFilters:
    """Проверяет параметры выборки для экрана и выгрузки."""
    if contest_id is not None:
        if any(value is not None for value in (kind, audience, source_code, since, until)):
            raise HTTPException(422, "Для выбранного розыгрыша используются его сохранённые условия")
        contest = await session.get(InvitationContest, contest_id)
        if contest is None or contest.cancelled_at is not None:
            raise HTTPException(404, "Розыгрыш не найден")
        return contest_filters(contest)
    if since and until and since > until:
        raise HTTPException(422, "Начало периода должно быть не позже окончания")
    return InvitationFilters(kind, audience or "new", (source_code or "").strip() or None, since, until)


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
