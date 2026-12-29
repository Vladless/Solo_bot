from collections.abc import Callable
from functools import cache
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response
from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import get_session, verify_session_identity
from api.extensions import OperationContext, RegisteredOperation
from api.shared.operation_headers import IdempotencyKey
from core.executor import run_io
from database.models import Identity, User
from database.web_operations import operation_digest
from logger import logger
from services.errors import ServiceError


class ExtensionStatus(BaseModel):
    id: str
    version: int
    operation_id: str
    status: Literal["processing", "review", "succeeded", "failed"]
    result: dict | None
    message: str


@cache
def _journal():
    """Подключает журнал команд без загрузки бота при регистрации маршрутов."""
    from api.shared.subscription_operations import PaymentOperation

    return PaymentOperation(
        kind="extensions.command",
        code="extension",
        bucket="extension_command",
        result_type=ExtensionStatus,
        receipt=None,
        messages={
            "processing": "Команда выполняется",
            "review": "Результат команды не подтверждён. Проверьте статус или обратитесь в поддержку.",
            "succeeded": "Команда выполнена",
            "failed": "Команда отклонена",
        },
    )


def _unavailable() -> HTTPException:
    return HTTPException(404, detail={"code": "extension_unavailable", "message": "Расширение недоступно"})


def _parse(entry: RegisteredOperation, body: dict) -> BaseModel:
    """Проверяет вход по модели модуля без возврата исходных значений в ошибке."""
    model = entry.operation.input
    schema = entry.description["input"]
    if schema.get("additionalProperties") is False and body.keys() - schema.get("properties", {}).keys():
        raise HTTPException(422, detail="Переданы неизвестные поля расширения")
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        fields = [error["loc"] for error in exc.errors(include_input=False, include_context=False)]
        raise HTTPException(
            422, detail={"code": "invalid_input", "message": "Проверьте поля расширения", "fields": fields}
        ) from None
    except Exception as exc:
        logger.error("[Modules:API] Ошибка проверки {} ({})", entry.operation.id, type(exc).__name__)
        raise HTTPException(500, detail="Не удалось проверить поля расширения") from None


async def _invoke(
    entry: RegisteredOperation, context: OperationContext, data: BaseModel, available: Callable[[str], bool] | None
) -> dict:
    """Проверяет вывод модуля и его доступность перед фиксацией результата."""
    if available is not None and not await run_io(available, entry.owner):
        raise _unavailable()
    operation = entry.operation
    try:
        value = await operation.handler(context, data)
        result = operation.serialize(value)
        if available is None or await run_io(available, entry.owner):
            return result
        if not context.operation_id:
            raise _unavailable()
    except ServiceError as exc:
        code = {"not_found": 404, "limit_exceeded": 409, "forbidden": 403, "insufficient_funds": 402}
        raise HTTPException(code.get(exc.code, 400), detail={"code": exc.code, "message": exc.message}) from None
    except HTTPException as exc:
        if 400 <= exc.status_code < 500:
            raise
    except Exception as exc:
        logger.error("[Modules:API] Ошибка обработчика {} ({})", operation.id, type(exc).__name__)
    if context.operation_id:
        raise HTTPException(
            500,
            detail={
                "code": "extension_review",
                "operation_id": context.operation_id,
                "message": _journal().messages["review"],
            },
        )
    raise HTTPException(500, detail="Не удалось загрузить данные расширения")


def build_extension_router(
    entries: dict[tuple[str, int], RegisteredOperation],
    available: Callable[[str], bool],
    *,
    core: dict[tuple[str, int], RegisteredOperation] | None = None,
) -> APIRouter:
    """Создаёт каталог и обработчики для одного экземпляра приложения."""
    router = APIRouter(prefix="/api/extensions", tags=["Extensions"])
    owners = {entry.owner for entry in entries.values()}
    builtins = core or {}

    @router.get("")
    async def extension_catalog(response: Response, *, resources: bool = False) -> dict:
        """Добавляет ресурсы ядра по явному запросу веба."""
        response.headers["Cache-Control"] = "private, no-store"
        enabled = await run_io(lambda: {owner for owner in owners if available(owner)})
        operations = [entry.description for entry in entries.values() if entry.owner in enabled]
        if resources:
            operations.extend({**entry.description, "source": "core"} for entry in builtins.values())
            return {"operations": operations, "events": 1}
        return {"operations": operations}

    @router.get("/operations/{operation_id}")
    async def extension_status(
        operation_id: str,
        response: Response,
        session: Annotated[AsyncSession, Depends(get_session)],
        identity: Annotated[Identity, Depends(verify_session_identity)],
    ) -> ExtensionStatus:
        """Читает сохранённое состояние команды владельца без запуска модуля."""
        response.headers["Cache-Control"] = "private, no-store"
        target, fields = await _journal().read(session, identity, operation_id)
        name, version = target.rsplit("@", 1)
        fields["result"] = (fields["result"] or {}).get("result")
        if not isinstance(fields["message"], str):
            fields["message"] = _journal().messages[fields["status"]]
        return ExtensionStatus(id=name, version=int(version), **fields)

    @router.post("/{id}/{version}")
    async def extension_call(
        name: Annotated[str, Path(alias="id")],
        version: Annotated[int, Path(ge=1)],
        body: dict,
        request: Request,
        response: Response,
        session: Annotated[AsyncSession, Depends(get_session)],
        identity: Annotated[Identity, Depends(verify_session_identity)],
        idempotency_key: IdempotencyKey = None,
    ) -> dict:
        """Читает ресурс или однократно выполняет команду с проверкой владельца."""
        from api.ratelimit import enforce_rate_limit

        response.headers["Cache-Control"] = "private, no-store"
        builtin = (name, version) in builtins
        entry = builtins.get((name, version)) if builtin else entries.get((name, version))
        if entry is None or (not builtin and not await run_io(available, entry.owner)):
            raise _unavailable()
        resource = entry.operation.kind == "resource"
        if not resource and not idempotency_key:
            raise HTTPException(400, detail="Для команды нужен Idempotency-Key")
        from api.shared.subscription_operations import submission_owner

        data = _parse(entry, body)
        if builtin:
            from database.users import get_billing_user_id_for_identity

            owner = await get_billing_user_id_for_identity(session, identity.id)
            if owner is None:
                raise HTTPException(409, detail={"code": "account_unavailable", "message": "Счёт пока недоступен"})
        else:
            owner = await submission_owner(request, identity, session)
        context = OperationContext(session, owner, identity.id, None if resource else idempotency_key)
        if resource:
            await enforce_rate_limit(request, session, bucket="extension_read", max_per_window=120, window_sec=60)
            if not builtin:
                await session.commit()
            try:
                result = await _invoke(entry, context, data, None if builtin else available)
                account = select(User.id).where(User.id == owner, User.identity_id == context.identity_id)
                if await session.scalar(account) is None:
                    raise HTTPException(403, detail="Владелец счёта изменился")
                return result
            finally:
                await session.rollback()

        async def execute() -> ExtensionStatus:
            account = select(User.id).where(User.id == owner, User.identity_id == context.identity_id)
            if await session.scalar(account.with_for_update(key_share=True)) is None:
                raise HTTPException(403, detail="Владелец счёта изменился")
            result = await _invoke(entry, context, data, available)
            if entry.operation.invalidates:
                from services.resource_events import defer_resource_change

                defer_resource_change(session, *entry.operation.invalidates, user_id=owner)
            return ExtensionStatus(
                id=name,
                version=version,
                operation_id=idempotency_key,
                status="succeeded",
                result=result,
                message=_journal().messages["succeeded"],
            )

        target = f"{name}@{version}"
        digest = operation_digest({"target": target, "input": body})
        status = await _journal().run(
            session, request, context.identity_id, owner, idempotency_key, target, digest, execute
        )
        return status.model_dump(mode="json")

    return router
