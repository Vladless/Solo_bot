from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Header, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import get_session, verify_session_identity
from core.executor import run_io
from database.models import Identity
from database.web_pack_state import read_state
from services.resource_events import defer_resource_change
from services.web.pack_state import load_state_model, state_model_hash, validate_state_value


router = APIRouter(prefix="/api/web/packs/{pack}/state")
_CONFLICT = "Версия модели или данные изменились. Загрузите их повторно."


class StateReset(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    version: int = Field(ge=1, le=2**31 - 1)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class StateWrite(StateReset):
    value: object


class StateResponse(StateWrite):
    pack_id: str = Field(serialization_alias="packId")
    model: str


def _body_schema(payload: type[StateReset]) -> dict:
    return {"requestBody": {"required": True, "content": {"application/json": {"schema": payload.model_json_schema()}}}}


async def _body(request: Request) -> StateReset | StateWrite:
    """Ограничивает тело до разбора и не возвращает личные значения в ошибках."""
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > 128 * 1024:
            raise HTTPException(413, "Слишком большой запрос для модели набора")
        data.extend(chunk)
    try:
        payload = StateWrite if request.method == "PUT" else StateReset
        return payload.model_validate_json(data)
    except ValidationError as exc:
        raise HTTPException(422, "Некорректный запрос изменения данных набора") from exc


async def _definition(pack: str, model: str) -> dict:
    try:
        definition = await run_io(load_state_model, pack, model)
    except ValueError as exc:
        raise HTTPException(409, "Схема модели набора недоступна") from exc
    if definition is None:
        raise HTTPException(404, "Модель данных набора не найдена")
    return definition


@router.get("/{model}", operation_id="readPackState")
@router.put("/{model}", operation_id="writePackState", openapi_extra=_body_schema(StateWrite))
@router.delete("/{model}", operation_id="resetPackState", openapi_extra=_body_schema(StateReset))
async def pack_state(
    pack: str,
    model: str,
    request: Request,
    response: Response,
    session: Annotated[AsyncSession, Depends(get_session)],
    identity: Annotated[Identity, Depends(verify_session_identity)],
    expected_owner: Annotated[str, Header(alias="X-Identity-Id")],
) -> StateResponse:
    """Читает, заменяет или сбрасывает модель владельца текущей сессии."""
    if request.query_params or len(request.headers.getlist("X-Identity-Id")) != 1:
        raise HTTPException(422, "Неверные параметры запроса модели набора")
    if not identity.id or expected_owner != identity.id:
        raise HTTPException(409, "Владелец сессии изменился")
    response.headers["Cache-Control"] = "private, no-store"
    change = None if request.method == "GET" else await _body(request)
    definition = await _definition(pack, model)
    version = int(definition["version"])
    fingerprint = state_model_hash(definition)
    document = await read_state(session, identity.id, pack, model, fingerprint)
    if change is not None:
        if change.version != version or change.revision != document.revision:
            raise HTTPException(409, _CONFLICT)
        value = None
        if isinstance(change, StateWrite):
            value = change.value
            try:
                validate_state_value(definition, value)
            except ValueError as exc:
                raise HTTPException(422, "Данные не соответствуют модели набора или превышают 64 КиБ") from exc
        document = await document.save(session, value)
        if document is None or state_model_hash(await _definition(pack, model)) != fingerprint:
            raise HTTPException(409, _CONFLICT)
        defer_resource_change(session, f"packs.state.{model.lower()}", identity_id=identity.id)
    return StateResponse(
        pack_id=pack,
        model=model,
        version=version,
        revision=document.revision,
        value=document.value(definition["default"]),
    )
