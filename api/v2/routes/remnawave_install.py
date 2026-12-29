import hashlib
import re
import secrets
import time

from html import unescape
from types import SimpleNamespace

import orjson

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select

from api.admin_permissions import require_full_admin
from api.depends import get_session, verify_identity_admin
from audit import record_audit_event
from core.executor import run_io
from database.models import RemnawaveInstall
from services.remnawave_installer import jobs
from services.remnawave_installer.types import ROLES, TRANSPORTS, InstallError
from services.remnawave_installer.vault import SecretVault


router = APIRouter(prefix="/api/management/remnawave-install", tags=["Remnawave"])
screens = SecretVault("data/remnawave-web.key")
TTL = 1800
CONFIRM = {"start", "retry", "apply", "stop", "delete", "bulkdelete", "reinst", "rm", "forgetfp"}
PRESETS = {"normal", "cascade", "cdn_vk", "cdn_yandex", "cdn_yandex_v2"}


def store_screen(binding, snapshot):
    """Сохраняет зашифрованный одноразовый шаг вне браузера."""
    folder = screens.path.parent / "remnawave-web"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    now = time.time()
    for path in folder.glob("*.step"):
        try:
            if path.stat().st_mtime < now - TTL:
                path.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
    nonce = secrets.token_hex(24)
    content = screens.seal(binding + nonce, {**snapshot, "expires": now + TTL})
    with (folder / (nonce + ".step")).open("x") as stream:
        stream.write(content)
    return nonce


def take_screen(binding, nonce, choice, value):
    """Разрешает один переход только с экрана текущей сессии."""
    if not isinstance(nonce, str) or not re.fullmatch("[a-f0-9]{48}", nonce):
        raise HTTPException(400, "Недействительный шаг")
    path = screens.path.parent / "remnawave-web" / (nonce + ".step")
    try:
        snapshot = screens.open(binding + nonce, path.read_text())
        if snapshot["expires"] <= time.time():
            raise ValueError
        if not isinstance(choice, str) or choice not in snapshot["choices"]:
            raise HTTPException(400, "Недоступное действие")
        if (choice == "input") != (value is not None):
            raise HTTPException(400, "Проверьте значение")
        path.unlink()
        return snapshot
    except (FileNotFoundError, ValueError, KeyError):
        raise HTTPException(409, "Экран устарел. Откройте список установок заново.") from None


def plain(text):
    """Возвращает только текст подсказок общего мастера."""
    return unescape(re.sub(r"</?(?:b|i|u|s|pre|code|blockquote|a|tg-spoiler)(?: [^>]*)?>", "", text)).strip()


def node(job):
    """Отбирает только данные, нужные для карточки ноды."""
    params = job.get("pending_params") or job.get("params") or {}
    return {
        "name": params.get("name") or "Без названия",
        "address": params.get("address") or "",
        "transport": TRANSPORTS.get(params.get("transport"), ""),
        "role": ROLES.get(params.get("role"), ""),
        "domain": params.get("cdn_domain") or params.get("domain") or "",
        "status": job["status"],
        "percent": (job.get("progress") or {}).get("percent", 0),
        "deleting": bool(job.get("deletion")),
    }


class WebScreen:
    """Представление общего мастера без отправки сообщений в Telegram."""

    document = None
    message_id = None

    def __init__(self, owner, text) -> None:
        self.from_user = self.chat = SimpleNamespace(id=owner)
        self.message = self
        self.text = text
        self.view = {}
        self.choices = {}
        self.items = {}
        self.targets = set()

    async def answer(self):
        """Веб-запрос получает результат при завершении шага."""

    async def delete(self):
        """Введённый текст существует только в текущем запросе."""

    def installer_list(self, result):
        """Формирует страницу установок текущего владельца."""
        self.view = {"kind": "list", "total": result["total"], "page": result["page"] + 1, "pages": result["pages"]}
        self.items = {row["id"]: node(row) for row in result["items"]}

    def installer_job(self, job):
        """Добавляет статус и прогресс без секретных полей."""
        self.view = {"kind": "job", "node": node(job)}
        self.view["dns"] = [
            {
                "type": str(item.get("type") or "CNAME"),
                "name": str(item.get("name") or ""),
                "value": str(item.get("value") or ""),
            }
            for item in job.get("dns_records") or []
            if isinstance(item, dict)
        ]

    def render_installer(self, text, markup):
        """Переводит доступные переходы мастера в действия веб-формы."""
        from handlers.admin.settings.settings_remnawave_install import InstallCallback

        actions = []
        self.choices = {}
        for row in markup.inline_keyboard:
            for button in row:
                if not button.callback_data:
                    continue
                cb = InstallCallback.unpack(button.callback_data)
                if cb.action == "exit":
                    continue
                if cb.job and cb.action in CONFIRM and cb.action != "stop":
                    self.targets.add(cb.job)
                key = str(len(actions))
                self.choices[key] = button.callback_data
                actions.append({
                    "id": key,
                    "action": cb.action,
                    "label": button.text,
                    "confirm": cb.action in CONFIRM or (cb.action == "flag" and cb.value == "replace"),
                    "node": self.items.get(cb.job) if cb.action == "show" else None,
                })
                if cb.action == "new" and not cb.job and self.view.get("kind") == "list":
                    for preset in PRESETS:
                        self.choices[preset] = "preset"
        self.view.update(text=plain(text), actions=actions)


async def read_request(request):
    """Ограничивает размер и исключает попадание секретов в ошибки валидации."""
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 400000:
            raise HTTPException(413)
        body.extend(chunk)
    try:
        data = orjson.loads(body)
    except orjson.JSONDecodeError:
        raise HTTPException(400, "Некорректный запрос") from None
    if not isinstance(data, dict) or set(data) - {"screen", "choice", "value"}:
        raise HTTPException(400)
    value = data.get("value")
    if value is not None and (not isinstance(value, str) or len(value.encode()) > 65536):
        raise HTTPException(400, "Допустимо не более 64 КБ")
    return data


async def revisions(session, owner, targets):
    """Отмечает версии черновиков, показанных при согласовании."""
    if not targets:
        return {}
    model = RemnawaveInstall
    result = await session.execute(
        select(model.id, model.status, model.updated_at).where(model.owner_id == owner, model.id.in_(targets))
    )
    return {key: [status, stamp.isoformat() if stamp else None] for key, status, stamp in result}


async def advance(owner, binding, data, session, identity_id):
    """Запускает один разрешённый переход с общими проверками установщика."""
    from handlers.admin.settings import settings_remnawave_install as wizard

    event = WebScreen(owner, data.get("value"))
    state = FSMContext(storage=MemoryStorage(), key=StorageKey(bot_id=0, chat_id=owner, user_id=owner))
    choice = data.get("choice")
    if data:
        snapshot = await run_io(take_screen, binding, data.get("screen"), choice, event.text)
        await state.set_data(snapshot["data"])
        await state.set_state(snapshot["state"])
        command = snapshot["choices"][choice]
        cb = wizard.InstallCallback.unpack(command) if command not in {"input", "preset"} else None
        action = cb.action if cb else command
        versions = snapshot.get("versions", {})
        if versions and action not in {"show", "list", "page", "stop", "stopask"}:
            if await revisions(session, owner, list(versions)) != versions:
                raise HTTPException(409, "Эта установка изменилась. Откройте её заново и проверьте параметры.")
    else:
        action = "open"
        cb = None
    if action not in {"open", "show", "list", "page"}:
        await record_audit_event(
            session,
            event_type="remnawave.installer",
            channel="web",
            actor_identity_id=identity_id,
            actor_tg_id=owner,
            path_or_handler=action,
            entity_id=cb.job if cb else None,
            result="requested",
        )
    await session.commit()
    if action == "open":
        await wizard._show_jobs(event, state, owner, page=0, selecting=False)
    elif action == "input":
        await wizard.installer_input(event, state)
    elif action == "preset":
        try:
            job = await jobs.create_draft(owner, owner)
        except (ValueError, LookupError) as error:
            if isinstance(error, InstallError) and error.step == "permission":
                raise
            if isinstance(error, InstallError) and error.step == "panel":
                raise HTTPException(409, str(error)) from None
            raise HTTPException(
                409, "Проверьте подключение панели Remnawave и её доступность в настройках бота."
            ) from None
        if choice.startswith("cdn_"):
            job = await wizard._save(job, owner, {"transport": choice}, state)
        await wizard._step(event, state, job, "cascade_type" if choice == "cascade" else "1")
    else:
        await wizard.installer_action(event, cb, state)
    context = await state.get_data()
    current = await state.get_state()
    if "actions" not in event.view:
        raise HTTPException(409, "Обновите список установок")
    event.view.setdefault("kind", "wizard")
    if event.view["kind"] == "wizard" and context.get("job_id"):
        job = await jobs.get_job(context["job_id"], owner)
        event.view["node"] = node(await wizard._effective_job(job, state))
        if job["status"] == "draft":
            event.targets.add(job["id"])
            event.targets.update(
                v for k, v in (job.get("cascade_pair") or {}).items() if k in {"entry_id", "exit_id"} and v
            )
    event.view["step"] = context.get("wizard_step") or context.get("step")
    if current and context.get("field"):
        code = context["field"]
        sensitive = current == wizard.RemnaInstallState.secret.state
        fields = wizard.SECRET_FIELDS if sensitive else {**wizard.FIELDS, **wizard.SHAPING_FIELDS}
        event.view["field"] = {
            "code": code,
            "title": fields.get(code, ("", "Значение"))[1],
            "secret": sensitive,
            "file": code in {"pk", "ya", "pc"},
        }
        event.choices["input"] = "input"
        if (
            code == "pw"
            and context.get("step") == "1"
            and not context.get("access_recovery")
            and any(a["action"] == "step" and "SSH" in a["label"] for a in event.view["actions"])
        ):
            event.choices["keys"] = wizard.InstallCallback(action="step", job=context["job_id"], value="server").pack()
            event.view["actions"].insert(
                0, {"id": "keys", "action": "step", "label": "SSH-ключ и проверка подключения", "confirm": False}
            )
    versions = await revisions(session, owner, list(event.targets))
    event.view["screen"] = await run_io(
        store_screen, binding, {"data": context, "state": current, "choices": event.choices, "versions": versions}
    )
    return event.view


@router.post("")
async def installer(
    request: Request, response: Response, identity=Depends(verify_identity_admin), session=Depends(get_session)
):
    """Открывает установки или выполняет одно действие полного администратора."""
    await require_full_admin(session, identity)
    auth = getattr(request.state, "auth_session", None)
    if (
        not auth
        or auth.identity_id != identity.id
        or request.headers.get("x-remna-installer") != "1"
        or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
    ):
        raise HTTPException(403, "Откройте установщик из веб-админки")
    if not identity.tg_id or identity.tg_id <= 0:
        raise HTTPException(403, "Для доступа к своим установкам привяжите Telegram администратора")
    response.headers["Cache-Control"] = "private, no-store"
    binding = hashlib.sha256(f"{auth.id}:{identity.id}:{identity.tg_id}".encode()).hexdigest()
    data = await read_request(request)
    try:
        return await advance(identity.tg_id, binding, data, session, identity.id)
    except InstallError as exc:
        if exc.step == "permission":
            raise HTTPException(403, "Нет доступа к установкам Remnawave") from None
        raise HTTPException(409, "Не удалось открыть установку. Проверьте настройки Remnawave.") from None
    except (OSError, ValueError):
        raise HTTPException(409, "Не удалось обработать шаг. Откройте список заново.") from None
