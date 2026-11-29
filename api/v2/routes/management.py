import re

from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import distinct, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.admin_permissions import admin_action_capabilities, require_admin_action
from api.depends import get_session, verify_identity_admin, verify_identity_admin_short
from api.shared.broadcast_admin import (
    BroadcastLaunchPayload,
    DomainChange,
    MaintenanceUpdate,
    ScheduledBroadcastCreatePayload,
    ScheduledBroadcastUpdatePayload,
    get_broadcast_bot,
    require_future_schedule,
    resolve_update_payload,
    restart_bot_process,
)
from api.v2.schemas.audit import (
    AuditEventListResponse,
    AuditEventResponse,
    CampaignAuditItem,
    CampaignAuditPage,
)
from audit import drain_audit_redis_to_db, list_audit_events
from core.bootstrap import MANAGEMENT_CONFIG
from core.client_origin import WEB_ORIGINS
from core.executor import spawn
from core.redis_cache import cache_incr
from core.settings.management_config import update_management_config
from database import async_session_maker
from database.audit import fetch_campaign_audit_page
from database.models import Identity, Key, Server, User
from database.scheduled_broadcasts import (
    cancel_scheduled_broadcast,
    create_scheduled_broadcast,
    get_scheduled_broadcast,
    list_scheduled_broadcasts,
    mark_scheduled_broadcast_cancelled,
    mark_scheduled_broadcast_failed,
    mark_scheduled_broadcast_sent,
    start_scheduled_broadcast,
    update_scheduled_broadcast,
)
from filters.admin_actions import BULK_ACTION_PERMISSIONS
from filters.permissions import (
    PERM_ADS,
    PERM_KEY_CREATE,
    PERM_KEY_VIEW,
    PERM_USERS,
)
from handlers.admin.sender.scheduled_service import (
    execute_broadcast_payload,
    execute_scheduled_broadcast,
    prepare_broadcast_payload,
    scheduled_broadcast_to_dict,
)
from logger import logger
from services.user_audit import campaign_event_destination, campaign_event_kind, campaign_event_label
from utils.backup import backup_database


router = APIRouter()


async def _admin_rate_limit(request_or_identity, action: str, max_calls: int, window_sec: int) -> None:
    identity_id = getattr(request_or_identity, "id", "unknown")
    key = f"admin_rl:{action}:{identity_id}"
    count = await cache_incr(key, window_sec)
    if count > max_calls:
        raise HTTPException(status_code=429, detail="Слишком много запросов. Попробуйте позже.")


class BulkFilterPayload(BaseModel):
    filter_type: Literal["tariff", "cluster", "created", "expiry"]
    tariff_id: int | None = None
    cluster_name: str | None = None
    created_days: int | None = None
    created_dir: Literal["older", "newer"] | None = None
    expiry_kind: Literal["expired", "active", "soon"] | None = None
    expiry_days: int | None = None


class BulkApplyPayload(BulkFilterPayload):
    action: Literal["add_days", "add_gb", "freeze", "unfreeze", "delete"]
    value: int = 0


@router.post("/bulk/preview")
async def bulk_preview(
    payload: BulkFilterPayload,
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Сколько ключей попадает под фильтр (без действия)."""
    await require_admin_action(session, identity, PERM_KEY_VIEW)
    from handlers.admin.bulk.query import fetch_matching_keys

    keys = await fetch_matching_keys(session, payload.model_dump(exclude_none=True))
    return {"count": len(keys)}


@router.post("/bulk/apply")
async def bulk_apply(
    payload: BulkApplyPayload,
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Массовое действие над ключами по фильтру."""
    permission = BULK_ACTION_PERMISSIONS.get(payload.action)
    if permission is not None:
        await require_admin_action(session, identity, permission)
    from handlers.admin.bulk.operations import (
        bulk_add_days,
        bulk_add_gb,
        bulk_delete,
        bulk_freeze,
        bulk_unfreeze,
    )
    from handlers.admin.bulk.query import fetch_matching_keys

    data = payload.model_dump(exclude_none=True)
    keys = await fetch_matching_keys(session, data)
    if not keys:
        return {"matched": 0, "ok": 0, "failed": 0}

    if payload.action == "add_days":
        ok, failed, _ = await bulk_add_days(session, keys, int(payload.value))
    elif payload.action == "add_gb":
        ok, failed, _ = await bulk_add_gb(session, keys, int(payload.value))
    elif payload.action == "freeze":
        ok, failed, _ = await bulk_freeze(session, keys)
    elif payload.action == "unfreeze":
        ok, failed, _ = await bulk_unfreeze(session, keys)
    elif payload.action == "delete":
        ok, failed, _ = await bulk_delete(session, keys)
    else:
        raise HTTPException(status_code=400, detail="Unknown action")

    return {"matched": len(keys), "ok": int(ok), "failed": int(failed)}


@router.get("/status")
async def get_status(identity=Depends(verify_identity_admin)):
    """Текущий статус: maintenance и management config."""
    return {
        "maintenance_enabled": bool(MANAGEMENT_CONFIG.get("MAINTENANCE_ENABLED", False)),
        "management": dict(MANAGEMENT_CONFIG or {}),
    }


@router.post("/maintenance")
async def set_maintenance(
    payload: MaintenanceUpdate,
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Включение/выключение режима обслуживания."""
    current_config = dict(MANAGEMENT_CONFIG or {})
    current_config["MAINTENANCE_ENABLED"] = bool(payload.enabled)
    await update_management_config(session, current_config)
    return {"maintenance_enabled": bool(MANAGEMENT_CONFIG.get("MAINTENANCE_ENABLED", False))}


@router.post("/restart")
async def restart_bot(
    background: BackgroundTasks,
    identity=Depends(verify_identity_admin),
):
    """Запуск перезапуска бота в фоне."""
    await _admin_rate_limit(identity, "restart", max_calls=3, window_sec=60)
    background.add_task(restart_bot_process)
    return {"status": "restarting"}


@router.post("/change-domain")
async def change_domain(
    payload: DomainChange,
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Массовая замена домена в ключах и remnawave_link."""
    await _admin_rate_limit(identity, "change_domain", max_calls=3, window_sec=300)
    domain = payload.domain.strip()
    if not domain or " " in domain or not re.fullmatch(r"[a-zA-Z0-9.-]+", domain):
        raise HTTPException(status_code=400, detail="Invalid domain")
    new_domain_url = f"https://{domain}"
    stmt = (
        update(Key)
        .values(
            key=func.regexp_replace(Key.key, r"^https://[^/]+", new_domain_url),
            remnawave_link=func.regexp_replace(Key.remnawave_link, r"^https://[^/]+", new_domain_url),
        )
        .where(
            (Key.key.startswith("https://") & ~Key.key.startswith(new_domain_url))
            | (Key.remnawave_link.startswith("https://") & ~Key.remnawave_link.startswith(new_domain_url))
        )
    )
    result = await session.execute(stmt)
    return {"updated": result.rowcount or 0}


@router.post("/restore-trials")
async def restore_trials(
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Сбрасывает trial=0 у пользователей без ключей."""
    await require_admin_action(session, identity, PERM_KEY_CREATE)
    await _admin_rate_limit(identity, "restore_trials", max_calls=3, window_sec=300)
    stmt = (
        update(User)
        .where(
            User.trial == 1,
            ~exists(select(Key.user_id).where(Key.user_id == User.id)),
        )
        .values(trial=0)
    )
    result = await session.execute(stmt)
    return {"restored": result.rowcount or 0}


@router.post("/backup")
async def trigger_backup(identity=Depends(verify_identity_admin)):
    """Запуск бэкапа БД в фоне."""
    await _admin_rate_limit(identity, "backup", max_calls=2, window_sec=300)

    async def _run_backup() -> None:
        exception = await backup_database()
        if exception:
            logger.error(f"[Site:Admin] Резервная копия завершилась с ошибкой: {exception}")

    spawn(_run_backup())
    return {"status": "backup_started"}


@router.get("/broadcast/clusters")
async def get_broadcast_clusters(
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    """Список кластеров для рассылки по кластеру."""
    result = await session.execute(select(distinct(Server.cluster_name)).where(Server.cluster_name.is_not(None)))
    clusters = sorted([row[0] for row in result.all() if row and row[0]])
    return {"clusters": clusters}


@router.get("/audit-events", response_model=AuditEventListResponse)
async def get_audit_events_history(
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
    identity_id: str | None = Query(None, description="Фильтр по identity_id"),
    tg_id: int | None = Query(None, description="Фильтр по Telegram user id"),
    channel: str | None = Query(None, description="api или telegram"),
    event_type: str | None = Query(None, description="Точный event_type"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    """История аудита клиента по identity_id и/или tg_id."""
    if identity_id is None and tg_id is None:
        raise HTTPException(status_code=400, detail="Укажите identity_id или tg_id")

    events = await list_audit_events(
        session,
        identity_id=identity_id,
        tg_id=tg_id,
        channel=channel,
        event_type=event_type,
        limit=limit,
        offset=offset,
    )
    return AuditEventListResponse(
        items=[
            AuditEventResponse(
                id=getattr(event, "id", None),
                event_type=event.event_type,
                channel=event.channel,
                actor_identity_id=event.actor_identity_id,
                actor_tg_id=event.actor_tg_id,
                path_or_handler=event.path_or_handler,
                entity_type=event.entity_type,
                entity_id=event.entity_id,
                result=event.result,
                reason=event.reason,
                metadata=event.metadata_,
                request_id=event.request_id,
                created_at=event.created_at,
            )
            for event in events
        ],
        limit=limit,
        offset=offset,
    )


@router.get("/campaign-audit", response_model=CampaignAuditPage)
async def get_campaign_audit(
    identity: Annotated[Identity, Depends(verify_identity_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
    source: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    user_id: Annotated[int | None, Query(gt=0, le=2**63 - 1)] = None,
    event: Literal["trial_issued", "purchase", "web_page_viewed", "utm_link_opened"] | None = None,
    include_api_requests: bool = False,
    before: datetime | None = None,
    before_id: Annotated[int | None, Query(gt=0)] = None,
    after: datetime | None = None,
    after_id: Annotated[int | None, Query(gt=0)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
):
    """Показывает сохранённые действия клиентов после присвоения рекламной метки."""
    await require_admin_action(session, identity, PERM_ADS, PERM_USERS)
    if (before is None) != (before_id is None) or (after is None) != (after_id is None):
        raise HTTPException(422, "Для перехода между страницами нужны время и ID события")
    if before is not None and after is not None:
        raise HTTPException(422, "Укажите только одно направление просмотра")
    if before is not None and before.tzinfo is not None:
        before = before.astimezone(UTC).replace(tzinfo=None)
    if after is not None and after.tzinfo is not None:
        after = after.astimezone(UTC).replace(tzinfo=None)
    rows = await fetch_campaign_audit_page(
        session,
        source=source,
        user_id=user_id,
        event_filter=event,
        before=before,
        before_id=before_id,
        after=after,
        after_id=after_id,
        include_api_requests=include_api_requests,
        limit=limit,
    )
    items = []
    page = rows[:limit]
    for row in reversed(page) if after is not None else page:
        name = " ".join(part for part in (row.first_name, row.last_name) if part)
        channel = row.channel
        if row.event_type in ("web_page_viewed", "trial_issued") and row.details.get("origin") in WEB_ORIGINS:
            channel = row.details["origin"]
        elif row.event_type == "admin_user_source_assigned":
            channel = "admin"
        items.append(
            CampaignAuditItem(
                id=row.id,
                user_id=row.user_id,
                client_name=name or (f"@{row.username}" if row.username else f"#{row.user_id}"),
                source_code=row.source_code,
                source_name=row.source_name,
                kind=f"audit_{campaign_event_kind(row.event_type, row.path_or_handler)}",
                label=campaign_event_label(row.event_type, row.path_or_handler, row.details),
                destination=campaign_event_destination(row.event_type, row.details),
                channel=channel,
                result=row.result,
                created_at=row.created_at.replace(tzinfo=UTC),
            )
        )
    capabilities = await admin_action_capabilities(session, identity, {"profile": (PERM_KEY_VIEW,)})
    return CampaignAuditPage(
        items=items,
        has_next=after is not None or len(rows) > limit,
        has_previous=before is not None or (after is not None and len(rows) > limit),
        can_open_profile=capabilities["profile"],
    )


@router.post("/audit-drain")
async def post_audit_drain(identity=Depends(verify_identity_admin_short)):
    """Выгружает буфер аудита из Redis в БД. Для вызова по крону (например 0 0 * * * в 00:00)."""
    try:
        count = await drain_audit_redis_to_db(async_session_maker)
        return {"success": True, "drained": count}
    except Exception as exc:
        logger.warning("[Site:Audit] Перенос событий из Redis в базу не удался: {}", exc)
        raise HTTPException(status_code=500, detail="Внутренняя ошибка при дренаже аудита") from exc


@router.post("/broadcast")
async def launch_broadcast(
    payload: BroadcastLaunchPayload,
    identity=Depends(verify_identity_admin_short),
):
    """Запуск рассылки по выбранной аудитории. Сессия БД не держится на время рассылки."""
    await _admin_rate_limit(identity, "broadcast", max_calls=5, window_sec=300)
    try:
        prepared = prepare_broadcast_payload(
            send_to=payload.send_to,
            text=payload.text,
            photo=payload.photo,
            cluster_name=payload.cluster_name,
            workers=payload.workers,
            messages_per_second=payload.messages_per_second,
            channel=payload.channel,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await execute_broadcast_payload(prepared, bot=get_broadcast_bot())


@router.post("/broadcast/scheduled")
async def create_broadcast_schedule(
    payload: ScheduledBroadcastCreatePayload,
    identity=Depends(verify_identity_admin_short),
    session: AsyncSession = Depends(get_session),
):
    try:
        prepared = prepare_broadcast_payload(
            send_to=payload.send_to,
            text=payload.text,
            photo=payload.photo,
            cluster_name=payload.cluster_name,
            workers=payload.workers,
            messages_per_second=payload.messages_per_second,
            channel=payload.channel,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    broadcast = await create_scheduled_broadcast(
        session,
        created_by_tg_id=getattr(identity, "tg_id", None),
        send_to=prepared["send_to"],
        channel=prepared["channel"],
        cluster_name=prepared["cluster_name"],
        text=prepared["text"],
        photo=prepared["photo"],
        keyboard_json=prepared["keyboard_json"],
        scheduled_for=require_future_schedule(payload.scheduled_for),
        workers=prepared["workers"],
        messages_per_second=prepared["messages_per_second"],
    )
    return {"success": True, "item": scheduled_broadcast_to_dict(broadcast)}


@router.get("/broadcast/scheduled")
async def list_broadcast_schedules(
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
    status: str | None = Query(None, description="Фильтр статусов через запятую"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
):
    statuses = [item.strip() for item in (status or "").split(",") if item.strip()] or None
    items = await list_scheduled_broadcasts(session, statuses=statuses, limit=limit, offset=offset)
    return {"items": [scheduled_broadcast_to_dict(item) for item in items], "limit": limit, "offset": offset}


@router.get("/broadcast/scheduled/{broadcast_id}")
async def get_broadcast_schedule(
    broadcast_id: str,
    identity=Depends(verify_identity_admin),
    session: AsyncSession = Depends(get_session),
):
    item = await get_scheduled_broadcast(session, broadcast_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Scheduled broadcast not found")
    return {"item": scheduled_broadcast_to_dict(item)}


@router.patch("/broadcast/scheduled/{broadcast_id}")
async def update_broadcast_schedule(
    broadcast_id: str,
    payload: ScheduledBroadcastUpdatePayload,
    identity=Depends(verify_identity_admin_short),
    session: AsyncSession = Depends(get_session),
):
    current = await get_scheduled_broadcast(session, broadcast_id)
    if current is None:
        raise HTTPException(status_code=404, detail="Scheduled broadcast not found")
    try:
        values = resolve_update_payload(payload, current)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    updated = await update_scheduled_broadcast(session, broadcast_id, **values)
    if updated is None:
        raise HTTPException(status_code=409, detail="Scheduled broadcast can no longer be edited")
    return {"success": True, "item": scheduled_broadcast_to_dict(updated)}


@router.post("/broadcast/scheduled/{broadcast_id}/cancel")
async def cancel_broadcast_schedule(
    broadcast_id: str,
    identity=Depends(verify_identity_admin_short),
    session: AsyncSession = Depends(get_session),
):
    item = await cancel_scheduled_broadcast(session, broadcast_id)
    if item is None:
        raise HTTPException(status_code=409, detail="Scheduled broadcast can no longer be cancelled")
    return {"success": True, "item": scheduled_broadcast_to_dict(item)}


@router.post("/broadcast/scheduled/{broadcast_id}/send-now")
async def send_broadcast_schedule_now(
    broadcast_id: str,
    identity=Depends(verify_identity_admin_short),
    session: AsyncSession = Depends(get_session),
):
    await _admin_rate_limit(identity, "broadcast_now", max_calls=5, window_sec=300)
    item = await start_scheduled_broadcast(session, broadcast_id)
    if item is None:
        raise HTTPException(status_code=409, detail="Scheduled broadcast can no longer be sent now")
    await session.commit()
    try:
        result = await execute_scheduled_broadcast(item, bot=get_broadcast_bot())
    except Exception as exc:
        logger.error("[Site:Broadcast] Немедленная отправка рассылки {} не удалась: {}", broadcast_id, exc)
        await mark_scheduled_broadcast_failed(session, broadcast_id, str(exc))
        await session.commit()
        raise HTTPException(status_code=500, detail="Ошибка при выполнении рассылки") from exc
    if result.get("stopped"):
        item = await mark_scheduled_broadcast_cancelled(session, broadcast_id, result)
    elif result.get("success"):
        item = await mark_scheduled_broadcast_sent(session, broadcast_id, result)
    else:
        item = await mark_scheduled_broadcast_failed(session, broadcast_id, result.get("message", "Broadcast failed"))
    return {"success": bool(result.get("success")), "item": scheduled_broadcast_to_dict(item), "result": result}
