from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import func, select

from database.models import Key, User
from database.models.yookassa_autopay import YooKassaSubscription
from filters.permissions import PERM_KEY_CREATE, PERM_KEY_DEVICES, PERM_KEY_VIEW, PERM_USER_BALANCE

from .tools import (
    Change,
    Confirmed,
    Owner,
    Subscription,
    TariffID,
    UserPage,
    checked_key,
    reference,
    resolve,
    rows,
    tool,
)


async def key_count(session, user_id):
    """Считает подписки для проверки повторной выдачи."""
    return await session.scalar(select(func.count()).select_from(Key).where(Key.user_id == user_id))


@tool("issuance_options", Owner, PERM_KEY_CREATE, PERM_KEY_VIEW, full=True)
async def subscription_options(session, args, actor):
    """Доступные кластеры, тарифы, лимиты и число подписок перед выдачей."""
    from api.v2.routes.user_actions import user_creation_options

    options = await user_creation_options(args.user_id, actor, session)
    return {**options, "current_count": await key_count(session, args.user_id)}


class Issue(Confirmed, Owner, TariffID):
    cluster_id: str = Field(min_length=1, max_length=255)
    duration_days: int = Field(gt=0, le=36500)
    selected_device_limit: int | None = Field(default=None, ge=0, le=1000000)
    selected_traffic_gb: int | None = Field(default=None, ge=0, le=1000000000)
    expected_count: int = Field(ge=0, description="current_count из subscription_options")


@tool("issuance", Issue, PERM_KEY_CREATE, PERM_KEY_VIEW, write=True, full=True)
async def issue_subscription(session, args, actor):
    """Выдать подписку без списания с баланса по выбранному тарифу."""
    from api.v2.routes.user_actions import CreateUserSubscriptionRequest, create_user_subscription

    if not await session.scalar(select(User.id).where(User.id == args.user_id).with_for_update()):
        raise HTTPException(404)
    if await key_count(session, args.user_id) != args.expected_count:
        raise HTTPException(409)
    payload = CreateUserSubscriptionRequest(**args.model_dump(exclude={"confirm", "user_id", "expected_count"}))
    result = await create_user_subscription(payload, args.user_id, actor, session)
    return {"subscription_ref": reference(result["client_id"]), "expiry_ms": result["expiry_time"]}


class Trial(Owner, Confirmed):
    pass


@tool("trial_restore", Trial, PERM_KEY_CREATE, write=True, full=True)
async def restore_trial(session, args, actor):
    """Вернуть клиенту право на пробный период."""
    from api.v2.routes.user_actions import restore_user_trial

    return await restore_user_trial(args.user_id, actor, session)


@tool("autorenew", UserPage, PERM_KEY_VIEW, PERM_USER_BALANCE, full=True)
async def list_autorenewals(session, args, actor):
    """Автопродления ЮKassa клиента без сведений о картах."""
    s = YooKassaSubscription
    items = await rows(
        session,
        select(
            s.id.label("renewal_id"),
            s.client_id,
            s.tariff_id,
            s.period_days,
            s.amount,
            s.is_active,
            s.is_processing,
            s.next_payment_date,
        )
        .where(s.user_id == args.user_id)
        .order_by(s.id.desc()),
        args,
    )
    for item in items:
        item["subscription_ref"] = reference(item.pop("client_id"))
    return items


class StopRenewal(Owner, Confirmed):
    renewal_id: int = Field(gt=0, le=2147483647)


@tool("autorenew_stop", StopRenewal, PERM_USER_BALANCE, write=True, full=True)
async def disable_autorenewal(session, args, actor):
    """Отменить автопродление ЮKassa указанного клиента."""
    from api.v2.routes.user_actions import disable_user_autorenew

    return await disable_user_autorenew(args.user_id, args.renewal_id, actor, session)


async def devices(session, actor, key):
    """Сопоставляет краткие идентификаторы с устройствами текущей подписки."""
    from api.v2.routes.keys.admin_subs import sub_hwid_devices

    result = await sub_hwid_devices(key, actor, session)
    return result["supported"], {
        reference(key + "|" + d["hwid"]): d for d in result["devices"] if isinstance(d, dict) and d.get("hwid")
    }


@tool("hardware", Subscription, PERM_KEY_VIEW, PERM_KEY_DEVICES, full=True)
async def list_devices(session, args, actor):
    """Устройства Remnawave без аппаратных идентификаторов и User-Agent."""
    key = await resolve(session, args)
    supported, items = await devices(session, actor, key)
    return {
        "supported": supported,
        "devices": [
            {
                "device_ref": ref,
                "platform": item.get("platform"),
                "model": item.get("deviceModel"),
                "last_update": item.get("updatedAt"),
            }
            for ref, item in items.items()
        ],
    }


class Device(Change):
    device_ref: str = Field(pattern="^[a-f0-9]{32}$")


@tool("hardware_edit", Device, PERM_KEY_VIEW, PERM_KEY_DEVICES, write=True, full=True)
async def unbind_device(session, args, actor):
    """Отвязать устройство по отпечатку из list_devices."""
    from api.v2.routes.keys.admin_subs import sub_hwid_unbind

    key = await checked_key(session, args, False)
    _, items = await devices(session, actor, key)
    item = items.get(args.device_ref)
    if not item:
        raise HTTPException(404)
    return await sub_hwid_unbind(key, {"hwid": item["hwid"]}, actor, session)


class Reset(Change):
    expected_devices: list[str] = Field(
        min_length=1, max_length=256, description="Полный список device_ref из list_devices"
    )


@tool("hardware_reset", Reset, PERM_KEY_VIEW, PERM_KEY_DEVICES, write=True, full=True)
async def reset_devices(session, args, actor):
    """Отвязать подтверждённый список устройств при совпадении с панелью."""
    from api.v2.routes.keys.admin_subs import _hwid_api, _resolve

    key = await checked_key(session, args, False)
    entry = await _resolve(session, key)
    async with _hwid_api(session, entry, write=True) as api:
        items = await api.get_user_hwid_devices(key, username=entry.email)
        if items is None:
            raise HTTPException(502)
        current = {reference(key + "|" + d["hwid"]): d["hwid"] for d in items if isinstance(d, dict) and d.get("hwid")}
        if sorted(current) != sorted(args.expected_devices):
            raise HTTPException(409)
        removed = 0
        for hwid in current.values():
            if await api.delete_user_hwid_device(key, hwid, username=entry.email) is True:
                removed += 1
        if not removed:
            raise HTTPException(502)
        return {"removed": removed, "complete": removed == len(current)}
