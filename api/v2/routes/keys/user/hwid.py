from database.keys import get_key_by_client_id
from panels.remnawave_runtime import invalidate_key_devices_cache
from services.renewal_access import key_panel_placement
from services.subscription_links import key_panel_subscription_url
from settings.texts import MY_DEVICES_UNAVAILABLE_TEXT

from .._common import (
    AccountKeyResetHwidResponse,
    AsyncSession,
    Depends,
    HTTPException,
    Query,
    Request,
    _key_actions_config,
    get_session,
    logger,
    resolve_billing_user_id,
    user_router,
    verify_identity_token,
    with_remnawave_api,
)


@user_router.post("/{client_id}/reset-hwid", response_model=AccountKeyResetHwidResponse)
async def user_key_reset_hwid(
    client_id: str,
    request: Request,
    force_web: bool = Query(False),
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_token),
):
    actions = _key_actions_config()
    if not force_web and not actions.hwid_reset_enabled:
        raise HTTPException(status_code=403, detail="Сброс устройств отключен в настройках")
    billing_user_id = await resolve_billing_user_id(request, identity, session)
    db_key = await get_key_by_client_id(session, client_id, billing_user_id)
    if db_key is None:
        raise HTTPException(status_code=404, detail="Подписка не найдена")
    server_id = str(getattr(db_key, "server_id", "") or "")
    key_email = str(getattr(db_key, "email", "") or "") or None
    if not server_id:
        raise HTTPException(status_code=400, detail="У подписки не указан сервер")

    from services.hwid_cooldown import check_delete_allowed, format_wait_time, register_deletion

    allowed, wait_days = await check_delete_allowed(client_id)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Слишком частое удаление устройств. Попробуйте через {format_wait_time(wait_days)}.",
        )

    _, panel_type, api_url = await key_panel_placement(session, db_key)
    if panel_type != "remnawave" or not api_url:
        raise HTTPException(status_code=502, detail="Не удалось выполнить сброс устройств")

    async def _reset_devices(api):
        devices = await api.get_user_hwid_devices(client_id, username=key_email)
        if devices is None:
            return None
        if not devices:
            return 0, 0
        reset_local = 0
        for device in devices:
            hwid = device.get("hwid") if isinstance(device, dict) else None
            if not hwid:
                continue
            try:
                if await api.delete_user_hwid_device(client_id, hwid, username=key_email) is True:
                    reset_local += 1
            except Exception as error:
                logger.warning("[Site:Subs] Не удалось отвязать устройство подписки {}: {}", client_id, error)
        return len(devices), reset_local

    reset_result = await with_remnawave_api(
        session,
        server_id,
        _reset_devices,
        api_url=api_url,
        timeout_sec=12.0,
        client_id=client_id,
        username=key_email,
        subscription_url=key_panel_subscription_url(db_key, key_email),
    )
    if reset_result is None:
        raise HTTPException(status_code=502, detail="Не удалось выполнить сброс устройств")
    total_devices, reset_devices = reset_result
    if reset_devices > 0:
        await register_deletion(client_id)
    await invalidate_key_devices_cache(db_key, api_url)
    if total_devices > 0 and reset_devices == 0:
        raise HTTPException(status_code=502, detail="Не удалось отвязать устройства. Повторите попытку.")
    complete = reset_devices == total_devices
    message = (
        "Устройства не были привязаны"
        if total_devices == 0
        else "Устройства сброшены"
        if complete
        else f"Сброшена часть устройств: {reset_devices} из {total_devices}. Остальные устройства не удалось отвязать."
    )
    return AccountKeyResetHwidResponse(
        ok=complete,
        message=message,
        total_devices=int(total_devices),
        reset_devices=int(reset_devices),
    )


@user_router.get("/{client_id}/devices")
async def user_key_devices(
    client_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_token),
):
    from core.redis_cache import cache_get, cache_key, cache_set

    billing_user_id = await resolve_billing_user_id(request, identity, session)
    db_key = await get_key_by_client_id(session, client_id, billing_user_id)
    if db_key is None:
        raise HTTPException(status_code=404, detail="Подписка не найдена")
    server_id = str(getattr(db_key, "server_id", "") or "")
    key_email = str(getattr(db_key, "email", "") or "") or None
    if not server_id:
        return {"devices": [], "total": 0}

    _, panel_type, api_url = await key_panel_placement(session, db_key)
    if panel_type != "remnawave" or not api_url:
        raise HTTPException(status_code=502, detail=MY_DEVICES_UNAVAILABLE_TEXT)
    devices_key = cache_key("key_devices", billing_user_id, client_id, server_id, api_url)
    cached = await cache_get(devices_key)
    if isinstance(cached, dict):
        return cached

    async def _list(api):
        return await api.get_user_hwid_devices(client_id, username=key_email)

    devices = await with_remnawave_api(
        session,
        server_id,
        _list,
        api_url=api_url,
        timeout_sec=12.0,
        client_id=client_id,
        username=key_email,
        subscription_url=key_panel_subscription_url(db_key, key_email),
    )
    if devices is None:
        raise HTTPException(status_code=502, detail=MY_DEVICES_UNAVAILABLE_TEXT)
    normalized = []
    for device in devices:
        if not isinstance(device, dict):
            continue
        normalized.append({
            "hwid": str(device.get("hwid") or ""),
            "device_model": str(device.get("deviceModel") or device.get("device_model") or ""),
            "platform": str(device.get("platform") or ""),
            "os_version": str(device.get("osVersion") or device.get("os_version") or ""),
            "user_agent": str(device.get("userAgent") or device.get("user_agent") or ""),
            "created_at": str(device.get("createdAt") or device.get("created_at") or ""),
        })
    response = {"devices": normalized, "total": len(normalized)}
    await cache_set(devices_key, response, 60)
    return response


@user_router.post("/{client_id}/devices/delete")
async def user_key_delete_device(
    client_id: str,
    request: Request,
    hwid: str = Query(...),
    force_web: bool = Query(False),
    session: AsyncSession = Depends(get_session),
    identity=Depends(verify_identity_token),
):
    actions = _key_actions_config()
    if not force_web and not actions.hwid_reset_enabled:
        raise HTTPException(status_code=403, detail="Управление устройствами отключено в настройках")
    if not hwid.strip():
        raise HTTPException(status_code=400, detail="Не указано устройство")
    billing_user_id = await resolve_billing_user_id(request, identity, session)
    db_key = await get_key_by_client_id(session, client_id, billing_user_id)
    if db_key is None:
        raise HTTPException(status_code=404, detail="Подписка не найдена")
    server_id = str(getattr(db_key, "server_id", "") or "")
    key_email = str(getattr(db_key, "email", "") or "") or None
    if not server_id:
        raise HTTPException(status_code=400, detail="У подписки не указан сервер")

    from services.hwid_cooldown import check_delete_allowed, format_wait_time, register_deletion

    allowed, wait_days = await check_delete_allowed(client_id)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Слишком частое удаление устройств. Попробуйте через {format_wait_time(wait_days)}.",
        )

    _, panel_type, api_url = await key_panel_placement(session, db_key)
    if panel_type != "remnawave" or not api_url:
        raise HTTPException(status_code=502, detail="Не удалось отвязать устройство")

    async def _delete(api):
        return await api.delete_user_hwid_device(client_id, hwid, username=key_email)

    ok = await with_remnawave_api(
        session,
        server_id,
        _delete,
        api_url=api_url,
        timeout_sec=12.0,
        client_id=client_id,
        username=key_email,
        subscription_url=key_panel_subscription_url(db_key, key_email),
    )
    if not ok:
        raise HTTPException(status_code=502, detail="Не удалось отвязать устройство")
    await invalidate_key_devices_cache(db_key, api_url)
    await register_deletion(client_id)
    return {"ok": True}
