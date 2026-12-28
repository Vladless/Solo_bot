import copy

from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from pytz import timezone
from sqlalchemy import Float, and_, case, cast, func, insert, literal, or_, select, union_all, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.client_origin import client_origin
from core.constants import PAYMENT_SYSTEMS_EXCLUDED
from core.redis_cache import cache_delete, cache_delete_pattern, cache_get, cache_key
from database.access.resolution import (
    TelegramId,
    UserId,
    get_user_by_tg_id,
    resolve_user_optional,
    user_id_from_legacy_ref,
    user_ref_cache_key,
)
from database.cache_purge import defer_purge, defer_purge_patterns
from database.db import async_session_maker
from database.models import (
    AddonsReceipt,
    Gift,
    Payment,
    PaymentOperationReceipt,
    PurchaseReceipt,
    SubscriptionEvent,
    TemporaryData,
    User,
    WebOperation,
)
from database.temporary_data import get_temporary_data
from database.timestamps import utc_now_naive
from logger import logger
from services.resource_events import defer_resource_change, write_resource_rows


MOSCOW_TZ = timezone("Europe/Moscow")
PAYMENT_CHECKOUT_SNAPSHOT = "payment_checkout_snapshot"
PAYMENT_CHECKOUT_OPERATION = "payment_checkout_operation"
WEB_PAYMENT_METHOD = "web_payment_method"
YOOMONEY_OPERATIONS_SINCE = "yoomoney_operations_since"
PROVIDERS_WITH_OWN_EXPIRY = (
    "YOOKASSA_AUTOPAY",
    "YOOKASSA_AUTOPAY_WEB",
    "KASSAI_AUTOPAY",
    "OVERPAY_AUTOPAY",
    "PAYHOT_AUTOPAY",
    "2328",
    "PAYRED",
    "PAYHOT",
    "PAYHOT_CARDS",
    "PAYHOT_SBP",
    "PAYHOT_SBERPAY",
)
_GIFT_ORDER_FIELDS = (
    "payment_flow",
    "gift_create_operation_id",
    "tariff_id",
    "selected_device_limit",
    "selected_traffic_gb",
    "selected_price_rub",
    "selected_duration_days",
    "required_amount",
)
_TRIAL_ORDER_FIELDS = (
    "payment_flow",
    "trial_operation_id",
    "tariff_id",
    "selected_price_rub",
    "selected_duration_days",
    "required_amount",
)


def gift_order_metadata(data: dict) -> dict:
    """Выбирает условия подарка, привязанные к счёту до оплаты."""
    return {field: data.get(field) for field in _GIFT_ORDER_FIELDS}


def trial_order_metadata(data: dict) -> dict:
    """Сохраняет тариф, цену и оплаченный срок пробного периода вместе с номером операции."""
    return {field: data.get(field) for field in _TRIAL_ORDER_FIELDS}


def matches_checkout_terms(metadata: dict, snapshot: dict | None) -> bool:
    """Сверяет условия счёта подарка или пробного периода со снимком корзины."""
    if not isinstance(snapshot, dict) or snapshot.get("state") != "waiting_for_payment":
        return False
    data = snapshot.get("data")
    if not isinstance(data, dict):
        return False
    if "trial_operation_id" in metadata:
        return metadata.get("payment_flow") == "trial_purchase" and trial_order_metadata(
            metadata
        ) == trial_order_metadata(data)
    return metadata.get("payment_flow") == "gift_create" and gift_order_metadata(metadata) == gift_order_metadata(data)


async def lock_payment_operation(
    session: AsyncSession, provider: str, operation_id: str
) -> PaymentOperationReceipt | None:
    """Сериализует отдельный перевод провайдера до изменения счёта."""
    provider = canonical_payment_provider(provider)
    await _lock_payment_id(session, f"operation:{provider}:{operation_id}")
    return await session.scalar(
        select(PaymentOperationReceipt)
        .where(
            PaymentOperationReceipt.provider == provider,
            PaymentOperationReceipt.operation_id == operation_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def canonical_payment_provider(provider: str) -> str:
    """Приводит названия одной кассы к общему идентификатору."""
    name = str(provider or "").strip().lower()
    aliases = {
        "kassa2328": "2328",
        "yookassa_autopay_web": "yookassa_autopay",
        "yookassa_sbp": "yookassa",
        "yookassa_smart": "yookassa",
    }
    for base, suffixes in {
        "wata": ("ru", "int"),
        "kassai": ("cards", "sbp", "sberpay"),
        "platega": ("cards", "sbp", "int", "crypto"),
        "overpay": ("cards", "sbp"),
        "paritypay": ("sbp", "crypto", "form"),
        "payhot": ("cards", "sbp", "sberpay"),
    }.items():
        aliases.update({f"{base}_{suffix}": base for suffix in suffixes})
    return aliases.get(name, name)


def require_payment_provider(payment: Payment, provider: str) -> None:
    """Отклоняет уведомление другой кассы для совпавшего номера счёта."""
    if canonical_payment_provider(payment.payment_system) != canonical_payment_provider(provider):
        raise ValueError("Payment belongs to another provider")


def yookassa_refunded_net(payment: Payment) -> Decimal:
    """Возвращает уже списанную при возвратах сумму зачисления."""
    metadata = payment.metadata_ or {}
    refunds = metadata.get("yookassa_refunds") or {}
    refunded_gross = sum((Decimal(str(value)) for value in refunds.values()), Decimal(0))
    net = Decimal(str(payment.amount))
    frozen = metadata.get("yookassa_amounts")
    gross = Decimal(str(frozen["gross"])) if frozen is not None else net
    if not net.is_finite() or not gross.is_finite() or net <= 0 or gross < net:
        raise ValueError("Invalid saved refund amounts")
    if not refunded_gross.is_finite() or not 0 <= refunded_gross <= gross:
        raise ValueError("Invalid saved refund total")
    return (net * refunded_gross / gross).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


async def apply_yookassa_refund(
    session: AsyncSession,
    user_id: UserId,
    payment_id: str,
    refund_id: str,
    amount,
    *,
    provider: str,
) -> bool:
    """Однократно списывает зачисление при полном или частичном возврате."""
    if not isinstance(user_id, UserId):
        raise ValueError("A canonical users.id is required")
    try:
        refund_amount = Decimal(str(amount))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("Invalid provider refund amount") from exc
    if (
        not refund_amount.is_finite()
        or refund_amount <= 0
        or not refund_id
        or refund_amount != refund_amount.quantize(Decimal("0.01"))
    ):
        raise ValueError("Refund amount and provider refund ID are required")
    payment = await lock_payment_for_processing(session, payment_id)
    if payment is None or payment.user_id != int(user_id) or payment.status not in ("success", "refunded"):
        raise ValueError("Successful payment does not belong to this billing user")
    require_payment_provider(payment, provider)
    user = await session.scalar(
        select(User).where(User.id == int(user_id)).with_for_update().execution_options(populate_existing=True)
    )
    if user is None:
        raise ValueError("Billing user does not exist")
    metadata = dict(payment.metadata_ or {})
    if metadata.get("owner_deleted") is True:
        raise ValueError("Payment owner has been deleted")
    refunds = dict(metadata.get("yookassa_refunds") or {})
    if refund_id in refunds:
        if Decimal(str(refunds[refund_id])) != refund_amount:
            raise ValueError("Provider refund ID has a different amount")
        return False
    net = Decimal(str(payment.amount))
    frozen = metadata.get("yookassa_amounts")
    gross = Decimal(str(frozen["gross"])) if frozen is not None else net
    if frozen is not None and (Decimal(str(frozen["net"])) != net or gross != net + Decimal(str(frozen["fee"]))):
        raise ValueError("Invalid saved refund amounts")
    previous_net = yookassa_refunded_net(payment)
    total = sum((Decimal(str(value)) for value in refunds.values()), Decimal(0)) + refund_amount
    if total > gross or payment.status == "refunded":
        raise ValueError("Refund total exceeds the original payment amount")
    refunds[refund_id] = str(refund_amount)
    metadata["yookassa_refunds"] = refunds
    payment.metadata_ = metadata
    debit = yookassa_refunded_net(payment) - previous_net
    if total == gross:
        payment.status = "refunded"
    await session.execute(
        update(User).where(User.id == user.id).values(balance=func.coalesce(User.balance, 0) - float(debit))
    )
    defer_resource_change(session, "core.balance", "core.payments", user_id=user.id)
    keys = [
        cache_key(prefix, ref)
        for ref in (user.id, user.tg_id)
        if ref is not None
        for prefix in ("balance", "profile_data", "user_snapshot")
    ]
    keys.extend(user_ref_cache_key(prefix, user_id) for prefix in ("balance", "profile_data", "user_snapshot"))
    if user.tg_id is not None:
        keys.extend(
            user_ref_cache_key(prefix, ref)
            for ref in (TelegramId(user.tg_id), user.tg_id)
            for prefix in ("balance", "profile_data", "user_snapshot")
        )
    keys.append(_payment_cache_key(payment_id))
    if not defer_purge(session, *keys):
        for key in keys:
            await cache_delete(key)
    await session.flush()
    return True


def _checkout_snapshot(temporary: dict | None) -> dict | None:
    """Убирает из корзины изменяемые реквизиты интерфейса."""
    if not temporary or temporary.get("state") not in {
        "waiting_for_payment",
        "waiting_for_renewal_payment",
        "waiting_for_addons_payment",
        "waiting_for_gift_payment",
    }:
        return None
    volatile = {"message_id", "chat_id", "back_callback", "return_callback", "updated_at", "created_at"}
    return {
        "state": temporary["state"],
        "data": {
            key: copy.deepcopy(value) for key, value in (temporary.get("data") or {}).items() if key not in volatile
        },
    }


async def capture_payment_checkout(session: AsyncSession | None, owner: int, metadata: dict | None = None) -> dict:
    """Привязывает новый счёт к корзине до обращения к кассе."""
    if session is None:
        async with async_session_maker() as own_session:
            return await capture_payment_checkout(own_session, owner, metadata)
    result = copy.deepcopy(metadata or {})
    temporary = None if result.get("payment_flow") == "balance_topup" else await get_temporary_data(session, owner)
    result[PAYMENT_CHECKOUT_SNAPSHOT] = _checkout_snapshot(temporary)
    return result


async def payment_checkout_matches(session: AsyncSession, owner: int, metadata: dict | None) -> bool:
    """Разрешает завершение только той корзины, для которой создан счёт."""
    metadata = metadata or {}
    if metadata.get("payment_flow") == "balance_topup":
        return False
    if PAYMENT_CHECKOUT_SNAPSHOT not in metadata:
        return True
    expected = metadata[PAYMENT_CHECKOUT_SNAPSHOT]
    if not isinstance(expected, dict):
        return False
    uid = await user_id_from_legacy_ref(session, owner)
    if uid is None:
        return False
    row = await session.scalar(
        select(TemporaryData)
        .where(TemporaryData.user_id == int(uid))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    current = {"state": row.state, "data": row.data} if row is not None else None
    return expected == _checkout_snapshot(current)


def saved_renewal_checkout(metadata: dict | None, amount: float) -> dict | None:
    """Возвращает условия продления, подтверждённые данными оплаченного счёта."""
    metadata = metadata or {}
    snapshot = metadata.get(PAYMENT_CHECKOUT_SNAPSHOT)
    operation = metadata.get(PAYMENT_CHECKOUT_OPERATION)
    if metadata.get("payment_flow") == "balance_topup" or not isinstance(snapshot, dict):
        return None
    if snapshot.get("state") != "waiting_for_renewal_payment" or not isinstance(operation, dict):
        return None
    data = snapshot.get("data")
    key = operation.get("key_snapshot")
    if not isinstance(data, dict) or not isinstance(key, dict):
        return None
    if not all(data.get(field) and data[field] == key.get(field) for field in ("client_id", "email")):
        return None
    try:
        required = Decimal(str(data.get("required_amount")))
        cost = Decimal(str(data.get("cost")))
        if not (required.is_finite() and required > 0 and required == Decimal(str(amount))):
            return None
        if not (cost.is_finite() and cost > 0 and data.get("tariff_id")):
            return None
    except InvalidOperation:
        return None
    return snapshot


async def matches_web_order(
    session: AsyncSession,
    owner: int,
    amount: float,
    metadata: dict | None,
    data: dict,
    *,
    current: bool,
    addons: bool,
) -> bool:
    """Проверяет связь снимка заказа с владельцем, операцией и оплаченным счётом."""
    identifier = data.get("addons_operation_id" if addons else "purchase_operation_id")
    flow = "key_addons" if addons else "tariff_purchase"
    price = data.get("final_price_rub" if addons else "selected_price_rub")
    creation = (metadata or {}).get(PAYMENT_CHECKOUT_OPERATION)
    if (
        not isinstance(identifier, str)
        or not identifier
        or (metadata or {}).get("payment_flow", flow) != flow
        or data.get("payment_flow", flow) != flow
        or data.get("required_amount") != amount
        or type(price) is not int
        or price <= 0
    ):
        return False
    if addons:
        key = creation.get("key_snapshot") if isinstance(creation, dict) else data.get("addons_key_snapshot")
        if (
            (metadata is not None and not isinstance(creation, dict))
            or not isinstance(key, dict)
            or not isinstance(data.get("addons_mode"), str)
            or type(data.get("total_price_rub")) is not int
            or data["total_price_rub"] < 0
            or not all(
                data.get(field) and data[field] == key.get(field) for field in ("client_id", "email", "tariff_id")
            )
            or not all(
                type(data.get(field)) is int and data[field] >= 0 for field in ("new_device_limit", "new_traffic_gb")
            )
        ):
            return False
    elif (
        not isinstance(creation, dict)
        or not all(creation.get(field) for field in ("client_id", "email", "cluster"))
        or not isinstance(data.get("selected_duration_days"), int)
        or data["selected_duration_days"] <= 0
    ):
        return False
    user_id = await user_id_from_legacy_ref(session, owner)
    payment_id = session.info.get("cashback_invoice_id")
    if user_id is None or not payment_id:
        return False
    matches = (
        await session.execute(
            select(WebOperation, Payment)
            .join(Payment, Payment.user_id == WebOperation.user_id)
            .where(
                WebOperation.user_id == user_id,
                WebOperation.operation_id == identifier,
                WebOperation.kind == ("subscriptions.addons" if addons else "subscriptions.purchase"),
                WebOperation.target == str(data.get("client_id" if addons else "tariff_id")),
                Payment.payment_id == payment_id,
            )
            .limit(2)
        )
    ).all()
    if len(matches) != 1:
        return False
    record, invoice = matches[0]
    saved = invoice.metadata_ or {}
    if invoice.status != "success":
        return False
    if addons and (
        invoice.amount != amount
        or saved.get("payment_flow", flow) != flow
        or (metadata is None and saved.get("addons_operation_id") != identifier)
    ):
        return False
    if metadata is not None and (
        saved.get(PAYMENT_CHECKOUT_SNAPSHOT) != metadata.get(PAYMENT_CHECKOUT_SNAPSHOT)
        or saved.get(PAYMENT_CHECKOUT_OPERATION) != creation
    ):
        return False
    if record.status == "processing":
        if not current:
            return False
    else:
        result = record.result or {}
        order_id = saved.get("platega_order_id") if invoice.payment_system == "platega" else None
        if (
            record.status not in {"payment_required", "paid", "review"}
            or not result.get("payment_id")
            or result["payment_id"] not in (payment_id, order_id)
            or result.get("tariff_id") != data.get("tariff_id")
            or result.get("final_price_rub") != price
            or result.get("required_amount_rub") != amount
            or (
                addons
                and any(
                    result.get(field) != data[field] for field in ("client_id", "new_device_limit", "new_traffic_gb")
                )
            )
        ):
            return False
    if addons:
        issued = await session.scalar(
            select(AddonsReceipt.invoice_payment_id).where(
                AddonsReceipt.user_id == user_id, AddonsReceipt.operation_id == identifier
            )
        )
        return issued is None
    issued = await session.scalar(
        select(PurchaseReceipt.invoice_payment_id)
        .join(Payment, Payment.id == PurchaseReceipt.invoice_payment_id)
        .where(
            PurchaseReceipt.user_id == user_id,
            Payment.metadata_[PAYMENT_CHECKOUT_SNAPSHOT]["data"]["purchase_operation_id"].as_string() == identifier,
        )
        .limit(1)
    )
    return issued is None


async def paid_checkout_options(
    session: AsyncSession,
    owner: int,
    amount: float,
    metadata: dict | None,
    *,
    enabled: bool = True,
    allow_saved_renewal: bool = True,
) -> dict:
    """Выбирает текущую корзину или проверенные условия оплаченного счёта."""
    metadata = metadata or {}
    use_current = enabled and await payment_checkout_matches(session, owner, metadata)
    options = {"use_temporary_checkout": use_current, "checkout_operation": metadata.get(PAYMENT_CHECKOUT_OPERATION)}
    snapshot = metadata.get(PAYMENT_CHECKOUT_SNAPSHOT)
    if "gift_create_operation_id" in metadata or "trial_operation_id" in metadata:
        if not enabled or not allow_saved_renewal or not matches_checkout_terms(metadata, snapshot):
            return {"use_temporary_checkout": False}
        if not use_current:
            options["checkout_snapshot"] = snapshot
        return options
    if (
        enabled
        and isinstance(snapshot, dict)
        and snapshot.get("state") in {"waiting_for_payment", "waiting_for_addons_payment"}
    ):
        addons = snapshot["state"] == "waiting_for_addons_payment"
        data = snapshot.get("data")
        if isinstance(data, dict) and ("addons_operation_id" if addons else "purchase_operation_id") in data:
            if not await matches_web_order(session, owner, amount, metadata, data, current=use_current, addons=addons):
                return {"use_temporary_checkout": False}
            if allow_saved_renewal and not use_current:
                options["checkout_snapshot"] = snapshot
            return options
    if enabled and allow_saved_renewal and not use_current:
        options["checkout_snapshot"] = saved_renewal_checkout(metadata, amount)
    return options


def _payment_cache_key(pid: str) -> str:
    return cache_key("payment_pending", pid)


async def resolve_payment_creation_owner(session: AsyncSession | None, user_ref: int) -> UserId:
    """Определяет users.id владельца нового счёта."""
    if session is None:
        async with async_session_maker() as own_session:
            return await resolve_payment_creation_owner(own_session, user_ref)
    owner = await user_id_from_legacy_ref(session, user_ref)
    if owner is None:
        raise ValueError("Payment owner was not found")
    return owner


async def _lock_payment_id(session: AsyncSession, payment_id: str, *, wait: bool = True) -> None:
    """Сериализует изменения счёта без ожидания при создании."""
    lock = func.pg_advisory_xact_lock if wait else func.pg_try_advisory_xact_lock
    result = await session.execute(select(lock(func.hashtextextended(payment_id, 0))))
    if not wait and not result.scalar_one():
        raise ValueError("Платёж уже обрабатывается. Повторите создание счёта.")


async def lock_payment_for_processing(session: AsyncSession, payment_id: str) -> Payment | None:
    """Блокирует владельца и платёж для обработки вебхука."""
    await _lock_payment_id(session, payment_id)
    for _ in range(8):
        owner = (
            await session.execute(
                select(Payment.user_id, Payment.tg_id).where(Payment.payment_id == payment_id).limit(1)
            )
        ).first()
        if owner is None:
            return None
        uid = owner.user_id
        if uid is None and owner.tg_id is not None:
            uid = await session.scalar(select(User.id).where(User.tg_id == owner.tg_id))
        if uid is not None:
            locked_uid = await session.scalar(select(User.id).where(User.id == uid).with_for_update())
            if locked_uid is None:
                continue
            current_owner = (
                await session.execute(
                    select(Payment.user_id, Payment.tg_id).where(Payment.payment_id == payment_id).limit(1)
                )
            ).first()
            if current_owner is None:
                return None
            if tuple(current_owner) != tuple(owner):
                continue
        row = (
            await session.execute(
                select(Payment)
                .where(Payment.payment_id == payment_id)
                .limit(1)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if row is not None and (row.user_id, row.tg_id) != tuple(owner):
            raise RuntimeError("Payment owner changed outside account locking")
        if (
            row is not None
            and row.user_id is None
            and uid is not None
            and row.status not in {"success", "refunded", "chargebacked"}
            and (row.metadata_ or {}).get("owner_deleted") is not True
        ):
            row.user_id = uid
            await session.flush()
        return row
    raise RuntimeError("Payment owner changed repeatedly during processing")


async def resolve_unrecorded_payment_owner(session: AsyncSession, ref: int | None) -> UserId | None:
    """Разрешает владельца незарегистрированного платежа без неоднозначности."""
    if ref is None:
        return None
    if isinstance(ref, UserId):
        owner = await session.scalar(select(User).where(User.id == int(ref)).with_for_update())
    else:
        owner = await session.scalar(select(User).where(User.tg_id == int(ref)).with_for_update())
        conflicting_uid = await session.scalar(select(User.id).where(User.id == int(ref)))
        if owner is not None and conflicting_uid is not None and owner.id != conflicting_uid:
            raise ValueError("Unregistered payment has an ambiguous legacy owner")
    if owner is None:
        raise ValueError("Unregistered payment owner was not found")
    return UserId(owner.id)


async def _notify_admins_payment(
    session: AsyncSession,
    uid: int,
    amount: float,
    payment_system: str,
    metadata: dict | None,
    payment_id: str | None = None,
    internal_id: int | None = None,
) -> None:
    """Уведомляет администраторов о внешней оплате."""
    if str(payment_system or "").lower() in PAYMENT_SYSTEMS_EXCLUDED:
        return
    try:
        from services.admin_notify import notify_payment

        await notify_payment(
            session,
            uid,
            amount=float(amount or 0),
            payment_system=payment_system,
            origin=(metadata or {}).get("origin"),
            metadata=metadata,
            payment_id=payment_id,
            internal_id=internal_id,
        )
    except Exception as exc:
        logger.warning("[DB] Уведомление админам об оплате не ушло: {}", exc)


def _with_client_origin(metadata: dict | None) -> dict:
    """Добавляет канал клиента в метаданные платежа."""
    data = dict(metadata or {})
    data.setdefault("origin", client_origin())
    return data


async def register_pending_payment(
    payment_id: str,
    tg_id: int,
    amount: float,
    payment_system: str,
    *,
    currency: str = "RUB",
    metadata: dict | None = None,
    original_amount: float | None = None,
) -> bool:
    """Сохраняет ожидающий платёж и удаляет устаревший кеш."""
    async with async_session_maker() as session:
        await _lock_payment_id(session, payment_id, wait=False)
        payment = await session.scalar(select(Payment).where(Payment.payment_id == payment_id).limit(1))
        if payment is None:
            internal_id = await add_payment(
                session=session,
                tg_id=tg_id,
                amount=amount,
                payment_system=payment_system,
                status="pending",
                currency=currency,
                payment_id=payment_id,
                metadata=metadata,
                original_amount=original_amount,
            )
            payment = await session.scalar(select(Payment).where(Payment.id == internal_id))
        require_payment_provider(payment, payment_system)
        owner = await resolve_user_optional(session, tg_id)
        if owner is None or payment.user_id != owner.id or Decimal(str(payment.amount)) != Decimal(str(amount)):
            raise ValueError("Existing payment has different owner or amount")
        await session.commit()
    await invalidate_payment_cache(payment_id)
    return True


async def invalidate_payment_cache(payment_id: str) -> None:
    """Удаляет кеш платежа."""
    await cache_delete(_payment_cache_key(payment_id))


async def add_payment(
    session: AsyncSession,
    legacy_user_ref: int | None = None,
    amount: float = 0,
    payment_system: str = "",
    *,
    user_id: int | None = None,
    tg_id: int | None = None,
    status: str = "success",
    currency: str = "RUB",
    payment_id: str | None = None,
    metadata: dict | None = None,
    original_amount: float | None = None,
) -> int:
    """Добавляет платёж с определением владельца."""
    metadata = _with_client_origin(metadata)
    ref = UserId(user_id) if user_id is not None else next((v for v in (tg_id, legacy_user_ref) if v is not None), None)
    if ref is None:
        raise ValueError("add_payment: не указан клиент")
    u = await resolve_user_optional(session, ref)
    if u is None:
        raise ValueError(f"user not found for payment: {ref}")
    if payment_id:
        await _lock_payment_id(session, payment_id, wait=False)
        existing = await session.scalar(select(Payment).where(Payment.payment_id == payment_id).limit(1))
        if existing is not None:
            require_payment_provider(existing, payment_system)
            if existing.user_id != u.id or Decimal(str(existing.amount)) != Decimal(str(amount)):
                raise ValueError("Existing payment has different owner or amount")
            return int(existing.id)
    if (
        status == "pending"
        and PAYMENT_CHECKOUT_SNAPSHOT not in metadata
        and str(payment_system).lower()
        not in {
            "2328",
            "yookassa_autopay",
            "yookassa_autopay_web",
            "kassai_autopay",
            "overpay_autopay",
            "payhot_autopay",
        }
    ):
        metadata = await capture_payment_checkout(session, UserId(u.id), metadata)
    now_moscow = datetime.now(MOSCOW_TZ).replace(tzinfo=None)
    stmt = (
        insert(Payment)
        .values(
            user_id=u.id,
            tg_id=u.tg_id,
            amount=amount,
            payment_system=payment_system,
            status=status,
            created_at=now_moscow,
            currency=currency,
            payment_id=payment_id,
            metadata_=metadata,
            original_amount=original_amount,
        )
        .returning(Payment.id)
    )
    result = await session.execute(stmt)
    internal_id = result.scalar_one()
    defer_resource_change(session, "core.payments", user_id=u.id)
    history_pattern = cache_key("my_payments", u.id, "*")
    defer_purge_patterns(session, history_pattern)
    await cache_delete_pattern(history_pattern)
    logger.info(
        f"Добавлен платёж id={internal_id}: user_id={u.id}, amount={amount}, system={payment_system}, status={status}"
    )
    if status == "success":
        await _notify_admins_payment(
            session,
            int(u.id),
            amount,
            payment_system,
            metadata,
            payment_id=payment_id,
            internal_id=int(internal_id),
        )
    return internal_id


def _balance_activity_union(uid: int | None, tg_id: int | None, success_only: bool):
    if uid is not None:
        tg_id = select(User.tg_id).where(User.id == uid).scalar_subquery()
        uid = select(User.id).where(User.id == uid).scalar_subquery()
    payment_refs = []
    if uid is not None:
        payment_refs.append(Payment.user_id == uid)
    if tg_id is not None:
        payment_refs.append(and_(Payment.user_id.is_(None), Payment.tg_id == tg_id))
    p = select(
        Payment.created_at.label("created_at"),
        cast(Payment.amount, Float).label("amount"),
        literal("payment").label("kind"),
        Payment.payment_system.label("system"),
        Payment.status.label("status"),
        Payment.payment_id.label("ref"),
        case((Payment.payment_system == "cashback", Payment.metadata_)).label("cashback_meta"),
    ).where(or_(*payment_refs) if payment_refs else literal(False))
    if success_only:
        p = p.where(Payment.status == "success")

    gift_refs = []
    if uid is not None:
        gift_refs.append(Gift.sender_user_id == uid)
    if tg_id is not None:
        gift_refs.append(and_(Gift.sender_user_id.is_(None), Gift.sender_tg_id == tg_id))
    g = select(
        Gift.created_at.label("created_at"),
        cast(-func.coalesce(Gift.selected_price_rub, 0), Float).label("amount"),
        literal("gift").label("kind"),
        literal("gift").label("system"),
        literal("success").label("status"),
        Gift.gift_id.label("ref"),
        literal(None).label("cashback_meta"),
    ).where(or_(*gift_refs) if gift_refs else literal(False))

    spend_refs = []
    if uid is not None:
        spend_refs.append(SubscriptionEvent.user_id == uid)
    if tg_id is not None:
        spend_refs.append(and_(SubscriptionEvent.user_id.is_(None), SubscriptionEvent.tg_id == tg_id))
    s = (
        select(
            SubscriptionEvent.created_at.label("created_at"),
            cast(-SubscriptionEvent.price_rub, Float).label("amount"),
            literal("spend").label("kind"),
            SubscriptionEvent.event_type.label("system"),
            literal("success").label("status"),
            SubscriptionEvent.client_id.label("ref"),
            literal(None).label("cashback_meta"),
        )
        .where(or_(*spend_refs) if spend_refs else literal(False))
        .where(SubscriptionEvent.event_type.in_(("created", "renewed", "addons")))
        .where(SubscriptionEvent.price_rub > 0)
        .where(or_(SubscriptionEvent.source.is_(None), SubscriptionEvent.source != "backfill"))
    )

    return union_all(p, g, s).subquery()


async def count_balance_activity(
    session: AsyncSession, *, uid: int | None, tg_id: int | None, success_only: bool = False
) -> int:
    if uid is None and tg_id is not None:
        user = await get_user_by_tg_id(session, tg_id)
        uid = user.id if user is not None else None
    u = _balance_activity_union(uid, tg_id, success_only)
    return int((await session.scalar(select(func.count()).select_from(u))) or 0)


async def get_balance_activity(
    session: AsyncSession,
    *,
    uid: int | None,
    tg_id: int | None,
    limit: int,
    offset: int = 0,
    success_only: bool = False,
) -> list:
    if uid is None and tg_id is not None:
        user = await get_user_by_tg_id(session, tg_id)
        uid = user.id if user is not None else None
    u = _balance_activity_union(uid, tg_id, success_only)
    stmt = select(u).order_by(u.c.created_at.desc()).offset(offset).limit(limit)
    return (await session.execute(stmt)).all()


async def update_payment_status(
    session: AsyncSession,
    internal_id: int,
    new_status: str,
    *,
    payment_id: str | None = None,
    metadata_patch: dict | None = None,
) -> bool:
    result = await session.execute(select(Payment).where(Payment.id == internal_id).limit(1))
    payment = result.scalar_one_or_none()
    if not payment:
        logger.info(f"Не удалось сменить статус: платёж id={internal_id} не найден")
        return False

    payment.status = new_status
    if payment_id is not None:
        payment.payment_id = payment_id
    base = dict(payment.metadata_ or {})
    if new_status == "success" and "status_changed_at" not in base:
        base["status_changed_at"] = utc_now_naive().isoformat()
    if metadata_patch:
        protected = {
            PAYMENT_CHECKOUT_SNAPSHOT,
            PAYMENT_CHECKOUT_OPERATION,
            WEB_PAYMENT_METHOD,
            "yookassa_amounts",
            "balance_topup_operation_id",
            "balance_topup_provider_id",
            "gift_create_operation_id",
            "trial_operation_id",
        }
        if "balance_topup_operation_id" in base:
            protected.update(("payment_flow", "platega_order_id"))
        if "gift_create_operation_id" in base:
            protected.update(_GIFT_ORDER_FIELDS)
            protected.add("platega_order_id")
        if "trial_operation_id" in base:
            protected.update(_TRIAL_ORDER_FIELDS)
            protected.add("platega_order_id")
        base.update({key: value for key, value in metadata_patch.items() if key not in protected})
    if base:
        payment.metadata_ = base

    await session.flush()
    defer_resource_change(session, "core.payments", user_id=payment.user_id)
    logger.info(f"Статус платежа id={internal_id} изменён на {new_status}")
    if new_status == "success" and payment.user_id is not None:
        await _notify_admins_payment(
            session,
            int(payment.user_id),
            float(payment.amount or 0),
            str(payment.payment_system or ""),
            payment.metadata_,
            payment_id=payment.payment_id,
            internal_id=int(payment.id),
        )
    return True


async def get_payment_from_db_by_payment_id(session: AsyncSession, pid: str) -> dict | None:
    """Читает актуальное состояние счёта, в том числе после сверки в другой транзакции."""
    if not str(pid or "").strip():
        return None
    result = await session.execute(
        select(Payment).where(Payment.payment_id == pid).limit(1).execution_options(populate_existing=True)
    )
    payment = result.scalar_one_or_none()
    if not payment:
        return None
    return _payment_details(payment)


async def get_platega_payment_by_order_id(session: AsyncSession, owner_id: int, order_id: str) -> dict | None:
    """Находит однозначный заказ Platega среди счетов клиента."""
    stmt = (
        select(Payment)
        .where(
            Payment.user_id == owner_id,
            Payment.payment_system == "platega",
            Payment.metadata_["platega_order_id"].as_string() == order_id,
        )
        .limit(2)
        .execution_options(populate_existing=True)
    )
    matches = (await session.scalars(stmt)).all()
    return _payment_details(matches[0]) if len(matches) == 1 else None


def _payment_details(payment: Payment) -> dict:
    return {
        "id": payment.id,
        "tg_id": UserId(payment.user_id) if payment.user_id is not None else payment.tg_id,
        "user_id": UserId(payment.user_id) if payment.user_id is not None else None,
        "amount": payment.amount,
        "currency": payment.currency,
        "status": payment.status,
        "payment_system": payment.payment_system,
        "payment_id": payment.payment_id,
        "created_at": payment.created_at,
        "metadata": payment.metadata_,
        "original_amount": payment.original_amount,
    }


async def gift_cashback_for_invoice(session: AsyncSession, owner_id: int, invoice_id: str) -> dict | None:
    """Возвращает начисление отправителю по конкретному оплаченному счёту."""
    gift_id = Payment.metadata_["reference"].as_string()
    row = (
        await session.execute(
            select(Gift.gift_id, Payment.amount)
            .join(Gift, and_(Gift.gift_id == gift_id, Gift.sender_user_id == Payment.user_id))
            .where(
                Payment.user_id == owner_id,
                Payment.payment_system == "cashback",
                Payment.status == "success",
                Payment.metadata_["operation"].as_string() == "gift_create",
                Payment.metadata_["invoice_id"].as_string() == invoice_id,
            )
        )
    ).one_or_none()
    if row:
        return {"gift_id": row.gift_id, "amount_rub": int(row.amount)}
    pending = await session.scalar(
        select(Gift).where(
            Gift.sender_user_id == owner_id,
            Gift.cashback_offer["metadata"]["invoice_id"].as_string() == invoice_id,
            Gift.cashback_offer["status"].as_string() == "pending",
            or_(Gift.expiry_time.is_(None), Gift.expiry_time > utc_now_naive()),
        )
    )
    if pending:
        return {
            "gift_id": pending.gift_id,
            "amount_rub": 0,
            "pending_cashback_rub": pending.cashback_offer["reward_rub"],
            "gift_rule": pending.gift_rule,
        }
    return None


async def get_payment_by_payment_id(session: AsyncSession, pid: str) -> dict | None:
    """Находит платёж по ID с приоритетом данных БД."""
    return await get_payment_from_db_by_payment_id(session, pid) or await get_cached_payment_by_payment_id(pid)


async def get_cached_payment_by_payment_id(pid: str) -> dict | None:
    """Читает временный счёт после отсутствия записи в БД."""
    cached = await cache_get(_payment_cache_key(pid))
    if cached is None:
        return None
    return {
        "id": None,
        "tg_id": UserId(cached["user_id"]) if cached.get("user_id") is not None else cached.get("tg_id"),
        "user_id": UserId(cached["user_id"]) if cached.get("user_id") is not None else None,
        "amount": cached["amount"],
        "currency": cached.get("currency", "RUB"),
        "status": cached.get("status", "pending"),
        "payment_system": cached["payment_system"],
        "payment_id": cached["payment_id"],
        "created_at": None,
        "metadata": cached.get("metadata"),
        "original_amount": cached.get("original_amount"),
    }


async def count_successful_payments(session: AsyncSession, user_id: int) -> int:
    """Считает успешные внешние платежи клиента."""
    result = await session.execute(
        select(func.count())
        .select_from(Payment)
        .where(
            Payment.user_id == int(user_id),
            func.lower(Payment.status) == "success",
            Payment.payment_system.notin_(PAYMENT_SYSTEMS_EXCLUDED),
        )
    )
    return int(result.scalar() or 0)


async def cancel_expired_pending_payments(session: AsyncSession) -> int:
    cutoff = datetime.now(MOSCOW_TZ).replace(tzinfo=None) - timedelta(minutes=60)
    method = Payment.metadata_[WEB_PAYMENT_METHOD]
    managed_by_web_method = and_(
        method["id"].as_string() == func.upper(Payment.payment_system),
        func.length(method["revision"].as_string()) == 64,
        func.length(method["invoice"].as_string()) == 32,
    )
    stmt = (
        update(Payment)
        .where(
            and_(
                Payment.status.in_(("pending", "issued", "processing", "awaiting_choice")),
                Payment.created_at < cutoff,
                managed_by_web_method.is_not(True),
                func.upper(func.coalesce(Payment.payment_system, "")).notin_(PROVIDERS_WITH_OWN_EXPIRY),
            )
        )
        .values(status="cancelled")
    )
    return await write_resource_rows(session, stmt, Payment.user_id, "core.payments")
