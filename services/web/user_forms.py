import json
import re


_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}")
_REF = re.compile(r"[a-zA-Z0-9_-]{1,64}:[a-zA-Z0-9_-]{1,64}")
_OPERATION = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_-]*)+@([1-9][0-9]{0,15})")
_RESERVED = {
    "constructor",
    "prototype",
    "toString",
    "toLocaleString",
    "valueOf",
    "hasOwnProperty",
    "isPrototypeOf",
    "propertyIsEnumerable",
}
_FIELD_TYPES = {
    "text",
    "textarea",
    "number",
    "email",
    "tel",
    "date",
    "checkbox",
    "select",
    "radio",
    "multi",
    "computed",
}


def _name(value: object) -> bool:
    return isinstance(value, str) and value not in _RESERVED and bool(_NAME.fullmatch(value))


def _operation(ref: object) -> bool:
    match = isinstance(ref, str) and _OPERATION.fullmatch(ref)
    return bool(match and int(match.group(1)) < 2**53)


def _number(value: object) -> bool:
    return type(value) in (float, int) and abs(value) <= 2**53 - 1


def _text(value: object, limit: int = 4096) -> bool:
    return isinstance(value, str) and "\x00" not in value and len(value.encode("utf-16-le")) <= 2 * limit


def _caption(value: object) -> bool:
    return _text(value, 256) and bool(value.strip())


def _title(data: dict) -> None:
    if not _caption(data.get("title")) or not _text(data.get("description", "")):
        raise ValueError("Проверьте название и описание формы, шага или группы")


def _reference(ref: object) -> bool:
    return (
        isinstance(ref, str)
        and bool(_REF.fullmatch(ref))
        and all(part not in _RESERVED - {"prototype"} and part != "__proto__" for part in ref.split(":"))
    )


def _path(value: object) -> bool:
    if not _text(value, 512):
        return False
    parts = value.split(".")
    return len(parts) <= 8 and all(map(_name, parts))


def _rows(data: dict, key: str, limit: int) -> list[dict]:
    items = data.get(key)
    if not isinstance(items, list) or not 1 <= len(items) <= limit or not all(isinstance(item, dict) for item in items):
        raise ValueError(f"В форме ожидается список {key} размером от 1 до {limit}")
    return items


def _mapping(data: dict, keys: set[str]) -> None:
    params = data.get("params", {})
    if (
        not isinstance(params, dict)
        or len(params) > 100
        or any(not _name(name) or not isinstance(value, str) or value not in keys for name, value in params.items())
    ):
        raise ValueError("Проверьте соответствие параметров полям формы")


def _condition(data: dict, key: str, keys: set[str]) -> None:
    if key not in data:
        return
    rule = data[key]
    if not isinstance(rule, dict) or not isinstance(rule.get("field"), str) or rule["field"] not in keys:
        raise ValueError("Условие формы должно ссылаться на предыдущее поле")
    op = rule.get("op")
    value = rule.get("value")
    if op in ("filled", "empty"):
        return
    if op in ("gt", "lt") and _number(value):
        return
    if op in ("eq", "neq", "contains") and (_number(value) or _text(value) or type(value) is bool):
        return
    raise ValueError("Проверьте условие и значение сравнения")


def _options(data: dict, name: str) -> None:
    seen: set[str] = set()
    for option in _rows(data, name, 500):
        value = option.get("value")
        if not _caption(value) or value in seen or not _caption(option.get("label")):
            raise ValueError("Для списка нужны уникальные значения вариантов и подписи")
        seen.add(value)


def _initial(kind: str, value: object) -> bool:
    if kind == "checkbox":
        return type(value) is bool
    if kind == "number":
        return _number(value)
    if kind == "multi":
        return (
            isinstance(value, list)
            and len(value) <= 500
            and all(_text(item, 256) for item in value)
            and len(set(value)) == len(value)
        )
    return kind != "computed" and _text(value, 16384)


def _field(field: dict, keys: set[str]) -> None:
    key = field.get("key")
    kind = field.get("type")
    if len(keys) >= 100 or not _name(key) or key in keys or not isinstance(kind, str) or kind not in _FIELD_TYPES:
        raise ValueError("Проверьте тип, количество и уникальность имён полей формы")
    if not _caption(field.get("label")) or not _text(field.get("hint", "")) or not _text(field.get("placeholder", "")):
        raise ValueError("Проверьте подпись и подсказки поля")
    if type(field.get("required", False)) is not bool or "initial" in field and not _initial(kind, field["initial"]):
        raise ValueError("Проверьте обязательность и начальное значение поля")
    low, high = field.get("min", 1 - 2**53), field.get("max", 2**53 - 1)
    if not _number(low) or not _number(high) or low > high:
        raise ValueError("Проверьте диапазон поля")
    low, high = field.get("minLength", 0), field.get("maxLength", 16384)
    if type(low) is not int or type(high) is not int or not 0 <= low <= high <= 16384:
        raise ValueError("Проверьте допустимую длину поля")
    _condition(field, "when", keys)
    _condition(field, "requiredWhen", keys)
    if "source" in field:
        source = field["source"]
        if (
            kind not in ("select", "radio", "multi")
            or not isinstance(source, dict)
            or not _operation(source.get("ref"))
        ):
            raise ValueError("Для списка нужен ресурс с версией")
        if "options" in field or not all(_path(source.get(name)) for name in ("items", "value", "label")):
            raise ValueError("Укажите пути к списку, значениям и подписям вариантов")
        _mapping(source, keys)
        if "searchParam" in source:
            search = source["searchParam"]
            if not _name(search) or search in source.get("params", {}):
                raise ValueError("Проверьте имя параметра поиска")
        if source.get("example", []) != []:
            _options(source, "example")
    elif kind in ("select", "radio", "multi"):
        _options(field, "options")
    elif "options" in field:
        raise ValueError("Варианты доступны только для полей выбора")
    if kind == "computed":
        calc = field.get("calculate")
        args = calc.get("args") if isinstance(calc, dict) else None
        if (
            not isinstance(args, list)
            or not 1 <= len(args) <= 20
            or calc.get("op") not in ("copy", "join", "sum", "product", "difference")
            or (calc["op"] == "copy" and len(args) != 1)
            or not _text(calc.get("separator", ""))
            or any(not _number(arg) and not (isinstance(arg, str) and arg in keys) for arg in args)
        ):
            raise ValueError("Формула допускает числа и ссылки на предыдущие поля")
    keys.add(key)


def validate_user_form_block(data: dict) -> None:
    """Проверяет границы схемы, связи полей и адреса операций до записи страницы."""
    ref = data.get("formRef", "")
    if ref != "" and not _reference(ref):
        raise ValueError("Имя формы набора должно иметь вид набор:форма")
    if "form" not in data:
        return
    form = data["form"]
    if not isinstance(form, dict) or not _name(form.get("id")):
        raise ValueError("Неверное имя пользовательской формы")
    if type(form.get("version")) is not int or not 1 <= form["version"] < 2**53:
        raise ValueError("Укажите положительную целую версию пользовательской формы")
    if len(json.dumps(form, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()) > 128 * 1024:
        raise ValueError("Описание формы превышает 128 КиБ")
    if "validate" in form and not _operation(form["validate"]):
        raise ValueError("Для проверки формы нужен ресурс с версией")
    _title(form)
    if type(form.get("draft", False)) is not bool or not all(
        _text(form.get(k, "")) for k in ("submitLabel", "successMessage")
    ):
        raise ValueError("Проверьте параметр черновика и тексты отправки")
    keys: set[str] = set()
    for step in _rows(form, "steps", 20):
        _title(step)
        for group in _rows(step, "groups", 20):
            _title(group)
            _condition(group, "when", keys)
            for field in _rows(group, "fields", 100):
                _field(field, keys)
    if "submit" in form:
        action = form["submit"]
        if not isinstance(action, dict):
            raise ValueError("Проверьте действие отправки формы")
        kind = action.get("kind")
        target = action.get("ref")
        if not (
            kind == "complete" or (kind == "command" and _operation(target)) or (kind == "event" and _reference(target))
        ):
            raise ValueError("Форма принимает команду с версией, событие или завершение шага Flow")
        _mapping(action, keys)


def validate_form_blocks(content: object) -> None:
    """Проверяет также формы внутри групп и модальных окон."""
    stack = [content]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            if item.get("type") == "userForm" and isinstance(item.get("data"), dict):
                validate_user_form_block(item["data"])
            stack.extend(item.values())
