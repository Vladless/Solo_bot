from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.admin_permissions import require_full_admin
from api.depends import get_session, verify_identity_admin
from core.executor import run_io
from database.models.web import WebDomain
from database.web_domains import assign_design, lock_domain, normalize_domain, persist_domain, primary_domain
from services.web.packs import list_installed_packs, load_pack_seed


router = APIRouter(prefix="/api/web/domains", tags=["Web"])


class DomainInput(BaseModel):
    host: str = Field(min_length=1, max_length=254)
    pack_id: str = Field(default="", max_length=64)
    enabled: bool = True
    previous_pack: str | None = None


def _packs():
    return [
        {"id": item["id"], "name": item.get("name") or item["id"]}
        for item in list_installed_packs()
        if item.get("id") and (item.get("seed") or load_pack_seed(item["id"]))
    ]


def _row(domain):
    return {"host": domain.host, "pack_id": domain.pack_id, "enabled": domain.enabled}


@router.get("")
async def list_domains(session: AsyncSession = Depends(get_session), admin=Depends(verify_identity_admin)):
    await require_full_admin(session, admin)
    domains = await session.scalars(select(WebDomain).order_by(WebDomain.host))
    return {"domains": [_row(item) for item in domains], "packs": await run_io(_packs), "primary": primary_domain()}


@router.put("")
async def save_domain(
    payload: DomainInput,
    request: Request,
    session: AsyncSession = Depends(get_session),
    admin=Depends(verify_identity_admin),
):
    await require_full_admin(session, admin)
    try:
        host = normalize_domain(payload.host)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not payload.enabled and host in (primary_domain(), request.state.site_host):
        raise HTTPException(409, "Нельзя отключить основной сайт или сайт текущей сессии")
    domain = await lock_domain(session, host)
    if (domain.pack_id if domain else None) != payload.previous_pack:
        raise HTTPException(409, "Домен уже добавлен или изменён. Обновите список")
    if not payload.pack_id:
        domain = domain or WebDomain(host=host)
        domain.pack_id = ""
    elif not domain or domain.pack_id != payload.pack_id:
        if payload.pack_id not in {pack["id"] for pack in await run_io(_packs)}:
            raise HTTPException(422, "Выберите установленный набор с оформлением")
        seed = await run_io(load_pack_seed, payload.pack_id)
        if not seed or not isinstance(seed.get("landing"), list) or not seed["landing"]:
            raise HTTPException(422, "У набора нет главной страницы")
        domain = domain or WebDomain(host=host)
        await assign_design(session, domain, payload.pack_id, seed)
    await persist_domain(session, domain, payload.enabled)
    return _row(domain)
