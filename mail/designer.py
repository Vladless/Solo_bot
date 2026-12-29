import re

from html import escape
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from . import smtp


Kind = Literal["LOGIN", "RESET", "VERIFY", "LINK", "SUPPORT_REPLY", "BROADCAST"]
Color = Annotated[str, Field(pattern=r"^#[a-fA-F0-9]{6}$")]


class Block(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    type: Literal["heading", "text", "highlight", "button", "image", "divider", "caption", "media", "cta"]
    text: str = Field(default="", max_length=8000)
    url: str = Field(default="", max_length=1024)
    align: Literal["left", "center", "right"] = "left"


class Design(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    accent: Color
    background: Color
    paper: Color
    ink: Color
    radius: int = Field(ge=0, le=36)
    blocks: list[Block] = Field(min_length=1, max_length=32)

    def row(self, block: Block) -> str:
        """Собирает одну строку письма с локальными стилями."""
        kind = block.type
        if kind in ("media", "cta"):
            return "{image}" if kind == "media" else "{cta}"
        text = escape(block.text).replace("\n", "<br>")
        style = f"font:16px/1.55 Arial,sans-serif;color:{self.ink};padding:10px 24px;overflow-wrap:anywhere;"
        if kind == "heading":
            style += "font-size:24px;font-weight:bold;line-height:1.25;"
        elif kind == "caption":
            style += "font-size:13px;"
        elif kind == "divider":
            text = f'<div style="border-top:1px solid {self.accent}"></div>'
        elif kind == "highlight":
            text = f'<div style="color:{self.accent};font-weight:bold;font-size:26px;border:1px solid {self.accent};border-radius:{self.radius}px;padding:12px">{text}</div>'
        elif kind in ("button", "image"):
            url = block.url.strip()
            if not (kind == "button" and url == "{site_url}") and not re.fullmatch(r"https://[^\s{}<>]+", url):
                raise ValueError("Укажите ссылку HTTPS для изображения или кнопки.")
            if kind == "image":
                text = (
                    f'<img src="{escape(url)}" alt="{escape(block.text)}" style="max-width:100%;height:auto;border:0">'
                )
            else:
                text = f'<a href="{escape(url)}" style="background:{self.accent};display:inline-block;color:white;font-weight:bold;padding:12px 20px;text-decoration:none;border-radius:{self.radius}px">{text}</a>'
        return f'<tr><td align="{block.align}" style="{style}">{text}</td></tr>'

    def render(self) -> str:
        """Формирует адаптивное письмо для почтовых клиентов."""
        rows = "\n".join(self.row(block) for block in self.blocks)
        return (
            '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
            f'<body style="margin:0;background:{self.background}">'
            '<table role="presentation" width="100%" cellspacing="0" cellpadding="0">'
            f'<tr><td align="center" style="padding:24px 10px;background:{self.background}">'
            '<table role="presentation" width="600" cellspacing="0" cellpadding="0" '
            f'style="width:100%;max-width:600px;background:{self.paper};border-top:5px solid {self.accent};'
            f'border-radius:{self.radius}px;padding:16px 0">\n{rows}\n</table></td></tr></table></body></html>'
        )


def fields(kind: Kind) -> tuple[str, str, str]:
    prefix = f"EMAIL_{kind}_"
    return prefix + "SUBJECT", prefix + ("TEMPLATE" if kind == "BROADCAST" else "BODY"), prefix + "DESIGN"


def template(kind: Kind, config: dict) -> dict:
    """Убирает устаревшие блоки после ручной правки шаблона в боте."""
    subject, body, design = fields(kind)
    source = smtp._get_email_template(config, body, smtp.DEFAULT_BROADCAST_TEMPLATE)
    layout = None
    if config.get(design):
        try:
            model = Design.model_validate(config[design])
            if model.render() == source:
                layout = model.model_dump()
        except ValueError:
            pass
    return {
        "kind": kind,
        "subject": smtp._get_email_template(config, subject, ""),
        "source": source,
        "design": layout,
        "html": kind == "BROADCAST" or smtp.is_html(source),
    }


def sample(kind: Kind, config: dict) -> tuple[str, str, str]:
    """Использует только вымышленные данные, без выпуска настоящего кода."""
    if kind == "BROADCAST":
        return smtp.build_broadcast_email(
            "<b>Новости проекта</b>\nМы обновили личный кабинет. Загляните в раздел подписок.", config=config
        )
    if kind == "SUPPORT_REPLY":
        return smtp.build_system_email(
            kind, config, ref="A-1042", reply="Здравствуйте!\nМы проверили подключение. Теперь всё работает."
        )
    return smtp.build_system_email(kind, config, code="482913")
