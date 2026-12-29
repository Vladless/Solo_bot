import re

from graphlib import CycleError, TopologicalSorter

from .navigation import is_screen_identifier
from .user_forms import _operation


class PickerError(ValueError):
    """Некорректное объявление поля выбора в манифесте."""


def _name(value: object) -> bool:
    return is_screen_identifier(value) and value != "prototype"


def valid_choice_path(value: object) -> bool:
    """Проверяет путь к свойству строки списка."""
    if not isinstance(value, str):
        return False
    parts = value.split(".", 8)
    return len(parts) <= 8 and all(map(_name, parts))


def _text(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 2000 and re.search(r"[\x00\ud800-\udfff]", value) is None


def _caption(value: object) -> bool:
    return _text(value) and bool(value.replace("\ufeff", "").strip())


def _label(value: object) -> bool:
    return _caption(value) or (
        isinstance(value, dict) and value.keys() == {"ru", "en"} and all(map(_caption, value.values()))
    )


def _scalar(value: object) -> bool:
    return _text(value) or isinstance(value, bool) or type(value) in (int, float) and abs(value) <= 2**53 - 1


def _options(options: object) -> None:
    if not isinstance(options, list) or not 1 <= len(options) <= 1000:
        raise PickerError("Для поля выбора укажите от 1 до 1000 вариантов")
    seen = set()
    for row in options:
        if not isinstance(row, dict) or row.keys() - {"value", "label", "hint"}:
            raise PickerError("Проверьте поля варианта выбора")
        value = row.get("value")
        if not _caption(value) or value in seen:
            raise PickerError("У вариантов выбора должны быть непустые уникальные значения")
        seen.add(value)
        if not _label(row.get("label")) or "hint" in row and not _label(row["hint"]):
            raise PickerError("Проверьте подпись и подсказку варианта выбора")


def _resource(source: dict, key: str) -> None:
    if not _operation(source["resource"]) or type(source.get("live", False)) is not bool:
        raise PickerError("Проверьте ссылку на ресурс с версией и параметр live")
    seen = set()
    for group in ("params", "filters", "bind"):
        params = source.get(group, {})
        if not isinstance(params, dict) or len(params) > 32:
            raise PickerError(f"В {group} допускается до 32 параметров")
        for name, value in params.items():
            if not _name(name) or name in seen:
                raise PickerError("Укажите разные имена параметров ресурса в params, filters и bind")
            seen.add(name)
            if group == "bind":
                if not _name(value) or value == key:
                    raise PickerError("В bind укажите имя другого поля")
            elif not _scalar(value):
                raise PickerError("Для параметров ресурса подходят строки, числа и логические значения")


def _source(source: object, key: str) -> None:
    if not isinstance(source, dict):
        raise PickerError("Укажите источник вариантов выбора")
    size = source.get("pageSize", 20)
    if type(size) is not int or not 1 <= size <= 100:
        raise PickerError("Для pageSize укажите целое число от 1 до 100")
    if "options" in source:
        if source.keys() - {"options", "pageSize"}:
            raise PickerError("Для статического списка допустимы только options и pageSize")
        _options(source["options"])
        return
    allowed = {"value", "label", "hint", "pageSize"}
    if "items" in source:
        allowed.add("items")
        if not valid_choice_path(source["items"]) or "value" not in source:
            raise PickerError("Для локального списка нужны пути items, value и label")
    elif "resource" in source:
        allowed.update(("resource", "params", "filters", "bind", "live"))
        _resource(source, key)
    else:
        raise PickerError("Укажите один источник вариантов выбора — options, items или resource")
    if source.keys() - allowed or ("value" in source) != ("label" in source):
        raise PickerError("Проверьте свойства источника выбора. Поля value и label задаются вместе")
    if any(not valid_choice_path(source[name]) for name in ("value", "label", "hint") if name in source):
        raise PickerError("Проверьте пути value, label и hint в источнике выбора")


def _check_dependencies(graph: TopologicalSorter) -> None:
    try:
        graph.prepare()
    except CycleError as exc:
        raise PickerError("Устраните циклические зависимости bind между полями выбора") from exc


def validate_setting_pickers(fields: dict) -> None:
    """Проверяет источники настроек и исключает циклические зависимости."""
    graph = TopologicalSorter()
    for key, field in fields.items():
        if not isinstance(field, dict) or "picker" not in field:
            continue
        if not _name(key):
            raise PickerError("Проверьте имя настройки с полем выбора")
        if field.get("type") not in ("string", "strings") or "options" in field or "widget" in field:
            raise PickerError("Поле с picker должно иметь тип string или strings без options и widget")
        source = field["picker"]
        _source(source, key)
        if "items" in source:
            raise PickerError("Для настройки набора укажите варианты options или ресурс resource")
        dependencies = source.get("bind", {}).values()
        for name in dependencies:
            target = fields.get(name)
            if not isinstance(target, dict) or target.get("type") not in ("string", "number", "boolean"):
                raise PickerError("В bind укажите настройку типа string, number или boolean")
        graph.add(key, *dependencies)
    _check_dependencies(graph)


def _picker(field: dict) -> None:
    key = field.get("key")
    if not _name(key) or not _label(field.get("label")):
        raise PickerError("Проверьте имя и подпись поля выбора")
    _source(field.get("source"), key)
    if type(field.get("multiple", False)) is not bool:
        raise PickerError("Для multiple укажите логическое значение")
    if "default" not in field:
        return
    value = field["default"]
    if field.get("multiple"):
        if (
            not isinstance(value, list)
            or len(value) > 100
            or not all(map(_caption, value))
            or len(set(value)) != len(value)
        ):
            raise PickerError("Для множественного выбора допустимы до 100 уникальных непустых строк")
    elif value != "" and not _caption(value):
        raise PickerError("Для одиночного выбора укажите строку")


def editor_choices_enabled(manifest: dict) -> bool:
    """Проверяет явное подключение редактора списков."""
    requires = manifest.get("requires")
    web = requires.get("web") if isinstance(requires, dict) else None
    if not isinstance(web, dict) or "editor.choices" not in web:
        return False
    version = web["editor.choices"]
    if type(version) is not int or version != 1:
        raise PickerError("Неподдерживаемая версия editor.choices")
    return True


def _check_row(pickers: list[dict]) -> None:
    """Проверяет зависимости внутри одной формы или строки списка."""
    graph = TopologicalSorter()
    multiple = {field["key"] for field in pickers if field.get("multiple")}
    for field in pickers:
        dependencies = field["source"].get("bind", {}).values()
        if multiple.intersection(dependencies):
            raise PickerError("В bind нельзя ссылаться на поле множественного выбора")
        graph.add(field["key"], *dependencies)
    _check_dependencies(graph)


def validate_screen_pickers(manifest: dict) -> None:
    """Проверяет поля выбора экранов, включая элементы вложенных списков."""
    screens = manifest.get("screens")
    if not editor_choices_enabled(manifest) or not isinstance(screens, list):
        return
    for screen in screens:
        if not isinstance(screen, dict) or not isinstance(screen.get("form"), list):
            continue
        root = []
        for section in screen["form"]:
            if isinstance(section, dict) and isinstance(section.get("fields"), list):
                root.extend(section["fields"])
        pending = [(root, 0)]
        while pending:
            fields, depth = pending.pop()
            pickers = []
            for field in fields:
                if not isinstance(field, dict):
                    continue
                if field.get("kind") == "picker":
                    if depth > 2:
                        raise PickerError("Поле выбора допускает не более двух вложенных списков")
                    _picker(field)
                    pickers.append(field)
                elif field.get("kind") == "list" and isinstance(field.get("item"), list):
                    pending.append((field["item"], depth + 1))
            if pickers:
                _check_row(pickers)
