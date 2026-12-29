from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from api.shared.broadcast_admin import ScheduledBroadcastUpdatePayload, resolve_update_payload
from database.models import ScheduledBroadcast
from database.scheduled_broadcasts import (
    cancel_scheduled_broadcast,
    get_scheduled_broadcast,
    list_scheduled_broadcasts,
    update_scheduled_broadcast,
)
from handlers.admin.sender.scheduled_service import scheduled_broadcast_to_dict


async def _require_schedule(session: AsyncSession, broadcast_id: str) -> ScheduledBroadcast:
    item = await get_scheduled_broadcast(session, broadcast_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Scheduled broadcast not found")
    return item


async def list_schedules(session: AsyncSession, status: str | None, limit: int, offset: int) -> dict:
    statuses = [item.strip() for item in (status or "").split(",") if item.strip()] or None
    items = await list_scheduled_broadcasts(session, statuses=statuses, limit=limit, offset=offset)
    return {"items": [scheduled_broadcast_to_dict(item) for item in items], "limit": limit, "offset": offset}


async def get_schedule(session: AsyncSession, broadcast_id: str) -> dict:
    item = await _require_schedule(session, broadcast_id)
    return {"item": scheduled_broadcast_to_dict(item)}


async def update_schedule(session: AsyncSession, broadcast_id: str, payload: ScheduledBroadcastUpdatePayload) -> dict:
    current = await _require_schedule(session, broadcast_id)
    try:
        values = resolve_update_payload(payload, current)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    updated = await update_scheduled_broadcast(session, broadcast_id, **values)
    if updated is None:
        raise HTTPException(status_code=409, detail="Scheduled broadcast can no longer be edited")
    return {"success": True, "item": scheduled_broadcast_to_dict(updated)}


async def cancel_schedule(session: AsyncSession, broadcast_id: str) -> dict:
    item = await cancel_scheduled_broadcast(session, broadcast_id)
    if item is None:
        raise HTTPException(status_code=409, detail="Scheduled broadcast can no longer be cancelled")
    return {"success": True, "item": scheduled_broadcast_to_dict(item)}
