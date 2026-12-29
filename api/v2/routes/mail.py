import hashlib
import json
import re

from datetime import UTC
from html.parser import HTMLParser
from typing import get_args

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from api.admin_permissions import require_full_admin
from api.depends import get_session, verify_identity_admin
from audit import record_audit_event
from core.rate_limit import rate_limit_hit
from core.settings.web_config import WEB_SETTING_KEY, refresh_web_config, update_web_config
from database.models import AuditEvent, Setting
from mail import smtp
from mail.designer import Design, Kind, fields, sample, template


async def authorized(
    request: Request, response: Response, identity=Depends(verify_identity_admin), session=Depends(get_session)
):
    """Разрешает настройку почты полным администраторам сайта."""
    if (
        request.headers.get("x-mail-admin") != "1"
        or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
    ):
        raise HTTPException(403, "Откройте раздел почты в админке")
    await require_full_admin(session, identity)
    response.headers["Cache-Control"] = "private, no-store"
    return identity


router = APIRouter(prefix="/api/management/mail", tags=["Почта"], dependencies=[Depends(authorized)])


class Draft(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    kind: Kind
    subject: str = Field(max_length=250)
    source: str = Field(max_length=80000)
    design: Design | None = None
    sender: str = Field(max_length=100)
    reply_to: str = Field(max_length=254)


class Save(Draft):
    revision: str


class TestLetter(Draft):
    recipient: str = Field(max_length=254)


def address(value: str) -> str:
    value = value.strip()
    if not re.fullmatch(r"[a-zA-Z0-9._%+'-]+@[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", value) or ".." in value:
        raise HTTPException(422, "Проверьте адрес электронной почты")
    return value


def sender(config: dict) -> dict:
    return {"sender": config.get("EMAIL_FROM_NAME") or "", "reply_to": config.get("EMAIL_REPLY_TO") or ""}


def version(item: dict, config: dict) -> str:
    return hashlib.sha256(json.dumps([item, sender(config)], sort_keys=True).encode()).hexdigest()


class TemplateText(HTMLParser):
    """Проверяет размещение переменных в текстовых узлах письма."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.hidden = set()
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"head", "style", "script", "title", "template"}:
            self.hidden.add(tag)

    def handle_endtag(self, tag):
        self.hidden.discard(tag)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def prepare(draft: Draft, config: dict, *, validate: bool = True):
    """Проверяет шаблон и подставляет тестовые данные без записи в базу."""
    try:
        source = draft.design.render() if draft.design else draft.source.strip()
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if len(source) > 80000 or not source or not draft.subject.strip():
        raise HTTPException(422, "Заполните тему и письмо до 80 000 символов")
    if re.search(r"[\r\n\x00]", draft.subject + draft.sender) or re.search(r"[<>]", draft.sender):
        raise HTTPException(422, "Проверьте тему и имя отправителя")
    if re.search(
        r"<\s*(?:script|iframe|object|embed|form|base|svg|link)\b|<meta\b[^>]*http-equiv|\son\w+\s*=|javascript\s*:",
        source,
        re.I,
    ):
        raise HTTPException(422, "Уберите скрипты, формы, внешние стили и перенаправления из HTML")
    required = {"BROADCAST": "{content}", "SUPPORT_REPLY": "{reply}"}.get(draft.kind, "{code}")
    if validate:
        visible = source
        if smtp.is_html(source):
            parser = TemplateText()
            try:
                parser.feed(source)
                parser.close()
            except (ValueError, AssertionError):
                raise HTTPException(422, "Проверьте разметку письма") from None
            visible = "\n".join(parser.parts)
        if required not in visible:
            raise HTTPException(422, f"Добавьте {required} в видимый текст письма")
        if any(source.count(key) != visible.count(key) for key in ("{code}", "{reply}", "{content}")):
            raise HTTPException(422, "Код, ответ и содержимое рассылки допустимы только в тексте")
        if "{site_url}" in source and (
            not (config.get("SITE_URL") or smtp.SITE_URL)
            or (draft.kind == "BROADCAST" and not config.get("WEB_ENABLED"))
        ):
            raise HTTPException(422, "Укажите прямую ссылку или включите сайт и задайте его адрес")
    subject, body, design = fields(draft.kind)
    changes = {
        subject: draft.subject.strip(),
        body: source,
        design: draft.design.model_dump() if draft.design else None,
        "EMAIL_FROM_NAME": draft.sender.strip(),
        "EMAIL_REPLY_TO": address(draft.reply_to) if draft.reply_to else "",
    }
    return changes, sample(draft.kind, {**config, **changes})


async def log_action(session, identity, action, kind, result="success"):
    await record_audit_event(
        session,
        event_type="mail.management",
        channel="web",
        path_or_handler=action,
        actor_identity_id=identity.id,
        actor_tg_id=identity.tg_id,
        entity_id=kind,
        result=result,
    )


@router.get("")
async def status(session=Depends(get_session)):
    """Возвращает только публичные параметры отправителя и шаблоны."""
    config = await refresh_web_config(session)
    templates = []
    for kind in get_args(Kind):
        item = template(kind, config)
        templates.append({**item, "revision": version(item, config), "default": template(kind, {})})
    events = await session.scalars(
        select(AuditEvent).where(AuditEvent.event_type == "mail.management").order_by(AuditEvent.id.desc()).limit(25)
    )
    return {
        **sender(config),
        "project": smtp.PROJECT_NAME,
        "templates": templates,
        "smtp": {
            "configured": smtp.smtp_configured(),
            "host": smtp.EMAIL_SMTP_HOST,
            "port": smtp.EMAIL_SMTP_PORT,
            "from": smtp.EMAIL_FROM or smtp.EMAIL_SMTP_USER,
            "tls": "TLS" if smtp.EMAIL_SMTP_PORT == 465 else "STARTTLS",
        },
        "history": [
            {
                "time": e.created_at.replace(tzinfo=UTC).isoformat(),
                "kind": e.entity_id,
                "action": e.path_or_handler,
                "result": e.result,
            }
            for e in events
        ],
    }


@router.post("/preview")
async def preview(draft: Draft, session=Depends(get_session)):
    changes, (subject, html, text) = prepare(draft, await refresh_web_config(session), validate=False)
    return {"subject": subject, "html": html, "text": text, "source": changes[fields(draft.kind)[1]]}


@router.put("")
async def save(draft: Save, session=Depends(get_session), identity=Depends(authorized)):
    await session.execute(select(Setting.key).where(Setting.key == WEB_SETTING_KEY).with_for_update())
    config = await refresh_web_config(session)
    if version(template(draft.kind, config), config) != draft.revision:
        raise HTTPException(409, "Шаблон или отправитель уже изменён. Обновите страницу.")
    changes, _ = prepare(draft, config)
    await log_action(session, identity, "save", draft.kind)
    await update_web_config(session, changes)
    return {"ok": True}


@router.post("/test")
async def send_test(draft: TestLetter, session=Depends(get_session), identity=Depends(authorized)):
    """Отправляет один пример без сохранения и без обращения к системе кодов входа."""
    recipient = address(draft.recipient)
    if not smtp.smtp_configured():
        raise HTTPException(409, "SMTP не настроен на сервере")
    config = await refresh_web_config(session)
    changes, (subject, html, text) = prepare(draft, config)
    if (await rate_limit_hit(f"mail-test:{identity.id}", 10, 600))[1]:
        raise HTTPException(429, "Лимит тестов исчерпан. Повторите через 10 минут.")
    await session.commit()
    try:
        await smtp.send_message(recipient, f"[Тест] {subject}", html, text, config={**config, **changes})
    except Exception:
        await log_action(session, identity, "test", draft.kind, "fail")
        await session.commit()
        raise HTTPException(502, "Не удалось отправить письмо. Проверьте адрес, SMTP и доступ к серверу.") from None
    await log_action(session, identity, "test", draft.kind)
    await session.commit()
    return {"ok": True}
