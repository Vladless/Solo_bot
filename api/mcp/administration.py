import time

from decimal import Decimal
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import func, select

from api.shared.modules_state import available_module_names, module_state, read_local_module_version
from core.executor import run_io
from database.models import (
    Admin,
    AuditEvent,
    Key,
    ManualBan,
    News,
    Payment,
    Referral,
    ScheduledBroadcast,
    Server,
    Tariff,
    Ticket,
    TrackingSource,
    TrackingSourcePurchaseTotal,
    User,
    WebBlock,
    WebCustomElementBuild,
    WebErrorReport,
    WebFlow,
    WebFlowEvent,
    WebPackRelease,
    WebPage,
    WebPageVariant,
    WebPageView,
)
from database.timestamps import utc_now_naive
from filters import permissions as perm
from utils.modules_manager import manager

from .tools import (
    Arguments,
    Change,
    Confirmed,
    Owner,
    Page,
    TariffID,
    UserPage,
    checked_key,
    payment_query,
    reference,
    rows,
    tool,
)


ID = Annotated[int, Field(gt=0, le=2147483647)]
ResourceID = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,36}$")]


@tool("modules", Arguments, perm.PERM_MODULES)
async def list_modules(session, args, actor):
    """Показать установленные модули, версии и состояние без запуска."""

    def snapshot():
        return [
            {
                **module_state(name),
                "available": manager.is_installed_and_available(name),
                "version": read_local_module_version(name),
            }
            for name in available_module_names()
        ]

    return await run_io(snapshot)


class ModuleCommand(Confirmed):
    module_name: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,63}$")
    action: Literal["start", "stop", "restart"]


@tool("module_control", ModuleCommand, perm.PERM_MODULES, write=True, full=True)
async def control_module(session, args, actor):
    """Запустить, остановить или перезапустить установленный модуль."""
    from api.v2.routes.modules import (
        ModuleAction,
        control_module as control,
    )

    if args.module_name not in await run_io(available_module_names):
        raise HTTPException(404)
    return await control(args.module_name, ModuleAction(action=args.action), actor)


@tool("operations", Arguments, perm.PERM_MANAGEMENT, full=True)
async def system_status(session, args, actor):
    """Проверить БД, режим обслуживания и версию API."""
    from core.settings.management_config import MANAGEMENT_CONFIG
    from settings.config import API_VERSION

    return {
        "database": await session.scalar(select(1)) == 1,
        "maintenance": bool(MANAGEMENT_CONFIG.get("MAINTENANCE_ENABLED")),
        "api_version": API_VERSION,
    }


@tool("settings_view", Arguments, perm.PERM_SETTINGS, full=True)
async def settings_switches(session, args, actor):
    """Показать только логические переключатели управления ботом."""
    from core.settings.management_config import MANAGEMENT_CONFIG

    return {key: value for key, value in MANAGEMENT_CONFIG.items() if isinstance(value, bool)}


class Switch(Confirmed):
    enabled: bool


@tool("maintenance", Switch, perm.PERM_MANAGEMENT, write=True, full=True)
async def set_maintenance(session, args, actor):
    """Установить режим обслуживания, сохранив прочие параметры."""
    from core.settings.management_config import MANAGEMENT_SETTING_KEY, update_management_config
    from database.models import Setting

    config = await session.scalar(select(Setting).where(Setting.key == MANAGEMENT_SETTING_KEY).with_for_update())
    current = dict(config.value or {}) if config else {}
    await update_management_config(session, {**current, "MAINTENANCE_ENABLED": args.enabled})
    return {"maintenance": args.enabled}


@tool("user_admin", Page, perm.PERM_USERS, full=True)
async def recent_users(session, args, actor):
    """Последние зарегистрированные клиенты без контактных данных."""
    from database.users import exclude_shadow_placeholders

    return await rows(
        session,
        select(User.id.label("user_id"), User.username, User.trial, User.created_at)
        .where(exclude_shadow_placeholders())
        .order_by(User.created_at.desc(), User.id.desc()),
        args,
    )


@tool("user_admin", Page, perm.PERM_USER_BAN)
async def list_bans(session, args, actor):
    """Ручные блокировки, их начало и срок."""
    return await rows(
        session,
        select(ManualBan.user_id, ManualBan.banned_at, ManualBan.until).order_by(
            ManualBan.banned_at.desc(), ManualBan.user_id
        ),
        args,
    )


@tool("user_admin", UserPage, perm.PERM_USERS)
async def user_referrals(session, args, actor):
    """Приглашённые пользователи и состояние начисления награды."""
    return await rows(
        session,
        select(Referral.referred_user_id, Referral.reward_issued)
        .where(Referral.referrer_user_id == args.user_id)
        .order_by(Referral.referred_user_id),
        args,
    )


@tool("user_admin", Owner, perm.PERM_USERS)
async def user_profile(session, args, actor):
    """Получить имя, язык, статус триала и дату изменения профиля."""
    return (
        (
            await session.execute(
                select(
                    User.first_name, User.last_name, User.username, User.language_code, User.trial, User.updated_at
                ).where(User.id == args.user_id)
            )
        )
        .mappings()
        .first()
    )


class UserChange(Confirmed, Owner):
    pass


class Profile(UserChange):
    first_name: str = Field(min_length=1, max_length=128, pattern=r"\S")
    last_name: str | None = Field(default=None, max_length=128)


@tool("user_edit", Profile, perm.PERM_USERS, write=True, full=True)
async def edit_user_name(session, args, actor):
    """Изменить имя клиента и при необходимости фамилию."""
    from api.v2.routes.users import UserProfileRequest, update_user_profile

    body = UserProfileRequest(**args.model_dump(include={"first_name", "last_name"}, exclude_unset=True))
    await update_user_profile(body, args.user_id, actor, session)
    return {"updated": True}


class Ban(UserChange):
    banned: bool


@tool("user_bans", Ban, perm.PERM_USER_BAN, write=True, full=True)
async def set_user_ban(session, args, actor):
    """Установить или снять ручную блокировку клиента."""
    from api.v2.routes.users import ban_user, unban_user

    action = ban_user if args.banned else unban_user
    return await action(args.user_id, actor, session)


class Balance(UserChange):
    operation_id: str = Field(pattern="^[a-f0-9]{32}$", description="Уникальный UUID без дефисов для одной операции")
    expected_kopecks: int = Field(ge=0, le=10**12)
    delta_kopecks: int = Field(ge=-999999999999, le=999999999999)


@tool("balance_edit", Balance, perm.PERM_USER_BALANCE, write=True, full=True)
async def adjust_balance(session, args, actor):
    """Начислить или списать копейки при совпадении ожидаемого баланса."""
    from api.v2.routes.users import UserBalanceRequest, apply_balance_adjustment

    if not args.delta_kopecks:
        raise HTTPException(400)
    user = await session.scalar(select(User).where(User.id == args.user_id).with_for_update())
    if not user:
        raise HTTPException(404)
    if round(Decimal(str(user.balance or 0)) * 100) != args.expected_kopecks:
        raise HTTPException(409)
    marker = f"mcp:{args.user_id}:{args.operation_id}"
    if await session.scalar(select(Payment.id).where(Payment.payment_id == marker).limit(1)):
        raise HTTPException(409)
    return await apply_balance_adjustment(
        session, actor, args.user_id, UserBalanceRequest(amount=Decimal(args.delta_kopecks) / 100), payment_id=marker
    )


class PaymentFilter(Page):
    status: str | None = Field(default=None, max_length=32)
    system: str | None = Field(default=None, max_length=64)


@tool("billing", PaymentFilter, perm.PERM_USER_BALANCE, full=True)
async def search_payments(session, args, actor):
    """Последние платежи с фильтром по статусу и системе."""
    query = payment_query()
    if args.status:
        query = query.where(Payment.status == args.status)
    if args.system:
        query = query.where(Payment.payment_system == args.system)
    return await rows(session, query.order_by(Payment.id.desc()), args)


@tool("billing", Owner, perm.PERM_USER_BALANCE)
async def user_payment_summary(session, args, actor):
    """Сгруппировать платежи клиента по системе и статусу."""
    result = await session.execute(
        select(
            Payment.payment_system,
            Payment.status,
            func.count().label("count"),
            func.sum(Payment.amount).label("total"),
            func.max(Payment.created_at).label("last"),
        )
        .where(Payment.user_id == args.user_id)
        .group_by(Payment.payment_system, Payment.status)
        .limit(100)
    )
    return [dict(row) for row in result.mappings()]


class KeyFilter(Page):
    state: Literal["active", "expired", "frozen", "expiring"] = "expiring"
    days: int = Field(default=7, ge=1, le=90)
    tariff_id: ID | None = None


@tool("subscription_admin", KeyFilter, perm.PERM_KEY_VIEW, full=True)
async def search_subscriptions(session, args, actor):
    """Найти подписки по состоянию, тарифу и сроку окончания."""
    now = int(time.time() * 1000)
    query = select(Key.client_id, Key.user_id, Key.tariff_id, Key.expiry_time.label("expiry_ms"), Key.is_frozen)
    if args.state == "frozen":
        query = query.where(Key.is_frozen.is_(True))
    else:
        query = query.where(
            Key.is_frozen.is_not(True), Key.expiry_time <= now if args.state == "expired" else Key.expiry_time > now
        )
        if args.state == "expiring":
            query = query.where(Key.expiry_time <= now + 86400000 * args.days)
    if args.tariff_id:
        query = query.where(Key.tariff_id == args.tariff_id)
    items = await rows(session, query.order_by(Key.expiry_time, Key.user_id, Key.client_id), args)
    for item in items:
        item["subscription_ref"] = reference(item.pop("client_id"))
    return items


class Alias(Change):
    alias: str = Field(max_length=64)


@tool("alias_edit", Alias, perm.PERM_KEY_VIEW, write=True, full=True)
async def rename_subscription(session, args, actor):
    """Изменить псевдоним незамороженной подписки, пустая строка удаляет имя."""
    from api.v2.routes.keys.admin_subs import sub_set_alias

    return await sub_set_alias(await checked_key(session, args, False), {"alias": args.alias}, actor, session)


class Shorten(Change):
    days: int = Field(ge=1, le=365)


@tool("expiry_edit", Shorten, perm.PERM_KEY_EXPIRY, perm.PERM_KEY_VIEW, write=True)
async def shorten_subscription(session, args, actor):
    """Сократить оставшийся срок активной подписки на N дней."""
    from api.v2.routes.keys.admin_subs import sub_change_expiry

    if args.expected_expiry_ms <= int(time.time() * 1000):
        raise HTTPException(409)
    return await sub_change_expiry(
        await checked_key(session, args, False), {"op": "take", "days": args.days}, actor, session
    )


class Plan(Change, TariffID):
    expected_tariff_id: ID | None


@tool("tariff_change", Plan, perm.PERM_KEY_TARIFF, perm.PERM_KEY_VIEW, write=True)
async def change_subscription_tariff(session, args, actor):
    """Применить базовые лимиты действующего тарифа без изменения срока."""
    from api.v2.routes.keys.admin_subs import sub_change_tariff

    key = await checked_key(session, args, False)
    current = await session.scalar(select(Key.tariff_id).where(Key.client_id == key, Key.user_id == args.user_id))
    if current != args.expected_tariff_id or current == args.tariff_id:
        raise HTTPException(409)
    if not await session.scalar(select(Tariff.is_active).where(Tariff.id == args.tariff_id)):
        raise HTTPException(404)
    return await sub_change_tariff(key, {"tariff_id": args.tariff_id}, actor, session)


class Devices(Change):
    device_limit: int = Field(ge=0, le=2147483647)


class Traffic(Change):
    traffic_limit: int = Field(ge=0, le=2147483647)


@tool("devices_edit", Devices, perm.PERM_KEY_DEVICES, perm.PERM_KEY_VIEW, write=True)
async def set_device_limit(session, args, actor):
    """Установить лимит устройств подписки."""
    from api.v2.routes.keys.admin_subs import sub_set_limits

    return await sub_set_limits(
        await checked_key(session, args, False), {"device_limit": args.device_limit}, actor, session
    )


@tool("traffic_edit", Traffic, perm.PERM_KEY_TRAFFIC, perm.PERM_KEY_VIEW, write=True)
async def set_traffic_limit(session, args, actor):
    """Установить лимит трафика подписки в гигабайтах."""
    from api.v2.routes.keys.admin_subs import sub_set_limits

    return await sub_set_limits(
        await checked_key(session, args, False), {"traffic_limit": args.traffic_limit}, actor, session
    )


@tool("traffic_reset", Change, perm.PERM_KEY_TRAFFIC, perm.PERM_KEY_VIEW, write=True)
async def reset_traffic(session, args, actor):
    """Сбросить счётчик трафика и сообщить о частичном результате."""
    from api.v2.routes.keys.admin_subs import sub_reset_traffic

    result = await sub_reset_traffic(await checked_key(session, args, False), actor, session)
    return {"complete": not result.get("failed"), "failed_count": len(result.get("failed") or [])}


class ServerSwitch(Switch):
    server_id: ID


@tool("server_edit", ServerSwitch, perm.PERM_CLUSTERS, write=True, full=True)
async def set_server_enabled(session, args, actor):
    """Включить или отключить сервер в каталоге бота."""
    from database.servers import update_server_field

    name = await session.scalar(select(Server.server_name).where(Server.id == args.server_id).with_for_update())
    if not name:
        raise HTTPException(404)
    await update_server_field(session, name, "enabled", args.enabled)
    return {"enabled": args.enabled}


class Price(Confirmed, TariffID):
    expected_price_rub: int = Field(ge=0, le=2147483647)
    price_rub: int = Field(ge=0, le=2147483647)


class TariffSwitch(Switch, TariffID):
    pass


async def edit_tariff(session, args, changes):
    """Обновляет проверенные поля тарифа и сбрасывает кеш."""
    from database.tariffs import invalidate_tariff_cache

    item = await session.scalar(select(Tariff).where(Tariff.id == args.tariff_id).with_for_update())
    if not item:
        raise HTTPException(404)
    if isinstance(args, Price) and (item.price_rub != args.expected_price_rub or item.configurable):
        raise HTTPException(409)
    for key, value in changes.items():
        setattr(item, key, value)
    item.updated_at = utc_now_naive()
    await session.flush()
    await invalidate_tariff_cache(session, item.id)
    return {"tariff_id": item.id, **changes}


@tool("pricing", Price, perm.PERM_TARIFFS, write=True, full=True)
async def set_tariff_price(session, args, actor):
    """Задать цену простого тарифа при совпадении прежней цены."""
    return await edit_tariff(session, args, {"price_rub": args.price_rub})


@tool("pricing", TariffSwitch, perm.PERM_TARIFFS, write=True, full=True)
async def set_tariff_enabled(session, args, actor):
    """Изменить доступность тарифа для новых покупок."""
    return await edit_tariff(session, args, {"is_active": args.enabled})


class NewCoupon(Confirmed):
    code: str = Field(pattern="^[a-zA-Z0-9_-]{3,48}$")
    usage_limit: int = Field(ge=1, le=2147483647)
    kind: Literal["percent", "days", "amount"]
    value: int = Field(ge=1, le=2147483647)
    new_users_only: bool = False


@tool("coupon_create", NewCoupon, perm.PERM_COUPONS, write=True, full=True)
async def create_coupon(session, args, actor):
    """Создать купон на процент скидки, дни или рубли."""
    from database.coupons import create_coupon as create

    if args.kind == "percent" and args.value > 100:
        raise HTTPException(400)
    values = {"amount": None, "days": None, "percent": None, args.kind: args.value}
    if not await create(
        session, code=args.code, usage_limit=args.usage_limit, new_users_only=args.new_users_only, **values
    ):
        raise HTTPException(409)
    return {"created": True}


@tool("web_admin", Page, perm.PERM_SETTINGS, full=True)
async def list_web_pages(session, args, actor):
    """Страницы сайта с количеством блоков без содержимого."""
    query = (
        select(WebPage.slug, WebPage.title, func.count(WebBlock.id).label("blocks"))
        .outerjoin(WebBlock, WebBlock.page_slug == WebPage.slug)
        .group_by(WebPage.slug, WebPage.title)
        .order_by(WebPage.slug)
    )
    return await rows(session, query, args)


@tool("web_admin", Page, perm.PERM_SETTINGS, full=True)
async def list_page_variants(session, args, actor):
    """Варианты страниц и их активность."""
    v = WebPageVariant
    return await rows(
        session, select(v.page_slug, v.variant_key, v.name, v.is_active, v.updated_at).order_by(v.page_slug, v.id), args
    )


@tool("web_admin", Page, perm.PERM_SETTINGS, full=True)
async def list_web_flows(session, args, actor):
    """Сценарии веба и их версии без содержимого узлов."""
    return await rows(
        session, select(WebFlow.id, WebFlow.name, WebFlow.version, WebFlow.updated_at).order_by(WebFlow.id), args
    )


@tool("web_admin", Page, perm.PERM_SETTINGS, full=True)
async def list_pack_releases(session, args, actor):
    """Сохранённые снимки наборов без внутренних данных."""
    return await rows(
        session, select(WebPackRelease.pack_id, WebPackRelease.taken_at).order_by(WebPackRelease.pack_id), args
    )


@tool("web_admin", Page, perm.PERM_SETTINGS, full=True)
async def list_widget_builds(session, args, actor):
    """Статусы сборок веб-элементов без исходного кода."""
    item = WebCustomElementBuild
    return await rows(
        session,
        select(item.slug, item.status, item.runtime, item.created_at, item.completed_at).order_by(
            item.created_at.desc(), item.id
        ),
        args,
    )


@tool("web_admin", Page, perm.PERM_SETTINGS, full=True)
async def list_web_errors(session, args, actor):
    """Ошибки веба по частоте и времени без URL, текста и трассировок."""
    e = WebErrorReport
    return await rows(
        session,
        select(e.id.label("report_id"), e.error_name, e.count, e.resolved, e.last_seen_at).order_by(
            e.resolved, e.last_seen_at.desc(), e.id
        ),
        args,
    )


class ErrorChange(Confirmed):
    report_id: ResourceID
    resolved: bool


@tool("error_edit", ErrorChange, perm.PERM_SETTINGS, write=True, full=True)
async def mark_web_error(session, args, actor):
    """Пометить ошибку веба решённой или вернуть в работу."""
    from api.v2.routes.web import ErrorReportPatch, update_error_report

    return await update_error_report(args.report_id, ErrorReportPatch(resolved=args.resolved), session, actor)


@tool("campaigns", Page, perm.PERM_ADS)
async def list_campaigns(session, args, actor):
    """Рекламные источники, названия и число запусков бота."""
    s = TrackingSource
    return await rows(
        session, select(s.id, s.name, s.type, s.bot_starts, s.new_only, s.created_at).order_by(s.id.desc()), args
    )


@tool("campaigns", Page, perm.PERM_ADS, perm.PERM_STATS)
async def campaign_purchases(session, args, actor):
    """Сводка покупок по рекламным источникам и категориям."""
    p = TrackingSourcePurchaseTotal
    return await rows(
        session,
        select(TrackingSource.id, TrackingSource.name, p.category, p.purchase_count, p.amount_rub)
        .join(TrackingSource, TrackingSource.code == p.source_code)
        .order_by(TrackingSource.id, p.category),
        args,
    )


@tool("campaigns", Page, perm.PERM_STATS)
async def web_page_traffic(session, args, actor):
    """Просмотры и уникальные посетители по страницам за всё время."""
    v = WebPageView
    return await rows(
        session,
        select(v.page_slug, func.count().label("views"), func.count(func.distinct(v.visitor_id)).label("visitors"))
        .group_by(v.page_slug)
        .order_by(func.count().desc(), v.page_slug),
        args,
    )


@tool("campaigns", Page, perm.PERM_STATS)
async def web_flow_activity(session, args, actor):
    """События сценариев сайта по типу и количеству."""
    e = WebFlowEvent
    return await rows(
        session,
        select(e.flow_id, e.event_type, func.count().label("events"))
        .group_by(e.flow_id, e.event_type)
        .order_by(func.count().desc(), e.flow_id, e.event_type),
        args,
    )


@tool("broadcasts", Page, perm.PERM_BROADCASTING)
async def list_broadcasts(session, args, actor):
    """Расписание, канал, аудитория и статус рассылок без текста и кнопок."""
    b = ScheduledBroadcast
    return await rows(
        session,
        select(b.id.label("broadcast_id"), b.send_to, b.channel, b.status, b.scheduled_for, b.sent_at).order_by(
            b.scheduled_for.desc(), b.id
        ),
        args,
    )


class Broadcast(Confirmed):
    broadcast_id: ResourceID


@tool("broadcast_cancel", Broadcast, perm.PERM_BROADCASTING, write=True, full=True)
async def cancel_broadcast(session, args, actor):
    """Отменить запланированную или остановить выполняемую рассылку."""
    from database.scheduled_broadcasts import cancel_scheduled_broadcast

    item = await cancel_scheduled_broadcast(session, args.broadcast_id)
    if item is None:
        raise HTTPException(409)
    return {"status": item.status}


@tool("news", Page, perm.PERM_SETTINGS, full=True)
async def list_news(session, args, actor):
    """Новости кабинета и периоды публикации."""
    return await rows(
        session,
        select(
            News.id.label("news_id"), News.title, News.content, News.is_active, News.starts_at, News.ends_at
        ).order_by(News.id.desc()),
        args,
    )


class NewsText(Confirmed):
    title: str = Field(min_length=1, max_length=120, pattern=r"\S")
    content: str = Field(min_length=1, max_length=1000, pattern=r"\S")


class NewsEdit(NewsText):
    news_id: ID


class NewsSwitch(Switch):
    news_id: ID


@tool("news_edit", NewsText, perm.PERM_SETTINGS, write=True, full=True)
async def create_news_draft(session, args, actor):
    """Создать неопубликованную новость кабинета."""
    from database.news import create_news

    item = await create_news(session, title=args.title, content=args.content, is_active=False)
    return {"news_id": item.id, "is_active": False}


@tool("news_edit", NewsEdit, perm.PERM_SETTINGS, write=True, full=True)
async def edit_news_draft(session, args, actor):
    """Изменить заголовок и текст неопубликованной новости."""
    from database.news import update_news

    active = await session.scalar(select(News.is_active).where(News.id == args.news_id).with_for_update())
    if active is not False:
        raise HTTPException(409)
    await update_news(session, args.news_id, title=args.title, content=args.content)
    return {"news_id": args.news_id}


@tool("news_edit", NewsSwitch, perm.PERM_SETTINGS, write=True, full=True)
async def set_news_visibility(session, args, actor):
    """Включить или скрыть новость с учётом срока публикации."""
    from database.news import update_news

    item = await update_news(session, args.news_id, is_active=args.enabled)
    if item is None:
        raise HTTPException(404)
    return {"news_id": item.id, "is_active": item.is_active}


@tool("audit", Page, perm.PERM_MANAGEMENT, full=True)
async def audit_summary(session, args, actor):
    """События аудита по каналу, типу и результату без содержимого запросов."""
    e = AuditEvent
    return await rows(
        session,
        select(e.channel, e.event_type, e.result, func.count().label("count"), func.max(e.created_at).label("last"))
        .group_by(e.channel, e.event_type, e.result)
        .order_by(func.max(e.created_at).desc(), e.channel, e.event_type, e.result),
        args,
    )


@tool("audit", Page, perm.PERM_MANAGEMENT, full=True)
async def mcp_history(session, args, actor):
    """История действий MCP без аргументов и токенов."""
    e = AuditEvent
    return await rows(
        session,
        select(e.id, e.created_at, e.actor_tg_id, e.path_or_handler, e.result)
        .where(e.channel == "mcp")
        .order_by(e.id.desc()),
        args,
    )


@tool("audit", Page, perm.PERM_MANAGEMENT, full=True)
async def admin_roles(session, args, actor):
    """Роли администраторов из БД без ключей API."""
    return await rows(session, select(Admin.tg_id, Admin.role, Admin.added_at).order_by(Admin.tg_id), args)


@tool("support_admin", Page, perm.PERM_USERS, full=True)
async def list_tickets(session, args, actor):
    """Очередь поддержки с приоритетами без переписки."""
    from api.v2.routes.tickets import require_tickets_enabled

    try:
        await require_tickets_enabled()
    except HTTPException as exc:
        if exc.status_code == 404:
            return {"enabled": False, "items": []}
        raise
    query = select(
        Ticket.id.label("ticket_id"), Ticket.priority, Ticket.status, Ticket.assigned_agent_tg_id, Ticket.updated_at
    ).order_by(Ticket.updated_at.desc(), Ticket.id)
    return {"enabled": True, "items": await rows(session, query, args)}


class Priority(Confirmed):
    ticket_id: ResourceID
    priority: Literal["low", "normal", "high"]


@tool("ticket_edit", Priority, perm.PERM_USERS, write=True, full=True)
async def set_ticket_priority(session, args, actor):
    """Изменить приоритет обращения без отправки ответа."""
    from api.v2.routes.tickets import require_tickets_enabled
    from services.tickets.service import set_priority

    await require_tickets_enabled()
    if not await set_priority(session, ticket_id=args.ticket_id, priority=args.priority):
        raise HTTPException(404)
    return {"priority": args.priority}


class TariffDraft(Confirmed):
    name: str = Field(min_length=1, max_length=100, pattern=r"\S")
    group_code: str = Field(min_length=1, max_length=64, pattern=r"\S")
    duration_days: int = Field(ge=1, le=36500)
    price_rub: int = Field(ge=0, le=2147483647)
    device_limit: int = Field(ge=0, le=2147483647)
    traffic_limit: int = Field(ge=0, le=2147483647, description="Гигабайты")
    vless: bool = False


@tool("tariff_create", TariffDraft, perm.PERM_TARIFFS, write=True, full=True)
async def create_tariff_draft(session, args, actor):
    """Создать отключённый простой тариф для проверки перед публикацией."""
    from database.tariffs import create_tariff, invalidate_tariff_cache

    if await session.scalar(
        select(Tariff.id).where(Tariff.name == args.name, Tariff.group_code == args.group_code).limit(1)
    ):
        raise HTTPException(409)
    values = args.model_dump(exclude={"confirm"})
    for field in ("traffic_limit", "device_limit"):
        values[field] = values[field] or None
    item = await create_tariff(session, {**values, "is_active": False, "configurable": False})
    await invalidate_tariff_cache(session, item.id)
    return {"tariff_id": item.id, "is_active": False}


class Cluster(Change):
    cluster: str = Field(min_length=1, max_length=128, pattern=r"\S")


@tool("location_edit", Cluster, perm.PERM_KEY_LOCATION, perm.PERM_KEY_VIEW, write=True, full=True)
async def move_subscription(session, args, actor):
    """Перенести незамороженную подписку в работающий кластер."""
    from api.v2.routes.keys.admin_subs import sub_change_location

    if not await session.scalar(
        select(Server.id).where(Server.cluster_name == args.cluster, Server.enabled.is_(True)).limit(1)
    ):
        raise HTTPException(404)
    return await sub_change_location(await checked_key(session, args, False), {"cluster": args.cluster}, actor, session)


@tool("reissue", Change, perm.PERM_KEY_REISSUE, perm.PERM_KEY_VIEW, write=True, full=True)
async def reissue_subscription(session, args, actor):
    """Перевыпустить подписку на текущем кластере без раскрытия новой ссылки."""
    from api.v2.routes.keys.admin_subs import sub_reissue

    return await sub_reissue(await checked_key(session, args, False), {}, actor, session)
