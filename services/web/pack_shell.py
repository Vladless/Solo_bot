import re

from .navigation import is_screen_identifier
from .user_forms import _operation


_PARTS = {
    "shell": ("header", "sidebar", "content", "footer", "bottomNav"),
    "cabinet": ("installBanner", "contests", "content", "bottomNav"),
}
_TARGETS = {
    "frames": tuple(_PARTS),
    "screens": ("loading", "empty", "error", "access", "payment", "paymentNotice", "notFound", "webAppOnly"),
    "navigation": (
        "site.topNav",
        "site.bottomNav",
        "site.sidebar",
        "site.footer",
        "cabinet.topNav",
        "cabinet.bottomNav",
        "cabinet.sidebar",
    ),
}
_FIELDS = {
    "frames": {"parts", "className", "contentClassName"},
    "screens": {"view"},
    "navigation": {"view", "position"},
}
_SELECTOR = {"target", "pages", "viewport", "when"}
_PAGE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9._-]{0,63}")


def _class_name(item: dict, key: str) -> None:
    value = item.get(key, "")
    if not isinstance(value, str) or "\x00" in value or len(value.encode("utf-16-le")) > 1024:
        raise ValueError(f"В {key} требуется строка длиной до 512 символов")


def _frame(rule: dict, regions: bool) -> None:
    """Разрешает группировку боковых элементов, сохраняя один основной узел в корне."""
    _class_name(rule, "className")
    _class_name(rule, "contentClassName")
    allowed = _PARTS[rule["target"]]
    seen = set()

    def collect(parts: object, depth: int) -> None:
        if not isinstance(parts, list) or not 1 <= len(parts) <= 32 or depth > 3:
            raise ValueError("В parts требуется от 1 до 32 элементов, допустимо до трёх уровней групп")
        for part in parts:
            if isinstance(part, str):
                if part not in allowed or (part == "content" and depth):
                    raise ValueError("Недопустимая часть оболочки или вложенный content")
                key = ("part", part)
            elif isinstance(part, dict):
                if part.keys() == {"region"} and regions:
                    kind = "region"
                elif "group" in part and not part.keys() - {"group", "className", "parts"}:
                    kind = "group"
                    _class_name(part, "className")
                else:
                    raise ValueError("Проверьте описание группы или подключение layout.regions версии 1")
                if not isinstance(part[kind], str) or not _NAME.fullmatch(part[kind]):
                    raise ValueError("Недопустимое имя группы или области оболочки")
                key = (kind, part[kind])
            else:
                raise ValueError("В parts ожидается имя части, группа или область")
            if key in seen or len(seen) >= 64:
                raise ValueError("В одном шаблоне допустимо до 64 частей, областей и групп без повторов")
            seen.add(key)
            if key[0] == "group":
                collect(part.get("parts"), depth + 1)

    collect(rule.get("parts"), 0)
    if ("part", "content") not in seen:
        raise ValueError("В корне оболочки требуется content")


def _selection(rule: dict, seen: set) -> None:
    """Проверяет условия и исключает пересечение равнозначных назначений."""
    viewport = rule.get("viewport", "*")
    if "viewport" in rule and viewport not in ("desktop", "mobile"):
        raise ValueError("В viewport укажите desktop или mobile")
    if "when" in rule:
        when = rule["when"]
        refs = [when] if isinstance(when, str) else when
        if (
            not isinstance(refs, list)
            or not 1 <= len(refs) <= 64
            or not all(isinstance(ref, str) and len(ref) <= 160 and _operation(ref) for ref in refs)
            or len(set(refs)) != len(refs)
        ):
            raise ValueError("В when укажите до 64 уникальных ссылок на операции с версией")
    pages = rule.get("pages", ["*"])
    if not isinstance(pages, list) or not 1 <= len(pages) <= 64:
        raise ValueError("В pages укажите от 1 до 64 страниц")
    for page in pages:
        if "pages" in rule and (not isinstance(page, str) or not _PAGE.fullmatch(page)):
            raise ValueError("Недопустимый идентификатор страницы в pages")
        key = (rule["target"], page, viewport)
        if key in seen:
            raise ValueError("Повторное назначение оболочки для одной страницы и размера экрана")
        seen.add(key)


def validate_pack_shell(manifest: dict) -> None:
    """Проверяет правила оболочки только при явном подключении возможности shell."""
    requires = manifest.get("requires")
    web = requires.get("web") if isinstance(requires, dict) else None
    if not isinstance(web, dict) or "shell" not in web:
        return
    if type(web["shell"]) is not int or web["shell"] != 1:
        raise ValueError("Неподдерживаемая версия shell")
    owner, entry = manifest.get("id"), manifest.get("entry")
    if (
        not is_screen_identifier(owner)
        or owner == "prototype"
        or not isinstance(entry, str)
        or not entry.strip().lstrip("/")
    ):
        raise ValueError("Для оболочки укажите допустимый идентификатор набора и бандл")
    shell = manifest.get("shell")
    if not isinstance(shell, dict) or shell.keys() - _TARGETS.keys():
        raise ValueError("В shell допустимы только списки frames, screens и navigation")
    regions = type(web.get("layout.regions")) is int and web["layout.regions"] == 1
    count = 0
    for group, rules in shell.items():
        if not isinstance(rules, list) or count + len(rules) > 64:
            raise ValueError("В списках shell допустимо суммарно до 64 правил")
        count += len(rules)
        seen = set()
        for rule in rules:
            if (
                not isinstance(rule, dict)
                or rule.get("target") not in _TARGETS[group]
                or rule.keys() - _SELECTOR - _FIELDS[group]
            ):
                raise ValueError(f"Проверьте назначение и поля правила shell.{group}")
            _selection(rule, seen)
            if group == "frames":
                _frame(rule, regions)
                continue
            view = rule.get("view")
            if not is_screen_identifier(view) or view == "prototype" or not view[0].isalpha():
                raise ValueError(f"Укажите локальное имя компонента view в shell.{group}")
            if "position" in rule and rule["position"] != "inline":
                if rule["position"] != "fixed" or rule["target"] == "site.footer":
                    raise ValueError("В position допустимы inline и fixed, для подвала только inline")
    if not count:
        raise ValueError("В shell требуется хотя бы одно правило")
