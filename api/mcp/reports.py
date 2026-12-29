import time

from datetime import timedelta

from sqlalchemy import func, select

from database.analytics import DOMAINS, StatsCtx
from database.models import (
    Coupon,
    CouponHold,
    CouponUsage,
    DailySubscriptionMetric,
    Gift,
    GiftUsage,
    Key,
    KeyTrafficHourly,
    Payment,
    Server,
    ServerSubgroup,
    SubscriptionEvent,
    Tariff,
    Ticket,
)
from database.timestamps import utc_now_naive
from filters.permissions import (
    PERM_CLUSTERS,
    PERM_COUPONS,
    PERM_GIFTS,
    PERM_KEY_VIEW,
    PERM_STATS,
    PERM_TARIFFS,
    PERM_USERS,
)

from .tools import Page, Period, Subscription, UserPage, resolve, rows, tool


async def report(session, query):
    """Ограничивает объём сводки."""
    return [dict(row) for row in (await session.execute(query.limit(100))).mappings()]


def since(args):
    """Возвращает начало скользящего периода."""
    return utc_now_naive() - timedelta(days=args.days)


@tool("reports", Period, PERM_STATS)
async def overview_report(session, args, actor):
    """Сводка показателей главной страницы за период."""
    return await DOMAINS["overview"](StatsCtx(session, args.days))


@tool("reports", Period, PERM_STATS)
async def revenue_report(session, args, actor):
    """Выручка, средний чек, платящие пользователи и успешность оплат."""
    return await DOMAINS["revenue"](StatsCtx(session, args.days))


@tool("reports", Period, PERM_STATS)
async def audience_report(session, args, actor):
    """Привлечение, источники регистраций и реферальная воронка."""
    return await DOMAINS["audience"](StatsCtx(session, args.days))


@tool("reports", Period, PERM_STATS)
async def payment_statuses(session, args, actor):
    """Число платежей по статусам и платёжным системам за период."""
    return await report(
        session,
        select(Payment.payment_system, Payment.status, func.count().label("count"))
        .where(Payment.created_at >= since(args))
        .group_by(Payment.payment_system, Payment.status)
        .order_by(func.count().desc()),
    )


@tool("reports", Period, PERM_STATS)
async def subscription_dynamics(session, args, actor):
    """Дневные снимки активных подписок, продлений и выручки."""
    metric = DailySubscriptionMetric
    return await report(
        session,
        select(
            metric.snapshot_date,
            metric.active,
            metric.created,
            metric.renewed,
            metric.expired,
            metric.deleted,
            metric.revenue_rub,
        )
        .where(metric.snapshot_date >= since(args).date() + timedelta(days=1))
        .order_by(metric.snapshot_date),
    )


@tool("reports", Period, PERM_STATS)
async def renewal_forecast(session, args, actor):
    """Число незамороженных подписок, истекающих в ближайшие N суток, по тарифам."""
    now = int(time.time() * 1000)
    return await report(
        session,
        select(Key.tariff_id, func.count().label("expiring"))
        .where(Key.is_frozen.is_not(True), Key.expiry_time > now, Key.expiry_time <= now + 86400000 * args.days)
        .group_by(Key.tariff_id)
        .order_by(func.count().desc()),
    )


@tool("diagnostics", Subscription, PERM_KEY_VIEW)
async def hourly_traffic(session, args, actor):
    """Последние 48 почасовых измерений трафика подписки."""
    client_id = await resolve(session, args)
    hourly = KeyTrafficHourly
    query = select(hourly.snapshot_hour, hourly.used_gb).where(hourly.client_id == client_id)
    return [
        dict(row) for row in (await session.execute(query.order_by(hourly.snapshot_hour.desc()).limit(48))).mappings()
    ]


@tool("diagnostics", Subscription, PERM_KEY_VIEW)
async def subscription_limits(session, args, actor):
    """Сравнить выбранные и текущие лимиты устройств и трафика."""
    client_id = await resolve(session, args)
    return (
        (
            await session.execute(
                select(
                    Key.selected_device_limit,
                    Key.current_device_limit,
                    Key.selected_traffic_limit,
                    Key.current_traffic_limit,
                    Key.last_tariff_change_at,
                ).where(Key.user_id == args.user_id, Key.client_id == client_id)
            )
        )
        .mappings()
        .first()
    )


@tool("diagnostics", UserPage, PERM_KEY_VIEW)
async def subscription_events(session, args, actor):
    """Хронология операций с подписками пользователя."""
    event = SubscriptionEvent
    return await rows(
        session,
        select(
            event.created_at,
            event.event_type,
            event.tariff_id,
            event.duration_days,
            event.was_expired,
            event.expiry_time,
        )
        .where(event.user_id == args.user_id)
        .order_by(event.id.desc()),
        args,
    )


@tool("diagnostics", Subscription, PERM_KEY_VIEW)
async def expiry_notifications(session, args, actor):
    """Проверить отметки об уведомлениях перед окончанием подписки."""
    client_id = await resolve(session, args)
    return (
        (
            await session.execute(
                select(Key.notified, Key.notified_24h).where(Key.user_id == args.user_id, Key.client_id == client_id)
            )
        )
        .mappings()
        .first()
    )


@tool("catalog", Page, PERM_CLUSTERS)
async def list_clusters(session, args, actor):
    """Количество включённых и всех серверов по кластерам."""
    return await rows(
        session,
        select(
            Server.cluster_name,
            func.count().label("total"),
            func.count().filter(Server.enabled.is_(True)).label("enabled"),
        )
        .group_by(Server.cluster_name)
        .order_by(Server.cluster_name),
        args,
    )


@tool("catalog", Page, PERM_CLUSTERS, PERM_TARIFFS)
async def server_tariff_groups(session, args, actor):
    """Привязки серверов к тарифным подгруппам."""
    return await rows(
        session,
        select(ServerSubgroup.server_id, ServerSubgroup.group_code, ServerSubgroup.subgroup_title).order_by(
            ServerSubgroup.id
        ),
        args,
    )


@tool("catalog", Page, PERM_TARIFFS)
async def tariff_groups(session, args, actor):
    """Диапазон базовых цен и число активных тарифов по группам."""
    return await rows(
        session,
        select(
            Tariff.group_code,
            func.count().label("active"),
            func.min(Tariff.price_rub).label("min_rub"),
            func.max(Tariff.price_rub).label("max_rub"),
        )
        .where(Tariff.is_active.is_(True))
        .group_by(Tariff.group_code)
        .order_by(Tariff.group_code),
        args,
    )


@tool("catalog", Page, PERM_TARIFFS, PERM_STATS)
async def tariff_popularity(session, args, actor):
    """Распределение действующих подписок по тарифам."""
    return await rows(
        session,
        select(Key.tariff_id, func.count().label("active"))
        .where(Key.is_frozen.is_not(True), Key.expiry_time > int(time.time() * 1000))
        .group_by(Key.tariff_id)
        .order_by(func.count().desc(), Key.tariff_id),
        args,
    )


@tool("coupons", Page, PERM_COUPONS)
async def coupon_inventory(session, args, actor):
    """Размер скидок и расход лимитов без самих кодов."""
    return await rows(
        session,
        select(
            Coupon.id,
            Coupon.amount,
            Coupon.percent,
            Coupon.days,
            Coupon.usage_limit,
            Coupon.usage_count,
            Coupon.is_used,
            Coupon.new_users_only,
        ).order_by(Coupon.id.desc()),
        args,
    )


@tool("coupons", Period, PERM_COUPONS)
async def coupon_activity(session, args, actor):
    """Использования купонов по ID за период."""
    return await report(
        session,
        select(CouponUsage.coupon_id, func.count().label("uses"))
        .where(CouponUsage.used_at >= since(args))
        .group_by(CouponUsage.coupon_id)
        .order_by(func.count().desc()),
    )


@tool("coupons", Page, PERM_COUPONS)
async def coupon_reservations(session, args, actor):
    """Число резервов и дата старейшего резерва по купонам."""
    return await rows(
        session,
        select(CouponHold.coupon_id, func.count().label("holds"), func.min(CouponHold.created_at).label("oldest"))
        .group_by(CouponHold.coupon_id)
        .order_by(CouponHold.coupon_id),
        args,
    )


@tool("gifts", Period, PERM_GIFTS)
async def gift_stats(session, args, actor):
    """Созданные подарки по сроку и признаку использования."""
    return await report(
        session,
        select(Gift.selected_months, Gift.is_used, func.count().label("count"))
        .where(Gift.created_at >= since(args))
        .group_by(Gift.selected_months, Gift.is_used)
        .order_by(Gift.selected_months),
    )


@tool("gifts", Period, PERM_GIFTS)
async def gift_redemptions(session, args, actor):
    """Дневная динамика активаций подарков."""
    day = func.date(GiftUsage.used_at)
    return await report(
        session,
        select(day.label("day"), func.count().label("activations"))
        .where(GiftUsage.used_at >= since(args))
        .group_by(day)
        .order_by(day),
    )


@tool("gifts", UserPage, PERM_GIFTS, PERM_USERS)
async def sent_gifts(session, args, actor):
    """Отправленные пользователем подарки без ссылок и данных получателя."""
    from .tools import reference

    items = await rows(
        session,
        select(Gift.gift_id, Gift.created_at, Gift.expiry_time, Gift.selected_months, Gift.is_used, Gift.is_unlimited)
        .where(Gift.sender_user_id == args.user_id)
        .order_by(Gift.created_at.desc(), Gift.gift_id),
        args,
    )
    for item in items:
        item["gift_ref"] = reference(item.pop("gift_id"))
    return items


@tool("support", Period, PERM_STATS)
async def ticket_queue(session, args, actor):
    """Число обращений по статусу и приоритету за период."""
    return await report(
        session,
        select(Ticket.status, Ticket.priority, func.count().label("count"))
        .where(Ticket.created_at >= since(args))
        .group_by(Ticket.status, Ticket.priority)
        .order_by(func.count().desc()),
    )


@tool("support", Period, PERM_STATS)
async def ticket_sources(session, args, actor):
    """Количество обращений по каналам и категориям."""
    return await report(
        session,
        select(Ticket.source, Ticket.category, func.count().label("count"))
        .where(Ticket.created_at >= since(args))
        .group_by(Ticket.source, Ticket.category)
        .order_by(func.count().desc()),
    )


@tool("support", Period, PERM_STATS)
async def support_ratings(session, args, actor):
    """Распределение оценок по обращениям, открытым за период."""
    return await report(
        session,
        select(Ticket.rating, func.count().label("count"))
        .where(Ticket.created_at >= since(args), Ticket.rating.is_not(None))
        .group_by(Ticket.rating)
        .order_by(Ticket.rating),
    )
