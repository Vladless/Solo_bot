import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from database.db import async_session_maker
from database.keys import get_key_for_checkout
from database.payments import (
    PAYMENT_CHECKOUT_OPERATION,
    PAYMENT_CHECKOUT_SNAPSHOT,
    capture_payment_checkout as capture_checkout_snapshot,
    matches_checkout_terms,
    resolve_payment_creation_owner,
)
from database.tariffs import get_tariff_by_id
from services.clusters import select_cluster
from services.errors import ValidationError
from services.payments.checkout_intent import _optional_int, checkout_key_snapshot, validate_trial_checkout
from services.renewal_access import resolve_key_renewal_scope
from settings.texts import RENEWAL_TARIFF_UNAVAILABLE


async def capture_payment_checkout(session: AsyncSession | None, owner: int, metadata: dict | None = None) -> dict:
    """Фиксирует корзину и постоянные реквизиты выдачи до создания счёта."""
    if session is None:
        async with async_session_maker() as own_session:
            return await capture_payment_checkout(own_session, owner, metadata)
    owner = await resolve_payment_creation_owner(session, owner)
    captured = await capture_checkout_snapshot(session, owner, metadata)
    captured.pop(PAYMENT_CHECKOUT_OPERATION, None)
    snapshot = captured.get(PAYMENT_CHECKOUT_SNAPSHOT) or {}
    previous = (metadata or {}).get(PAYMENT_CHECKOUT_SNAPSHOT)
    repeat_renewal = isinstance(previous, dict) and previous.get("state") == "waiting_for_renewal_payment"
    repeat_addons = (
        isinstance(previous, dict)
        and previous.get("state") == "waiting_for_addons_payment"
        and isinstance(previous.get("data"), dict)
        and previous["data"].get("addons_operation_id")
    )
    if repeat_addons and previous != snapshot:
        raise ValidationError("Условия докупки изменились. Повторите расчёт.")
    repeat_purchase = (
        isinstance(previous, dict)
        and previous.get("state") == "waiting_for_payment"
        and isinstance(previous.get("data"), dict)
        and previous["data"].get("purchase_operation_id")
    )
    if repeat_purchase and previous != snapshot:
        raise ValidationError("Условия покупки изменились. Повторите расчёт.")
    if repeat_renewal and previous != snapshot:
        raise ValidationError("Условия продления изменились. Повторите расчёт.")
    data = snapshot.get("data") or {}
    if "gift_create_operation_id" in captured or "trial_operation_id" in captured:
        if not matches_checkout_terms(captured, snapshot) or (previous is not None and previous != snapshot):
            if "trial_operation_id" in captured:
                raise ValidationError("Условия пробного периода изменились. Повторите расчёт.")
            raise ValidationError("Условия покупки подарка изменились. Повторите расчёт.")
    elif "gift_create_operation_id" in data or "trial_operation_id" in data:
        captured[PAYMENT_CHECKOUT_SNAPSHOT] = None
        return captured
    if snapshot.get("state") in {"waiting_for_renewal_payment", "waiting_for_addons_payment"}:
        key = await get_key_for_checkout(
            session,
            owner,
            client_id=data.get("client_id"),
            email=data.get("email"),
            lock=False,
        )
        if key is None or key.is_frozen:
            raise ValidationError("Подписка для оплаты недоступна")
        if snapshot.get("state") == "waiting_for_renewal_payment":
            tariff_id = _optional_int(data.get("tariff_id"))
            tariff = await get_tariff_by_id(session, tariff_id) if tariff_id else None
            if not tariff or not tariff.get("is_active", True):
                raise ValidationError(RENEWAL_TARIFF_UNAVAILABLE)
            await resolve_key_renewal_scope(session, key, tariff)
        captured[PAYMENT_CHECKOUT_OPERATION] = {"key_snapshot": checkout_key_snapshot(key)}
        if repeat_addons and captured[PAYMENT_CHECKOUT_OPERATION] != metadata.get(PAYMENT_CHECKOUT_OPERATION):
            raise ValidationError("Подписка изменилась. Повторите расчёт докупки.")
        if repeat_renewal and captured[PAYMENT_CHECKOUT_OPERATION] != metadata.get(PAYMENT_CHECKOUT_OPERATION):
            raise ValidationError("Подписка изменилась. Повторите расчёт продления.")
        return captured
    if snapshot.get("state") != "waiting_for_payment" or data.get("payment_flow") == "gift_create":
        return captured
    tariff_id = data.get("tariff_id")
    if not tariff_id:
        raise ValidationError("Тариф для оплаты не указан")
    tariff = await get_tariff_by_id(session, int(tariff_id))
    if not tariff:
        raise ValidationError("Тариф для оплаты не найден")
    await validate_trial_checkout(session, owner, tariff, data.get("payment_flow") or "tariff_purchase")
    cluster = await select_cluster(
        session, tariff_id=int(tariff_id), is_trial=data.get("payment_flow") == "trial_purchase"
    )
    from handlers.utils import generate_random_email

    operation_id = uuid.uuid4()
    captured[PAYMENT_CHECKOUT_OPERATION] = {
        "client_id": str(operation_id),
        "email": await generate_random_email(session=session),
        "cluster": cluster.cluster_name,
    }
    return captured
