import hashlib
import json
import re

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import get_session, verify_session_identity
from core.executor import run_io
from database.models import Identity, WebFlow
from database.web_flow_bookmark import read_bookmark
from services.web.pack_flow import load_flow_resume, validate_bookmark_data, validate_bookmark_path


router = APIRouter(prefix="/api/web/packs/{pack}/flows/{flow_id}")
_CONFLICT = "Закладка, сценарий или набор изменились. Обновите данные."
_PRIVATE = "private, no-store"
_NodeId = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[^\x00]+$")]


class _Message(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", strict=True, hide_input_in_errors=True)


class BookmarkData(_Message):
    node_id: _NodeId
    step: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}:[a-zA-Z0-9_-]{1,64}$")
    history: list[_NodeId] = Field(min_length=1, max_length=256)
    skipped_steps: list[Annotated[int, Field(ge=0, le=254)]] = Field(max_length=255)
    collected_data: dict[str, object] = Field(max_length=64)


class BookmarkDelete(_Message):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class BookmarkWrite(BookmarkData, BookmarkDelete):
    version: int = Field(ge=1, le=2**31 - 1)
    build: str = Field(min_length=1, max_length=2048)


class Bookmark(BookmarkData):
    expires_at: int


class BookmarkResponse(BookmarkDelete):
    pack_id: str
    flow_id: str
    version: int
    build: str
    bookmark: Bookmark | None


def _error(status: int, detail: str) -> HTTPException:
    return HTTPException(status, detail, headers={"Cache-Control": _PRIVATE})


def _schema(model: type[BookmarkDelete]) -> dict:
    return {"requestBody": {"required": True, "content": {"application/json": {"schema": model.model_json_schema()}}}}


async def _change(request: Request) -> BookmarkDelete | BookmarkWrite:
    """Ограничивает тело до разбора и скрывает личные данные при отказе."""
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 128 * 1024:
            raise _error(413, "Слишком большой запрос для сохранения шага")
        body.extend(chunk)
    model = BookmarkWrite if request.method == "PUT" else BookmarkDelete
    try:
        return model.model_validate_json(body)
    except ValidationError as exc:
        raise _error(422, "Некорректный запрос изменения закладки") from exc


async def _publication(pack: str) -> tuple[str, frozenset[str]]:
    """Проверяет доступность серверных закладок в установленном наборе."""
    try:
        result = await run_io(load_flow_resume, pack)
    except (ValueError, OSError, RuntimeError) as exc:
        raise _error(409, _CONFLICT) from exc
    if result is None:
        raise _error(404, "Сохранение сценария недоступно для этого набора")
    return result


def _fingerprint(flow: WebFlow, build: str) -> str:
    """Привязывает ревизию к графу даже при восстановлении прежнего номера версии."""
    updated = flow.updated_at.isoformat() if flow.updated_at else None
    content = [build, flow.version, updated, flow.entry_node_id, flow.nodes, flow.edges]
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@router.get("/bookmark", operation_id="readFlowBookmark")
@router.put("/bookmark", operation_id="saveFlowBookmark", openapi_extra=_schema(BookmarkWrite))
@router.delete("/bookmark", operation_id="consumeFlowBookmark", openapi_extra=_schema(BookmarkDelete))
async def flow_bookmark(
    pack: str,
    flow_id: str,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
    expected_owner: Annotated[str, Header(alias="X-Identity-Id")],
) -> BookmarkResponse:
    """Сохраняет шаг или однократно снимает закладку текущего пользователя."""
    if request.query_params or len(request.headers.getlist("X-Identity-Id")) != 1:
        raise _error(422, "Неверные параметры запроса закладки")
    if not identity.id or identity.id != expected_owner:
        raise _error(409, "Владелец сессии изменился")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", flow_id):
        raise _error(404, "Сценарий недоступен")
    response.headers["Cache-Control"] = _PRIVATE
    change = None if request.method == "GET" else await _change(request)
    build, fields = await _publication(pack)
    query = select(WebFlow).where(WebFlow.id == flow_id)
    if change is not None:
        query = query.with_for_update(read=True)
    flow = await session.scalar(query)
    if not flow:
        raise _error(404, "Сценарий недоступен")
    document = await read_bookmark(session, identity.id, pack, flow_id, _fingerprint(flow, build))
    if change is not None:
        if change.revision != document.revision:
            raise _error(409, _CONFLICT)
        value = None
        if isinstance(change, BookmarkWrite):
            if change.version != flow.version or change.build != build:
                raise _error(409, _CONFLICT)
            try:
                validate_bookmark_data(fields, change.collected_data)
                value = change.model_dump(by_alias=True, include=set(BookmarkData.model_fields))
                validate_bookmark_path(pack, flow.nodes or [], flow.edges or [], value)
            except ValueError as exc:
                raise _error(422, "Проверьте шаг, историю и разрешённые поля сценария") from exc
        elif document.value is None:
            raise _error(409, _CONFLICT)
        document = await document.save(session, value)
        if document is None:
            raise _error(409, _CONFLICT)
    if (build, fields) != await _publication(pack):
        raise _error(409, _CONFLICT)
    bookmark = None
    if document.value is not None and document.expires_at is not None:
        bookmark = Bookmark(**document.value, expiresAt=int(document.expires_at.timestamp() * 1000))
    result = BookmarkResponse(
        packId=pack,
        flowId=flow_id,
        version=flow.version,
        build=build,
        revision=document.revision,
        bookmark=bookmark,
    )
    if change is not None:
        await session.commit()
    return result
