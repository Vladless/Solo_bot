import asyncio

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING

from anyio import CancelScope

from logger import logger


if TYPE_CHECKING:
    from redis.asyncio.client import PubSub


@asynccontextmanager
async def redis_subscription(
    url: str,
    *channels: str,
    max_connections: int,
    socket_connect_timeout: float | None = None,
    subscribe_timeout: float | None = None,
) -> AsyncIterator["PubSub"]:
    """Закрывает выделенную подписку и клиент Redis даже при отмене потока."""
    from redis.asyncio import from_url

    resources = AsyncExitStack()
    try:
        client = await resources.enter_async_context(
            from_url(
                url,
                encoding="utf-8",
                decode_responses=True,
                max_connections=max_connections,
                socket_connect_timeout=socket_connect_timeout,
            )
        )
        subscriber = await resources.enter_async_context(client.pubsub(ignore_subscribe_messages=True))
        async with asyncio.timeout(subscribe_timeout):
            await subscriber.subscribe(*channels)
        yield subscriber
    finally:
        with CancelScope(shield=True):
            try:
                await resources.aclose()
            except Exception as exc:
                logger.debug("[SSE] Ошибка закрытия соединения Redis ({})", type(exc).__name__)
