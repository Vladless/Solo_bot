from datetime import UTC
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from api import admin_permissions
from api.depends import get_session, verify_identity_admin
from audit import ensure_api_context, record_audit_event
from core.executor import run_io
from database.models import Admin, AuditEvent

from . import approvals, providers, tokens
from .catalog import current_tools, permitted


class Settings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    enabled: bool


class Endpoint(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    expected: str | None = Field(pattern=tokens.SUFFIX_PATTERN)
    suffix: str = Field(pattern=tokens.SUFFIX_PATTERN)


class Permissions(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    name: str = Field(min_length=1, max_length=64, pattern=r"^[^\x00-\x1f]*\S[^\x00-\x1f]*$")
    scopes: list[str] = Field(min_length=1, max_length=256)


class Create(Permissions):
    admin: str = Field(pattern=r"^[1-9][0-9]{0,18}$")
    days: int = Field(ge=1, le=365)


class Edit(Permissions):
    revision: int = Field(ge=0)


TokenID = Annotated[str, Path(pattern="^[0-9a-f]{16}$")]


async def authorized(
    request: Request, response: Response, identity=Depends(verify_identity_admin), session=Depends(get_session)
):
    """Ограничивает управление полными администраторами веба."""
    await admin_permissions.require_full_admin(session, identity)
    response.headers["Cache-Control"] = "private, no-store"
    if (
        request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
        or request.headers.get("x-mcp-admin") != "1"
    ):
        raise HTTPException(403, "Откройте настройки MCP в админке")
    return identity


router = APIRouter(prefix="/api/management/mcp", tags=["MCP"], dependencies=[Depends(authorized)])


async def owners(session, catalog):
    """Перечисляет допустимых владельцев и доступные им инструменты."""
    configured = admin_permissions.ADMIN_ID
    ids = {configured} if isinstance(configured, int) else set(configured or ())
    ids.update(await session.scalars(select(Admin.tg_id)))
    result = []
    for tg_id in sorted(x for x in ids if x and x > 0):
        try:
            access, permissions = await admin_permissions._admin_access(session, Admin(tg_id=tg_id))
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            continue
        result.append({
            "id": str(tg_id),
            "full": access.is_super,
            "tools": [name for name, tool in catalog.items() if permitted(tool, access, permissions)],
        })
    return result


@router.get("")
async def status(session=Depends(get_session)):
    """Показывает подключение, каталог инструментов и последние события."""
    catalog = await current_tools()
    events = await session.scalars(
        select(AuditEvent).where(AuditEvent.channel == "mcp").order_by(AuditEvent.id.desc()).limit(50)
    )
    return {
        "enabled": await run_io(tokens.enabled),
        "suffix": await run_io(tokens.endpoint_suffix),
        "providers": await run_io(providers.inventory),
        "approvals": await run_io(approvals.inventory),
        "tokens": await run_io(tokens.inventory),
        "owners": await owners(session, catalog),
        "tools": [
            {
                "name": name,
                "scope": tool.scope,
                "write": tool.write,
                "module": tool.owner,
                "label": tool.label,
                "requires": tokens.requirements(tool.scope),
                "description": tool.run.__doc__,
            }
            for name, tool in catalog.items()
        ],
        "events": [
            {
                "id": e.id,
                "time": e.created_at.replace(tzinfo=UTC).isoformat(),
                "actor": str(e.actor_tg_id) if e.actor_tg_id else "web",
                "action": e.path_or_handler,
                "result": e.result,
                "approval_id": (e.metadata_ or {}).get("approval_id"),
                "token_id": (e.metadata_ or {}).get("token_id"),
                "user_id": (e.metadata_ or {}).get("user_id"),
            }
            for e in events
        ],
    }


async def change(request, session, identity, action, operation, metadata):
    """Записывает попытку до изменения хранилища и результат после него."""
    event = {
        "event_type": "mcp.management",
        "entity_id": metadata.get("approval_id"),
        "channel": "mcp",
        "actor_identity_id": identity.id,
        "actor_tg_id": identity.tg_id,
        "request_id": ensure_api_context(request).request_id,
        "path_or_handler": action,
    }
    await record_audit_event(session, **event, metadata=dict(metadata), result="started")
    await session.commit()
    try:
        value = await run_io(operation)
    except (ValueError, OSError) as exc:
        await record_audit_event(session, **event, metadata=metadata, result="fail", reason=type(exc).__name__)
        await session.commit()
        if isinstance(exc, FileNotFoundError):
            raise HTTPException(404, "Токен не найден. Обновите список.") from None
        if action == "endpoint" and isinstance(exc, ValueError):
            raise HTTPException(409, "Адрес MCP уже изменён. Обновите настройки.") from None
        if action in ("approve", "reject") and isinstance(exc, ValueError):
            raise HTTPException(409, "Заявка недействительна. Обновите список.") from None
        if isinstance(exc, ValueError):
            raise HTTPException(409, "Проверьте права и обновите список токенов.") from None
        raise HTTPException(503, "Хранилище MCP недоступно") from None
    if action == "issue":
        metadata["token_id"] = value.split(".")[0].removeprefix("solo_")
    await record_audit_event(session, **event, metadata=metadata, result="success")
    await session.commit()
    return {"token": value} if action == "issue" else {"ok": True}


async def validate_owner(session, admin, scopes):
    """Не выдаёт разрешения, недоступные владельцу."""
    try:
        tokens.validate_scopes(scopes)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    catalog = await current_tools()
    owner = next((item for item in await owners(session, catalog) if item["id"] == admin), None)
    if not owner or set(scopes).difference(catalog[name].scope for name in owner["tools"]):
        raise HTTPException(409, "Права владельца изменились. Обновите список.")
    return sorted(name for name in owner["tools"] if catalog[name].scope in scopes)


@router.put("")
async def toggle(payload: Settings, request: Request, identity=Depends(authorized), session=Depends(get_session)):
    """Меняет доступность сервера."""
    return await change(
        request,
        session,
        identity,
        "enable" if payload.enabled else "disable",
        lambda: tokens.set_enabled(payload.enabled),
        {},
    )


@router.put("/endpoint")
async def update_endpoint(
    payload: Endpoint, request: Request, identity=Depends(authorized), session=Depends(get_session)
):
    """Меняет только путь подключения, сохраняя выданные токены."""
    return await change(
        request, session, identity, "endpoint", lambda: tokens.set_endpoint(payload.expected, payload.suffix), {}
    )


@router.post("/tokens")
async def issue(payload: Create, request: Request, identity=Depends(authorized), session=Depends(get_session)):
    """Возвращает секрет только при выпуске."""
    names = await validate_owner(session, payload.admin, payload.scopes)
    return await change(
        request,
        session,
        identity,
        "issue",
        lambda: tokens.issue(int(payload.admin), payload.scopes, payload.days, payload.name, names),
        {"admin": payload.admin, "scopes": payload.scopes, "days": payload.days},
    )


@router.put("/tokens/{token_id}")
async def edit(
    token_id: TokenID, payload: Edit, request: Request, identity=Depends(authorized), session=Depends(get_session)
):
    """Применяет права к действующему токену."""
    item = next((t for t in await run_io(tokens.inventory) if t["id"] == token_id), None)
    if not item or item.get("invalid"):
        raise HTTPException(404, "Токен недоступен")
    names = await validate_owner(session, item["admin"], payload.scopes)
    return await change(
        request,
        session,
        identity,
        "edit",
        lambda: tokens.update(token_id, payload.revision, payload.scopes, payload.name, names),
        {"token_id": token_id, "scopes": payload.scopes},
    )


@router.delete("/tokens/{token_id}")
async def revoke(token_id: TokenID, request: Request, identity=Depends(authorized), session=Depends(get_session)):
    """Немедленно отзывает доступ."""
    return await change(request, session, identity, "revoke", lambda: tokens.revoke(token_id), {"token_id": token_id})


class Decision(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    approve: bool


@router.post("/approvals/{approval_id}")
async def review(
    approval_id: Annotated[str, Path(pattern="^[0-9a-f]{32}$")],
    payload: Decision,
    request: Request,
    identity=Depends(authorized),
    session=Depends(get_session),
):
    """Разрешает один повтор запроса либо отменяет согласование."""
    auth = getattr(request.state, "auth_session", None)
    if payload.approve and (not auth or auth.identity_id != identity.id):
        raise HTTPException(403, "Нужна активная веб-сессия")
    reviewer = {"identity": identity.id, "tg": identity.tg_id, "session": auth.id} if payload.approve else None
    metadata = {"approval_id": approval_id}
    return await change(
        request,
        session,
        identity,
        "approve" if payload.approve else "reject",
        lambda: approvals.decide(approval_id, payload.approve, reviewer, metadata),
        metadata,
    )


class Provider(Settings):
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


@router.put("/providers/{owner}")
async def trust_provider(
    owner: Annotated[str, Path(pattern="^[a-z][a-z0-9_]{0,47}$")],
    payload: Provider,
    request: Request,
    identity=Depends(authorized),
    session=Depends(get_session),
):
    """Управляет доверенными точками входа расширений."""
    return await change(
        request,
        session,
        identity,
        "trust" if payload.enabled else "untrust",
        lambda: providers.set_trust(owner, payload.sha256, payload.enabled),
        {"module": owner, "sha256": payload.sha256},
    )
