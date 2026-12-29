import re

from html import escape

from markdown_it import MarkdownIt


_MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable("strikethrough")
_TAGS = {"strong": "b", "em": "i", "s": "s"}
_HTML = re.compile(r"</(?:b|i|u|s|strong|em|ins|del|strike|tg-spoiler|span|a|code|pre|blockquote|tg-emoji)>", re.I)


def native_markup(message) -> str | None:
    """Сохраняет оформление Telegram без автоматических ссылок и команд."""
    entities = getattr(message, "entities", None) or getattr(message, "caption_entities", None) or []
    if any(
        entity.type
        in {
            "bold",
            "italic",
            "underline",
            "strikethrough",
            "spoiler",
            "code",
            "pre",
            "text_link",
            "blockquote",
            "expandable_blockquote",
            "custom_emoji",
            "text_mention",
        }
        for entity in entities
    ):
        if len((message.text or message.caption or "").strip()) <= 4000:
            return message.html_text.strip()
    return None


def agent_markup(text: str) -> str | None:
    """Переводит распространённую разметку ответа в HTML для Telegram."""
    if _HTML.search(text):
        return text
    if not any(marker in text for marker in ("*", "_", "`", "](", "~~")):
        return None
    parts = []
    formatted = False
    for token in _MARKDOWN.parseInline(text)[0].children or []:
        kind = token.type
        if kind == "text":
            parts.append(escape(token.content))
        elif kind in ("hardbreak", "softbreak"):
            parts.append("\n")
        elif kind == "code_inline":
            formatted = True
            parts.append(f"<code>{escape(token.content)}</code>")
        elif kind == "link_open":
            formatted = True
            parts.append(f'<a href="{escape(token.attrGet("href") or "")}">')
        elif kind == "link_close":
            parts.append("</a>")
        elif kind.split("_")[0] in _TAGS:
            formatted = True
            tag = _TAGS[kind.split("_")[0]]
            parts.append(f"<{'' if token.nesting == 1 else '/'}{tag}>")
        else:
            return None
    return "".join(parts) if formatted else None
