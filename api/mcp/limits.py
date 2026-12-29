import hashlib
import time

import orjson

from fastapi import HTTPException

from core.executor import run_io
from core.redis_cache import cache_incr_checked

from . import tokens


def fallback(key, limit):
    """Делит лимиты между процессами даже при недоступном Redis."""
    stamp = int(time.time())
    bucket = hashlib.sha256(key.encode()).hexdigest()[:2]
    path = tokens.DIRECTORY / f".limits-{bucket}"
    with tokens.locked():
        entries = orjson.loads(path.read_bytes()) if path.exists() else {}
        entries = {k: v for k, v in entries.items() if v[0] > stamp}
        if key not in entries and len(entries) >= 256:
            return False
        counter = entries.setdefault(key, [stamp + 60, 0])
        if counter[1] >= limit:
            return False
        counter[1] += 1
        tokens.save_json(path, orjson.dumps(entries))
        return True


async def enforce(key, limit):
    """Проверяет единый лимит до выполнения MCP."""
    key = "mcp:" + hashlib.sha256(key.encode()).hexdigest()
    count, shared = await cache_incr_checked(key, 60)
    if count > limit or (not shared and not await run_io(fallback, key, limit)):
        raise HTTPException(429, headers={"Retry-After": "60"})
