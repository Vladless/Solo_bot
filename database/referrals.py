from sqlalchemy import and_, desc, func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.redis_cache import cache_delete, cache_delete_pattern, cache_get, cache_key, cache_set
from database.access.resolution import resolve_uid_cached, resolve_user_optional
from database.cache_purge import defer_purge, is_purge_pending
from database.invite_attribution import record_relationship_invitation
from database.models import Payment, Referral
from logger import logger
from settings.cache_config import REFERRAL_STATS_CACHE_TTL_SEC


async def _invalidate_referral_stats(session: AsyncSession, referrer_id: int) -> None:
    """Сбрасывает статистику пригласившего и вышестоящих участников его цепочки."""
    from core.settings.money_config import referral_stats_depth

    depth = referral_stats_depth()
    owners = {referrer_id}
    if depth > 1:
        ancestors = await session.execute(
            text("""
            WITH RECURSIVE ancestors(owner_id, level) AS (
                SELECT referrer_user_id, 2 FROM referrals WHERE referred_user_id = :referrer_id
                UNION
                SELECT r.referrer_user_id, a.level + 1
                FROM ancestors a JOIN referrals r ON r.referred_user_id = a.owner_id
                WHERE a.level < :depth
            )
            SELECT DISTINCT owner_id FROM ancestors
            """),
            {"referrer_id": referrer_id, "depth": depth},
        )
        owners.update(ancestors.scalars())
    keys = [cache_key("referral_stats", owner) for owner in owners]
    if not defer_purge(session, *keys):
        for key in keys:
            await cache_delete(key)


async def add_referral(session: AsyncSession, referred_legacy: int, referrer_legacy: int):
    ru = await resolve_user_optional(session, referred_legacy)
    rf = await resolve_user_optional(session, referrer_legacy)
    if ru is None or rf is None:
        return
    if ru.id == rf.id:
        logger.warning(f"⚠️ Попытка самореферала: {referred_legacy}")
        return

    stmt = insert(Referral).values(
        referred_user_id=ru.id,
        referrer_user_id=rf.id,
        referred_tg_id=ru.tg_id,
        referrer_tg_id=rf.tg_id,
    )
    await session.execute(stmt)
    from core.settings.money_config import MONEY_CONFIG

    await record_relationship_invitation(
        session,
        kind="referral",
        inviter_id=rf.id,
        invitee_id=ru.id,
        inviter_tg_id=rf.tg_id,
        new_only=MONEY_CONFIG.get("REFERRAL_REWARD_NEW_ONLY") is True,
    )
    await _invalidate_referral_stats(session, rf.id)
    await cache_delete_pattern("referral_top:*")
    await cache_delete_pattern("referral_rank:*")
    logger.info(f"✅ Добавлена реферальная связь: {ru.id} → {rf.id}")


async def get_referral_by_referred_id(session: AsyncSession, referred_legacy: int) -> dict | None:
    ru = await resolve_user_optional(session, referred_legacy)
    if ru is None:
        return None
    stmt = select(Referral).where(Referral.referred_user_id == ru.id)
    result = await session.execute(stmt)
    row = result.scalar_one_or_none()
    return dict(row.__dict__) if row else None


async def get_total_referrals(session: AsyncSession, referrer_legacy: int) -> int:
    ru = await resolve_user_optional(session, referrer_legacy)
    if ru is None:
        return 0
    stmt = select(func.count()).select_from(Referral).where(Referral.referrer_user_id == ru.id)
    result = await session.execute(stmt)
    return result.scalar()


async def get_active_referrals(session: AsyncSession, referrer_legacy: int) -> int:
    ru = await resolve_user_optional(session, referrer_legacy)
    if ru is None:
        return 0
    stmt = (
        select(func.count())
        .select_from(Referral)
        .where(
            and_(
                Referral.referrer_user_id == ru.id,
                Referral.reward_issued.is_(True),
            )
        )
    )
    result = await session.execute(stmt)
    return result.scalar()


async def mark_referral_reward_issued(session: AsyncSession, referred_legacy: int):
    ru = await resolve_user_optional(session, referred_legacy)
    if ru is None:
        return
    referrer_ids = await session.execute(
        update(Referral)
        .where(Referral.referred_user_id == ru.id)
        .values(reward_issued=True)
        .returning(Referral.referrer_user_id)
    )
    for rid in referrer_ids.scalars():
        await _invalidate_referral_stats(session, rid)


async def get_total_referral_bonus(session: AsyncSession, referrer_legacy: int, max_levels: int) -> float:
    """Суммирует фактически начисленные бонусы по всем уровням."""
    user = await resolve_user_optional(session, referrer_legacy)
    if user is None:
        return 0.0
    owner = Payment.user_id == user.id
    if user.tg_id is not None and user.tg_id > 0:
        owner |= and_(Payment.user_id.is_(None), Payment.tg_id == user.tg_id)
    total = await session.scalar(
        select(func.sum(Payment.amount)).where(owner, Payment.status == "success", Payment.payment_system == "referral")
    )
    return round(float(total or 0), 2)


async def get_referrals_by_level(session: AsyncSession, referrer_legacy: int, max_levels: int) -> dict:
    ru = await resolve_user_optional(session, referrer_legacy)
    if ru is None:
        return {}
    query = """
        WITH RECURSIVE referral_levels AS (
            SELECT referred_user_id, referrer_user_id, 1 AS level 
            FROM referrals 
            WHERE referrer_user_id = :referrer_user_id
            UNION
            SELECT r.referred_user_id, r.referrer_user_id, rl.level + 1
            FROM referrals r
            JOIN referral_levels rl ON r.referrer_user_id = rl.referred_user_id
            WHERE rl.level < :max_levels
        )
        SELECT level, 
               COUNT(*) AS level_count, 
               COUNT(CASE WHEN reward_issued THEN 1 END) AS active_level_count
        FROM referral_levels rl
        JOIN referrals r ON rl.referred_user_id = r.referred_user_id
        GROUP BY level
        ORDER BY level
    """
    result = await session.execute(
        text(query),
        {"referrer_user_id": ru.id, "max_levels": max_levels},
    )
    return {
        row["level"]: {
            "total": row["level_count"],
            "active": row["active_level_count"],
        }
        for row in result.mappings()
    }


async def get_referral_stats(session: AsyncSession, referrer_legacy: int):
    from core.settings.money_config import referral_stats_depth

    uid = await resolve_uid_cached(session, referrer_legacy)
    max_levels = referral_stats_depth()
    ckey = cache_key("referral_stats", uid) if uid is not None else None
    if ckey is not None and is_purge_pending(session, ckey):
        ckey = None
    if ckey is not None:
        entry = await cache_get(ckey)
        cached = entry.get("stats") if isinstance(entry, dict) and entry.get("depth") == max_levels else None
        if isinstance(cached, dict):
            levels = cached.get("referrals_by_level")
            if isinstance(levels, dict):
                try:
                    cached["referrals_by_level"] = {int(k): v for k, v in levels.items()}
                except (TypeError, ValueError):
                    pass
            return cached

    total_referrals = await get_total_referrals(session, referrer_legacy)
    active_referrals = await get_active_referrals(session, referrer_legacy)
    referrals_by_level = await get_referrals_by_level(session, referrer_legacy, max_levels)
    total_referral_bonus = await get_total_referral_bonus(session, referrer_legacy, max_levels)

    stats = {
        "total_referrals": total_referrals,
        "active_referrals": active_referrals,
        "referrals_by_level": referrals_by_level,
        "total_referral_bonus": total_referral_bonus,
    }
    if ckey is not None:
        await cache_set(ckey, {"depth": max_levels, "stats": stats}, REFERRAL_STATS_CACHE_TTL_SEC)
    return stats


async def get_user_referral_count(session: AsyncSession, legacy: int) -> int:
    ru = await resolve_user_optional(session, legacy)
    if ru is None:
        return 0
    result = await session.execute(select(func.count()).select_from(Referral).where(Referral.referrer_user_id == ru.id))
    return result.scalar_one() or 0


async def get_referral_position(session: AsyncSession, referral_count: int) -> int:
    ckey = cache_key("referral_rank", referral_count)
    cached = await cache_get(ckey)
    if cached is not None:
        try:
            return int(cached)
        except (TypeError, ValueError):
            pass
    subq = (
        select(Referral.referrer_user_id)
        .group_by(Referral.referrer_user_id)
        .having(func.count() > referral_count)
        .subquery()
    )
    query = select(func.count()).select_from(subq)
    result = await session.execute(query)
    count = result.scalar() or 0
    await cache_set(ckey, count + 1, REFERRAL_STATS_CACHE_TTL_SEC)
    return count + 1


async def get_top_referrals(session: AsyncSession, limit: int = 5):
    ckey = cache_key("referral_top", limit)
    cached = await cache_get(ckey)
    if isinstance(cached, list):
        return cached
    query = (
        select(Referral.referrer_user_id, func.count().label("referral_count"))
        .group_by(Referral.referrer_user_id)
        .order_by(desc("referral_count"))
        .limit(limit)
    )
    result = await session.execute(query)
    rows = [{"referrer_user_id": row.referrer_user_id, "referral_count": row.referral_count} for row in result.all()]
    await cache_set(ckey, rows, REFERRAL_STATS_CACHE_TTL_SEC)
    return rows
