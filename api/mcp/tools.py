import hashlib
import time

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select

from database.access.resolution import public_tg_id
from database.models import Key, KeyTrafficHistory, ManualBan, Payment, Server, Tariff, User
from database.timestamps import utc_now_naive
from filters.permissions import (
    PERM_CLUSTERS,
    PERM_KEY_EXPIRY,
    PERM_KEY_FREEZE,
    PERM_KEY_VIEW,
    PERM_STATS,
    PERM_TARIFFS,
    PERM_USERS,
    PERM_USER_BALANCE,
    PERM_USER_BAN,
)


PositiveID = Annotated[int, Field(gt=0, le=2**63 - 1)]


class Arguments(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Page(Arguments):
    limit: int = Field(default=20, ge=1, le=50)
    offset: int = Field(default=0, ge=0, le=100000)


class Owner(Arguments):
    user_id: PositiveID = Field(description="Внутренний ID пользователя Solo")


class Telegram(Arguments):
    tg_id: PositiveID


class Username(Arguments):
    username: str = Field(pattern=r"^@?[a-zA-Z0-9_]{1,64}$")


class UserPage(Page, Owner):
    pass


class Subscription(Owner):
    subscription_ref: str = Field(pattern="^[0-9a-f]{32}$", description="Из list_subscriptions")


class Confirmed(Arguments):
    confirm: Literal[True] = Field(description="Только после явного согласия оператора")

    @field_validator("confirm", mode="before")
    @classmethod
    def validate_confirmation(cls, value) -> Literal[True]:
        """Принимает только логическое подтверждение."""
        if value is not True:
            raise ValueError("Требуется подтверждение")
        return value


class Change(Subscription, Confirmed):
    expected_expiry_ms: int = Field(ge=0, le=2**63 - 1, description="Текущее значение expiry_ms")


class Extend(Change):
    days: int = Field(ge=1, le=365)


class Period(Arguments):
    days: int = Field(default=7, ge=1, le=90)


class PaymentID(Arguments):
    payment_id: int = Field(gt=0, le=2147483647, description="Внутренний ID платежа")


class TariffID(Arguments):
    tariff_id: int = Field(gt=0, le=2147483647)


@dataclass(frozen=True)
class Tool:
    scope: str
    permissions: tuple[str, ...]
    arguments: type[Arguments]
    run: Callable
    write: bool
    full: bool = False
    owner: str = ""
    label: str = ""
    preview: Callable | None = None

    @property
    def name(self):
        """Отделяет имена расширений от ядра."""
        return f"mod_{self.owner}__{self.run.__name__}" if self.owner else self.run.__name__

    def describe(self):
        """Формирует описание для клиента MCP."""
        schema = self.arguments.model_json_schema()
        if self.write:
            schema["properties"]["approval_id"] = {
                "type": "string",
                "pattern": "^[a-f0-9]{32}$",
                "description": "Сначала пропустите. После подтверждения в вебе повторите те же параметры с ID заявки.",
            }
        return {
            "name": self.name,
            "description": self.run.__doc__,
            "inputSchema": schema,
            "annotations": {"readOnlyHint": not self.write, "destructiveHint": self.write, "openWorldHint": self.write},
        }


TOOLS: dict[str, Tool] = {}


def tool(scope, arguments, *permissions: str, write=False, full=False):
    """Регистрирует инструмент с явными правами."""

    def register(fn):
        TOOLS[fn.__name__] = Tool(scope, permissions, arguments, fn, write, full)
        return fn

    return register


async def rows(session, query, page):
    """Читает ограниченную страницу результатов."""
    result = await session.execute(query.limit(page.limit).offset(page.offset))
    return [dict(row) for row in result.mappings()]


async def profile(session, condition):
    """Возвращает только публичные поля профиля."""
    result = await session.execute(
        select(User.id.label("user_id"), User.tg_id, User.username, User.created_at)
        .where(condition)
        .order_by(User.id)
        .limit(10)
    )
    return [dict(row, tg_id=public_tg_id(row["tg_id"])) for row in result.mappings()]


@tool("users", Owner, PERM_USERS)
async def get_user(session, args, actor):
    """Найти профиль по внутреннему ID."""
    return await profile(session, User.id == args.user_id)


@tool("users", Telegram, PERM_USERS)
async def find_telegram_user(session, args, actor):
    """Найти профиль по Telegram ID."""
    return await profile(session, User.tg_id == args.tg_id)


@tool("users", Username, PERM_USERS)
async def find_username(session, args, actor):
    """Найти до десяти профилей по точному username без учёта регистра."""
    return await profile(session, func.lower(User.username) == args.username.lstrip("@").lower())


@tool("users", Owner, PERM_USER_BAN)
async def get_ban(session, args, actor):
    """Показать дату и срок ручной блокировки."""
    result = await session.execute(
        select(ManualBan.banned_at, ManualBan.until).where(ManualBan.user_id == args.user_id)
    )
    return result.mappings().first()


@tool("payments", Owner, PERM_USER_BALANCE)
async def get_balance(session, args, actor):
    """Показать текущий баланс в рублях."""
    return {"balance_rub": await session.scalar(select(User.balance).where(User.id == args.user_id))}


def payment_query():
    """Исключает данные провайдеров и служебные поля."""
    return select(
        Payment.id.label("payment_id"),
        Payment.user_id,
        Payment.amount,
        Payment.payment_system,
        Payment.status,
        Payment.created_at,
        Payment.original_amount,
        Payment.currency,
    )


@tool("payments", UserPage, PERM_USER_BALANCE)
async def list_payments(session, args, actor):
    """Показать платежи пользователя от новых к старым."""
    return await rows(session, payment_query().where(Payment.user_id == args.user_id).order_by(Payment.id.desc()), args)


@tool("payments", PaymentID, PERM_USER_BALANCE)
async def get_payment(session, args, actor):
    """Проверить статус платежа по внутреннему ID."""
    return (await session.execute(payment_query().where(Payment.id == args.payment_id))).mappings().first()


def tariff_query():
    """Выбирает основные параметры тарифа."""
    return select(
        Tariff.id.label("tariff_id"),
        Tariff.name,
        Tariff.duration_days,
        Tariff.price_rub,
        Tariff.traffic_limit,
        Tariff.device_limit,
        Tariff.is_active,
        Tariff.configurable,
    )


@tool("tariffs", Page, PERM_TARIFFS)
async def list_tariffs(session, args, actor):
    """Показать тарифы, включая отключённые."""
    return await rows(session, tariff_query().order_by(Tariff.id), args)


@tool("tariffs", TariffID, PERM_TARIFFS)
async def get_tariff(session, args, actor):
    """Получить параметры тарифа."""
    return (await session.execute(tariff_query().where(Tariff.id == args.tariff_id))).mappings().first()


@tool("servers", Page, PERM_CLUSTERS)
async def list_servers(session, args, actor):
    """Показать серверы и их настройки доступности без адресов панелей."""
    return await rows(
        session,
        select(
            Server.id, Server.cluster_name, Server.server_name, Server.enabled, Server.max_keys, Server.panel_type
        ).order_by(Server.id),
        args,
    )


@tool("statistics", Period, PERM_STATS)
async def registration_stats(session, args, actor):
    """Посчитать регистрации за последние N суток."""
    start = utc_now_naive() - timedelta(days=args.days)
    return {
        "since_utc": start,
        "registrations": await session.scalar(select(func.count()).select_from(User).where(User.created_at >= start)),
    }


@tool("statistics", Arguments, PERM_STATS)
async def subscription_stats(session, args, actor):
    """Посчитать действующие, замороженные и остальные подписки."""
    active = Key.is_frozen.is_not(True) & (Key.expiry_time > int(time.time() * 1000))
    total, valid, frozen = (
        await session.execute(
            select(func.count(Key.client_id), func.count().filter(active), func.count().filter(Key.is_frozen.is_(True)))
        )
    ).one()
    return {"total": total, "active": valid, "frozen": frozen, "other": total - valid - frozen}


def reference(client_id):
    """Скрывает исходный UUID доступа за отпечатком."""
    return hashlib.sha256(client_id.encode()).hexdigest()[:32]


@tool("subscriptions", UserPage, PERM_KEY_VIEW)
async def list_subscriptions(session, args, actor):
    """Показать подписки пользователя. expiry_ms при заморозке хранит остаток времени."""
    query = select(
        Key.client_id,
        Key.tariff_id,
        Key.expiry_time.label("expiry_ms"),
        Key.is_frozen,
        Key.current_device_limit,
        Key.current_traffic_limit,
    ).where(Key.user_id == args.user_id)
    items = await rows(session, query.order_by(Key.client_id), args)
    for item in items:
        item["subscription_ref"] = reference(item.pop("client_id"))
    return items


async def resolve(session, args):
    """Находит подписку только у указанного владельца."""
    ids = await session.scalars(select(Key.client_id).where(Key.user_id == args.user_id))
    for client_id in ids:
        if reference(client_id) == args.subscription_ref:
            return client_id
    raise HTTPException(404)


@tool("subscriptions", Subscription, PERM_KEY_VIEW)
async def traffic_history(session, args, actor):
    """Показать последние 30 суточных измерений трафика."""
    client_id = await resolve(session, args)
    history = KeyTrafficHistory
    query = (
        select(history.snapshot_date, history.used_gb, history.limit_gb)
        .where(history.client_id == client_id)
        .order_by(history.snapshot_date.desc())
        .limit(30)
    )
    return [dict(row) for row in (await session.execute(query)).mappings()]


async def checked_key(session, args, frozen):
    """Блокирует подписку и отвергает устаревшие команды."""
    client_id = await resolve(session, args)
    key = await session.scalar(
        select(Key)
        .where(Key.user_id == args.user_id, Key.client_id == client_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not key or bool(key.is_frozen) != frozen or key.expiry_time != args.expected_expiry_ms:
        raise HTTPException(409)
    return client_id


@tool("extend", Extend, PERM_KEY_VIEW, PERM_KEY_EXPIRY, write=True)
async def extend_subscription(session, args, actor):
    """Продлить незамороженную подписку без списания и сброса трафика."""
    from api.v2.routes.keys.admin_subs import sub_change_expiry

    client_id = await checked_key(session, args, False)
    return await sub_change_expiry(client_id, {"op": "add", "days": args.days}, actor, session)


@tool("freeze", Change, PERM_KEY_VIEW, PERM_KEY_FREEZE, write=True)
async def freeze_subscription(session, args, actor):
    """Заморозить действующую подписку."""
    from api.v2.routes.keys.admin_subs import sub_freeze

    client_id = await checked_key(session, args, False)
    if args.expected_expiry_ms <= int(time.time() * 1000):
        raise HTTPException(409)
    return await sub_freeze(client_id, actor, session)


@tool("freeze", Change, PERM_KEY_VIEW, PERM_KEY_FREEZE, write=True)
async def unfreeze_subscription(session, args, actor):
    """Возобновить замороженную подписку."""
    from api.v2.routes.keys.admin_subs import sub_unfreeze

    client_id = await checked_key(session, args, True)
    if not args.expected_expiry_ms:
        raise HTTPException(409)
    return await sub_unfreeze(client_id, actor, session)
