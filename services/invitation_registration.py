from contextlib import nullcontext
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.client_origin import registering_gift_referral
from database.access.resolution import UserId
from database.invitations import lock_invitation_users
from database.models import Referral, User
from database.referrals import add_referral
from hooks.hooks import run_hooks


async def register_invited_user(
    session: AsyncSession, inviter: User, invitee: User, *, context: str, gift_id: str | None = None
) -> Literal["partner", "referral", "exists"]:
    """Закрепляет приглашённого за одним владельцем в действующей программе."""
    if inviter.id == invitee.id:
        return "exists"
    await lock_invitation_users(session, inviter.id, invitee.id)
    if await session.scalar(select(Referral.referrer_user_id).where(Referral.referred_user_id == invitee.id)):
        return "exists"
    with registering_gift_referral(gift_id) if gift_id is not None else nullcontext():
        results = await run_hooks(
            "referral_register",
            raise_on_error=True,
            referrer=inviter.tg_id,
            referred=invitee.tg_id,
            referrer_user_id=UserId(inviter.id),
            referred_user_id=UserId(invitee.id),
            context=context,
            session=session,
        )
        if "EXISTS" in results:
            return "exists"
        if "HANDLED" in results:
            return "partner"
        await add_referral(session, UserId(invitee.id), UserId(inviter.id))
    return "referral"
