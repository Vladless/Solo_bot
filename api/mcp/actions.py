import hashlib

from datetime import UTC, datetime
from typing import Literal

import orjson

from fastapi import BackgroundTasks, HTTPException
from pydantic import Field, model_validator
from sqlalchemy import func, select, tuple_, update

from api.v2.schemas.user_actions import CabinetTab
from database.models import Coupon, Gift, Key, ScheduledBroadcast, User
from filters import permissions as perm

from .administration import ResourceID
from .tools import Arguments, Change, Confirmed, Owner, TariffID, checked_key, reference, tool


class RemoveUser(Owner, Confirmed):
    expected_count: int = Field(ge=0)


@tool("user_delete", RemoveUser, perm.PERM_USERS, perm.PERM_KEY_DELETE, write=True, full=True)
async def delete_user(session, args, actor):
    """Безвозвратно удалить клиента, его данные и все подписки с серверов."""
    from api.v2.routes.users import delete_user as remove

    if not await session.scalar(select(User.id).where(User.id == args.user_id).with_for_update()):
        raise HTTPException(404)
    count = await session.scalar(select(func.count()).select_from(Key).where(Key.user_id == args.user_id))
    if count != args.expected_count:
        raise HTTPException(409)
    return await remove(args.user_id, actor, session)


class RemoveKey(Change):
    frozen: bool


@tool("subscription_delete", RemoveKey, perm.PERM_KEY_VIEW, perm.PERM_KEY_DELETE, write=True, full=True)
async def delete_subscription(session, args, actor):
    """Безвозвратно удалить подписку с панели и из базы."""
    from api.v2.routes.keys.admin_subs import sub_delete

    return await sub_delete(await checked_key(session, args, args.frozen), actor, session)


class Message(Owner, Confirmed):
    text: str = Field(min_length=1, max_length=4096)


@tool("message_send", Message, perm.PERM_USERS, write=True, full=True)
async def send_user_message(session, args, actor):
    """Доставить сообщение клиенту в Telegram и личный кабинет."""
    from api.v2.routes.user_actions import (
        UserMessageRequest,
        send_user_message as send,
    )

    return await send(UserMessageRequest(text=args.text), args.user_id, actor, session)


class Mailing(Confirmed):
    send_to: Literal["all", "subscribed", "unsubscribed", "untrial", "trial", "hotleads", "cluster"]
    channel: Literal["bot", "site", "both"]
    cluster_name: str | None = Field(default=None, min_length=1, max_length=128)
    text: str = Field(min_length=1, max_length=4096)

    @model_validator(mode="after")
    def check_target(self):
        """Проверяет соответствие аудитории и кластера."""
        if (self.send_to == "cluster") != bool(self.cluster_name) or not self.text.strip():
            raise ValueError
        return self

    def payload(self):
        """Выбирает разрешённые параметры рассылки."""
        return self.model_dump(include={"send_to", "channel", "cluster_name", "text"})


class Schedule(Mailing):
    scheduled_for_unix: int = Field(gt=0, le=253402300799, description="Время отправки в секундах Unix")


def broadcast_result(result):
    """Отражает частичные ошибки без раскрытия адресатов."""
    stats = result.get("stats") or {}
    return {
        "success": bool(result.get("success")) and not result.get("stopped") and bool(result.get("recipients")),
        "recipients": result.get("recipients", 0),
        "failed_count": stats.get("failed_count", 0),
        "delivered": stats.get("success_count", 0),
    }


async def bind_schedule(session, key):
    """Закрепляет одобренную аудиторию за отложенной отправкой."""
    await session.execute(
        update(ScheduledBroadcast)
        .where(ScheduledBroadcast.id == key)
        .values(stats_json={"approval_id": session.info["mcp_approval_id"], "audience": session.info["mcp_audience"]})
    )


@tool("broadcast_send", Mailing, perm.PERM_BROADCASTING, write=True, full=True)
async def send_broadcast(session, args, actor):
    """Немедленно отправить массовую рассылку всей выбранной аудитории."""
    from api.v2.routes.management import BroadcastLaunchPayload, launch_broadcast

    body = BroadcastLaunchPayload(**args.payload())
    body._approved_audience = session.info["mcp_audience"]
    return broadcast_result(await launch_broadcast(body, actor))


@tool("broadcast_schedule", Schedule, perm.PERM_BROADCASTING, write=True, full=True)
async def schedule_broadcast(session, args, actor):
    """Запланировать массовую рассылку с автоматической отправкой в заданное время."""
    from api.v2.routes.management import ScheduledBroadcastCreatePayload, create_broadcast_schedule

    payload = ScheduledBroadcastCreatePayload(
        **args.payload(), scheduled_for=datetime.fromtimestamp(args.scheduled_for_unix, UTC)
    )
    result = await create_broadcast_schedule(payload, actor, session)
    await bind_schedule(session, result["item"]["id"])
    return {"broadcast_id": result["item"]["id"], "status": result["item"]["status"]}


class RemoveNews(Confirmed):
    news_id: int = Field(gt=0, le=2147483647)


@tool("news_delete", RemoveNews, perm.PERM_SETTINGS, write=True, full=True)
async def delete_news(session, args, actor):
    """Удалить новость из кабинета."""
    from api.v2.routes.news import delete_news as remove

    return await remove(args.news_id, session, actor)


class RemoveReport(Confirmed):
    report_id: ResourceID


@tool("error_delete", RemoveReport, perm.PERM_SETTINGS, write=True, full=True)
async def delete_web_error(session, args, actor):
    """Удалить отчёт об ошибке веба."""
    from api.v2.routes.web import delete_error_report

    return await delete_error_report(args.report_id, session, actor)


class RemovePlan(Confirmed, TariffID):
    replacement_id: int | None = Field(
        default=None, gt=0, le=2147483647, description="Другой тариф подарков при наличии привязок"
    )


@tool("tariff_delete", RemovePlan, perm.PERM_TARIFFS, write=True, full=True)
async def delete_tariff(session, args, actor):
    """Удалить тариф с сохранением условий существующих подписок."""
    from database.tariffs import remove_admin_tariff

    if not await remove_admin_tariff(session, args.tariff_id, args.replacement_id):
        raise HTTPException(409)
    return {"deleted": True}


class RemoveCoupon(Confirmed):
    coupon_id: int = Field(gt=0, le=2147483647)


@tool("coupon_delete", RemoveCoupon, perm.PERM_COUPONS, write=True, full=True)
async def delete_coupon(session, args, actor):
    """Удалить купон с сохранением истории активаций."""
    from database.coupons import delete_coupon as remove

    code = await session.scalar(select(Coupon.code).where(Coupon.id == args.coupon_id).with_for_update())
    if not code or not await remove(session, code):
        raise HTTPException(404)
    return {"deleted": True}


class RemoveGift(Confirmed, Owner):
    gift_ref: str = Field(pattern="^[0-9a-f]{32}$")


@tool("gift_delete", RemoveGift, perm.PERM_USERS, perm.PERM_GIFTS, write=True, full=True)
async def delete_gift(session, args, actor):
    """Удалить подарок отправителя с сохранением выданных подписок."""
    from api.v2.routes.user_relations import gift_delete

    ids = await session.scalars(select(Gift.gift_id).where(Gift.sender_user_id == args.user_id))
    for key in ids:
        if reference(key) == args.gift_ref:
            await gift_delete(actor, session, args.user_id, key)
            return {"deleted": True}
    raise HTTPException(404)


@tool("trials_reset", Confirmed, perm.PERM_KEY_CREATE, write=True, full=True)
async def restore_all_trials(session, args, actor):
    """Вернуть пробный период всем клиентам без подписок."""
    from api.v2.routes.management import _admin_rate_limit
    from services.trial_restore import restore_trials_without_keys

    await _admin_rate_limit(actor, "restore_trials", 3, 300)
    targets = session.info.pop("mcp_targets")
    restored = await restore_trials_without_keys(session, targets)
    if restored != len(targets):
        raise HTTPException(409)
    return {"restored": restored}


@tool("backup", Confirmed, perm.PERM_MANAGEMENT, write=True, full=True)
async def backup_database(session, args, actor):
    """Создать локальный дамп БД без конфигурации и внешней отправки."""
    from api.v2.routes.management import _admin_rate_limit
    from core.executor import run_io
    from utils.backup import _create_database_backup

    await _admin_rate_limit(actor, "backup", 2, 300)
    path, failure = await run_io(_create_database_backup)
    if failure or not path:
        raise HTTPException(500)
    return {"status": "completed", "destination": "local"}


@tool("restart", Confirmed, perm.PERM_MANAGEMENT, write=True, full=True)
async def restart_bot(session, args, actor):
    """Перезапустить процесс бота после отправки ответа."""
    from api.v2.routes.management import restart_bot as restart

    tasks = BackgroundTasks()
    result = await restart(tasks, actor)
    session.info["mcp_background"] = tasks
    return result


class Detach(Owner, Confirmed):
    channel: Literal["email", "telegram"]


@tool("identity_detach", Detach, perm.PERM_USERS, write=True, full=True)
async def detach_login(session, args, actor):
    """Отвязать email или Telegram клиента, сохранив последний способ входа."""
    from api.v2.routes.user_actions import detach_user_email, detach_user_telegram

    detach = detach_user_email if args.channel == "email" else detach_user_telegram
    return await detach(args.user_id, actor, session)


class Cabinet(Owner, Confirmed):
    tab: CabinetTab


@tool("message_send", Cabinet, perm.PERM_USERS, write=True, full=True)
async def send_cabinet(session, args, actor):
    """Отправить клиенту в Telegram кнопку выбранного раздела кабинета."""
    from api.v2.routes.user_actions import UserCabinetRequest, send_user_cabinet

    return await send_user_cabinet(UserCabinetRequest(tab=args.tab), args.user_id, actor, session)


class Domain(Confirmed):
    domain: str = Field(max_length=253, pattern=r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


@tool("domain_change", Domain, perm.PERM_MANAGEMENT, write=True, full=True)
async def change_domain(session, args, actor):
    """Заменить домен во всех HTTPS-ссылках подписок, включая Remnawave."""
    from api.v2.routes.management import _admin_rate_limit

    from .review import domain_condition

    await _admin_rate_limit(actor, "change_domain", 3, 300)
    base = "https://" + args.domain
    stmt = (
        update(Key)
        .where(domain_condition(args.domain))
        .values(
            key=func.regexp_replace(Key.key, r"^https://[^/]+", base),
            remnawave_link=func.regexp_replace(Key.remnawave_link, r"^https://[^/]+", base),
        )
    )
    return {"updated": await apply_targets(session, stmt, tuple_(Key.user_id, Key.client_id))}


async def apply_targets(session, stmt, identifier):
    """Меняет только сверенный набор записей, отменяя неполное обновление."""
    targets = session.info.pop("mcp_targets")
    for start in range(0, len(targets), 500):
        batch = targets[start : start + 500]
        result = await session.execute(stmt.where(identifier.in_(batch)).execution_options(synchronize_session=False))
        if result.rowcount != len(batch):
            raise HTTPException(409)
    return len(targets)


class Selection(Arguments):
    filter_type: Literal["tariff", "cluster", "created", "expiry"]
    tariff_id: int | None = Field(default=None, gt=0, le=2147483647)
    cluster_name: str | None = Field(default=None, min_length=1, max_length=128)
    created_days: int | None = Field(default=None, ge=1, le=3650)
    created_dir: Literal["older", "newer"] | None = None
    expiry_kind: Literal["expired", "active", "soon"] | None = None
    expiry_days: int | None = Field(default=None, ge=1, le=3650)

    @model_validator(mode="after")
    def check_filter(self):
        """Запрещает неполные и неоднозначные фильтры."""
        required = {
            "tariff": {"tariff_id"},
            "cluster": {"cluster_name"},
            "created": {"created_days", "created_dir"},
            "expiry": {"expiry_kind", "expiry_days"} if self.expiry_kind == "soon" else {"expiry_kind"},
        }
        if set(self.criteria()) != required[self.filter_type] | {"filter_type"}:
            raise ValueError
        return self

    def criteria(self):
        """Выбирает только параметры отбора подписок."""
        return self.model_dump(include=set(Selection.model_fields), exclude_none=True)


async def selection(session, args):
    """Привязывает массовую команду к составу и состоянию подписок."""
    from handlers.admin.bulk.query import fetch_matching_keys

    keys = await fetch_matching_keys(session, args.criteria(), lock=isinstance(args, Confirmed))
    snapshot = sorted(
        orjson.dumps([
            k.user_id,
            k.client_id,
            k.email,
            k.location_revision,
            k.server_id,
            k.tariff_id,
            k.expiry_time,
            k.is_frozen,
            k.current_traffic_limit,
        ])
        for k in keys
    )
    return keys, hashlib.sha256(b"\n".join(snapshot)).hexdigest()


@tool("bulk_preview", Selection, perm.PERM_KEY_VIEW, full=True)
async def preview_subscriptions(session, args, actor):
    """Посчитать подписки по фильтру и получить отпечаток выборки."""
    keys, digest = await selection(session, args)
    return {"expected_count": len(keys), "selection_hash": digest}


class Batch(Selection, Confirmed):
    expected_count: int = Field(gt=0)
    selection_hash: str = Field(pattern="^[0-9a-f]{64}$")
    action: Literal["add_days", "add_gb", "freeze", "unfreeze"]
    value: int = Field(default=0, ge=0, le=365)

    @model_validator(mode="after")
    def check_value(self):
        """Требует величину только для увеличения срока или трафика."""
        if (self.value > 0) != self.action.startswith("add_"):
            raise ValueError
        return self


@tool("bulk_apply", Batch, perm.PERM_MANAGEMENT, perm.PERM_KEY_VIEW, write=True, full=True)
async def update_subscriptions(session, args, actor):
    """Массово продлить, добавить ГБ, заморозить или разморозить проверенную выборку подписок."""
    from handlers.admin.bulk.operations import bulk_add_days, bulk_add_gb, bulk_freeze, bulk_unfreeze

    keys, digest = await selection(session, args)
    if len(keys) != args.expected_count or digest != args.selection_hash:
        raise HTTPException(409)
    operations = {"add_days": bulk_add_days, "add_gb": bulk_add_gb, "freeze": bulk_freeze, "unfreeze": bulk_unfreeze}
    values = [args.value] if args.value else []
    ok, failed, skipped = await operations[args.action](session, keys, *values)
    return {"matched": len(keys), "ok": ok, "failed": failed, "skipped": skipped}


class EditSchedule(Schedule):
    broadcast_id: ResourceID


@tool("broadcast_schedule", EditSchedule, perm.PERM_BROADCASTING, write=True, full=True)
async def edit_broadcast(session, args, actor):
    """Заменить содержимое, аудиторию и время запланированной рассылки, убрав фото."""
    from api.v2.routes.management import ScheduledBroadcastUpdatePayload, update_broadcast_schedule

    payload = ScheduledBroadcastUpdatePayload(
        **args.payload(), photo=None, scheduled_for=datetime.fromtimestamp(args.scheduled_for_unix, UTC)
    )
    result = await update_broadcast_schedule(args.broadcast_id, payload, actor, session)
    await bind_schedule(session, args.broadcast_id)
    return {"broadcast_id": args.broadcast_id, "status": result["item"]["status"]}


class SendNow(Mailing):
    broadcast_id: ResourceID


@tool("broadcast_send", SendNow, perm.PERM_BROADCASTING, write=True, full=True)
async def send_scheduled_now(session, args, actor):
    """Сразу отправить запланированную рассылку при совпадении текста, кнопок и аудитории."""
    from api.v2.routes.management import prepare_broadcast_payload, send_broadcast_schedule_now
    from database.models import ScheduledBroadcast

    item = await session.scalar(
        select(ScheduledBroadcast).where(ScheduledBroadcast.id == args.broadcast_id).with_for_update()
    )
    try:
        prepared = prepare_broadcast_payload(**args.payload(), photo=None, workers=5, messages_per_second=35)
    except ValueError:
        raise HTTPException(400) from None
    if not item or any(
        getattr(item, field) != prepared[field]
        for field in ("text", "send_to", "channel", "cluster_name", "photo", "keyboard_json")
    ):
        raise HTTPException(409)
    await bind_schedule(session, args.broadcast_id)
    result = await send_broadcast_schedule_now(args.broadcast_id, actor, session)
    return {**broadcast_result(result["result"]), "status": result["item"]["status"]}


@tool("audit_drain", Confirmed, perm.PERM_MANAGEMENT, write=True, full=True)
async def persist_audit(session, args, actor):
    """Перенести события аудита из буфера Redis в базу."""
    from api.v2.routes.management import post_audit_drain

    return await post_audit_drain(actor)


class RemoveBatch(Selection, Confirmed):
    expected_count: int = Field(gt=0)
    selection_hash: str = Field(pattern="^[0-9a-f]{64}$")


@tool("bulk_delete", RemoveBatch, perm.PERM_KEY_DELETE, perm.PERM_KEY_VIEW, write=True, full=True)
async def delete_subscriptions(session, args, actor):
    """Безвозвратно удалить всю проверенную выборку подписок с панелей и из базы."""
    from api.v2.routes.keys.admin_subs import sub_delete

    keys, digest = await selection(session, args)
    if len(keys) != args.expected_count or digest != args.selection_hash:
        raise HTTPException(409)
    failed = 0
    for key in sorted(keys, key=lambda k: k.client_id):
        try:
            async with session.begin_nested():
                await checked_key(
                    session,
                    Change(
                        user_id=key.user_id,
                        subscription_ref=reference(key.client_id),
                        expected_expiry_ms=key.expiry_time,
                        confirm=True,
                    ),
                    bool(key.is_frozen),
                )
                await sub_delete(key.client_id, actor, session)
        except HTTPException:
            failed += 1
    return {"matched": len(keys), "ok": len(keys) - failed, "failed": failed}
