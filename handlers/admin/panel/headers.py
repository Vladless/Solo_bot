import re

from collections.abc import Iterable
from html import escape, unescape


MENU_TEXT_EM = 15.6
QUOTE_TEXT_EM = 14.8

MONO_LINE_LIMIT = 32
LABEL_COLUMN = 10

_NARROW = set("iljtfrI.,:;!'`|/\\()[]{}")
_WIDE_LAT = set("mwMW")
_WIDE_CYR = set("мжшщюфыъМЖШЩЮФЫЪ")
_CYR = set("абвгдеёзийклнопрстухцчьэяАБВГДЕЁЗИЙКЛНОПРСТУХЦЧЬЭЯ")

_TAG_RE = re.compile(r"<[^>]+>")
_MASK_RE = re.compile("\x00(\\d+)\x00")
_PRE_RE = re.compile(r"<pre>.*?</pre>|<code>.*?</code>", re.S)


def char_width(char: str) -> float:
    """Возвращает ширину символа в долях em."""
    if char == " ":
        return 0.26
    if char == "\u2007":
        return 0.6
    if char == "-":
        return 0.33
    if char in _NARROW:
        return 0.30
    if char in _WIDE_LAT:
        return 0.88
    if char in _WIDE_CYR:
        return 0.82
    if char.isdigit():
        return 0.56
    if char in _CYR:
        return 0.68 if char.isupper() else 0.56
    if char.isascii() and char.isalpha():
        return 0.66 if char.isupper() else 0.56
    if ord(char) > 0x2000:
        return 1.15
    return 0.56


def text_width(text: str) -> float:
    """Возвращает ширину строки в em без учёта html-тегов."""
    return sum(char_width(char) for char in _TAG_RE.sub("", text))


def strip_tags(text: str) -> str:
    """Возвращает текст без html-тегов."""
    return _TAG_RE.sub("", text)


def wrap_text(text: str, width: float = MENU_TEXT_EM) -> str:
    """Переносит текст в колонку заданной ширины, не разрывая теги и моноширинные блоки."""
    if _PRE_RE.search(text):
        parts = _PRE_RE.split(text)
        blocks = _PRE_RE.findall(text)
        out = [wrap_text(parts[0], width)]
        for block, tail in zip(blocks, parts[1:], strict=False):
            out += [block, wrap_text(tail, width)]
        return "".join(out)

    tags: list[str] = []

    def hide(match: re.Match) -> str:
        tags.append(match.group(0))
        return f"\x00{len(tags) - 1}\x00"

    space = char_width(" ")
    result: list[str] = []
    for paragraph in _TAG_RE.sub(hide, text).split("\n"):
        line: list[str] = []
        size = 0.0
        for word in paragraph.split(" "):
            length = text_width(_MASK_RE.sub("", word))
            if line and size + space + length > width:
                result.append(" ".join(line))
                line, size = [word], length
                continue
            size += length + (space if line else 0)
            line.append(word)
        result.append(" ".join(line))
    return _MASK_RE.sub(lambda m: tags[int(m.group(1))], "\n".join(result))


RULE_CHAR_EM = 0.52

WIDE_TEXT_EM = 26.0
WIDE_QUOTE_TEXT_EM = 25.0

MENU_RULE = "_" * int(MENU_TEXT_EM / RULE_CHAR_EM)
WIDE_MENU_RULE = "_" * int(WIDE_TEXT_EM / RULE_CHAR_EM)


def menu_title(title: str, wide: bool = False) -> str:
    """Возвращает заголовок экрана с подчёркивающей линией."""
    return f"<b>{title}</b>\n{WIDE_MENU_RULE if wide else MENU_RULE}"


_TREE_CHARS = ("├", "└", "│")


def branch(text: str, last: bool = False) -> str:
    """Ставит строке соединитель дерева, если она не несёт свой."""
    if text.lstrip().startswith(_TREE_CHARS):
        return text
    return f"{'└' if last else '├'} {text}"


def _table(rows: list[str]) -> str | None:
    """Выравнивает строки «метка: значение» в колонки, если они влезают."""
    if len(rows) < 2:
        return None
    pairs = [row.split(": ", 1) for row in rows]
    if not all(len(pair) == 2 and _is_label(pair[0]) and "<" not in pair[1] for pair in pairs):
        return None
    labels = [branch(label, index == len(pairs) - 1) for index, (label, _) in enumerate(pairs)]
    width = max(LABEL_COLUMN + 2, max(len(label) for label in labels))
    aligned = [f"{label.ljust(width)}  {value}" for label, (_, value) in zip(labels, pairs, strict=True)]
    if max(len(row) for row in aligned) > MONO_LINE_LIMIT:
        return None
    return "\n".join(aligned)


_CODE_BLOCK_RE = re.compile(r"<pre\b[^>]*>.*?</pre>|<code>([^<]*)</code>", re.S)
_TREE_PREFIX_RE = re.compile(r"^[ \t]*[├└│][─├└│ \t]*")
_CELL_RE = re.compile(r"([├└│][─├└│]* )<code>([^<\n]+)</code>(\u2007* +)(<code>[^\n]+?)(?=</blockquote>|\n|$)")
_QUOTE_RE = re.compile(r"<blockquote\b[^>]*>.*?</blockquote>", re.S)


def _is_label(text: str) -> bool:
    """Отличает метку от начала JSON, команды или ссылки."""
    label = _TREE_PREFIX_RE.sub("", text).strip()
    return (
        bool(label) and "<" not in label and "://" not in label and not label.startswith(("{", "[", '"', "/", "&quot;"))
    )


def _split_pair(row: str) -> tuple[str, str] | None:
    """Разбирает поле, не затрагивая пробелы и двоеточия внутри значения."""
    boundary = row.find(": <code>")
    if boundary > 0 and _is_label(row[:boundary]):
        return row[:boundary], row[boundary + 2 :]
    label, sep, value = row.partition(": ")
    if not sep and row.startswith(_TREE_CHARS):
        label, sep, value = row.partition("  ")
        value = value.lstrip()
    if sep and _is_label(label) and value.strip():
        return label, value
    return None


def copy_fields(values: Iterable[object], separator: str = ", ") -> str:
    """Разделяет самостоятельные значения, оставляя разделитель вне кода."""
    return separator.join(_mono(escape(str(value), quote=False)) for value in values)


def _mono(text: str) -> str:
    """Оставляет отступы снаружи и сохраняет уже размеченные фрагменты."""
    value = text.strip()
    if not value or _TAG_RE.search(value):
        return text
    return text.replace(value, f"<code>{value}</code>", 1)


def _copy_rows(rows: list[str], *, tree: bool) -> str:
    """Разделяет строки, метки и значения, оставляя ветки дерева вне кода."""
    pairs = [_split_pair(row) for row in rows]
    table = all(pairs)
    lines = []
    for index, (row, pair) in enumerate(zip(rows, pairs, strict=True)):
        label, value = pair if pair else (row, "")
        if table or (tree and len(rows) > 1 and label.strip()):
            label = branch(label, index == len(rows) - 1)
        prefix = _TREE_PREFIX_RE.match(label)
        head = prefix.group() if prefix else ""
        line = head + _mono(label[len(head) :])
        if pair:
            line += (" " if table else ": ") + _mono(value)
        lines.append(line)
    return "\n".join(lines)


def _split_code(match: re.Match) -> str:
    """Размечает таблицы шаблонов и многострочные списки, не трогая встроенный код."""
    body = match[1]
    if not body:
        return match[0]
    if "\n" not in body and not body.lstrip().startswith(_TREE_CHARS):
        standalone = match.start() == 0 and match.end() == len(match.string)
        quoted = match.string.endswith("<blockquote>", 0, match.start()) and match.string.startswith(
            "</blockquote>", match.end()
        )
        if not (standalone or quoted):
            return match[0]
        if not _split_pair(body):
            return match[0]
    return _copy_rows(body.split("\n"), tree=False)


def _align_tables(text: str) -> str:
    """Выравнивает колонки экрана цифровыми пробелами вне копируемых полей."""
    tables = []
    width = LABEL_COLUMN + 2
    blocks = [block.span() for block in _QUOTE_RE.finditer(text)]
    for left, right in blocks or [(0, len(text))]:
        cells = list(_CELL_RE.finditer(text, left, right))
        if not cells:
            continue
        sizes = [len(cell[1]) + len(unescape(cell[2])) for cell in cells]
        local = max(LABEL_COLUMN + 2, max(sizes))
        available = MONO_LINE_LIMIT - 2 - max(len(unescape(strip_tags(cell[4]))) for cell in cells)
        if local <= available:
            width = max(width, local)
        tables.append((cells, sizes, local, available))

    result = []
    start = 0
    for cells, sizes, local, available in tables:
        column = max(local, width) if width <= available else local
        for cell, size in zip(cells, sizes, strict=True):
            result.append(text[start : cell.start(3)])
            result.append("\u2007" * (column - size) + ("  " if column > available else " "))
            start = cell.end(3)
    result.append(text[start:])
    return "".join(result)


def align_screen(text: str) -> str:
    """Оформляет экран, сохраняя границы копирования при повторной сборке."""
    return _align_tables(_CODE_BLOCK_RE.sub(_split_code, text))


def quote(*paragraphs: str, wide: bool = False) -> str:
    """Оборачивает абзацы в цитату; пары «метка: значение» выстраивает таблицей."""
    width = WIDE_QUOTE_TEXT_EM if wide else QUOTE_TEXT_EM
    blocks = []
    for paragraph in paragraphs:
        if not paragraph:
            continue
        rows = [line for line in paragraph.split("\n") if line]
        blocks.append(_copy_rows(rows, tree=True) if _table(rows) else wrap_text(paragraph, width))
    return align_screen("<blockquote>" + "\n\n".join(blocks) + "</blockquote>") if blocks else ""


def table_text(*lines: str) -> str:
    """Возвращает таблицу строк «метка: значение» без обёрток: выравненную или деревом."""
    rows = [_TAG_RE.sub("", line) if line.startswith("<code>") else line for line in lines if line]
    if not rows:
        return ""
    table = _table(rows)
    if table is not None:
        return table
    if len(rows) == 1:
        return rows[0]
    return "\n".join(branch(row, index == len(rows) - 1) for index, row in enumerate(rows))


def section(title: str, *lines: str) -> str:
    """Возвращает подписанный блок данных: заголовок и таблица под ним."""
    entries = [line for line in lines if line]
    if not entries:
        return ""
    rows = [row for entry in entries for row in entry.split("\n")]
    body = _copy_rows(rows, tree=len(entries) > 1)
    return _align_tables(f"<b>{title}</b>\n<blockquote>{body}</blockquote>")


def note(title: str, *paragraphs: str) -> str:
    """Возвращает подписанный блок прозы: заголовок и цитата под ним."""
    body = quote(*paragraphs)
    return f"<b>{title}</b>\n{body}" if body else ""


def card(*sections: str) -> str:
    """Собирает секции подряд и выравнивает значения всех таблиц по одной вертикали."""
    return align_screen("\n".join(block for block in sections if block))


def menu_text(title: str, *paragraphs: str, wide: bool = False) -> str:
    """Собирает экран с заголовком, абзацами и выровненными таблицами."""
    body = [wrap_text(p, WIDE_TEXT_EM if wide else MENU_TEXT_EM) for p in paragraphs if p]

    return align_screen("\n\n".join([menu_title(title, wide), *body]))


def render_version_block(version_text: str | None) -> str:
    """Возвращает версию бота цитатой."""
    if not version_text:
        return ""
    parts = [p.strip() for p in str(version_text).split("\n") if p.strip()]
    if not parts:
        return ""
    version = parts[0]
    note = " ".join(parts[1:]).strip("()") if len(parts) > 1 else ""
    inner = f"<code>{version}</code>"
    if note:
        inner = f"{inner}\n{note}"
    return f"<blockquote>{inner}</blockquote>"


def render_panel_text(version_text: str | None) -> str:
    """Возвращает текст главного экрана админки."""
    lines = [menu_title("Панель администратора")]
    block = render_version_block(version_text)
    if block:
        lines += ["", "Версия бота:", block]
    return "\n".join(lines)
