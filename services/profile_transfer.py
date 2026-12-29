from hashlib import sha256

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.settings.tariffs_config import get_transfer_price
from database.access.identity_cache import invalidate_identity_cache
from database.access.resolution import UserId
from database.admins import is_configured_web_admin
from database.autopay import cancel_subscription_autopays, subscription_autopays
from database.identities import _combine_billing_users, _lock_identities, _lock_users
from database.models import Admin, Identity, IdentitySession, Key, Referral, User
from database.partners import (
    get_partner_profile,
    list_partner_payouts,
    partner_schema_available,
    update_partner_profile,
)
from database.users import update_balance
from services.resource_events import defer_resource_change
from settings.config import ADMIN_ID


class TransferError(ValueError):
    """Безопасное сообщение для администратора."""


async def can_transfer_profile(session: AsyncSession, actor: int | Identity) -> bool:
    """Проверяет полные права без кеша."""
    if isinstance(actor, Identity):
        if not actor.is_admin:
            return False
        if is_configured_web_admin(actor) or actor.tg_id is None:
            return True
        actor = actor.tg_id
    configured = (ADMIN_ID,) if isinstance(ADMIN_ID, int) else ADMIN_ID
    if actor in configured:
        return True
    role = await session.scalar(select(Admin.role).where(Admin.tg_id == actor))
    return (role or "").strip().lower() in {"admin", "superadmin"}


async def _snapshot(session, user, partners, email):
    """Собирает данные для сверки перед переносом."""
    profile = await get_partner_profile(session, user.id) if partners else None
    return {
        "id": user.id,
        "tg": user.tg_id,
        "identity": user.identity_id,
        "username": user.username,
        "email": email,
        "balance": float(user.balance or 0),
        "keys": await session.scalar(select(func.count()).select_from(Key).where(Key.user_id == user.id)),
        "referrals": await session.scalar(
            select(func.count()).select_from(Referral).where(Referral.referrer_user_id == user.id)
        ),
        "partner": float(profile["partner_balance"]) if profile else None,
        "partner_code": profile["partner_code"] if profile else None,
    }


async def preview_transfer(
    session: AsyncSession,
    actor: int | Identity,
    source_id: int,
    target_ref: int,
    *,
    client_id: str | None = None,
    lock: bool = False,
) -> dict:
    """Ищет по Telegram ID или явно указанному внутреннему ID."""
    if not await can_transfer_profile(session, actor):
        raise TransferError("Перенос доступен только администратору с полными правами.")
    source = await session.scalar(select(User).where(User.id == source_id).execution_options(populate_existing=True))
    column = User.id if isinstance(target_ref, UserId) else User.tg_id
    target = await session.scalar(select(User).where(column == target_ref).execution_options(populate_existing=True))
    if not source or not target or target_ref <= 0 or (not target.identity_id and (target.tg_id or 0) <= 0):
        raise TransferError("Профиль не найден. Проверьте ID и регистрацию получателя.")
    if source.id == target.id or (source.identity_id and source.identity_id == target.identity_id):
        raise TransferError("Выберите другой аккаунт.")
    configured = (ADMIN_ID,) if isinstance(ADMIN_ID, int) else ADMIN_ID
    addresses = {source.tg_id, target.tg_id} - {None}
    identities = {source.identity_id, target.identity_id} - {None}
    if addresses.intersection(configured) or await session.scalar(
        select(Admin.tg_id).where(Admin.tg_id.in_(addresses))
    ):
        raise TransferError("Перенос с участием сотрудников запрещён.")
    owners = (
        await session.scalars(
            select(Identity)
            .where(Identity.id.in_(identities) | Identity.tg_id.in_(addresses))
            .execution_options(populate_existing=True)
        )
    ).all()
    expected = {(u.identity_id, u.tg_id if (u.tg_id or 0) > 0 else None) for u in (source, target) if u.identity_id}
    if any(owner.is_admin for owner in owners) or {(owner.id, owner.tg_id) for owner in owners} != expected:
        raise TransferError("Проверьте права и привязки аккаунтов перед переносом.")
    emails = {owner.id: owner.email for owner in owners} if isinstance(actor, Identity) else {}
    subscription = None
    if client_id is not None:
        query = select(Key).where(Key.client_id == client_id).execution_options(populate_existing=True)
        keys = (await session.scalars(query.with_for_update() if lock else query)).all()
        if len(keys) != 1 or keys[0].user_id != source.id or not keys[0].subscription_link:
            raise TransferError("Подписка не найдена, ссылка отсутствует или владелец изменился.")
        key = keys[0]
        try:
            price = await get_transfer_price(session, lock=lock)
            active = await subscription_autopays(session, source.id, client_id, lock=lock)
        except ValueError as exc:
            raise TransferError(str(exc)) from exc
        subscription = {
            "client_id": client_id,
            "email": key.email,
            "alias": key.alias,
            "tariff_id": key.tariff_id,
            "expiry": key.expiry_time,
            "frozen": key.is_frozen,
            "link_hash": sha256(key.subscription_link.encode()).hexdigest(),
            "autopays": active,
            "price": price,
        }
    partners = subscription is None and await partner_schema_available(session)
    if partners:
        pending, _ = await list_partner_payouts(session, user_id=source_id, statuses=("pending", "processing"), limit=1)
        if pending:
            raise TransferError("Дождитесь завершения партнёрской выплаты старого профиля.")
    return {
        **({"subscription": subscription} if subscription else {}),
        "actor": actor.id if isinstance(actor, Identity) else actor,
        "source": await _snapshot(session, source, partners, emails.get(source.identity_id)),
        "target": await _snapshot(session, target, partners, emails.get(target.identity_id)),
    }


async def transfer_profile(
    session: AsyncSession, actor: int | Identity, preview: dict, *, payer: str | None = None
) -> None:
    """Сверяет данные и переносит профиль либо одну выбранную подписку."""
    from audit import record_audit_event

    source, target = preview["source"], preview["target"]
    src, dst = source["id"], target["id"]
    identities = [row["identity"] for row in (source, target) if row["identity"]]
    if identities:
        await _lock_identities(session, *identities)
    await _lock_users(session, src, dst)
    subscription = preview.get("subscription")
    client_id = subscription["client_id"] if subscription else None
    if preview != await preview_transfer(session, actor, src, UserId(dst), client_id=client_id, lock=True):
        raise TransferError("Данные изменились. Проверьте профили заново.")
    price = subscription["price"] if subscription else 0
    if not price and payer is not None:
        raise TransferError("Списание не предусмотрено. Проверьте условия заново.")
    if subscription:
        payer_id = None
        if price:
            if payer not in ("source", "target"):
                raise TransferError("Выберите, с чьего баланса списать стоимость переноса.")
            payer_id = preview[payer]["id"]
            if await update_balance(session, UserId(payer_id), -price) is None:
                raise TransferError("На выбранном балансе недостаточно средств. Подписка не перенесена.")
        if subscription["autopays"]:
            try:
                await cancel_subscription_autopays(session, src, subscription["autopays"])
            except ValueError as exc:
                raise TransferError(str(exc)) from exc
        await invalidate_identity_cache(session, user_ids=(src, dst))
        moved = await session.scalar(
            update(Key)
            .where(Key.user_id == src, Key.client_id == client_id)
            .values(user_id=dst, tg_id=target["tg"])
            .returning(Key.client_id)
            .execution_options(synchronize_session=False)
        )
        if moved != client_id:
            raise TransferError("Владелец изменился. Проверьте подписку заново.")
        for owner in (src, dst):
            defer_resource_change(session, "core.subscriptions", user_id=owner)
        await record_audit_event(
            session,
            event_type="admin_subscription_transfer",
            channel="api" if isinstance(actor, Identity) else "telegram",
            path_or_handler=f"/users/{src}/transfer" if isinstance(actor, Identity) else "users_move_key",
            actor_identity_id=actor.id if isinstance(actor, Identity) else None,
            actor_tg_id=actor.tg_id if isinstance(actor, Identity) else actor,
            entity_type="subscription",
            entity_id=client_id,
            metadata={
                "source_user_id": src,
                "target_user_id": dst,
                "autopays": list(subscription["autopays"]),
                "price_rub": price,
                "payer_user_id": payer_id,
            },
        )
        return
    if source["identity"]:
        iid = source["identity"]
        await invalidate_identity_cache(session, identity_ids=(iid,))
        await session.execute(delete(IdentitySession).where(IdentitySession.identity_id == iid))
        await session.execute(
            update(Identity).where(Identity.id == iid).values(api_token_hash=None, token_issued_at=None)
        )
    if source["partner"] is not None:
        await update_partner_profile(session, src, card_number=None)
    await _combine_billing_users(session, src, dst, target["identity"], recovery=True)
    await record_audit_event(
        session,
        event_type="admin_user_transfer",
        channel="api" if isinstance(actor, Identity) else "telegram",
        path_or_handler=f"/users/{src}/transfer" if isinstance(actor, Identity) else "users_transfer",
        actor_identity_id=actor.id if isinstance(actor, Identity) else None,
        actor_tg_id=actor.tg_id if isinstance(actor, Identity) else actor,
        entity_type="user",
        entity_id=dst,
        metadata={
            "source_user_id": src,
            "source_tg_id": source["tg"],
            "target_tg_id": target["tg"],
            "balance": source["balance"],
            "partner_balance": source["partner"],
            "keys": source["keys"],
            "referrals": source["referrals"],
        },
    )


async def sync_transferred_subscription(session: AsyncSession, preview: dict) -> bool:
    """Обновляет контакты в панели после фиксации нового владельца."""
    import asyncio

    from logger import logger

    try:
        from services.panel_identity_sync import push_identity_to_panel

        async with asyncio.timeout(10):
            return await push_identity_to_panel(
                session, UserId(preview["target"]["id"]), only_client_id=preview["subscription"]["client_id"]
            )
    except Exception as exc:
        logger.warning("Синхронизация владельца подписки с панелью не выполнена ({})", type(exc).__name__)
        return False
