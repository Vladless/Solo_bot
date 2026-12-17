import json
import math

from .editor_choices import editor_choices_enabled, validate_setting_pickers
from .navigation import is_screen_identifier
from .pack_editor import EditorExtensionError, check_control_ref, editor_control_refs


_SCOPES = ("pack", "variant", "block", "user")
_MAX_FIELDS = 64
_MAX_TEXT = 2000
_MAX_ITEMS = 100
_MAX_VALUES_BYTES = 128 * 1024
_MAX_SCHEMA_BYTES = 256 * 1024


def _check_size(value: dict, limit: int) -> int:
    """Считает размер JSON без экранирования кириллицы."""
    size = 0
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    try:
        for chunk in encoder.iterencode(value):
            size += len(chunk.encode("utf-8"))
            if size > limit:
                raise ValueError(f"Настройки набора превышают {limit // 1024} КиБ")
    except (TypeError, RecursionError, UnicodeError) as exc:
        raise ValueError("Некорректный JSON настроек набора") from exc
    return size


def _name(value: object) -> bool:
    return is_screen_identifier(value) and value != "prototype"


def _text(value: object) -> bool:
    return isinstance(value, str) and len(value) <= _MAX_TEXT and "\x00" not in value


def _number(value: object) -> bool:
    return type(value) in (int, float) and abs(value) <= 2**53 - 1


def _scalar(value: object) -> bool:
    return _text(value) or _number(value) or isinstance(value, bool)


def _names(values: object, limit: int = _MAX_FIELDS) -> bool:
    return (
        isinstance(values, list)
        and len(values) <= limit
        and all(_name(key) for key in values)
        and len(set(values)) == len(values)
    )


def _matches(field: dict, value: object) -> bool:
    match field["type"]:
        case "string":
            return (
                _text(value)
                and len(value) <= field.get("maxLength", _MAX_TEXT)
                and ("options" not in field or any(option["value"] == value for option in field["options"]))
            )
        case "number":
            return _number(value) and field.get("min", -math.inf) <= value <= field.get("max", math.inf)
        case "boolean":
            return isinstance(value, bool)
        case "strings" | "numbers":
            check = _text if field["type"] == "strings" else _number
            return isinstance(value, list) and len(value) <= _MAX_ITEMS and all(check(item) for item in value)
    return False


def validate_overrides(schema: dict, scope: str, values: dict) -> dict:
    """Проверяет только явно заданные значения одного уровня."""
    if scope not in _SCOPES or not isinstance(values, dict) or len(values) > _MAX_FIELDS:
        raise ValueError("Некорректная область или количество настроек набора")
    for key, value in values.items():
        field = schema["fields"].get(key)
        if not field or scope not in field["scopes"]:
            raise ValueError("Настройка недоступна на выбранном уровне")
        if not _matches(field, value):
            raise ValueError(f"Недопустимое значение настройки «{key}»")
    _check_size(values, _MAX_VALUES_BYTES)
    return values


def _message_keys(messages: dict) -> set[str]:
    if not isinstance(messages, dict) or messages.keys() - {"ru", "en"}:
        raise ValueError("Некорректный словарь переводов настроек")
    keys = set()
    for entries in messages.values():
        if not isinstance(entries, dict) or len(entries) > 256:
            raise ValueError("Некорректный словарь переводов настроек")
        for key, text in entries.items():
            if (
                not isinstance(key, str)
                or len(key) > 96
                or not all(_name(part) for part in key.split("."))
                or not _text(text)
            ):
                raise ValueError("Некорректный перевод настройки")
            keys.add(key)
    return keys


def _check_label(value: object, translations: set[str]) -> None:
    if isinstance(value, dict):
        if "ru" in value and not value.keys() - {"ru", "en"} and all(_text(label) for label in value.values()):
            return
    elif _text(value) and (not value.startswith("@") or value[1:] in translations):
        return
    raise ValueError("Некорректная подпись настройки или отсутствует перевод")


def _check_visibility(item: dict, fields: dict, translations: set[str]) -> None:
    for key in ("label", "hint"):
        if key in item:
            _check_label(item[key], translations)
    for key in ("visibleWhen", "enabledWhen"):
        if key not in item:
            continue
        rule = item[key]
        if not isinstance(rule, dict) or len(rule) != 2 or not _name(rule.get("key")) or rule["key"] not in fields:
            raise ValueError("Условие должно ссылаться на поле схемы настроек")
        if "truthy" in rule and isinstance(rule["truthy"], bool):
            continue
        if "equals" in rule and _scalar(rule["equals"]):
            continue
        values = rule.get("oneOf")
        if not isinstance(values, list) or not 1 <= len(values) <= _MAX_ITEMS or not all(_scalar(v) for v in values):
            raise ValueError("Условию настройки нужна одна проверка")


def _check_field(
    field: dict,
    fields: dict,
    translations: set[str],
    owner: str | None,
    *,
    editor_choices: bool,
    editor_controls: frozenset[str] | None,
) -> None:
    if not isinstance(field, dict) or "default" not in field:
        raise ValueError("У настройки должно быть значение по умолчанию")
    scopes = field.get("scopes")
    if not scopes or not _names(scopes, len(_SCOPES)) or not set(scopes).issubset(_SCOPES):
        raise ValueError("Некорректная область настройки")
    allowed = {"type", "default", "scopes", "label", "hint", "visibleWhen", "enabledWhen", "widget"}
    if editor_choices:
        allowed.add("picker")
    if editor_controls is not None and "editorControl" in field:
        if "widget" in field or "picker" in field:
            raise EditorExtensionError("Настройка с editorControl не может одновременно использовать widget или picker")
        check_control_ref(field["editorControl"], editor_controls)
        allowed.add("editorControl")
    _check_visibility(field, fields, translations)
    if "widget" in field:
        widget = field["widget"]
        parts = widget.split(":") if isinstance(widget, str) else []
        if len(parts) != 2 or not all(_name(part) for part in parts) or owner is not None and parts[0] != owner:
            raise ValueError("Виджет настройки должен принадлежать набору")
    if field.get("type") == "string":
        allowed.update(("maxLength", "options"))
        limit = field.get("maxLength", _MAX_TEXT)
        if type(limit) is not int or not 0 <= limit <= _MAX_TEXT:
            raise ValueError("Некорректное ограничение длины настройки")
        if "options" in field:
            options = field["options"]
            if not isinstance(options, list) or not 1 <= len(options) <= _MAX_ITEMS:
                raise ValueError("Некорректный список вариантов настройки")
            seen = set()
            for item in options:
                if not isinstance(item, dict) or item.keys() != {"value", "label"} or not _text(item["value"]):
                    raise ValueError("Некорректный вариант настройки")
                if len(item["value"]) > limit or item["value"] in seen:
                    raise ValueError("Повтор или превышение длины варианта настройки")
                seen.add(item["value"])
                _check_label(item["label"], translations)
    elif field.get("type") == "number":
        allowed.update(("min", "max", "step"))
        if any(not _number(field[k]) for k in ("min", "max", "step") if k in field) or field.get("step", 1) <= 0:
            raise ValueError("Некорректные границы или шаг числовой настройки")
    if field.keys() - allowed or "type" not in field or not _matches(field, field["default"]):
        raise ValueError("Некорректное описание настройки или значение по умолчанию")


def _check_sections(sections: list, fields: dict, translations: set[str]) -> None:
    if not isinstance(sections, list) or len(sections) > 32:
        raise ValueError("Некорректный список разделов настроек")
    ids = set()
    for section in sections:
        if (
            not isinstance(section, dict)
            or section.keys() - {"id", "label", "hint", "group", "fields", "visibleWhen"}
            or not _name(section.get("id"))
            or section["id"] in ids
            or "label" not in section
            or section.get("group", "main") not in ("main", "more")
            or not section.get("fields")
            or not _names(section["fields"])
            or set(section["fields"]) - fields.keys()
        ):
            raise ValueError("Некорректный раздел настроек набора")
        ids.add(section["id"])
        _check_visibility(section, fields, translations)


def _project_field(key: str, values: list, steps: list) -> tuple[str | None, list]:
    """Прослеживает имя и известные значения до последней версии."""
    for step in steps:
        key = step.get("rename", {}).get(key, key)
        if key in step.get("remove", []):
            return None, []
        mapping = step.get("map", {}).get(key)
        if mapping:
            values = [mapping.get(value, value) if isinstance(value, str) else value for value in values]
    return key, values


def _check_migrations(migrations: list, version: int, fields: dict) -> None:
    if not isinstance(migrations, list) or len(migrations) > 256:
        raise ValueError("Некорректный список миграций настроек")
    seen = set()
    for migration in migrations:
        if not isinstance(migration, dict) or migration.keys() - {"from", "rename", "remove", "map"}:
            raise ValueError("Некорректное описание миграции настроек")
        start = migration.get("from")
        if type(start) is not int or not 1 <= start < version or start in seen:
            raise ValueError("Некорректная или повторная версия миграции настроек")
        seen.add(start)
        rename = migration.get("rename", {})
        if not isinstance(rename, dict) or not _names(list(rename)) or not _names(list(rename.values())):
            raise ValueError("Некорректное переименование настройки")
        if not _names(migration.get("remove", [])):
            raise ValueError("Некорректное удаление настройки")
        changes = migration.get("map", {})
        if not isinstance(changes, dict) or not _names(list(changes)):
            raise ValueError("Некорректное преобразование настройки")
        for mapping in changes.values():
            if (
                not isinstance(mapping, dict)
                or not 1 <= len(mapping) <= _MAX_ITEMS
                or any(
                    not _text(key) or key in ("__proto__", "prototype", "constructor") or not _scalar(value)
                    for key, value in mapping.items()
                )
            ):
                raise ValueError("Некорректная таблица значений настройки")
    steps = sorted(migrations, key=lambda step: step["from"])
    for index, step in enumerate(steps):
        mapped = step.get("map", {})
        for key in set(step.get("rename", {}).values()) | mapped.keys():
            if key in step.get("remove", []):
                continue
            name, outputs = _project_field(key, list(mapped.get(key, {}).values()), steps[index + 1 :])
            if name is not None and (name not in fields or any(not _matches(fields[name], value) for value in outputs)):
                raise ValueError("Результат миграции не соответствует схеме настроек")


def validate_settings_schema(
    schema: object,
    *,
    pack_id: str | None = None,
    editor_choices: bool = False,
    editor_controls: frozenset[str] | None = None,
) -> dict:
    """Проверяет схему манифеста без преобразования исходных полей."""
    if not isinstance(schema, dict) or schema.keys() - {"version", "fields", "sections", "messages", "migrations"}:
        raise ValueError("Некорректная схема настроек набора")
    _check_size(schema, _MAX_SCHEMA_BYTES)
    version = schema.get("version")
    if type(version) is not int or not 1 <= version <= 2**31 - 1:
        raise ValueError("Некорректная версия схемы настроек набора")
    fields = schema.get("fields")
    if editor_choices and isinstance(fields, dict) and len(fields) <= _MAX_FIELDS:
        validate_setting_pickers(fields)
    if not isinstance(fields, dict) or not fields or not _names(list(fields)):
        raise ValueError("Некорректные имена или количество настроек набора")
    translations = _message_keys(schema.get("messages", {}))
    for key, field in fields.items():
        _check_field(
            field, fields, translations, pack_id, editor_choices=editor_choices, editor_controls=editor_controls
        )
        if any(field.get(rule, {}).get("key") == key for rule in ("visibleWhen", "enabledWhen")):
            raise ValueError(f"Настройка «{key}» не может зависеть от самой себя")
    _check_sections(schema.get("sections", []), fields, translations)
    _check_migrations(schema.get("migrations", []), version, fields)
    return schema


def _legacy_values(fields: dict, values: dict) -> dict:
    """Импортирует подходящие значения прежней темы, оставляя исходную тему нетронутой."""
    imported = {}
    size = 2
    for key, value in values.items():
        if not _matches(fields[key], value):
            continue
        try:
            extra = _check_size({key: value}, _MAX_VALUES_BYTES) - 2 + bool(imported)
        except ValueError:
            continue
        if size + extra <= _MAX_VALUES_BYTES:
            imported[key] = value
            size += extra
    return imported


def migrate_overrides(schema: dict, scope: str, values: dict, from_version: int, *, legacy: bool = False) -> dict:
    """Переносит значения одного уровня, сохраняя исходные данные для отката."""
    if type(from_version) is not int or not 1 <= from_version <= schema["version"] or not isinstance(values, dict):
        raise ValueError("Некорректная исходная версия настроек")
    result = dict(values)
    for step in sorted(schema.get("migrations", []), key=lambda item: item["from"]):
        if step["from"] < from_version:
            continue
        moved = {new: result.pop(old) for old, new in step.get("rename", {}).items() if old in result}
        for key, value in moved.items():
            result.setdefault(key, value)
        for key in step.get("remove", []):
            result.pop(key, None)
        for key, mapping in step.get("map", {}).items():
            value = result.get(key)
            if isinstance(value, str) and value in mapping:
                result[key] = mapping[value]
    fields = schema["fields"]
    kept = {key: value for key, value in result.items() if key in fields and scope in fields[key]["scopes"]}
    if legacy:
        if scope != "pack" or from_version != 1:
            raise ValueError("Импорт из прежней темы доступен только на уровне набора")
        return _legacy_values(fields, kept)
    return validate_overrides(schema, scope, kept)


def _manifest_schema(manifest: dict) -> dict | None:
    requires = manifest.get("requires")
    web = requires.get("web") if isinstance(requires, dict) else None
    if not isinstance(web, dict) or "settings.scoped" not in web:
        return None
    if type(web["settings.scoped"]) is not int or web["settings.scoped"] != 1:
        raise ValueError("Неподдерживаемая версия settings.scoped")
    if not _name(manifest.get("id")) or not isinstance(manifest.get("entry"), str) or not manifest["entry"].strip():
        raise ValueError("Для настроек набора нужны корректный идентификатор и бандл")
    schema = validate_settings_schema(
        manifest.get("settingsSchema"),
        pack_id=manifest["id"],
        editor_choices=editor_choices_enabled(manifest),
        editor_controls=editor_control_refs(manifest),
    )
    screens = manifest.get("screens")
    if isinstance(screens, list):
        screen_ids = {
            str(item.get("id", "")).strip() for item in screens if isinstance(item, dict) and item.get("form")
        }
        if any(section["id"] in screen_ids for section in schema.get("sections", [])):
            raise ValueError("Раздел настроек повторяет идентификатор существующего экрана")
    return schema


def load_settings_manifest(pack_id: str) -> dict | None:
    """Читает проверенную схему и список блоков из одной установленной сборки."""
    from . import packs

    if not _name(pack_id):
        return None
    directory = packs.packs_dir()
    with packs._pack_lock(directory, shared=True):
        manifest = packs.read_manifest(directory / pack_id / packs.MANIFEST_NAME)
        if not manifest or manifest.get("id") != pack_id or _manifest_schema(manifest) is None:
            return None
        if not (directory / pack_id / manifest["entry"].strip().lstrip("/")).is_file():
            return None
        return manifest


def load_settings_schema(pack_id: str) -> dict | None:
    """Читает схему настроек действующего набора."""
    manifest = load_settings_manifest(pack_id)
    return manifest["settingsSchema"] if manifest else None


def _compatible_field(old: dict, new: dict, samples: list) -> bool:
    if set(old["scopes"]) - set(new["scopes"]) or not all(_matches(new, value) for value in samples):
        return False
    if "options" in old:
        return True
    if old["type"] != new["type"]:
        return False
    if old["type"] == "number":
        return old.get("min", -math.inf) >= new.get("min", -math.inf) and old.get("max", math.inf) <= new.get(
            "max", math.inf
        )
    if old["type"] == "string":
        return "options" not in new and old.get("maxLength", _MAX_TEXT) <= new.get("maxLength", _MAX_TEXT)
    return True


def validate_settings_update(current: dict | None, incoming: dict, *, restoring: bool) -> None:
    """Не допускает несовместимой замены схемы без смены её версии."""
    new = _manifest_schema(incoming)
    if not current or restoring:
        return
    old = _manifest_schema(current)
    if not old:
        return
    if not new or new["version"] < old["version"]:
        raise ValueError("Вернуть прежнюю схему настроек можно только при откате набора")
    if old["version"] == new["version"] and old["fields"].keys() != new["fields"].keys():
        raise ValueError("Для изменения списка полей увеличьте версию схемы настроек")
    history = {step["from"]: step for step in old.get("migrations", [])}
    incoming_steps = {step["from"]: step for step in new.get("migrations", [])}
    previous_steps = {v: step for v, step in incoming_steps.items() if v < old["version"]}
    if json.dumps(previous_steps, sort_keys=True) != json.dumps(history, sort_keys=True):
        raise ValueError("Обновление должно сохранять предыдущие миграции настроек")
    steps = [incoming_steps[v] for v in sorted(incoming_steps) if v >= old["version"]]
    names = set()
    for name, field in old["fields"].items():
        key, samples = _project_field(name, [option["value"] for option in field.get("options", [])], steps)
        if key is None:
            continue
        target = new["fields"].get(key)
        if not target or key in names or not _compatible_field(field, target, samples):
            raise ValueError(f"Для настройки «{name}» нужна новая версия схемы и совместимая миграция или remove")
        if old["version"] == new["version"] and not _compatible_field(
            target, field, [option["value"] for option in target.get("options", [])]
        ):
            raise ValueError(f"Для отката настройки «{name}» нужна отдельная версия схемы")
        names.add(key)
