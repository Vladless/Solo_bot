from sqlalchemy import BigInteger, cast, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from core.client_origin import is_gift_referral, referral_gift_id, signup_invites
from database.access.resolution import UserId
from database.invitations import InvitationKind, record_invitation
from database.models import Identity, InvitationEvent, TrackingSource, User
from database.partners import signup_partner_owner
from database.settings import get_setting
from utils.referral_codes import decode_referral_code


async def capture_signup_invites(session: AsyncSession, *, telegram: bool = False) -> dict:
    """Записывает владельца персонального кода на момент создания аккаунта."""
    registration = signup_invites()
    code = registration.get("partner")
    if code:
        registration["partner_user_id"] = await signup_partner_owner(
            session, code, telegram_number=telegram and code.isdigit()
        )
    campaigns = registration.get("utm")
    if campaigns:
        known = set(await session.scalars(select(TrackingSource.code).where(TrackingSource.code.in_(campaigns))))
        registration["utm"] = [next(code for code in campaigns if code in known)] if known else []
    return registration


async def transfer_signup_partner_owner(session: AsyncSession, source_id: int, target_id: int) -> None:
    """Переносит доказательство регистрации по ссылке при объединении партнёров."""
    for model in (Identity, User):
        accounts = await session.scalars(
            select(model)
            .options(load_only(model.id, model.signup_invites))
            .where(cast(model.signup_invites["partner_user_id"].as_string(), BigInteger) == source_id)
            .order_by(model.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        for account in accounts:
            account.signup_invites = {**account.signup_invites, "partner_user_id": target_id}
    await session.flush()


async def telegram_signup_invites(session: AsyncSession, tg_id: int) -> dict | None:
    """Сохраняет контекст первой регистрации владельца Telegram."""
    identity = (await session.execute(select(Identity.signup_invites).where(Identity.tg_id == tg_id))).one_or_none()
    return identity[0] if identity is not None else await capture_signup_invites(session, telegram=True)


async def record_gift_invitation(
    session: AsyncSession, *, gift_id: str, sender_user_id: int, recipient_user_id: int, new_only: bool = False
) -> bool:
    """Фиксирует выдачу подарка и проверяет ссылку первой регистрации."""
    if sender_user_id == recipient_user_id:
        return False
    registration = await session.scalar(select(User.signup_invites).where(User.id == recipient_user_id))
    matched = registration.get("gift") == gift_id if registration is not None else None
    await record_invitation(
        session,
        kind="gift",
        reference=gift_id,
        inviter_id=sender_user_id,
        invitee_id=recipient_user_id,
        is_new=matched,
        new_only=new_only,
    )
    return matched is True


async def record_relationship_invitation(
    session: AsyncSession,
    *,
    kind: InvitationKind,
    inviter_id: int,
    invitee_id: int,
    inviter_tg_id: int | None,
    new_only: bool,
) -> None:
    """Сопоставляет владельца реферальной или партнёрской ссылки с регистрацией."""
    registration = await session.scalar(select(User.signup_invites).where(User.id == invitee_id))
    matched = None
    if registration is not None:
        if kind == "partner" and registration.get("partner"):
            matched = registration.get("partner_user_id") == inviter_id
        else:
            ref = decode_referral_code(registration.get("referral"))
            matched = ref is not None and ref == (inviter_id if isinstance(ref, UserId) else inviter_tg_id)
    implicit_gift_link = is_gift_referral() and not matched
    gift_id = referral_gift_id()
    if kind == "partner" and gift_id and registration and registration.get("gift") == gift_id:
        matched = True
        implicit_gift_link = True
    await record_invitation(
        session,
        kind=kind,
        reference=str(inviter_id),
        inviter_id=inviter_id,
        invitee_id=invitee_id,
        is_new=matched,
        new_only=new_only,
        eligible=not implicit_gift_link,
    )


async def invitation_new_only(session: AsyncSession, *, kind: InvitationKind) -> bool:
    """Возвращает сохранённое условие для приглашений указанного вида."""
    return await get_setting(session, f"INVITATION_NEW_ONLY:{kind}", False) is True


async def confirmed_signup_kind(
    session: AsyncSession, *, kinds: tuple[str, ...], inviter_id: int, invitee_id: int
) -> str | None:
    """Находит подтверждённый источник регистрации, отдавая приоритет активированному подарку."""
    return await session.scalar(
        select(InvitationEvent.kind)
        .where(
            InvitationEvent.kind.in_(kinds),
            InvitationEvent.inviter_id == inviter_id,
            InvitationEvent.invitee_id == invitee_id,
            InvitationEvent.is_new.is_(True),
        )
        .order_by((InvitationEvent.kind == "gift").desc())
        .limit(1)
    )


async def is_new_invitation(session: AsyncSession, *, kind: str, inviter_id: int, invitee_id: int) -> bool:
    """Проверяет подтверждённое приглашение указанного клиента."""
    return await confirmed_signup_kind(session, kinds=(kind,), inviter_id=inviter_id, invitee_id=invitee_id) is not None


async def record_source_invitation(session: AsyncSession, user_id: int, code: str, *, on_signup: bool) -> None:
    """Закрепляет участника и условия розыгрыша на момент назначения источника."""
    source = (
        await session.execute(
            select(TrackingSource.inviter_user_id, TrackingSource.new_only).where(TrackingSource.code == code)
        )
    ).one()
    await record_invitation(
        session,
        kind="utm",
        reference=code,
        invitee_id=user_id,
        inviter_id=source.inviter_user_id,
        source_code=code,
        is_new=on_signup,
        new_only=source.new_only,
    )
