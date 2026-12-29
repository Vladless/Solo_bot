from datetime import UTC, datetime
from typing import Literal, get_args
from uuid import UUID

from sqlalchemy import case, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from database.invitations import InvitationFilters, InvitationKind, invitation_counts
from database.models import InvitationContest, TrackingSource, User


def _utc(value: datetime) -> datetime:
    """Нормализует сохранённый момент времени в UTC."""
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


def contest_status(
    contest: InvitationContest, *, now: datetime | None = None
) -> Literal["scheduled", "active", "finished"]:
    """Определяет статус конкурса по его серверным границам."""
    at = now or datetime.now(UTC)
    if at < _utc(contest.starts_at):
        return "scheduled"
    if contest.ends_at is not None and at >= _utc(contest.ends_at):
        return "finished"
    return "active"


async def _existing_creation(session: AsyncSession, key: str) -> InvitationContest | None:
    """Возвращает исходный конкурс либо сообщает об отмене запроса."""
    existing = await session.scalar(
        select(InvitationContest).where(InvitationContest.creation_key == key).execution_options(populate_existing=True)
    )
    if existing is not None and existing.cancelled_at is not None:
        raise ValueError("Запланированный конкурс уже отменён")
    return existing


async def _lock_contest(session: AsyncSession, contest_id: int) -> InvitationContest | None:
    """Блокирует конкурс для изменения администратором."""
    return await session.scalar(
        select(InvitationContest)
        .where(InvitationContest.id == contest_id, InvitationContest.cancelled_at.is_(None))
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def create_contest(
    session: AsyncSession,
    *,
    name: str,
    starts_at: datetime | None = None,
    ends_at: datetime | None = None,
    show_leaderboard: bool = False,
    kind: InvitationKind | None = None,
    source_code: str | None = None,
    creation_key: str | None = None,
) -> InvitationContest:
    """Создаёт конкурс с точными и неизменными условиями учёта."""
    if creation_key is not None:
        creation_key = str(UUID(str(creation_key)))
        existing = await _existing_creation(session, creation_key)
        if existing is not None:
            return existing
    name = name.strip()
    if not 1 <= len(name) <= 120:
        raise ValueError("Введите название длиной от 1 до 120 символов")
    if kind is not None and kind not in get_args(InvitationKind):
        raise ValueError("Неизвестный вид приглашения")
    if source_code is not None:
        source_code = source_code.strip()
        if not 1 <= len(source_code) <= 64:
            raise ValueError("Введите код UTM-источника длиной от 1 до 64 символов")
        source = await session.scalar(
            select(TrackingSource.id)
            .where(TrackingSource.code == source_code)
            .with_for_update(read=True, key_share=True)
        )
        if source is None:
            raise ValueError("UTM-источник не найден")
    for value in (starts_at, ends_at):
        if value is not None and value.utcoffset() is None:
            raise ValueError("Укажите часовой пояс начала и окончания конкурса")
    now = datetime.now(UTC)
    start = starts_at.astimezone(UTC) if starts_at is not None else now
    end = ends_at.astimezone(UTC) if ends_at is not None else None
    if end is not None and end <= start:
        raise ValueError("Окончание должно быть позже начала конкурса")
    statement = (
        insert(InvitationContest)
        .values(
            name=name,
            starts_at=start,
            ends_at=end,
            kind=kind,
            source_code=source_code,
            show_leaderboard=show_leaderboard,
            creation_key=creation_key,
        )
        .on_conflict_do_nothing(index_elements=[InvitationContest.creation_key])
        .returning(InvitationContest)
    )
    async with session.begin_nested():
        contest = await session.scalar(statement)
        if contest is None:
            existing = await _existing_creation(session, creation_key)
            if existing is None:
                raise ValueError("Запланированный конкурс уже отменён")
            return existing
        if start < now:
            raise ValueError("Начало конкурса уже прошло")
        return contest


async def finish_contest(session: AsyncSession, contest_id: int) -> InvitationContest | None:
    """Останавливает действующий конкурс в момент подтверждения."""
    contest = await _lock_contest(session, contest_id)
    if contest is None:
        return None
    now = datetime.now(UTC)
    state = contest_status(contest, now=now)
    if state == "scheduled":
        raise ValueError("Конкурс ещё не начался")
    if state == "active":
        contest.ends_at = now
        await session.flush()
    return contest


async def cancel_scheduled_contest(session: AsyncSession, contest_id: int) -> bool:
    """Снимает конкурс до старта и сохраняет ключ отменённого запроса."""
    contest = await _lock_contest(session, contest_id)
    if contest is None:
        return False
    now = datetime.now(UTC)
    if contest_status(contest, now=now) != "scheduled":
        raise ValueError("Отменить можно только конкурс, который ещё не начался")
    contest.cancelled_at = now
    await session.flush()
    return True


async def set_contest_visibility(
    session: AsyncSession, contest_id: int, *, show_leaderboard: bool
) -> InvitationContest | None:
    """Меняет доступность общей таблицы для участников."""
    contest = await _lock_contest(session, contest_id)
    if contest is not None:
        contest.show_leaderboard = show_leaderboard
        await session.flush()
    return contest


def contest_filters(contest: InvitationContest, *, now: datetime | None = None) -> InvitationFilters:
    """Берёт для отчёта условия сохранённого конкурса."""
    return InvitationFilters(
        kind=contest.kind,
        source_code=contest.source_code,
        contest_start=_utc(contest.starts_at),
        contest_end=_utc(contest.ends_at) if contest.ends_at else None,
        as_of=now or datetime.now(UTC),
    )


def _ranked_counts(c):
    """Вычисляет общие места и порядок страниц по полному составу участников."""
    return select(
        c.inviter_id,
        c.weight,
        func.rank().over(order_by=c.weight.desc()).label("rank"),
        func.row_number().over(order_by=(c.weight.desc(), c.inviter_id)).label("position"),
        func.sum(c.weight).over().label("total_invited"),
        func.count().over().label("participant_count"),
    ).subquery()


def _with_username_prefix(query, inviter_id):
    """Добавляет к готовому рейтингу только первые три символа логина."""
    prefix = func.substr(func.ltrim(func.trim(User.username), "@"), 1, 3)
    return query.outerjoin(User, User.id == inviter_id).add_columns(prefix.label("username_prefix"))


async def client_contest_standings_page(
    session: AsyncSession,
    contest_id: int,
    *,
    user_id: int | None,
    limit: int = 10,
    offset: int = 0,
    include_username_prefix: bool = False,
) -> dict | None:
    """Показывает страницу опубликованного рейтинга без полных логинов и ID."""
    contest = await session.scalar(
        select(InvitationContest)
        .where(
            InvitationContest.id == contest_id,
            InvitationContest.cancelled_at.is_(None),
            InvitationContest.show_leaderboard.is_(True),
        )
        .execution_options(populate_existing=True)
    )
    if contest is None:
        return None
    now = datetime.now(UTC)
    if contest_status(contest, now=now) == "scheduled":
        return {"name": contest.name, "items": [], "has_more": False}
    standing = _ranked_counts(invitation_counts(contest_filters(contest, now=now)).c).c
    query = (
        select(standing.rank, standing.weight.label("count"), (standing.inviter_id == user_id).label("is_me"))
        .order_by(standing.position)
        .offset(offset)
        .limit(limit + 1)
    )
    if include_username_prefix:
        query = _with_username_prefix(query, standing.inviter_id)
    rows = (await session.execute(query)).mappings().all()
    return {"name": contest.name, "items": [dict(row) for row in rows[:limit]], "has_more": len(rows) > limit}


async def contest_standings(
    session: AsyncSession,
    contest: InvitationContest,
    *,
    user_id: int | None,
    now: datetime | None = None,
    limit: int = 10,
    include_username_prefix: bool = False,
) -> dict:
    """Возвращает личный счётчик и разрешённую общую статистику."""
    at = now or datetime.now(UTC)
    empty_board = {"total_invited": 0, "participant_count": 0, "my_rank": None, "top": []}
    result = {"my_count": 0, "leaderboard": empty_board if contest.show_leaderboard else None}
    if contest_status(contest, now=at) == "scheduled":
        return result
    c = invitation_counts(contest_filters(contest, now=at)).c
    if not contest.show_leaderboard:
        if user_id is not None:
            result["my_count"] = int(await session.scalar(select(c.weight).where(c.inviter_id == user_id)) or 0)
        return result
    standing = _ranked_counts(c)
    query = (
        select(standing)
        .where(or_(standing.c.position <= limit, standing.c.inviter_id == user_id))
        .order_by(standing.c.position)
    )
    if include_username_prefix:
        query = _with_username_prefix(query, standing.c.inviter_id)
    rows = await session.execute(query)
    board = result["leaderboard"]
    for row in rows.mappings():
        is_me = row.inviter_id == user_id
        board["total_invited"] = int(row.total_invited)
        board["participant_count"] = row.participant_count
        if row.position <= limit:
            place = {"rank": row.rank, "count": row.weight, "is_me": is_me}
            if include_username_prefix:
                place["username_prefix"] = row.username_prefix
            board["top"].append(place)
        if is_me:
            result["my_count"] = row.weight
            board["my_rank"] = row.rank
    return result


async def has_client_contests(session: AsyncSession) -> bool:
    """Проверяет, есть ли розыгрыш в клиентском списке."""
    contests = select(InvitationContest.id).where(InvitationContest.cancelled_at.is_(None))
    return bool(await session.scalar(select(contests.exists())))


async def client_contest_page(
    session: AsyncSession,
    user_id: int | None,
    *,
    limit: int = 10,
    offset: int = 0,
    include_username_prefix: bool = False,
) -> dict:
    """Показывает страницу конкурсов с личным результатом на один момент."""
    at = datetime.now(UTC)
    model = InvitationContest
    scheduled = model.starts_at > at
    finished = model.ends_at <= at
    rows = list(
        await session.scalars(
            select(model)
            .where(model.cancelled_at.is_(None))
            .execution_options(populate_existing=True)
            .order_by(
                case((scheduled, 1), (finished, 2), else_=0),
                case((scheduled, model.starts_at)),
                case((finished, model.ends_at)).desc(),
                model.starts_at.desc(),
                model.id.desc(),
            )
            .offset(offset)
            .limit(limit + 1)
        )
    )
    items = []
    for contest in rows[:limit]:
        stats = await contest_standings(
            session, contest, user_id=user_id, now=at, include_username_prefix=include_username_prefix
        )
        items.append({
            "id": contest.id,
            "name": contest.name,
            "kind": contest.kind,
            "source_code": contest.source_code,
            "starts_at": _utc(contest.starts_at),
            "ends_at": _utc(contest.ends_at) if contest.ends_at else None,
            "status": contest_status(contest, now=at),
            **stats,
        })
    return {"items": items, "has_more": len(rows) > limit}
