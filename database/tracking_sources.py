from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from core.client_origin import normalize_campaign
from core.redis_cache import cache_get, cache_key, cache_set
from database.access.resolution import UserId, public_tg_id, resolve_user_optional
from database.cache_purge import defer_purge
from database.models import AuditEvent, TrackingSource, TrackingSourcePurchaseTotal, User
from database.tracking_reports import (
    get_all_tracking_sources as get_all_tracking_sources,
    get_tracking_source_stats as get_tracking_source_stats,
)
from database.users import set_source_if_empty, upsert_source_if_empty
from logger import logger
from settings.cache_config import START_UTM_EXISTS_TTL_SEC as UTM_EXISTS_TTL_SEC


async def is_known_tracking_source(session: AsyncSession, code: str) -> bool:
    """Проверяет существование кода рекламного источника."""
    if not code:
        return False
    key = cache_key("utm_exists", code)
    cached = await cache_get(key)
    if cached is not None:
        return bool(cached)
    exists = (
        await session.execute(select(1).select_from(TrackingSource).where(TrackingSource.code == code).limit(1))
    ).scalar_one_or_none() is not None
    await cache_set(key, bool(exists), UTM_EXISTS_TTL_SEC)
    return exists


async def attribute_source_if_known(
    session: AsyncSession, user_ref: int, code: str | None, *, on_signup: bool = False
) -> bool:
    """Заполняет пустой источник клиента известной рекламной меткой."""
    normalized = normalize_campaign(code)
    if not normalized or not await is_known_tracking_source(session, normalized):
        return False
    user = await resolve_user_optional(session, user_ref)
    if user is not None:
        return await set_source_if_empty(session, int(user.id), normalized, on_signup=on_signup)
    if not isinstance(user_ref, UserId) and int(user_ref) > 0:
        return await upsert_source_if_empty(session, int(user_ref), normalized)
    return False


async def create_tracking_source(
    session: AsyncSession,
    name: str,
    code: str,
    type_: str,
    created_by: int | None,
    **parameters: str | int | bool | None,
) -> TrackingSource | None:
    """Создаёт рекламную ссылку, если её код свободен."""
    stmt = (
        insert(TrackingSource)
        .values(name=name, code=code, type=type_, created_by=created_by, **parameters)
        .on_conflict_do_nothing(index_elements=[TrackingSource.code])
        .returning(TrackingSource)
    )
    source = (await session.execute(stmt)).scalar_one_or_none()
    if source is not None:
        defer_purge(session, cache_key("utm_exists", code))
        logger.info(f"🆕 Источник трафика {code} создан")
    return source


async def record_campaign_start(session: AsyncSession, code: str) -> bool:
    """Засчитывает запуск бота по известной рекламной ссылке."""
    source_id = await session.scalar(
        update(TrackingSource)
        .where(TrackingSource.code == code)
        .values(bot_starts=TrackingSource.bot_starts + 1)
        .returning(TrackingSource.id)
    )
    return source_id is not None


async def record_campaign_purchase(session: AsyncSession, user_id: UserId, category: str, amount: float) -> None:
    """Сохраняет расход в аудите клиента и в сводке его кампании."""
    if amount <= 0:
        return
    buyer = (
        await session.execute(
            select(User.source_code, User.identity_id, User.tg_id)
            .where(User.id == user_id, User.source_code.is_not(None))
            .with_for_update()
        )
    ).one_or_none()
    if buyer is None:
        return
    totals = TrackingSourcePurchaseTotal
    stmt = insert(totals).values(
        source_code=buyer.source_code,
        category=category,
        purchase_count=1,
        amount_rub=Decimal(str(amount)),
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[totals.source_code, totals.category],
            set_={
                "purchase_count": totals.purchase_count + 1,
                "amount_rub": totals.amount_rub + stmt.excluded.amount_rub,
            },
        )
    )
    session.add(
        AuditEvent(
            event_type=f"campaign_purchase_{category}",
            channel="system",
            path_or_handler=category,
            actor_identity_id=buyer.identity_id,
            actor_tg_id=public_tg_id(buyer.tg_id),
            entity_type="billing_user",
            entity_id=str(user_id),
            metadata_={"campaign": buyer.source_code, "amount": float(amount)},
        )
    )
