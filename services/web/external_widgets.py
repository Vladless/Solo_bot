import re

from .navigation import is_screen_identifier
from .pack_state import _encoded, _integer, _name, _validate_schema


_FIELDS = frozenset({"id", "title", "src", "description", "height", "input", "events"})
_SOURCE = re.compile(r"https://((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})(/[a-zA-Z0-9._~/-]*)")


def _source(value: object) -> bool:
    if not isinstance(value, str) or len(value) > 256 or not (match := _SOURCE.fullmatch(value)):
        return False
    host, path = match.groups()
    for label in host.split("."):
        if label.startswith("xn--"):
            try:
                label[4:].encode("ascii").decode("punycode").encode("idna")
            except UnicodeError:
                return False
    return "//" not in path and not {".", ".."}.intersection(path.split("/"))


def _text(value: object, limit: int) -> bool:
    return isinstance(value, str) and "\x00" not in value and len(value.encode("utf-16-le")) <= 2 * limit


def _message(schema: object) -> None:
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError("Для входных данных и событий виджета укажите схему объекта")
    _validate_schema(schema)


def external_widget_sources(manifest: dict) -> dict[str, str]:
    """Проверяет объявления виджетов и сопоставляет локальные имена с разрешёнными адресами."""
    requires = manifest.get("requires")
    web = requires.get("web") if isinstance(requires, dict) else None
    if not isinstance(web, dict) or "widgets.external" not in web:
        return {}
    version = web["widgets.external"]
    if not _integer(version) or version != 1:
        raise ValueError("Неподдерживаемая версия widgets.external")
    if not is_screen_identifier(manifest.get("id")):
        raise ValueError("Проверьте идентификатор набора виджетов")
    if not isinstance(manifest.get("entry"), str) or not manifest["entry"].strip():
        raise ValueError("Для внешних виджетов нужен исполняемый набор")
    widgets = manifest.get("externalWidgets")
    if not isinstance(widgets, list) or not 1 <= len(widgets) <= 16 or len(_encoded(widgets)) > 64 * 1024:
        raise ValueError("В externalWidgets укажите от 1 до 16 виджетов общим размером до 64 КиБ")
    sources = manifest.get("frameSources")
    result = {}
    for widget in widgets:
        if not isinstance(widget, dict) or widget.keys() - _FIELDS:
            raise ValueError("Проверьте поля описания внешнего виджета")
        name, title, src = widget.get("id"), widget.get("title"), widget.get("src")
        if not _name(name) or name in result:
            raise ValueError("Укажите уникальные идентификаторы виджетов")
        if (
            not _text(title, 120)
            or not title.replace("\ufeff", "").strip()
            or not _text(widget.get("description", ""), 512)
        ):
            raise ValueError("Проверьте название и описание виджета")
        if not _source(src) or not isinstance(sources, list) or src not in sources[:8]:
            raise ValueError("Укажите точный HTTPS-адрес виджета из первых восьми значений frameSources")
        height = widget.get("height", 360)
        if not _integer(height) or not 120 <= height <= 1200:
            raise ValueError("Высота виджета должна быть целым числом от 120 до 1200")
        if "input" in widget:
            _message(widget["input"])
        events = widget.get("events", {})
        if not isinstance(events, dict) or len(events) > 16 or not all(_name(key) for key in events):
            raise ValueError("Допустимо до 16 именованных событий виджета")
        for schema in events.values():
            _message(schema)
        result[name] = src
    return result
