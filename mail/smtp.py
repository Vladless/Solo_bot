import re

from datetime import datetime
from email.headerregistry import Address
from email.message import EmailMessage
from html import (
    escape as html_escape,
    unescape,
)

import aiosmtplib

from core.defaults import DEFAULT_WEB_CONFIG
from core.settings.web_config import refresh_web_config
from database import async_session_maker
from settings.config import (
    EMAIL_FROM,
    EMAIL_SMTP_HOST,
    EMAIL_SMTP_PASSWORD,
    EMAIL_SMTP_PORT,
    EMAIL_SMTP_USER,
    PROJECT_NAME,
    SITE_URL,
)


_SMTP_TIMEOUT_SEC = 30.0
_SMTP_VALIDATE_CERTS = True


def smtp_configured() -> bool:
    return bool(EMAIL_SMTP_HOST and (EMAIL_FROM or EMAIL_SMTP_USER))


async def _load_email_config(session=None) -> dict:
    """Читает актуальные шаблоны писем из базы данных."""
    if session is None:
        async with async_session_maker() as current:
            return await _load_email_config(current)
    return await refresh_web_config(session)


def _get_email_template(config: dict, key: str, default: str) -> str:
    """Возвращает сохранённый шаблон или значение по умолчанию."""
    value = config.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return str(DEFAULT_WEB_CONFIG.get(key) or default)


def _render(template: str, **kwargs: str) -> str:
    return re.sub(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", lambda match: str(kwargs.get(match[1], match[0])), template)


def _apply_sender(msg: EmailMessage, config: dict) -> None:
    addr = EMAIL_FROM or EMAIL_SMTP_USER
    name = _get_email_template(config, "EMAIL_FROM_NAME", PROJECT_NAME)
    msg["From"] = Address(display_name=name, addr_spec=addr)
    reply_to = _get_email_template(config, "EMAIL_REPLY_TO", "").strip()
    if reply_to:
        msg["Reply-To"] = reply_to


def _smtp_kwargs() -> dict:
    kwargs: dict = {
        "hostname": EMAIL_SMTP_HOST,
        "port": EMAIL_SMTP_PORT,
        "username": EMAIL_SMTP_USER or None,
        "password": EMAIL_SMTP_PASSWORD or None,
        "timeout": _SMTP_TIMEOUT_SEC,
        "validate_certs": _SMTP_VALIDATE_CERTS,
    }
    if EMAIL_SMTP_PORT == 465:
        kwargs["use_tls"] = True
        kwargs["start_tls"] = False
    else:
        kwargs["use_tls"] = False
        kwargs["start_tls"] = True
    return kwargs


DEFAULT_BROADCAST_TEMPLATE = (
    '<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">'
    '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
    '<body style="margin:0;padding:24px 0;background:#f4f5f7;'
    'font-family:Arial,Helvetica,sans-serif;">'
    '<table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center">'
    '<table role="presentation" width="600" cellpadding="0" cellspacing="0" '
    'style="max-width:600px;width:100%;background:#ffffff;border-radius:12px;overflow:hidden;">'
    '<tr><td style="background:#111827;padding:20px 28px;">'
    '<span style="color:#ffffff;font-size:18px;font-weight:bold;">{project}</span></td></tr>'
    "{image}"
    '<tr><td style="padding:28px;color:#1f2937;font-size:15px;line-height:1.6;">{content}</td></tr>'
    "{cta}"
    '<tr><td style="background:#f9fafb;padding:18px 28px;color:#9ca3af;font-size:12px;">'
    "© {year} {project}</td></tr>"
    "</table></td></tr></table></body></html>"
)


def _html_to_text(html: str) -> str:
    text = re.sub(r'<tg-emoji emoji-id="[^"]*">([^<]*)</tg-emoji>', r"\1", html)
    text = re.sub(r"(?is)<(style|head|script)\b[^>]*>.*?</\1>", "", text)
    text = re.sub(r"(?i)</(?:h[1-6]|div|tr|li|td|section)>", "\n", text)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"</p>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = unescape(text).replace(chr(160), " ")
    return text.strip()


def _telegram_html_to_email(html: str) -> str:
    body = re.sub(r'<tg-emoji emoji-id="[^"]*">([^<]*)</tg-emoji>', r"\1", html)
    body = body.replace("\r\n", "\n").replace("\n", "<br>")
    return body


def build_broadcast_email(text_html: str, image_url: str | None = None, *, config: dict) -> tuple[str, str, str]:
    project = PROJECT_NAME
    plain = _html_to_text(text_html)
    first_line = plain.split("\n", 1)[0].strip()
    title = first_line or project
    subject = _render(
        _get_email_template(config, "EMAIL_BROADCAST_SUBJECT", "{project}: {title}"), project=project, title=title
    )

    site_url = str(config.get("SITE_URL") or SITE_URL or "").strip().rstrip("/") if config.get("WEB_ENABLED") else ""

    image_block = (
        f'<tr><td style="padding:0;"><img src="{html_escape(image_url)}" alt="" '
        f'style="width:100%;display:block;"></td></tr>'
        if image_url
        else ""
    )
    cta_block = (
        f'<tr><td style="padding:0 28px 28px;"><a href="{html_escape(site_url)}" '
        f'style="display:inline-block;background:#2563eb;color:#ffffff;text-decoration:none;'
        f'padding:12px 22px;border-radius:8px;font-size:14px;">Открыть личный кабинет</a></td></tr>'
        if site_url
        else ""
    )

    template = _get_email_template(config, "EMAIL_BROADCAST_TEMPLATE", DEFAULT_BROADCAST_TEMPLATE)
    html = _render(
        template,
        project=html_escape(project),
        image=image_block,
        cta=cta_block,
        site_url=html_escape(site_url),
        year=str(datetime.now().year),
        content=_telegram_html_to_email(text_html),
    )
    if template != DEFAULT_BROADCAST_TEMPLATE:
        plain = _html_to_text(html) or plain
    return clean_subject(subject), html, plain


async def send_broadcast_email(to_addr: str, subject: str, html_body: str, text_body: str, *, config: dict) -> None:
    await send_message(to_addr, subject, html_body, text_body, config=config)


async def send_message(to_addr: str, subject: str, html_body: str, text_body: str, *, config: dict) -> None:
    """Отправляет письмо с текстовой версией через настроенный SMTP."""
    if not smtp_configured():
        raise RuntimeError("smtp_not_configured")
    msg = EmailMessage()
    msg["Subject"] = subject
    _apply_sender(msg, config)
    msg["To"] = to_addr
    msg.set_content(text_body or " ")
    if html_body:
        msg.add_alternative(html_body, subtype="html")
    await aiosmtplib.send(msg, **_smtp_kwargs())


def clean_subject(value: str) -> str:
    """Сводит многострочные подстановки в одну строку заголовка."""
    return " ".join(value.splitlines()).strip()[:250]


def is_html(body: str) -> bool:
    return bool(re.search(r"<(?:!doctype\s+html|[a-z][\w-]*)(?:\s[^>]*|/?)>", body, re.I))


def build_system_email(kind: str, config: dict, **values: str) -> tuple[str, str, str]:
    """Формирует HTML и текст, сохраняя исходный формат текстовых шаблонов."""
    values.update(
        project=PROJECT_NAME,
        year=str(datetime.now().year),
        site_url=str(config.get("SITE_URL") or SITE_URL or "").rstrip("/"),
    )
    subject = clean_subject(_render(_get_email_template(config, f"EMAIL_{kind}_SUBJECT", ""), **values))
    body = _get_email_template(config, f"EMAIL_{kind}_BODY", "")
    if not is_html(body):
        return subject, "", _render(body, **values)
    escaped = {key: html_escape(value).replace("\n", "<br>") for key, value in values.items()}
    html = _render(body, **escaped)
    return subject, html, _html_to_text(html)


async def _send_system(to_addr: str, kind: str, session, **values: str) -> None:
    if not smtp_configured():
        raise RuntimeError("smtp_not_configured")
    config = await _load_email_config(session)
    await send_message(to_addr, *build_system_email(kind, config, **values), config=config)


async def send_login_code_email(to_addr: str, code: str, *, session=None) -> None:
    await _send_system(to_addr, "LOGIN", session, code=code)


async def send_password_reset_code_email(to_addr: str, code: str, *, session=None) -> None:
    await _send_system(to_addr, "RESET", session, code=code)


async def send_email_verify_code_email(to_addr: str, code: str, *, session=None) -> None:
    await _send_system(to_addr, "VERIFY", session, code=code)


async def send_email_link_code_email(to_addr: str, code: str, *, session=None) -> None:
    await _send_system(to_addr, "LINK", session, code=code)


async def send_support_reply_email(to_addr: str, ticket_ref: str, reply: str, *, session=None) -> None:
    await _send_system(to_addr, "SUPPORT_REPLY", session, ref=ticket_ref, reply=reply)
