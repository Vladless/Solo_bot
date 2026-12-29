import inspect
import json
import re

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field, StrictBool, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from api.shared.operation_catalog import AccountOperation
from database.access.resolution import UserId
from services.web.editor_choices import valid_choice_path


_OPERATION = r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_-]*)+"
_REFERENCE = re.compile(rf"{_OPERATION}(?:@([1-9][0-9]*))?")
_MAX_VERSION = 2**53 - 1


class FormValidationResult(BaseModel):
    """Передаёт проверку формы и сообщения для видимых полей."""

    valid: StrictBool
    errors: dict[str, str] = Field(default_factory=dict, max_length=100)
    message: str = Field(default="", max_length=512)

    @model_validator(mode="after")
    def check_errors(self) -> "FormValidationResult":
        """Исключает противоречивый результат проверки."""
        if self.valid and self.errors:
            raise ValueError("Успешная проверка не содержит ошибок полей")
        for key, message in self.errors.items():
            if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}", key) or not message.strip() or len(message) > 512:
                raise ValueError("Проверьте имя поля и текст ошибки")
        return self


@dataclass(frozen=True, slots=True)
class OperationContext:
    """Передаёт модулю подтверждённого владельца и транзакцию запроса."""

    session: AsyncSession
    user_id: UserId
    identity_id: str
    operation_id: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class ResourceChoice:
    """Задаёт пути к значению, подписи и подсказке в строке списка."""

    value: str
    label: str
    hint: str | None = None

    def describe(self, row: dict, definitions: dict) -> dict[str, str]:
        """Сверяет пути с именами, которые сериализует модель результата."""
        result = {"value": self.value, "label": self.label}
        if self.hint is not None:
            result["hint"] = self.hint
        for path in result.values():
            if not valid_choice_path(path) or not _has_choice_path(row, path.split("."), definitions):
                raise ValueError("Проверьте пути к полям варианта выбора в результате ресурса")
        return result


def _has_choice_path(schema: dict, parts: list[str], definitions: dict) -> bool:
    """Проверяет известные поля модели, оставляя открытыми динамические словари."""
    if not parts:
        return True
    ref = schema.get("$ref")
    if ref and ref.startswith("#/$defs/"):
        schema = definitions.get(ref.removeprefix("#/$defs/"), {})
    options = schema.get("anyOf") or schema.get("oneOf")
    if options:
        return any(_has_choice_path(option, parts, definitions) for option in options)
    if schema.get("type") not in (None, "object"):
        return False
    properties = schema.get("properties")
    if properties is None:
        return True
    if parts[0] not in properties:
        return bool(schema.get("additionalProperties", False))
    return _has_choice_path(properties[parts[0]], parts[1:], definitions)


@dataclass(frozen=True, slots=True, kw_only=True)
class ResourceCollection:
    """Связывает фильтры и страницу списка с полями публичных моделей."""

    items: str = "items"
    total: str = "total"
    search: str | None = None
    filters: tuple[str, ...] = ()
    limit: str | None = None
    offset: str | None = None
    choice: ResourceChoice | None = None

    def describe(self, request: dict, response: dict) -> dict:
        """Проверяет имена и типы полей списка до публикации каталога."""
        properties = request.get("properties", {})
        output = response.get("properties", {})
        if not isinstance(self.filters, tuple | list) or (self.offset is None) != (self.limit is None):
            raise ValueError("Неверные фильтры или параметры страницы")
        controls = [key for key in (self.search, self.limit, self.offset) if key is not None]
        fields = [*controls, *self.filters]
        if len(set(fields)) != len(fields) or any(not key or key not in properties for key in fields):
            raise ValueError("Неизвестный или повторный параметр списка")
        if output.get(self.items, {}).get("type") != "array" or output.get(self.total, {}).get("type") != "integer":
            raise ValueError("В результате списка требуется массив и общее количество")
        for key in controls:
            expected = "string" if key == self.search else "integer"
            field = properties[key]
            if not any(item.get("type") == expected for item in field.get("anyOf", [field])):
                raise ValueError("Неверный тип параметра списка")
        result = {"items": self.items, "total": self.total, "filters": list(self.filters)}
        if self.search is not None:
            result["search"] = self.search
        if self.limit is not None:
            result.update(limit=self.limit, offset=self.offset)
        if self.choice is not None:
            if not isinstance(self.choice, ResourceChoice):
                raise TypeError("Ожидается ResourceChoice")
            result["choice"] = self.choice.describe(output[self.items].get("items", {}), response.get("$defs", {}))
        return result


@dataclass(frozen=True, slots=True, kw_only=True)
class ExtensionOperation:
    """Описывает ресурс или команду из get_web_operations модуля."""

    id: str
    version: int
    kind: Literal["resource", "command"]
    input: type[BaseModel]
    output: type[BaseModel]
    handler: Callable[[OperationContext, Any], Awaitable[BaseModel | dict]]
    invalidates: tuple[str, ...] = ()
    example: BaseModel | dict | None = None
    depends_on: tuple[str, ...] = ()
    collection: ResourceCollection | None = None

    def serialize(self, value: BaseModel | dict) -> dict:
        """Проверяет ответ и оставляет только поля объявленной модели."""
        if isinstance(value, BaseModel) and type(value) is not self.output:
            value = value.model_dump(by_alias=True, round_trip=True)
        data = self.output.model_validate(value).model_dump(mode="json", by_alias=True, warnings="error")
        if not isinstance(data, dict):
            raise ValueError("Ожидается объект результата")
        json.dumps(data, allow_nan=False)
        return data


@dataclass(frozen=True, slots=True)
class RegisteredOperation:
    owner: str
    operation: ExtensionOperation
    description: dict


def module_operations(
    owner: str, definitions: Iterable[ExtensionOperation]
) -> dict[tuple[str, int], RegisteredOperation]:
    """Проверяет весь набор объявлений модуля до подключения к приложению."""
    result = {}
    kinds = {}
    for operation in definitions:
        if not isinstance(operation, ExtensionOperation):
            raise TypeError("Ожидается ExtensionOperation")
        name, version = operation.id, operation.version
        if not re.fullmatch(_OPERATION, name) or not name.startswith(owner + ".") or name in AccountOperation:
            raise ValueError("Идентификатор операции не принадлежит модулю")
        if type(version) is not int or not 1 <= version <= _MAX_VERSION or (name, version) in result:
            raise ValueError("Неизвестная или повторная версия операции")
        kind = operation.kind
        if kind not in ("resource", "command") or kinds.setdefault(name, kind) != kind:
            raise ValueError("Неизвестный или противоречивый тип операции")
        if not inspect.iscoroutinefunction(operation.handler):
            raise TypeError("Ожидается асинхронный обработчик")
        inspect.signature(operation.handler).bind(None, None)
        if not issubclass(operation.input, BaseModel) or not issubclass(operation.output, BaseModel):
            raise TypeError("Требуются модели Pydantic")
        if issubclass(operation.output, FormValidationResult) and kind != "resource":
            raise ValueError("Проверку формы нужно объявить ресурсом")
        request_schema = operation.input.model_json_schema(mode="validation")
        response_schema = operation.output.model_json_schema(mode="serialization")
        if request_schema.get("type") != "object" or response_schema.get("type") != "object":
            raise ValueError("Вход и результат должны быть объектами")
        if "properties" in request_schema:
            request_schema.setdefault("additionalProperties", False)
        if (kind == "resource" and operation.invalidates) or (kind == "command" and operation.example is not None):
            raise ValueError("Пример разрешён для ресурса, обновление кеша для команды")
        if not isinstance(operation.invalidates, tuple | list) or not isinstance(operation.depends_on, tuple | list):
            raise TypeError("Ожидается список ссылок на ресурсы")
        if kind != "resource" and (operation.depends_on or operation.collection is not None):
            raise ValueError("Зависимости и параметры выборки разрешены только для ресурса")
        for item in (*operation.invalidates, *operation.depends_on):
            reference = _REFERENCE.fullmatch(item)
            if not reference or (reference[1] and int(reference[1]) > _MAX_VERSION):
                raise ValueError("Некорректная ссылка на ресурс")
        description = {
            "id": name,
            "version": version,
            "kind": kind,
            "input": request_schema,
            "output": response_schema,
            "invalidates": list(dict.fromkeys(operation.invalidates)),
        }
        if operation.example is not None:
            description["example"] = operation.serialize(operation.example)
        if operation.depends_on:
            description["depends_on"] = list(dict.fromkeys(operation.depends_on))
        if operation.collection is not None:
            if not isinstance(operation.collection, ResourceCollection):
                raise TypeError("Ожидается ResourceCollection")
            description["collection"] = operation.collection.describe(request_schema, response_schema)
        json.dumps(description, allow_nan=False)
        result[name, version] = RegisteredOperation(owner, operation, description)
    return result
