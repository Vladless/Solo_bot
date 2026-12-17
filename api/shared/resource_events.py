import asyncio
import json

from collections.abc import AsyncIterator
from datetime import UTC, datetime

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import or_, select

from api.depends import verify_session_identity
from api.shared.redis_stream import redis_subscription
from database import async_session_maker
from database.models import IdentitySession, User
from database.users import get_billing_user_id_for_identity
from logger import logger
from services.resource_events import resource_channel, valid_resource_topic
from settings.config import REDIS_URL


router = APIRouter(tags=["Resources"])
_POLL = 'data: {"poll":true}\n\n'
_HEARTBEAT = 'data: {"topics":[]}\n\n'


async def _still_authorized(token_hash: str, identity_id: str, user_id: int) -> bool:
    """Проверяет отзыв сессии и смену владельца без продления сессии."""
    async with async_session_maker() as session:
        found = await session.scalar(
            select(IdentitySession.id)
            .join(User, User.identity_id == IdentitySession.identity_id)
            .where(
                IdentitySession.token_hash == token_hash,
                IdentitySession.identity_id == identity_id,
                or_(
                    IdentitySession.expires_at.is_(None),
                    IdentitySession.expires_at > datetime.now(UTC).replace(tzinfo=None),
                ),
                User.id == user_id,
            )
        )
        return found is not None


def _topics(message: dict | None) -> list[str]:
    """Отбрасывает служебные сообщения Redis и любые данные помимо имён."""
    if not message or message.get("type") != "message":
        return []
    try:
        payload = json.loads(message.get("data"))
    except (ValueError, TypeError):
        return []
    topics = payload.get("topics") if isinstance(payload, dict) else None
    if not isinstance(topics, list):
        return []
    return sorted({topic for topic in topics if valid_resource_topic(topic)})


async def _stream(request: Request, token_hash: str, identity_id: str, user_id: int | None) -> AsyncIterator[str]:
    """Передаёт события клиента либо предлагает сверку по таймеру."""
    if user_id is None or not REDIS_URL:
        yield _POLL
        return
    try:
        channels = (resource_channel(user_id=user_id), resource_channel(identity_id=identity_id))
        async with redis_subscription(
            REDIS_URL, *channels, max_connections=1, socket_connect_timeout=4, subscribe_timeout=5
        ) as subscriber:
            yield _HEARTBEAT
            last_check = asyncio.get_running_loop().time()
            while not await request.is_disconnected():
                message = await subscriber.get_message(timeout=15.0)
                topics = _topics(message)
                now = asyncio.get_running_loop().time()
                if topics or now - last_check >= 60:
                    if not await _still_authorized(token_hash, identity_id, user_id):
                        return
                    last_check = now
                if topics:
                    yield f"data: {json.dumps({'topics': topics})}\n\n"
                elif message is None:
                    yield _HEARTBEAT
    except Exception as exc:
        logger.debug("[Resources] Поток обновлений недоступен ({})", type(exc).__name__)
        yield _POLL


@router.get("/api/resources/events")
async def resource_events(request: Request) -> StreamingResponse:
    """Освобождает соединение с БД до открытия потока событий."""
    async with async_session_maker() as session:
        identity = await verify_session_identity(request, session)
        identity_id = identity.id
        token_hash = request.state.auth_session.token_hash
        user_id = await get_billing_user_id_for_identity(session, identity_id)
        await session.commit()
    return StreamingResponse(
        _stream(request, token_hash, identity_id, user_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "private, no-store, no-transform", "X-Accel-Buffering": "no"},
    )
