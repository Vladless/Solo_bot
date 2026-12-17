import time

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import ColumnElement, Select, case, func, or_, select

from api.extensions import ExtensionOperation, OperationContext, ResourceCollection
from database.models import Gift, Key, Payment, Tariff, User, WebNotification
from services.errors import ForbiddenError, ServiceError


_Text = Annotated[str, StringConstraints(strip_whitespace=True, max_length=128, pattern=r"^[^\u0000]*$")]
_SubscriptionStatus = Literal["active", "frozen", "expired"]


class EmptyInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PageQuery(EmptyInput):
    search: _Text | None = None
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=2**31 - 1)


class Page[T](BaseModel):
    items: list[T]
    total: int


class Balance(BaseModel):
    balance: float
    currency: Literal["RUB"] = "RUB"


class Summary(Balance):
    trial_status: int
    keys_total: int
    keys_active: int
    unread_notifications: int


class SubscriptionQuery(PageQuery):
    status: _SubscriptionStatus | None = None


class Subscription(BaseModel):
    client_id: str
    alias: str | None
    tariff_id: int | None
    tariff_name: str | None
    status: _SubscriptionStatus
    expiry_time: int | None
    device_limit: int | None
    traffic_gb: int | None


class PaymentQuery(PageQuery):
    status: _Text | None = None
    provider: _Text | None = None


class PaymentItem(BaseModel):
    id: int
    payment_id: str | None
    amount: float
    currency: str
    status: str
    provider: str
    created_at: datetime | None


class NotificationQuery(PageQuery):
    type: _Text | None = None
    read: bool | None = None


class NotificationItem(BaseModel):
    id: str
    type: str
    title: str
    message: str
    read: bool
    created_at: datetime | None


class Notifications(Page[NotificationItem]):
    unread_count: int


class GiftQuery(PageQuery):
    is_used: bool | None = None


class GiftItem(BaseModel):
    gift_id: str
    tariff_name: str | None
    price_rub: int | None
    is_used: bool
    is_unlimited: bool
    expiry_time: datetime | None
    created_at: datetime | None


class TariffQuery(PageQuery):
    group_code: _Text | None = None


class TariffItem(BaseModel):
    id: int
    name: str
    group_code: str
    duration_days: int
    price_rub: int
    traffic_limit: int | None
    device_limit: int | None
    subgroup_title: str | None
    sort_order: int | None
    configurable: bool = False
    vless: bool = False


async def _page(ctx: OperationContext, query: PageQuery, statement: Select, *search_columns: ColumnElement) -> dict:
    """Считает совпадения вместе со страницей, в том числе за последней строкой."""
    if query.search:
        statement = statement.where(
            or_(*(column.icontains(query.search, autoescape=True) for column in search_columns))
        )
    paged = statement.add_columns(func.count().over().label("total")).limit(query.limit).offset(query.offset)
    rows = (await ctx.session.execute(paged)).mappings().all()
    total = rows[0]["total"] if rows else 0
    if not rows and query.offset:
        total = await ctx.session.scalar(select(func.count()).select_from(statement.order_by(None).subquery()))
    return {"items": rows, "total": total}


def _unread(identity_id: str) -> Select:
    """Считает непрочитанные без кеша и независимо от фильтров страницы."""
    return (
        select(func.count())
        .select_from(WebNotification)
        .where(WebNotification.identity_id == identity_id, WebNotification.read.is_(False))
    )


def _subscription_status():
    """Определяет состояние по сроку в миллисекундах и признаку заморозки."""
    return case(
        (Key.is_frozen.is_(True), "frozen"),
        (Key.expiry_time > int(time.time() * 1000), "active"),
        else_="expired",
    )


async def _balance(ctx: OperationContext, _data: EmptyInput) -> Balance:
    """Читает актуальный баланс без блокировки счёта."""
    from database.users import get_checkout_balance

    balance = await get_checkout_balance(ctx.session, ctx.user_id)
    if balance is None:
        raise ForbiddenError("Счёт недоступен")
    return Balance(balance=balance)


async def _summary(ctx: OperationContext, _data: EmptyInput) -> Summary:
    """Собирает счётчики кабинета одним запросом без загрузки личных данных."""
    query = (
        select(
            func.coalesce(User.balance, 0).label("balance"),
            func.coalesce(User.trial, 0).label("trial_status"),
            func.count(Key.client_id).label("keys_total"),
            func.count(Key.client_id).filter(_subscription_status() == "active").label("keys_active"),
            _unread(ctx.identity_id).scalar_subquery().label("unread_notifications"),
        )
        .outerjoin(Key, Key.user_id == User.id)
        .where(User.id == ctx.user_id, User.identity_id == ctx.identity_id)
        .group_by(User.id, User.balance, User.trial)
    )
    row = (await ctx.session.execute(query)).mappings().one_or_none()
    if row is None:
        raise ForbiddenError("Счёт недоступен")
    return Summary.model_validate(row)


async def _subscriptions(ctx: OperationContext, data: SubscriptionQuery) -> dict:
    """Выбирает подписки пользователя без ссылок подключения и обращений к панели."""
    status = _subscription_status()
    query = (
        select(
            Key.client_id,
            Key.alias,
            Key.tariff_id,
            Tariff.name.label("tariff_name"),
            status.label("status"),
            Key.expiry_time,
            func.coalesce(Key.current_device_limit, Key.selected_device_limit, Tariff.device_limit).label(
                "device_limit"
            ),
            func.coalesce(Key.current_traffic_limit, Key.selected_traffic_limit, Tariff.traffic_limit).label(
                "traffic_gb"
            ),
        )
        .outerjoin(Tariff, Tariff.id == Key.tariff_id)
        .where(Key.user_id == ctx.user_id)
        .order_by(Key.expiry_time.desc().nulls_last(), Key.client_id)
    )
    if data.status:
        query = query.where(status == data.status)
    return await _page(ctx, data, query, Key.alias, Key.client_id, Tariff.name)


async def _payments(ctx: OperationContext, data: PaymentQuery) -> dict:
    """Показывает платежи счёта, исключая внутренние данные платёжных систем."""
    query = (
        select(
            Payment.id,
            Payment.payment_id,
            func.coalesce(Payment.amount, 0).label("amount"),
            Payment.currency,
            func.coalesce(Payment.status, "").label("status"),
            func.coalesce(Payment.payment_system, "").label("provider"),
            Payment.created_at,
        )
        .where(Payment.user_id == ctx.user_id)
        .order_by(Payment.created_at.desc().nulls_last(), Payment.id.desc())
    )
    if data.status:
        query = query.where(Payment.status == data.status)
    if data.provider:
        query = query.where(Payment.payment_system == data.provider)
    return await _page(ctx, data, query, Payment.payment_id, Payment.payment_system, Payment.status, Payment.currency)


async def _notifications(ctx: OperationContext, data: NotificationQuery) -> dict:
    """Возвращает уведомления текущей личности и общий счётчик непрочитанных."""
    notice = WebNotification
    query = (
        select(notice.id, notice.type, notice.title, notice.message, notice.read, notice.created_at)
        .where(notice.identity_id == ctx.identity_id)
        .order_by(notice.created_at.desc().nulls_last(), notice.id)
    )
    if data.type:
        query = query.where(notice.type == data.type)
    if data.read is not None:
        query = query.where(notice.read.is_(data.read))
    result = await _page(ctx, data, query, notice.title, notice.message, notice.type)
    result["unread_count"] = await ctx.session.scalar(_unread(ctx.identity_id))
    return result


async def _gifts(ctx: OperationContext, data: GiftQuery) -> dict:
    """Показывает отправленные подарки без данных получателей."""
    from api.v2.routes.gifts import _check_gifts_enabled

    _check_gifts_enabled()
    query = (
        select(
            Gift.gift_id,
            Tariff.name.label("tariff_name"),
            Gift.selected_price_rub.label("price_rub"),
            func.coalesce(Gift.is_used, False).label("is_used"),
            func.coalesce(Gift.is_unlimited, False).label("is_unlimited"),
            Gift.expiry_time,
            Gift.created_at,
        )
        .outerjoin(Tariff, Tariff.id == Gift.tariff_id)
        .where(Gift.sender_user_id == ctx.user_id)
        .order_by(Gift.created_at.desc().nulls_last(), Gift.gift_id)
    )
    if data.is_used is not None:
        query = query.where(Gift.is_used.is_(True) if data.is_used else Gift.is_used.is_not(True))
    return await _page(ctx, data, query, Gift.gift_id, Tariff.name)


async def _tariffs(ctx: OperationContext, data: TariffQuery) -> Page[TariffItem]:
    """Применяет поиск к списку, который разрешён клиенту на экране покупки."""
    from api.v2.routes.tariffs import _tariff_to_public
    from services.tariffs.purchase import resolve_purchase_tariffs

    try:
        selection = await resolve_purchase_tariffs(ctx.session, ctx.user_id)
    except ServiceError:
        return Page[TariffItem](items=[], total=0)
    term = (data.search or "").casefold()
    items = [
        tariff
        for tariff in selection.tariffs
        if (not data.group_code or tariff.get("group_code") == data.group_code)
        and (
            not term
            or any(term in str(tariff.get(key) or "").casefold() for key in ("name", "subgroup_title", "group_code"))
        )
    ]
    page = items[data.offset : data.offset + data.limit]
    return Page[TariffItem](
        items=[TariffItem.model_validate(_tariff_to_public(item), from_attributes=True) for item in page],
        total=len(items),
    )


def core_resources() -> tuple[ExtensionOperation, ...]:
    """Описывает данные личного кабинета для универсального каталога."""

    def collection(*filters: str) -> ResourceCollection:
        return ResourceCollection(search="search", filters=filters, limit="limit", offset="offset")

    return (
        ExtensionOperation(
            id="core.balance",
            version=1,
            kind="resource",
            input=EmptyInput,
            output=Balance,
            handler=_balance,
            example={"balance": 450},
        ),
        ExtensionOperation(
            id="core.summary",
            version=1,
            kind="resource",
            input=EmptyInput,
            output=Summary,
            handler=_summary,
            depends_on=("core.balance", "core.subscriptions", "core.notifications"),
            example={"balance": 450, "trial_status": 1, "keys_total": 2, "keys_active": 1, "unread_notifications": 3},
        ),
        ExtensionOperation(
            id="core.subscriptions",
            version=1,
            kind="resource",
            input=SubscriptionQuery,
            output=Page[Subscription],
            handler=_subscriptions,
            collection=collection("status"),
            example={
                "total": 1,
                "items": [
                    {
                        "client_id": "demo",
                        "alias": "Дом",
                        "tariff_id": 1,
                        "tariff_name": "Месяц",
                        "status": "active",
                        "expiry_time": 1893456000000,
                        "device_limit": 3,
                        "traffic_gb": 100,
                    }
                ],
            },
        ),
        ExtensionOperation(
            id="core.payments",
            version=1,
            kind="resource",
            input=PaymentQuery,
            output=Page[PaymentItem],
            handler=_payments,
            collection=collection("status", "provider"),
            example={
                "total": 1,
                "items": [
                    {
                        "id": 1,
                        "payment_id": "demo",
                        "amount": 450,
                        "currency": "RUB",
                        "provider": "demo",
                        "status": "success",
                        "created_at": "2026-01-01T10:00:00Z",
                    }
                ],
            },
        ),
        ExtensionOperation(
            id="core.notifications",
            version=1,
            kind="resource",
            input=NotificationQuery,
            output=Notifications,
            handler=_notifications,
            collection=collection("type", "read"),
            example={
                "total": 1,
                "unread_count": 1,
                "items": [
                    {
                        "id": "demo",
                        "type": "system",
                        "title": "Добро пожаловать",
                        "message": "Кабинет готов",
                        "read": False,
                        "created_at": "2026-01-01T10:00:00Z",
                    }
                ],
            },
        ),
        ExtensionOperation(
            id="core.gifts",
            version=1,
            kind="resource",
            input=GiftQuery,
            output=Page[GiftItem],
            handler=_gifts,
            collection=collection("is_used"),
            example={
                "total": 1,
                "items": [
                    {
                        "gift_id": "demo",
                        "tariff_name": "Месяц",
                        "price_rub": 150,
                        "is_used": False,
                        "is_unlimited": False,
                        "created_at": "2026-01-01T10:00:00Z",
                        "expiry_time": None,
                    }
                ],
            },
        ),
        ExtensionOperation(
            id="core.tariffs",
            version=1,
            kind="resource",
            input=TariffQuery,
            output=Page[TariffItem],
            handler=_tariffs,
            collection=collection("group_code"),
            depends_on=("core.subscriptions", "core.payments"),
            example={
                "total": 1,
                "items": [
                    {
                        "id": 1,
                        "name": "Месяц",
                        "group_code": "default",
                        "duration_days": 30,
                        "price_rub": 150,
                        "traffic_limit": 100,
                        "device_limit": 3,
                        "subgroup_title": None,
                        "sort_order": 1,
                    }
                ],
            },
        ),
    )
