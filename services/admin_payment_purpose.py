from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import (
    KassaIAutopayAttempt,
    OverPayAutopayAttempt,
    PayHotAutopayAttempt,
    Tariff,
    YooKassaAutopayAttempt,
)


_ATTEMPTS = {
    "YOOKASSA_AUTOPAY": YooKassaAutopayAttempt,
    "YOOKASSA_AUTOPAY_WEB": YooKassaAutopayAttempt,
    "KASSAI_AUTOPAY": KassaIAutopayAttempt,
    "OVERPAY_AUTOPAY": OverPayAutopayAttempt,
    "PAYHOT_AUTOPAY": PayHotAutopayAttempt,
}
_PURPOSES = {
    "tariff_purchase": "Покупка тарифа",
    "trial_purchase": "Пробный тариф",
    "key_renewal": "Продление",
    "recurring": "Автопродление",
    "gift_create": "Подарок",
}


def _addons(data: dict) -> str:
    """Различает покупку пакетов и увеличение настроенных лимитов."""
    from core.bootstrap import TARIFFS_CONFIG

    mode = data.get("pack_mode", data.get("addons_mode", TARIFFS_CONFIG.get("KEY_ADDONS_PACK_MODE")))
    parts = []
    for kind, field, label in (("device", "device_limit", "устройств"), ("traffic", "traffic_gb", "трафика")):
        if data.get(f"include_{kind}") is False or data.get(f"has_{kind}_choice") is False:
            continue
        selected = data.get(f"selected_{field}")
        if kind == "traffic" and selected is None:
            selected = data.get("selected_traffic_limit_gb")
        current = data.get(f"current_{field}")
        new = data.get(f"new_{field}")
        if selected is None and new is None:
            continue
        if new is not None:
            changed = new != current
        elif mode:
            changed = mode in (True, "all", "devices" if kind == "device" else "traffic")
        else:
            changed = selected != current
        if changed:
            parts.append(label)
    return "Докупка " + " и ".join(parts) if parts else "Докупка опций"


async def payment_purpose(session: AsyncSession, user_id: int, system: str, metadata: dict | None) -> str:
    """Определяет назначение по данным конкретного счёта."""
    from database.payments import PAYMENT_CHECKOUT_SNAPSHOT
    from services.payments.checkout_intent import checkout_flow

    meta = metadata or {}
    flow = str(meta.get("payment_flow") or "").lower()
    if flow == "balance_topup":
        return "Пополнение баланса"
    checkout = (
        meta.get(PAYMENT_CHECKOUT_SNAPSHOT)
        or meta.get("payhot_checkout_intent")
        or meta.get("kassa2328_checkout")
        or meta.get("checkout_intent")
    )
    model = _ATTEMPTS.get(str(system).upper())
    if model is not None and meta.get("autopay_attempt_id"):
        intent = await session.scalar(
            select(model.intent).where(model.id == str(meta["autopay_attempt_id"]), model.user_id == user_id)
        )
        if isinstance(intent, dict):
            if intent.get("kind") == "recurring" or model is PayHotAutopayAttempt:
                flow = "recurring"
                meta = intent
                checkout = None
            else:
                checkout = intent.get("checkout") or checkout

    data = meta
    if isinstance(checkout, dict):
        data = {**meta, **(checkout.get("data") or {})}
        if checkout.get("state") in {
            "waiting_for_payment",
            "waiting_for_renewal_payment",
            "waiting_for_gift_payment",
            "waiting_for_addons_payment",
            "balance_topup",
        }:
            flow = checkout_flow(checkout)
    if flow == "balance_topup" or (not flow and PAYMENT_CHECKOUT_SNAPSHOT in meta and checkout is None):
        return "Пополнение баланса"
    if flow in {"key_addons", "addons"} or data.get("addons_operation_id"):
        return _addons(data)
    purpose = _PURPOSES.get(flow)
    if not purpose:
        return "Не указано"
    if flow == "key_renewal" and (data.get("renewal_is_switch") or data.get("is_switch")):
        purpose = "Смена тарифа"
    name = data.get("tariff_name") or (data.get("label") if flow == "recurring" else None)
    tariff_id = str(data.get("tariff_id") or "")
    if not name and tariff_id.isdecimal() and len(tariff_id) <= 10 and int(tariff_id) <= 2147483647:
        name = await session.scalar(select(Tariff.name).where(Tariff.id == int(tariff_id)))
        name = name or f"ID {tariff_id}"
    return f"{purpose} · {' '.join(str(name).split())[:160]}" if name else purpose
