import asyncio
import threading

from dataclasses import dataclass
from typing import Any

from core.redis_cache import cache_incr_checked, cache_key
from core.settings.remnawave_config import REMNAWAVE_CONFIG
from logger import logger


@dataclass(frozen=True)
class HwidCheck:
    status: str
    count: int | None = None


_in_progress: set[tuple[str, str, int]] = set()
_guard = threading.Lock()


def saved_device_limit(key, tariff) -> int | None:
    """Берёт итог с пакетами, затем выбор клиента и только потом фиксированный тариф."""
    value = key.get("current_device_limit")
    if value is None:
        value = key.get("selected_device_limit")
    if value is None and tariff and not tariff.get("configurable"):
        value = tariff.get("device_limit")
    return value if type(value) is int and value >= 0 else None


async def _inspect(api, client_id, email, limit, *, reduced, audit, panel):
    """Проверяет превышение и исключает параллельный сброс."""
    count = None
    if not reduced or audit:
        devices = await api.get_user_hwid_devices(client_id, username=email)
        if not isinstance(devices, list):
            raise ValueError("список HWID недоступен")
        ids = {
            d["hwid"] for d in devices if isinstance(d, dict) and isinstance(d.get("hwid"), str) and d["hwid"].strip()
        }
        if len(ids) != len(devices):
            raise ValueError("неполный или неоднозначный список HWID")
        count = len(ids)
        if not count or count <= limit:
            return HwidCheck("ok", count)
        if audit == "report":
            return HwidCheck("excess", count)

    if audit:
        if REMNAWAVE_CONFIG.get("HWID_AUDIT_MODE") != audit:
            return HwidCheck("disabled", count)
        profile = await api.get_user_by_uuid(client_id, username=email)
        if (
            not isinstance(profile, dict)
            or type(profile.get("hwidDeviceLimit")) is not int
            or profile["hwidDeviceLimit"] != limit
        ):
            logger.warning(
                "[HWID] {} — лимит панели не подтверждён, ожидается {}. Нужна повторная проверка", client_id, limit
            )
            return HwidCheck("unconfirmed", count)
        if profile.get("username") != email or (
            str(client_id) not in {str(profile.get("vlessUuid") or ""), str(profile.get("uuid") or "")}
            and not api._matches_subscription_binding(client_id, profile)
        ):
            raise ValueError("панель вернула другую подписку")
        if profile.get("status", "ACTIVE") != "ACTIVE":
            raise ValueError("подписка не активна на панели")

    key = (panel, client_id, limit)
    with _guard:
        if key in _in_progress:
            return HwidCheck("busy", count)
        _in_progress.add(key)

    try:
        try:
            async with asyncio.timeout(0.5):
                attempts, shared = await cache_incr_checked(cache_key("hwid_reset", panel, client_id, limit), 15)
        except Exception as exc:
            logger.warning("[HWID] Межпроцессная проверка недоступна ({})", type(exc).__name__)
            attempts, shared = 1, False
        if shared and attempts > 1:
            return HwidCheck("busy", count)
        if not await api.clear_all_hwid_devices(client_id, username=email):
            logger.warning("[HWID] {} — сброс не подтверждён, нужна повторная проверка", client_id)
            return HwidCheck("failed", count)
        logger.info(
            "[HWID] {} — привязки сброшены, устройств {}, лимит {}, снижение {}", client_id, count, limit, reduced
        )
        return HwidCheck("reset", count)
    finally:
        with _guard:
            _in_progress.discard(key)


async def check_hwid_limit(
    api,
    api_url: str,
    client_id: str,
    email: str,
    limit: int | None,
    *,
    old_limit: int | None = None,
    audit_mode: str | None = None,
) -> HwidCheck:
    """Сверяет реальные привязки отдельно от подтверждения оплаченной операции."""
    if type(limit) is not int or limit < 0 or not client_id or not email or not api_url:
        logger.warning("[HWID] {} — нет однозначного лимита или привязки, нужна повторная проверка", client_id)
        return HwidCheck("unknown")
    if limit == 0:
        return HwidCheck("unlimited")
    reduced = type(old_limit) is int and (old_limit == 0 or old_limit > limit)
    if audit_mode is None:
        if not reduced and not REMNAWAVE_CONFIG.get("HWID_CHECK_ON_SYNC", True):
            return HwidCheck("disabled")
    elif audit_mode not in ("report", "reset", "notify"):
        return HwidCheck("disabled")

    panel = api_url.rstrip("/")
    try:
        async with asyncio.timeout(6):
            return await _inspect(api, client_id, email, limit, reduced=reduced, audit=audit_mode, panel=panel)
    except Exception as exc:
        logger.warning("[HWID] {} — ошибка {}. Нужна повторная проверка", client_id, type(exc).__name__)
        return HwidCheck("failed")


async def sync_user_limits(api, **params: Any) -> bool:
    """Проверяет HWID после подтверждённой синхронизации существующего ключа."""
    updated = await api.update_user(**params)
    if updated and params.get("status", "ACTIVE") == "ACTIVE":
        await check_hwid_limit(
            api,
            getattr(api, "base_url", ""),
            params["uuid"],
            params.get("lookup_username"),
            params.get("hwid_device_limit"),
        )
    return updated
