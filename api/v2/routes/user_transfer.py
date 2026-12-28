import hmac
import json
import secrets
import time

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.admin_permissions import require_full_admin
from api.depends import get_session, verify_identity_admin
from database.access.resolution import UserId, public_tg_id
from database.models import Identity
from services.profile_transfer import TransferError, preview_transfer, sync_transferred_subscription, transfer_profile
from settings.config import API_TOKEN


router = APIRouter()
ADMIN = Depends(verify_identity_admin)
SESSION = Depends(get_session)
_SIGNING_KEY = str(API_TOKEN or secrets.token_hex(32)).encode()


class Recipient(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["telegram", "user"]
    client_id: str | None = Field(default=None, min_length=1, max_length=256)
    recipient: int = Field(gt=0, le=2**53 - 1, strict=True)


class Confirmation(Recipient):
    payer: Literal["source", "target"] | None = None
    expires: int = Field(gt=0, strict=True)
    signature: str = Field(pattern=r"^[a-f0-9]{64}$")


def _signature(snapshot: dict, expires: int) -> str:
    """Привязывает подтверждение к администратору и состоянию обоих профилей."""
    payload = json.dumps(["profile-transfer-v1", expires, snapshot], sort_keys=True).encode()
    return hmac.digest(_SIGNING_KEY, payload, "sha256").hex()


async def _preview(session, identity, user_ref, body):
    """Проверяет полные права при каждом запросе."""
    await require_full_admin(session, identity)
    target = UserId(body.recipient) if body.kind == "user" else body.recipient
    try:
        return await preview_transfer(session, identity, user_ref, target, client_id=body.client_id)
    except TransferError as error:
        raise HTTPException(409, str(error)) from error


@router.post("/{user_ref}/transfer/preview")
async def preview(user_ref: int, body: Recipient, identity: Identity = ADMIN, session: AsyncSession = SESSION):
    """Показывает исходный профиль и получателя без изменения данных."""
    snapshot = await _preview(session, identity, user_ref, body)
    expires = int(time.time()) + 300
    result = {"expires": expires, "signature": _signature(snapshot, expires)}
    if key := snapshot.get("subscription"):
        result["subscription"] = {
            "client_id": key["client_id"],
            "email": key["email"],
            "autopay": bool(key["autopays"]),
            "price": key["price"],
        }
    for side in ("source", "target"):
        row = snapshot[side]
        result[side] = {key: row[key] for key in ("id", "username", "email", "balance", "keys", "referrals", "partner")}
        result[side]["tg"] = public_tg_id(row["tg"])
    return result


@router.post("/{user_ref}/transfer")
async def confirm(user_ref: int, body: Confirmation, identity: Identity = ADMIN, session: AsyncSession = SESSION):
    """Подтверждает перенос после повторной сверки данных."""
    snapshot = await _preview(session, identity, user_ref, body)
    if body.expires <= time.time() or not hmac.compare_digest(body.signature, _signature(snapshot, body.expires)):
        raise HTTPException(409, "Подтверждение устарело. Проверьте профили заново.")
    try:
        await transfer_profile(session, identity, snapshot, payer=body.payer)
        await session.commit()
    except TransferError as error:
        raise HTTPException(409, str(error)) from error
    result = {"target_id": snapshot["target"]["id"]}
    if "subscription" in snapshot:
        result["panel_synced"] = await sync_transferred_subscription(session, snapshot)
    return result
