from collections.abc import Iterator

from .navigation import is_screen_identifier


_GROUPS = ("panels", "tools", "controls")
_FIELD_KINDS = (
    "text",
    "number",
    "boolean",
    "select",
    "strings",
    "numbers",
    "range",
    "image",
    "color",
    "list",
    "variant",
)


class EditorExtensionError(ValueError):
    """Ошибка объявления расширений редактора набора."""


def editor_control_refs(manifest: dict) -> frozenset[str] | None:
    """Проверяет объявление редактора и возвращает полные имена его элементов управления."""
    requires = manifest.get("requires")
    web = requires.get("web") if isinstance(requires, dict) else None
    if not isinstance(web, dict) or "editor.extensions" not in web:
        return None
    version = web["editor.extensions"]
    if type(version) is not int or version != 1:
        raise EditorExtensionError("Неподдерживаемая версия editor.extensions")
    owner = manifest.get("id")
    entry = manifest.get("entry")
    if (
        not is_screen_identifier(owner)
        or owner == "prototype"
        or not isinstance(entry, str)
        or not entry.strip().lstrip("/")
    ):
        raise EditorExtensionError("Для расширений редактора укажите допустимый идентификатор набора и бандл")
    editor = manifest.get("editor")
    if not isinstance(editor, dict) or editor.keys() - set(_GROUPS):
        raise EditorExtensionError("В editor допустимы только списки panels, tools и controls")
    seen = set()
    for group in _GROUPS:
        names = editor.get(group, [])
        if not isinstance(names, list) or len(seen) + len(names) > 64:
            raise EditorExtensionError("В списках editor допустимо суммарно до 64 имён")
        for name in names:
            if not is_screen_identifier(name) or not name[0].isalpha() or name == "prototype" or name in seen:
                raise EditorExtensionError("Проверьте имена расширений редактора и исключите повторы")
            seen.add(name)
    if not seen:
        raise EditorExtensionError("В editor нужно объявить хотя бы одно расширение")
    return frozenset(f"{owner}:{name}" for name in editor.get("controls", []))


def _screen_fields(screens: list) -> Iterator[dict]:
    """Обходит поля экранов, включая вложенные списки."""
    for screen in screens:
        if not isinstance(screen, dict) or not isinstance(screen.get("form"), list):
            continue
        for section in screen["form"]:
            if not isinstance(section, dict) or not isinstance(section.get("fields"), list):
                continue
            pending = list(section["fields"])
            while pending:
                field = pending.pop()
                if not isinstance(field, dict):
                    continue
                yield field
                if field.get("kind") == "list" and isinstance(field.get("item"), list):
                    pending.extend(field["item"])


def check_control_ref(ref: object, controls: frozenset[str]) -> None:
    """Разрешает ссылку только на объявленный элемент управления этого набора."""
    if not isinstance(ref, str) or ref not in controls:
        raise EditorExtensionError("Укажите в editorControl полное имя из editor.controls своего набора")


def validate_screen_controls(manifest: dict) -> None:
    """Проверяет расширения редактора и ссылки на них в формах экранов."""
    controls = editor_control_refs(manifest)
    screens = manifest.get("screens")
    if controls is None or not isinstance(screens, list):
        return
    choices = manifest["requires"]["web"].get("editor.choices")
    for field in _screen_fields(screens):
        if "editorControl" not in field:
            continue
        check_control_ref(field["editorControl"], controls)
        key, kind = field.get("key"), field.get("kind")
        if (
            not isinstance(key, str)
            or not key
            or key != key.strip().strip("\ufeff")
            or key in ("__proto__", "prototype", "constructor")
        ):
            raise EditorExtensionError("Для поля с editorControl нужен допустимый ключ")
        if kind not in _FIELD_KINDS and not (kind == "picker" and type(choices) is int and choices == 1):
            raise EditorExtensionError("Тип поля не поддерживает editorControl")
