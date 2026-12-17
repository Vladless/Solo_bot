import hashlib

import orjson

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from sqlalchemy import exists, select

from api.admin_permissions import _admin_access, require_full_admin
from core.executor import run_io
from database.models import (
    AuditEvent,
    Coupon,
    Gift,
    Identity,
    IdentitySession,
    Key,
    News,
    ScheduledBroadcast,
    Tariff,
    User,
)
from database.timestamps import utc_now_naive

from . import approvals
from .catalog import permitted
from .tools import Change, resolve


def fingerprint(data):
    """Фиксирует значимые поля без их раскрытия в интерфейсе."""
    return hashlib.sha256(orjson.dumps(jsonable_encoder(data), option=orjson.OPT_SORT_KEYS)).hexdigest()


def domain_condition(domain):
    """Выбирает ссылки с отличающимся доменом."""
    base = f"https://{domain}"

    def changed(field):
        """Сравнивает имя хоста целиком."""
        return field.startswith("https://") & (field != base) & ~field.startswith(base + "/")

    return changed(Key.key) | changed(Key.remnawave_link)


def trial_condition():
    """Выбирает клиентов, которым можно вернуть пробный период."""
    return (User.trial == 1) & ~exists(select(Key.user_id).where(Key.user_id == User.id))


def locked(query, execute):
    """При исполнении удерживает блокировки до завершения записи."""
    return query.with_for_update().execution_options(populate_existing=True) if execute else query


async def snapshot(session, tool, args, execute=False):
    """Готовит проверяемый снимок и безопасное представление операции."""
    name = tool.name
    summary = {}
    state = []
    if tool.preview:
        summary, state = await tool.preview(session, args, execute)
    elif tool.owner:
        pass
    elif name in {"assign_ticket", "set_ticket_status", "reply_ticket", "set_ticket_priority"}:
        from .support import preview

        summary, state = await preview(session, args, execute)
    elif name in {
        "delete_user",
        "edit_user_name",
        "detach_login",
        "send_user_message",
        "send_cabinet",
        "issue_subscription",
    }:
        u = await session.scalar(locked(select(User).where(User.id == args.user_id), execute))
        if not u:
            raise HTTPException(404)
        state = [u.tg_id, u.identity_id, u.created_at]
        if name == "delete_user":
            keys = await session.scalars(
                locked(select(Key).where(Key.user_id == u.id).order_by(Key.client_id), execute)
            )
            state.extend([u.balance, [key_state(k) for k in keys]])
            summary = {
                "Подписок к удалению": len(state[-1]),
                "Баланс": u.balance,
                "Действие": "Безвозвратное удаление клиента",
            }
        elif name == "edit_user_name":
            state.extend([u.first_name, u.last_name])
            summary = {
                "Имя сейчас": u.first_name,
                "Фамилия сейчас": u.last_name,
                "Фамилия после изменения": (
                    "Без изменений" if "last_name" not in args.model_fields_set else args.last_name or "Очистить"
                ),
            }
        elif name == "detach_login" and u.identity_id:
            identity = await session.scalar(locked(select(Identity).where(Identity.id == u.identity_id), execute))
            if identity:
                state.extend([identity.email, identity.tg_id])
        elif name == "issue_subscription":
            state.append(await tariff_state(session, args.tariff_id, execute))
    elif isinstance(args, Change):
        client = await resolve(session, args)
        row = await session.scalar(
            locked(select(Key).where(Key.user_id == args.user_id, Key.client_id == client), execute)
        )
        if not row:
            raise HTTPException(404)
        state = key_state(row)
        if name == "change_subscription_tariff":
            state.append(await tariff_state(session, args.tariff_id, execute))
    elif name in {"set_news_visibility", "delete_news", "edit_news_draft"}:
        row = await session.scalar(locked(select(News).where(News.id == args.news_id), execute))
        if not row:
            raise HTTPException(404)
        summary = {c.name: getattr(row, c.name) for c in News.__table__.columns}
    elif name in {"change_domain", "restore_all_trials"}:
        query = (
            select(Key.user_id, Key.client_id, Key.key, Key.remnawave_link)
            .where(domain_condition(args.domain))
            .order_by(Key.user_id, Key.client_id)
            if name == "change_domain"
            else select(User.id).where(trial_condition()).order_by(User.id)
        )
        state = [list(row) for row in (await session.execute(locked(query, execute))).all()]
        summary = {"Количество затронутых записей": len(state)}
        if execute:
            session.info["mcp_targets"] = [tuple(row[:2]) if name == "change_domain" else row[0] for row in state]
    elif name in {"send_broadcast", "schedule_broadcast", "edit_broadcast", "send_scheduled_now", "cancel_broadcast"}:
        from database.broadcasts import get_recipients

        if hasattr(args, "broadcast_id"):
            row = await session.scalar(
                locked(select(ScheduledBroadcast).where(ScheduledBroadcast.id == args.broadcast_id), execute)
            )
            if not row:
                raise HTTPException(404)
            state.append([
                row.updated_at,
                row.status,
                row.scheduled_for,
                row.text,
                row.photo,
                row.keyboard_json,
                row.send_to,
                row.channel,
                row.cluster_name,
            ])
        if name != "cancel_broadcast":
            ids, total = await get_recipients(
                session, args.send_to, args.cluster_name, channel=args.channel, canonical=True
            )
            state.append(sorted(map(int, ids)))
            summary = {"Получателей": total, "Проверка": "Отправка отменится при изменении состава аудитории"}
            if execute:
                session.info["mcp_audience"] = fingerprint(sorted(map(int, ids)))
    elif name == "backup_database":
        summary = {
            "Состав": "Только дамп БД с персональными данными",
            "Назначение": "Локальный каталог резервных копий. Без S3 и Telegram.",
        }
    elif name == "delete_coupon":
        row = await session.scalar(locked(select(Coupon).where(Coupon.id == args.coupon_id), execute))
        if not row:
            raise HTTPException(404)
        state = [row.code, row.amount, row.percent, row.days, row.usage_limit, row.usage_count]
        summary = {"Использований": row.usage_count, "Лимит": row.usage_limit}
    elif name in {"delete_tariff", "set_tariff_price", "set_tariff_enabled"}:
        state = await tariff_state(session, args.tariff_id, execute)
        if name == "delete_tariff":
            gifts = list(
                await session.scalars(
                    locked(select(Gift.gift_id).where(Gift.tariff_id == args.tariff_id).order_by(Gift.gift_id), execute)
                )
            )
            state.append(gifts)
            summary = {"Связанных подарков": len(gifts)}
            if args.replacement_id is not None:
                state.append(await tariff_state(session, args.replacement_id, execute))
    return {"summary": jsonable_encoder(summary), "hash": fingerprint(state)}


def key_state(row):
    """Фиксирует владельца, привязку к панели и текущие условия."""
    return [
        row.user_id,
        row.client_id,
        row.email,
        row.created_at,
        row.server_id,
        row.location_revision,
        row.key,
        row.remnawave_link,
        row.tariff_id,
        row.expiry_time,
        row.is_frozen,
        row.alias,
        row.current_device_limit,
        row.current_traffic_limit,
    ]


async def tariff_state(session, key, execute):
    """Фиксирует актуальную версию тарифа."""
    row = await session.scalar(locked(select(Tariff).where(Tariff.id == key), execute))
    if not row:
        raise HTTPException(404)
    return [row.name, row.group_code, row.updated_at, row.price_rub, row.is_active, row.duration_days]


async def check_decision(session, item):
    """Проверяет решение в БД и исключает повтор из восстановленной очереди."""
    entry = await session.scalar(
        select(AuditEvent)
        .where(
            AuditEvent.channel == "mcp",
            AuditEvent.entity_id == item["id"],
            (
                (AuditEvent.result == "success")
                | ((AuditEvent.result == "started") & (AuditEvent.event_type == "mcp.tool"))
            ),
        )
        .order_by(AuditEvent.id.desc())
        .limit(1)
        .with_for_update()
    )
    if (
        not entry
        or entry.result != "success"
        or entry.path_or_handler != "approve"
        or entry.actor_identity_id != item["reviewer"]["identity"]
        or entry.actor_tg_id != item["reviewer"]["tg"]
        or (entry.metadata_ or {}).get("token_id") != item["token_id"]
    ):
        raise HTTPException(403)


async def verify_execution(session, item, actor, grant, tool, args):
    """Перепроверяет обе роли, веб-сессию и предмет согласия перед записью."""
    reviewer = item["reviewer"]
    identity = await session.scalar(
        select(Identity)
        .join(IdentitySession, IdentitySession.identity_id == Identity.id)
        .where(
            Identity.id == reviewer["identity"],
            IdentitySession.id == reviewer["session"],
            (IdentitySession.expires_at.is_(None)) | (IdentitySession.expires_at > utc_now_naive()),
        )
        .execution_options(populate_existing=True)
    )
    if not identity or not identity.is_admin or identity.tg_id != reviewer["tg"]:
        raise HTTPException(403)
    await require_full_admin(session, identity)
    if not permitted(tool, *await _admin_access(session, actor)):
        raise HTTPException(403)
    if item["snapshot"] != await snapshot(session, tool, args, True):
        raise HTTPException(409)
    if not await run_io(approvals.valid, item, grant):
        raise HTTPException(403)
