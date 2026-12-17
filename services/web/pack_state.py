import hashlib
import json
import re


_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}")
_RESERVED = frozenset({
    "prototype",
    "constructor",
    "toString",
    "toLocaleString",
    "valueOf",
    "hasOwnProperty",
    "isPrototypeOf",
    "propertyIsEnumerable",
})
_MAX_TEXT = 16_384
_MAX_ITEMS = 1_000
_MAX_NUMBER = 2**53 - 1
_FIELDS = {
    "string": {"maxLength"},
    "integer": {"minimum", "maximum"},
    "number": {"minimum", "maximum"},
    "boolean": set(),
    "object": {"properties", "required"},
    "array": {"items", "maxItems"},
}


def _encoded(value: object) -> bytes:
    """Сериализует данные модели для ограничения размера и сравнения версий."""
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    except (TypeError, RecursionError, UnicodeError) as exc:
        raise ValueError("Недопустимый JSON модели набора") from exc


def _name(value: object) -> bool:
    return isinstance(value, str) and value not in _RESERVED and _NAME.fullmatch(value) is not None


def _number(value: object) -> bool:
    return type(value) in (int, float) and abs(value) <= _MAX_NUMBER


def _integer(value: object) -> bool:
    return _number(value) and int(value) == value


def _validate_schema(schema: object, depth: int = 1) -> None:
    """Проверяет ограниченное подмножество JSON Schema модели."""
    if not isinstance(schema, dict) or depth > 6:
        raise ValueError("У модели данных набора допускается до 6 уровней")
    kind = schema.get("type")
    if not isinstance(kind, str) or kind not in _FIELDS or schema.keys() - {"type"} - _FIELDS[kind]:
        raise ValueError("Неизвестный тип или параметр модели данных набора")
    if kind == "object":
        props = schema.get("properties")
        if not isinstance(props, dict) or len(props) > 64 or not all(_name(key) for key in props):
            raise ValueError("Проверьте имена и количество полей объекта модели набора")
        required = schema.get("required", [])
        if (
            not isinstance(required, list)
            or not all(isinstance(key, str) and key in props for key in required)
            or len(required) != len(set(required))
        ):
            raise ValueError("Некорректный список обязательных полей модели набора")
        for field in props.values():
            _validate_schema(field, depth + 1)
    if kind in {"integer", "number"}:
        low = schema.get("minimum", -_MAX_NUMBER)
        high = schema.get("maximum", _MAX_NUMBER)
        if not _number(low) or not _number(high) or low > high:
            raise ValueError("Некорректные границы числа в модели набора")
    if kind in {"array", "string"}:
        key, limit = ("maxItems", _MAX_ITEMS) if kind == "array" else ("maxLength", _MAX_TEXT)
        size = schema.get(key, limit)
        if not _integer(size) or not 0 <= size <= limit:
            raise ValueError("Некорректное ограничение размера поля в модели набора")
        if kind == "array":
            _validate_schema(schema.get("items"), depth + 1)


def _matches(schema: dict, value: object) -> bool:
    match schema["type"]:
        case "string":
            return isinstance(value, str) and "\x00" not in value and len(value) <= schema.get("maxLength", _MAX_TEXT)
        case "integer" | "number":
            valid = _integer(value) if schema["type"] == "integer" else _number(value)
            return valid and schema.get("minimum", -_MAX_NUMBER) <= value <= schema.get("maximum", _MAX_NUMBER)
        case "boolean":
            return isinstance(value, bool)
        case "array":
            return (
                isinstance(value, list)
                and len(value) <= schema.get("maxItems", _MAX_ITEMS)
                and all(_matches(schema["items"], item) for item in value)
            )
        case "object":
            props = schema["properties"]
            return (
                isinstance(value, dict)
                and value.keys() <= props.keys()
                and all(key in value for key in schema.get("required", ()))
                and all(_matches(props[key], item) for key, item in value.items())
            )
    return False


def validate_state_value(definition: dict, value: object) -> None:
    """Проверяет значение по схеме и общему лимиту документа."""
    if not _matches(definition["schema"], value) or len(_encoded(value)) > 64 * 1024:
        raise ValueError("Данные не соответствуют модели набора или превышают 64 КиБ")


def validate_state_literal(value: object) -> None:
    """Проверяет границы JSON до загрузки схемы из JS набора."""

    def valid(item: object, depth: int) -> bool:
        if depth > 6:
            return False
        if isinstance(item, dict):
            return len(item) <= 64 and all(_name(key) and valid(child, depth + 1) for key, child in item.items())
        if isinstance(item, list):
            return len(item) <= _MAX_ITEMS and all(valid(child, depth + 1) for child in item)
        if isinstance(item, str):
            return "\x00" not in item and len(item) <= _MAX_TEXT
        return isinstance(item, bool) or _number(item)

    if not valid(value, 1) or len(_encoded(value)) > 64 * 1024:
        raise ValueError("Недопустимая структура параметра Flow или превышен лимит 64 КиБ")


def _models(manifest: dict) -> dict:
    """Распознаёт модели только при явном подключении возможности набора."""
    requires = manifest.get("requires")
    web = requires.get("web") if isinstance(requires, dict) else None
    if not isinstance(web, dict) or "state.models" not in web:
        return {}
    if not _integer(web["state.models"]) or web["state.models"] != 1:
        raise ValueError("Неподдерживаемая версия state.models")
    if not isinstance(manifest.get("entry"), str) or not manifest["entry"].strip():
        raise ValueError("Для моделей данных нужен исполняемый набор")
    models = manifest.get("stateModels")
    if not isinstance(models, dict) or not 1 <= len(models) <= 32 or len(_encoded(models)) > 256 * 1024:
        raise ValueError("Набору доступно до 32 моделей общим размером до 256 КиБ")
    for name, model in models.items():
        if (
            not _name(name)
            or not isinstance(model, dict)
            or model.keys() != {"version", "storage", "schema", "default"}
            or model["storage"] not in ("session", "local", "server")
            or not _integer(model["version"])
            or not 1 <= model["version"] <= 2**31 - 1
        ):
            raise ValueError("Проверьте имя, хранилище, версию и поля модели набора")
        _validate_schema(model["schema"])
        validate_state_value(model, model["default"])
    return models


def validate_state_update(current: dict | None, incoming: dict, *, restoring: bool) -> None:
    """Защищает опубликованную схему модели от переопределения под тем же номером."""
    new = _models(incoming)
    if not current or restoring or not new:
        return
    old = _models(current)
    for name in new.keys() & old.keys():
        if new[name]["version"] <= old[name]["version"] and _encoded(new[name]) != _encoded(old[name]):
            raise ValueError("При изменении модели данных увеличьте её версию или используйте откат")


def state_model_hash(definition: dict) -> str:
    """Разделяет версии и разные схемы после переустановки набора."""
    return hashlib.sha256(_encoded(definition)).hexdigest()


def load_state_model(pack_id: str, model: str) -> dict | None:
    """Возвращает только серверную модель установленной версии."""
    from . import packs

    if not packs.is_safe_pack_id(pack_id) or pack_id != pack_id.strip() or not _name(model):
        return None
    directory = packs.packs_dir()
    with packs._pack_lock(directory, shared=True):
        root = directory / pack_id
        manifest = packs.read_manifest(root / packs.MANIFEST_NAME)
        if not manifest or manifest.get("id") != pack_id:
            return None
        definition = _models(manifest).get(model)
        if not definition or definition["storage"] != "server":
            return None
        entry = root / manifest["entry"].strip().lstrip("/")
        if not entry.is_file() or not entry.resolve().is_relative_to(root.resolve()):
            return None
        return definition
