import asyncio
import copy
import hashlib
import hmac
import html
import ipaddress
import json
import re
import secrets as token_secrets
import time
import uuid

from contextlib import AsyncExitStack, suppress
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from database.db import async_session_maker
from database.models import RemnawaveInstall

from .naming import node_name_from_host
from .progress import build_progress, job_actions, job_status_text
from .types import (
    DELETABLE_STATUSES,
    ENTRY_ROLES,
    EXIT_ROLES,
    NODE_IMAGE,
    TCP_REALITY_TRANSPORTS,
    AccessRecoveryError,
    InstallError,
    InstallSpec,
    InstallWaitingError,
    needs_certificate,
)
from .vault import vault


_SECRET_FIELDS = {
    "ssh_password",
    "ssh_private_key",
    "ssh_key_passphrase",
    "vk_token",
    "vk_username",
    "vk_password",
    "vk_user_domain",
    "yandex_key",
    "psiphon_config",
}
_ACTIVE = {"queued", "running", "waiting_dns", "cancel_requested"}
_STAGES = (
    "keys",
    "panel_profile",
    "panel_node",
    "docker",
    "addons",
    "verify",
    "cdn",
    "panel_squad",
    "chain_verify",
    "panel_host",
)
_LEASE_SECONDS = 120
_DELETION_KEY = token_secrets.token_bytes(32)
MAX_BULK_DELETE = 100


async def _authorize(owner_id: int) -> None:
    """Проверяет действующие права без кеша старого администратора."""
    from filters.admin import get_admin_context
    from filters.permissions import PERM_SETTINGS

    is_admin, is_super, permissions = await get_admin_context(owner_id, fresh=True)
    if not is_admin or not (is_super or PERM_SETTINGS in permissions):
        raise InstallError("permission", "Нет доступа к настройкам Remnawave", retryable=False)


async def _row(session, job_id: str, owner_id: int | None = None, *, lock: bool = False):
    """Загружает задачу только её владельцу."""
    if not isinstance(job_id, str) or not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ValueError("Некорректный номер установки")
    query = select(RemnawaveInstall).where(RemnawaveInstall.id == job_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = (await session.execute(query)).scalar_one_or_none()
    if row is None or (owner_id is not None and row.owner_id != owner_id):
        raise InstallError("permission", "Установка не найдена или принадлежит другому администратору", retryable=False)
    return row


def _view(row, *, include_credentials: bool = True) -> dict:
    """Отдаёт интерфейсу только несекретные поля."""
    from .attachment import public_attachment

    pending = None
    artifacts = {}
    artifacts_known = not bool(row.encrypted_artifacts)
    access_recovery_required = False
    credential_fields = []
    try:
        if row.encrypted_artifacts:
            artifacts = vault.open(row.id, row.encrypted_artifacts)
            artifacts_known = True
            pending = artifacts.get("edit", {}).get("after")
    except AccessRecoveryError:
        access_recovery_required = True
    except InstallError:
        pass
    chain = artifacts.get("chain_verification") or {}
    if chain.get("fingerprint") != row.fingerprint:
        chain = {}
    if (
        include_credentials
        and row.encrypted_secrets
        and (not row.secrets_expire_at or row.secrets_expire_at > datetime.utcnow())
    ):
        try:
            secrets = vault.open(row.id, row.encrypted_secrets)
            credential_fields = sorted(name for name in _SECRET_FIELDS if secrets.get(name))
        except AccessRecoveryError:
            access_recovery_required = True
        except InstallError:
            pass
    return {
        "id": row.id,
        "status": "pause_requested" if row.pause_requested else row.status,
        "stage": row.stage,
        "params": copy.deepcopy(row.params or {}),
        "pending_params": copy.deepcopy(pending),
        "cascade_pair": copy.deepcopy(artifacts.get("cascade_pair") or {}),
        "extra_exit_for": artifacts.get("extra_exit_for", ""),
        "extra_exit_attachment": public_attachment(artifacts),
        "haproxy": {
            key: artifacts["haproxy"][key]
            for key in ("exit_install_id", "name", "address", "port", "squad_uuid")
            if key in artifacts.get("haproxy", {})
        },
        "chain_verification": {
            "status": chain.get("status"),
            "checked_at": chain.get("checked_at"),
            "routes": [
                {
                    key: route[key]
                    for key in ("name", "client_port", "exit_address", "status", "observed_exit_ip")
                    if key in route
                }
                for route in chain.get("routes", [])
                if isinstance(route, dict)
            ],
        },
        "deletion": _deleting(row, artifacts),
        "deletion_requires_credentials": _deletion_requires_credentials(artifacts),
        "can_delete": _idle_deletable(row),
        "has_panel_changes": _has_panel_changes(row, artifacts, unknown=not artifacts_known),
        "has_cloud_resources": bool(
            artifacts.get("cloud")
            or artifacts.get("cloud_pending")
            or any(
                item.get("kind") == "cloud"
                for item in artifacts.get("retained_resources", [])
                if isinstance(item, dict)
            )
        ),
        "cloud_providers": sorted({
            item.get("provider")
            for item in [
                artifacts.get("cloud"),
                (artifacts.get("cloud_pending") or {}).get("state"),
                *artifacts.get("retained_resources", []),
            ]
            if isinstance(item, dict) and item.get("provider") in {"vk", "yandex"}
        }),
        "resources": {
            **{key: artifacts[key] for key in ("profile_uuid", "node_uuid", "host_uuid") if artifacts.get(key)},
            "cdn": {
                key: artifacts.get("cloud", {}).get(key)
                for key in (
                    "provider",
                    "domain",
                    "origin_domain",
                    "resource_id",
                    "origin_group_id",
                    "certificate_id",
                    "project_id",
                    "ready",
                )
                if key in artifacts.get("cloud", {})
            },
        },
        "retained_resources": [
            {
                key: item[key]
                for key in (
                    "kind",
                    "provider",
                    "domain",
                    "origin_domain",
                    "resource_id",
                    "origin_group_id",
                    "certificate_id",
                    "folder_id",
                    "project_id",
                    "status",
                )
                if key in item
            }
            for item in artifacts.get("retained_resources", [])
        ],
        "logs": list(row.logs or []),
        "dns_records": copy.deepcopy(row.dns_records or []),
        "error": row.error,
        "retryable": row.retryable,
        "progress_message_id": row.progress_message_id,
        "progress": build_progress(
            "pause_requested" if row.pause_requested else row.status,
            row.stage,
            artifacts,
            _STAGES,
            row.params or {},
        ),
        "has_credentials": bool(credential_fields),
        "credential_fields": credential_fields,
        "access_recovery_required": access_recovery_required,
    }


def _secrets(value: dict) -> dict:
    """Ограничивает секретные поля и размер загружаемых ключей."""
    if not isinstance(value, dict) or set(value) - _SECRET_FIELDS:
        raise ValueError("Неизвестное секретное поле")
    result = {}
    for key, item in value.items():
        if key in {"yandex_key", "psiphon_config"} and isinstance(item, dict):
            item = json.dumps(item)
        if not isinstance(item, str) or len(item.encode()) > 128_000:
            raise ValueError("Секрет должен быть текстом размером до 128 КБ")
        if key in {"vk_username", "vk_user_domain"}:
            item = item.strip()
            if not item or len(item) > 255 or any(ord(char) < 32 or ord(char) == 127 for char in item):
                raise ValueError("Логин и домен пользователя VK должны быть строками до 255 символов")
        if key in {"vk_password", "vk_token"} and item and not item.strip():
            raise ValueError("Пароль или токен VK Cloud не должен состоять только из пробелов")
        result[key] = item
    return result


def _redact(value: str, secrets: dict, artifacts: dict) -> str:
    """Удаляет значения ключей и управляющие символы из статуса."""
    value = str(value)
    sensitive = []

    def collect(obj, private=False):
        if isinstance(obj, dict):
            for key, item in obj.items():
                collect(
                    item,
                    private
                    or any(
                        word in str(key).lower()
                        for word in ("secret", "token", "password", "private", "credential", "uuid")
                    ),
                )
        elif isinstance(obj, list):
            for item in obj:
                collect(item, private)
        elif private and isinstance(obj, str) and obj:
            sensitive.extend([obj, *obj.splitlines()])
            try:
                nested = json.loads(obj)
            except (ValueError, TypeError):
                return
            if isinstance(nested, dict | list):
                collect(nested, True)

    collect(secrets, True)
    collect(artifacts)
    for secret in sorted(set(sensitive) - {""}, key=len, reverse=True):
        value = value.replace(secret, "[скрыто]")
    value = re.sub(r"(?i)(bearer\s+|(?:password|token|secret|private_key)\s*[:=]\s*)\S+", r"\1[скрыто]", value)
    return "".join(char for char in value if char >= " " or char == "\n")[:512]


async def _pair_rows(session, row, *, lock: bool = False) -> list:
    """Проверяет сохранённую пару и блокирует её в едином порядке."""
    try:
        pair = vault.open(row.id, row.encrypted_artifacts).get("cascade_pair") or {}
    except InstallError:
        pair = {}
    if not pair:
        return [await _row(session, row.id, row.owner_id, lock=True)] if lock else [row]
    if not isinstance(pair, dict):
        raise ValueError("Связь серверов каскада повреждена")
    identifiers = [pair.get("entry_id"), pair.get("exit_id")]
    if (
        any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value) for value in identifiers)
        or row.id not in identifiers
        or len(set(identifiers)) != 2
    ):
        raise ValueError("Связь серверов каскада повреждена")
    if lock:
        for identifier in sorted(identifiers):
            await _row(session, identifier, row.owner_id, lock=True)
    rows = [await _row(session, identifier, row.owner_id) for identifier in identifiers]
    for item, role in zip(rows, ("haproxy_entry", "haproxy_exit"), strict=True):
        if (
            vault.open(item.id, item.encrypted_artifacts).get("cascade_pair") != pair
            or item.params.get("role") != role
            or item.params.get("panel_ref") != row.params.get("panel_ref")
        ):
            raise ValueError("Параметры связанного сервера каскада изменились")
    return rows


async def _unlink_pair(session, row) -> None:
    """Снимает связь с удаляемой установкой без удаления второго сервера."""
    for other in await _pair_rows(session, row):
        if other.id != row.id:
            artifacts = vault.open(other.id, other.encrypted_artifacts)
            artifacts.pop("cascade_pair", None)
            other.encrypted_artifacts = vault.seal(other.id, artifacts)


def _validate_cascade_addresses(entry: InstallSpec, exit_spec: InstallSpec) -> None:
    """Проверяет отдельные адреса связи входа и выхода."""
    source = ipaddress.ip_address(entry.transit_address())
    target = ipaddress.ip_address(exit_spec.transit_address())
    if source == target:
        raise ValueError("Для связи входа и выхода каскада нужны разные IP")
    if (entry.cascade_address or entry.role == "haproxy_entry") and (source.version != target.version):
        raise ValueError("Для связи между нодами укажите на входе и выходе IP одной версии: IPv4 или IPv6")


async def create_draft(owner_id: int, chat_id: int, panel_ref: str = "", *, entry_job_id: str = "") -> dict:
    """Создаёт черновик установки без сетевых изменений."""
    await _authorize(owner_id)
    if entry_job_id:
        async with async_session_maker() as session:
            entry = await _row(session, entry_job_id, owner_id, lock=True)
            _not_deleting(entry)
            if entry.status != "draft" or entry.params.get("role") != "haproxy_entry":
                raise ValueError("Сначала заполните черновик входного сервера HAProxy")
            if panel_ref and panel_ref != entry.params.get("panel_ref"):
                raise ValueError("Оба сервера каскада должны использовать одну панель")
            paired = await _pair_rows(session, entry)
            if len(paired) == 2:
                return _view(paired[1])
            if entry.params.get("exit_install_id"):
                raise ValueError("Для входа уже выбран установленный выход каскада")
            address = InstallSpec.from_dict(entry.params, complete=False).transit_address()
            address = str(ipaddress.ip_address(address))
            job_id = uuid.uuid4().hex
            pair = {"entry_id": entry.id, "exit_id": job_id}
            params = InstallSpec.from_dict(
                {
                    "panel_ref": entry.params["panel_ref"],
                    "role": "haproxy_exit",
                    "transport": "vless_tcp_selfsteal",
                    "client_port": 9443,
                    "haproxy_sources": [address],
                    "panel_sources": entry.params.get("panel_sources") or [],
                    "trusted_ssh_sources": entry.params.get("trusted_ssh_sources") or [],
                },
                complete=False,
            ).to_dict()
            artifacts = vault.open(entry.id, entry.encrypted_artifacts)
            artifacts["cascade_pair"] = pair
            entry.encrypted_artifacts = vault.seal(entry.id, artifacts)
            row = RemnawaveInstall(
                id=job_id,
                owner_id=owner_id,
                chat_id=chat_id,
                params=params,
                logs=[],
                dns_records=[],
                encrypted_artifacts=vault.seal(job_id, {"cascade_pair": pair}),
            )
            session.add(row)
            await session.flush()
            result = _view(row)
            await session.commit()
            return result
    if panel_ref:
        defaults = {"panel_ref": panel_ref}
    else:
        from .panel import get_install_defaults

        defaults = await get_install_defaults()
        if (
            not isinstance(defaults, dict)
            or not isinstance(defaults.get("panel_ref"), str)
            or not defaults["panel_ref"]
        ):
            raise ValueError("Не удалось определить настроенную панель Remnawave")
    job_id = uuid.uuid4().hex
    params = InstallSpec.from_dict(defaults, complete=False).to_dict()
    async with async_session_maker() as session:
        row = RemnawaveInstall(id=job_id, owner_id=owner_id, chat_id=chat_id, params=params, logs=[], dns_records=[])
        session.add(row)
        await session.flush()
        result = _view(row)
        await session.commit()
    return result


async def create_extra_exit_draft(entry_job_id: str, owner_id: int, chat_id: int) -> dict:
    """Создаёт отдельный выход без изменения работающего входа."""
    await _authorize(owner_id)
    async with async_session_maker() as session:
        entry = await _row(session, entry_job_id, owner_id, lock=True)
        _not_deleting(entry)
        _editable(entry)
        vault.open(entry.id, entry.encrypted_artifacts)
        vault.open(entry.id, entry.encrypted_secrets)
        spec = InstallSpec.from_dict(entry.params)
        if spec.role != "haproxy_entry":
            raise ValueError("Дополнительный выход HAProxy создаётся из карточки входа HAProxy")
        if not spec.squad_uuid:
            raise ValueError("Сначала выберите основной выход с клиентским сквадом")
        drafts = (
            await session.execute(
                select(RemnawaveInstall).where(
                    RemnawaveInstall.owner_id == owner_id,
                    RemnawaveInstall.status == "draft",
                )
            )
        ).scalars()
        for draft in drafts:
            if draft.id == entry.id:
                continue
            try:
                saved = vault.open(draft.id, draft.encrypted_artifacts)
            except AccessRecoveryError:
                continue
            if saved.get("extra_exit_for") == entry.id:
                candidate = InstallSpec.from_dict(draft.params, complete=False)
                if (
                    candidate.role == "haproxy_exit"
                    and candidate.panel_ref == spec.panel_ref
                    and candidate.squad_uuid == spec.squad_uuid
                    and not saved.get("cascade_pair")
                    and not _deleting(draft, saved)
                    and any(
                        ipaddress.ip_address(spec.transit_address()) in ipaddress.ip_network(source)
                        for source in candidate.haproxy_sources
                    )
                    and (
                        not candidate.cascade_address
                        or ipaddress.ip_address(candidate.cascade_address).version
                        == ipaddress.ip_address(spec.transit_address()).version
                    )
                ):
                    return _view(draft)
        params = InstallSpec.from_dict(
            {
                "panel_ref": spec.panel_ref,
                "role": "haproxy_exit",
                "transport": "vless_tcp_selfsteal",
                "client_port": 9443,
                "squad_uuid": spec.squad_uuid,
                "haproxy_sources": [spec.transit_address()],
                "panel_sources": spec.panel_sources,
                "trusted_ssh_sources": spec.trusted_ssh_sources,
            },
            complete=False,
        ).to_dict()
        identifier = uuid.uuid4().hex
        row = RemnawaveInstall(
            id=identifier,
            owner_id=owner_id,
            chat_id=chat_id,
            params=params,
            logs=[],
            dns_records=[],
            encrypted_artifacts=vault.seal(identifier, {"extra_exit_for": entry.id}),
        )
        session.add(row)
        await session.flush()
        result = _view(row)
        await session.commit()
        return result


async def prepare_extra_exit_attachment(job_id: str, owner_id: int) -> dict:
    """Готовит автоматическое подключение выхода для сводки установщика."""
    from .attachment import prepare_attachment

    return await prepare_attachment(job_id, owner_id, globals())


async def update_draft(job_id: str, owner_id: int, *, params: dict | None = None, secrets: dict | None = None) -> dict:
    """Сохраняет параметры черновика и отдельно шифрует секреты."""
    await _authorize(owner_id)
    async with async_session_maker() as session:
        row = await _assignment_row(session, job_id, owner_id, params)
        _not_deleting(row)
        if params is not None:
            if row.status != "draft":
                raise ValueError("После запуска используйте «Изменить настройки» и предварительный просмотр")
            spec = InstallSpec.from_dict({**row.params, **params}, complete=False)
            await _guard_extra_exit_configuration(session, row, spec)
            paired = await _pair_rows(session, row)
            if len(paired) == 2:
                entry, exit_row = paired
                expected = "haproxy_entry" if row.id == entry.id else "haproxy_exit"
                other = exit_row if row.id == entry.id else entry
                if spec.role != expected or spec.panel_ref != other.params.get("panel_ref"):
                    raise ValueError("Тип и панель связанной пары каскада менять нельзя")
                if spec.address and spec.address == other.params.get("address"):
                    raise ValueError("Для входа и выхода каскада нужны разные серверы")
                if row.id == entry.id and spec.exit_install_id:
                    raise ValueError("Выход новой пары назначается при запуске каскада")
                previous_spec = InstallSpec.from_dict(row.params, complete=False)
                if row.id == entry.id and spec.transit_address() != previous_spec.transit_address():
                    if exit_row.status != "draft":
                        raise ValueError("Выход уже запущен; IP связи входного сервера менять нельзя")
                    previous = str(ipaddress.ip_network(previous_spec.transit_address(), strict=False))
                    sources = [value for value in exit_row.params.get("haproxy_sources", []) if value != previous]
                    exit_row.params = InstallSpec.from_dict(
                        {
                            **exit_row.params,
                            "haproxy_sources": [*sources, spec.transit_address()],
                        },
                        complete=False,
                    ).to_dict()
            await _guard_exit_reference(session, row, spec)
            row.params, row.address = spec.to_dict(), spec.address
        if secrets is not None:
            if row.status in {"running", "cancel_requested", "canceled"}:
                raise ValueError("Дождитесь остановки операции перед обновлением ключей")
            previous = vault.open(row.id, row.encrypted_secrets) if row.encrypted_secrets else {}
            previous.update(_secrets(secrets))
            row.encrypted_secrets = vault.seal(row.id, previous)
            row.secrets_expire_at = datetime.utcnow() + timedelta(days=30 if row.fingerprint else 1)
        row.updated_at = datetime.utcnow()
        await session.commit()
        return _view(row)


async def get_job(job_id: str, owner_id: int) -> dict:
    """Возвращает безопасную карточку установки."""
    from .attachment import enrich_attachment

    await _authorize(owner_id)
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id)
        view = _view(row)
        if view.get("extra_exit_attachment", {}).get("status") == "queued":
            return await enrich_attachment(
                session, view, vault.open(row.id, row.encrypted_artifacts), owner_id, globals()
            )
        return view


async def bind_progress_message(
    job_id: str, owner_id: int, message_id: int | None, *, chat_id: int | None = None
) -> dict:
    """Привязывает фоновое обновление к открытой карточке установки."""
    await _authorize(owner_id)
    if message_id is not None and (type(message_id) is not int or message_id <= 0):
        raise ValueError("Некорректный номер сообщения установки")
    if chat_id is not None and (type(chat_id) is not int or chat_id == 0):
        raise ValueError("Некорректный номер чата установки")
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id, lock=True)
        row.progress_message_id = message_id
        if message_id is not None and chat_id is not None:
            row.chat_id = chat_id
        await session.commit()
        return _view(row)


async def list_jobs(owner_id: int, *, exits_only: bool = False) -> list[dict]:
    """Показывает установки текущего администратора."""
    await _authorize(owner_id)
    async with async_session_maker() as session:
        query = select(RemnawaveInstall).where(RemnawaveInstall.owner_id == owner_id)
        if exits_only:
            query = query.where(
                RemnawaveInstall.params["role"].as_string().in_(EXIT_ROLES),
                RemnawaveInstall.status.in_({"succeeded", "warning"}),
            )
        rows = (
            await session.execute(query.order_by(RemnawaveInstall.created_at.desc(), RemnawaveInstall.id.desc()))
        ).scalars()
        return [_view(row) for row in rows]


async def list_jobs_page(owner_id: int, *, page: int = 0, page_size: int = 8) -> dict:
    """Показывает страницу установок и общее число записей."""
    await _authorize(owner_id)
    if type(page) is not int or page < 0 or type(page_size) is not int or not 1 <= page_size <= 30:
        raise ValueError("Некорректная страница списка установок")
    async with async_session_maker() as session:
        condition = RemnawaveInstall.owner_id == owner_id
        total = (
            await session.execute(select(func.count()).select_from(RemnawaveInstall).where(condition))
        ).scalar_one()
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages - 1)
        rows = (
            await session.execute(
                select(RemnawaveInstall)
                .where(condition)
                .order_by(RemnawaveInstall.created_at.desc(), RemnawaveInstall.id.desc())
                .offset(page * page_size)
                .limit(page_size)
            )
        ).scalars()
        return {"items": [_view(row) for row in rows], "page": page, "pages": pages, "total": total}


async def _snapshot(job_id: str, owner_id: int | None = None, *, include_secrets: bool = True) -> dict:
    """Читает закрытый снимок вне длительной транзакции."""
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id)
        secrets = vault.open(row.id, row.encrypted_secrets) if include_secrets else {}
        if row.secrets_expire_at and row.secrets_expire_at <= datetime.utcnow():
            secrets = {}
        return {
            **_view(row, include_credentials=include_secrets),
            "owner_id": row.owner_id,
            "chat_id": row.chat_id,
            "fingerprint": row.fingerprint,
            "secrets": secrets,
            "artifacts": vault.open(row.id, row.encrypted_artifacts),
        }


def _ssh_state(row) -> dict:
    """Фиксирует состояние, запрещающее устаревшее сохранение SSH-ключа."""
    return {
        name: copy.deepcopy(getattr(row, name))
        for name in (
            "params",
            "owner_id",
            "status",
            "lease_token",
            "lease_until",
            "pause_requested",
            "fingerprint",
            "encrypted_artifacts",
            "encrypted_secrets",
            "secrets_expire_at",
        )
    }


def _ssh_setup_snapshot(row, *, include_secrets: bool = True) -> dict:
    """Снимает параметры и доступы перед обращением к SSH."""
    secrets = {}
    if include_secrets and (not row.secrets_expire_at or row.secrets_expire_at > datetime.utcnow()):
        secrets = vault.open(row.id, row.encrypted_secrets)
    return {
        "guard": _ssh_state(row),
        "params": copy.deepcopy(row.params),
        "artifacts": vault.open(row.id, row.encrypted_artifacts),
        "secrets": secrets,
    }


async def _read_ssh_setup(job_id: str, owner_id: int, *, include_secrets: bool = True) -> dict:
    """Читает остановленную установку без длительной блокировки."""
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id)
        _editable(row)
        return _ssh_setup_snapshot(row, include_secrets=include_secrets)


def _ssh_endpoint(spec: InstallSpec) -> tuple[str, int]:
    """Приводит адрес SSH к единому виду."""
    try:
        return str(ipaddress.ip_address(spec.address.strip())), spec.ssh_port
    except (ValueError, AttributeError) as error:
        raise ValueError("Сначала укажите IP сервера") from error


def _ssh_setup_spec(snapshot: dict, params: dict | None, *, complete: bool = False, reset: bool = False) -> InstallSpec:
    """Сохраняет доверие к известному ключу того же сервера."""
    visible = snapshot["artifacts"].get("edit", {}).get("after") or snapshot["params"]
    spec = InstallSpec.from_dict({**visible, **(params or {})}, complete=complete)
    spec.address, spec.ssh_port = _ssh_endpoint(spec)
    if snapshot["artifacts"].get("profile_uuid") and spec.address != snapshot["params"].get("address"):
        raise ValueError("Перенос на другой IP выполняется отдельной установкой")
    if not reset and not spec.host_fingerprint:
        for source in (visible, snapshot["params"]):
            previous = InstallSpec.from_dict(source, complete=False)
            if previous.address:
                with suppress(ValueError):
                    if _ssh_endpoint(previous) == _ssh_endpoint(spec) and previous.host_fingerprint:
                        spec.host_fingerprint = previous.host_fingerprint
                        break
    return spec


async def _resolve_ssh_pin(spec: InstallSpec, *, verify: bool = False, reset: bool = False) -> None:
    """Запоминает первый ключ и проверяет ранее сохранённый до авторизации."""
    from .remote import RemoteServer

    if spec.host_fingerprint and not verify and not reset:
        return
    if spec.host_fingerprint and verify and not reset:
        fingerprint = await RemoteServer.fingerprint(spec.address, spec.ssh_port, expected=spec.host_fingerprint)
    else:
        fingerprint = await RemoteServer.fingerprint(spec.address, spec.ssh_port)
    if not isinstance(fingerprint, str) or not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", fingerprint):
        raise InstallError("ssh", "Не удалось получить корректный SSH-ключ сервера")
    if not reset and spec.host_fingerprint and spec.host_fingerprint != fingerprint:
        raise InstallError(
            "ssh_host_key", "SSH-ключ сервера изменился. Проверьте сервер и подтвердите замену ключа", retryable=False
        )
    spec.host_fingerprint = fingerprint


def _check_ssh_setup(row, snapshot: dict) -> None:
    """Отклоняет результат проверки после изменения установки."""
    _editable(row)
    if _ssh_state(row) != snapshot["guard"]:
        raise ValueError("Параметры или состояние установки изменились. Повторите проверку SSH")


def _save_draft_ssh_pin(row, spec: InstallSpec) -> None:
    """Сохраняет ключ только у текущего адреса черновика."""
    if (
        row.status == "draft"
        and row.params.get("address")
        and _ssh_endpoint(InstallSpec.from_dict(row.params, complete=False)) == _ssh_endpoint(spec)
    ):
        row.params = {**row.params, "host_fingerprint": spec.host_fingerprint}
        row.updated_at = datetime.utcnow()


async def inspect_host_key(job_id: str, owner_id: int, *, params: dict | None = None) -> dict:
    """Показывает ключ сервера без авторизации и сохранения."""
    await _authorize(owner_id)
    snapshot = await _read_ssh_setup(job_id, owner_id, include_secrets=False)
    spec = _ssh_setup_spec(snapshot, params)
    previous = spec.host_fingerprint
    try:
        await _resolve_ssh_pin(spec, verify=True)
    except InstallError as error:
        if error.step != "ssh_host_key":
            raise
        await _resolve_ssh_pin(spec, reset=True)
    await _authorize(owner_id)
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id, lock=True)
        _check_ssh_setup(row, snapshot)
    return {"fingerprint": spec.host_fingerprint, "previous_fingerprint": previous, "params": spec.to_dict()}


def _save_confirmed_ssh_pin(row, spec: InstallSpec, artifacts: dict) -> bool:
    """Сохраняет подтверждённый ключ только для прежнего адреса SSH."""
    if not row.params.get("address") or _ssh_endpoint(
        InstallSpec.from_dict(row.params, complete=False)
    ) != _ssh_endpoint(spec):
        return False
    if row.fingerprint and InstallSpec.from_dict(row.params).fingerprint() != row.fingerprint:
        raise InstallError("snapshot", "Параметры установки не совпадают с сохранённым снимком", retryable=False)
    row.params = {**row.params, "host_fingerprint": spec.host_fingerprint}
    if row.fingerprint:
        row.fingerprint = InstallSpec.from_dict(row.params).fingerprint()
    edit = artifacts.get("edit")
    if isinstance(edit, dict):
        changed = False
        for name in ("before", "after"):
            params = edit.get(name)
            if not isinstance(params, dict):
                continue
            with suppress(ValueError):
                if _ssh_endpoint(InstallSpec.from_dict(params, complete=False)) == _ssh_endpoint(spec):
                    edit[name] = {**params, "host_fingerprint": spec.host_fingerprint}
                    changed = True
        if changed:
            row.encrypted_artifacts = vault.seal(row.id, artifacts)
    row.updated_at = datetime.utcnow()
    return True


async def reset_host_key(job_id: str, owner_id: int, *, fingerprint: str, params: dict | None = None) -> dict:
    """Закрепляет показанный владельцу ключ после повторной проверки."""
    await _authorize(owner_id)
    if not isinstance(fingerprint, str) or not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", fingerprint):
        raise InstallError("ssh_host_key", "Сначала заново откройте подтверждение SSH-ключа сервера", retryable=False)
    snapshot = await _read_ssh_setup(job_id, owner_id, include_secrets=False)
    spec = _ssh_setup_spec(snapshot, params, reset=True)
    spec.host_fingerprint = fingerprint
    try:
        await _resolve_ssh_pin(spec, verify=True)
    except InstallError as error:
        if error.step != "ssh_host_key":
            raise
        raise InstallError(
            "ssh_host_key",
            "SSH-ключ изменился после показа. Проверьте сервер и откройте подтверждение заново",
            retryable=False,
        ) from error
    await _authorize(owner_id)
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id, lock=True)
        _check_ssh_setup(row, snapshot)
        persisted = _save_confirmed_ssh_pin(row, spec, snapshot["artifacts"])
        await session.commit()
    return {
        "fingerprint": spec.host_fingerprint,
        "trusted": True,
        "authenticated": False,
        "params": spec.to_dict(),
        "persisted": persisted,
    }


async def probe_host(job_id: str, owner_id: int, *, params: dict | None = None) -> dict:
    """Запоминает первый ключ и проверяет доступ к серверу."""
    from .remote import (
        RemoteServer,
        owner_id as remote_owner_id,
        preflight,
    )

    await _authorize(owner_id)
    snapshot = await _read_ssh_setup(job_id, owner_id)
    spec = _ssh_setup_spec(snapshot, params)
    if snapshot["artifacts"].get("profile_uuid") or snapshot["artifacts"].get("remote_deployed"):
        spec._owner_id = snapshot["artifacts"].get("remote_owner_id") or remote_owner_id(
            InstallSpec.from_dict(snapshot["params"], complete=False)
        )
    await _resolve_ssh_pin(spec, verify=True)
    await _authorize(owner_id)
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id, lock=True)
        _check_ssh_setup(row, snapshot)
        _save_draft_ssh_pin(row, spec)
        await session.commit()
    result = {"fingerprint": spec.host_fingerprint, "trusted": True, "authenticated": False, "params": spec.to_dict()}
    if snapshot["secrets"].get("ssh_password") or snapshot["secrets"].get("ssh_private_key"):
        async with RemoteServer(spec, snapshot["secrets"]) as remote:
            try:
                result.update(await preflight(remote, spec))
            except InstallError as error:
                raise InstallError(
                    error.step,
                    "Подключение и вход по SSH выполнены. Проверка готовности сервера: " + error.message,
                    retryable=error.retryable,
                ) from error
        result["authenticated"] = True
    return result


async def _recovery_snapshot(job_id: str, owner_id: int) -> dict:
    """Читает доступные сведения без замены потерянного ключа."""
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id)
        _editable(row)
        artifacts, secrets = None, {}
        try:
            artifacts = vault.open(row.id, row.encrypted_artifacts)
        except AccessRecoveryError:
            pass
        if artifacts is None and row.status not in {"succeeded", "warning"}:
            raise InstallError(
                "recovery",
                "Для незавершённой установки сначала нужно проверить выполненные этапы; сервер не изменён",
                retryable=False,
            )
        if not row.secrets_expire_at or row.secrets_expire_at > datetime.utcnow():
            with suppress(AccessRecoveryError):
                secrets = vault.open(row.id, row.encrypted_secrets)
        return {
            "id": row.id,
            "owner_id": row.owner_id,
            "status": row.status,
            "params": copy.deepcopy(row.params),
            "guard": _ssh_state(row),
            "artifacts": artifacts,
            "secrets": secrets,
        }


async def prepare_recovery_key(job_id: str, owner_id: int, *, private_key: str) -> str:
    """Шифрует временный ключ без изменения установленной ноды."""
    await _authorize(owner_id)
    await _recovery_snapshot(job_id, owner_id)
    values = _secrets({"ssh_private_key": private_key})
    if not private_key.strip():
        raise ValueError("Отправьте приватный SSH-ключ")
    return vault.seal(job_id, {"recovery_credentials": values, "expires_at": time.time() + 900})


async def recover_access(job_id: str, owner_id: int, *, secrets_patch: dict, credential_envelope: str = "") -> dict:
    """Восстанавливает доступ и привязки после проверки работающей ноды."""
    from .recovery import recover_artifacts
    from .remote import RemoteServer

    await _authorize(owner_id)
    if not isinstance(secrets_patch, dict) or set(secrets_patch) - {
        "ssh_password",
        "ssh_private_key",
        "ssh_key_passphrase",
    }:
        raise ValueError("Для восстановления введите только SSH-доступ")
    snapshot = await _recovery_snapshot(job_id, owner_id)
    spec = InstallSpec.from_dict(snapshot["params"], complete=snapshot["status"] != "draft")
    if snapshot["guard"]["fingerprint"] and spec.fingerprint() != snapshot["guard"]["fingerprint"]:
        raise InstallError("recovery", "Параметры установки изменились; сервер не изменён", retryable=False)
    credentials = copy.deepcopy(snapshot["secrets"])
    if credential_envelope:
        temporary = vault.open(job_id, credential_envelope)
        if temporary.get("expires_at", 0) < time.time():
            raise ValueError("Время ввода пароля ключа истекло. Отправьте ключ повторно")
        values = temporary.get("recovery_credentials")
        if not isinstance(values, dict) or set(values) != {"ssh_private_key"}:
            raise ValueError("Отправьте приватный SSH-ключ повторно")
        credentials.update(_secrets(values))
        credentials.pop("ssh_password", None)
    patch = _secrets(secrets_patch)
    if patch.get("ssh_password"):
        credentials.pop("ssh_private_key", None)
        credentials.pop("ssh_key_passphrase", None)
    elif patch.get("ssh_private_key"):
        credentials.pop("ssh_password", None)
        credentials.pop("ssh_key_passphrase", None)
    credentials.update(patch)
    if not (credentials.get("ssh_password") or credentials.get("ssh_private_key")):
        raise ValueError("Введите SSH-пароль или приватный ключ")
    await _resolve_ssh_pin(spec, verify=True)
    related = {}

    async def lookup(identifier: str) -> dict:
        """Проверяет принадлежность связанного выхода до чтения панели."""
        value = await _recovery_snapshot(identifier, owner_id)
        related[identifier] = value
        return {key: value[key] for key in ("id", "owner_id", "status", "params", "artifacts")}

    async with RemoteServer(spec, credentials) as remote:
        try:
            restored = await recover_artifacts(job_id, spec, snapshot["artifacts"], remote, lookup)
        except InstallError as error:
            error.ssh_authenticated = True
            raise
    await _authorize(owner_id)
    async with async_session_maker() as session:
        rows = {}
        for identifier in sorted({job_id, *related}):
            row = await _row(session, identifier, owner_id, lock=True)
            _check_ssh_setup(row, snapshot if identifier == job_id else related[identifier])
            rows[identifier] = row
        row = rows[job_id]
        if spec.host_fingerprint != row.params.get("host_fingerprint"):
            if row.fingerprint:
                raise InstallError("recovery", "SSH-ключ установленной ноды не был закреплён", retryable=False)
            row.params = {**row.params, "host_fingerprint": spec.host_fingerprint}
        row.encrypted_artifacts = vault.seal(row.id, restored)
        row.encrypted_secrets = vault.seal(row.id, credentials)
        row.secrets_expire_at = datetime.utcnow() + timedelta(days=30 if row.fingerprint else 1)
        row.updated_at = datetime.utcnow()
        await session.commit()
        return _view(row)


async def _guard_extra_exit_configuration(session, row, spec: InstallSpec) -> None:
    """Сохраняет совместимость нового выхода с выбранным входом."""
    artifacts = vault.open(row.id, row.encrypted_artifacts)
    identifier = artifacts.get("extra_exit_for")
    if not identifier:
        return
    parent = await _row(session, identifier, row.owner_id)
    _not_deleting(parent)
    entry = InstallSpec.from_dict(parent.params)
    if (
        entry.role != "haproxy_entry"
        or spec.role != "haproxy_exit"
        or spec.panel_ref != entry.panel_ref
        or spec.squad_uuid != entry.squad_uuid
    ):
        raise ValueError("Новый выход должен сохранять панель и клиентский сквад входной ноды")
    if spec.address and spec.address == entry.address:
        raise ValueError("Новый выход нужно устанавливать на отдельный сервер")
    if not any(
        ipaddress.ip_address(entry.transit_address()) in ipaddress.ip_network(source) for source in spec.haproxy_sources
    ):
        raise ValueError("В доступе нового выхода должен оставаться IP входной ноды")
    if spec.cascade_address:
        _validate_cascade_addresses(entry, spec)


async def _require_cascade_access(session, row, spec: InstallSpec) -> None:
    """Запрашивает доступы выходов до запуска изменений каскада."""
    if spec.role not in ENTRY_ROLES or spec.transport not in TCP_REALITY_TRANSPORTS:
        return
    for route in spec.cascade_specs():
        if not route.exit_install_id:
            continue
        target = await _row(session, route.exit_install_id, row.owner_id)
        if target.status not in {"succeeded", "warning"}:
            continue
        vault.open(target.id, target.encrypted_artifacts)
        secrets = vault.open(target.id, target.encrypted_secrets)
        if (
            not (secrets.get("ssh_password") or secrets.get("ssh_private_key"))
            or target.secrets_expire_at
            and target.secrets_expire_at <= datetime.utcnow()
        ):
            raise AccessRecoveryError(target.id)


async def start_job(
    job_id: str, owner_id: int, message_id: int | None = None, *, attachment_token: str | None = None
) -> dict:
    """Ставит подтверждённую установку в устойчивую очередь."""
    from .attachment import (
        preflight_attachment_start,
        require_attachment_token,
        start_prepared_attachment_retry,
        validate_attachment_start,
    )

    await _authorize(owner_id)
    await require_attachment_token(job_id, owner_id, attachment_token, globals())
    attachment_retry = await start_prepared_attachment_retry(job_id, owner_id, globals(), attachment_token)
    if attachment_retry is not None:
        return attachment_retry
    async with async_session_maker() as session:
        requested = await _row(session, job_id, owner_id)
        rows = await _pair_rows(session, requested)
        entry = rows[0]
        _not_deleting(entry)
        if entry.status != "draft":
            return _view(entry)
        exit_row = rows[1] if len(rows) == 2 else None
        if exit_row and exit_row.status not in {"draft", "succeeded", "warning"}:
            raise ValueError("Сначала завершите или восстановите установку сервера 2 — выхода каскада")
        prepared = {}
        for row in rows:
            _not_deleting(row)
            if row.status != "draft":
                continue
            _editable(row)
            snapshot = _ssh_setup_snapshot(row)
            params = dict(row.params)
            if exit_row and row.id == entry.id:
                params.update(exit_install_id=exit_row.id, squad_uuid=exit_row.params.get("squad_uuid"))
            spec = InstallSpec.from_dict(params)
            await _guard_extra_exit_configuration(session, row, spec)
            await validate_attachment_start(session, row, spec, globals(), expected_token=attachment_token)
            spec.name = node_name_from_host(spec.host_remark, spec.name)
            _require_credentials(spec, snapshot["secrets"])
            if row.secrets_expire_at and row.secrets_expire_at <= datetime.utcnow():
                raise ValueError("Срок хранения ключей истёк. Введите их повторно")
            prepared[row.id] = (snapshot, spec)
        if exit_row:
            entry_spec = prepared[entry.id][1]
            exit_spec = InstallSpec.from_dict(exit_row.params)
            if entry_spec.address == exit_spec.address:
                raise ValueError("Для входа и выхода каскада нужны разные серверы")
            _validate_cascade_addresses(entry_spec, exit_spec)
            source = ipaddress.ip_address(entry_spec.transit_address())
            if not any(source in ipaddress.ip_network(value) for value in exit_spec.haproxy_sources):
                raise ValueError("В доступе выхода каскада отсутствует IP входного сервера")
    for _, spec in prepared.values():
        await _resolve_ssh_pin(spec)
    for identifier in prepared:
        await preflight_attachment_start(identifier, owner_id, globals())
    await _authorize(owner_id)
    async with async_session_maker() as session:
        requested = await _assignment_row(session, job_id, owner_id, prepared[entry.id][1].to_dict())
        rows = await _pair_rows(session, requested, lock=True)
        if {row.id for row in rows if row.status == "draft"} != set(prepared):
            raise ValueError("Состояние серверов изменилось. Проверьте сводку каскада повторно")
        for row in rows:
            if row.id not in prepared:
                continue
            snapshot, spec = prepared[row.id]
            _check_ssh_setup(row, snapshot)
            await _guard_extra_exit_configuration(session, row, spec)
            await _guard_exit_reference(session, row, spec)
            await _require_cascade_access(session, row, spec)
            await validate_attachment_start(session, row, spec, globals(), bind=True, expected_token=attachment_token)
            row.params, row.address, row.fingerprint = spec.to_dict(), spec.address, spec.fingerprint()
            row.status = "queued"
            row.stage = "waiting_exit" if len(rows) == 2 and row.id == rows[0].id else "preflight"
            row.progress_message_id = message_id if row.id == rows[0].id else None
            row.secrets_expire_at = datetime.utcnow() + timedelta(days=30)
            row.next_retry_at = datetime.utcnow()
        try:
            await session.commit()
        except IntegrityError as error:
            await session.rollback()
            raise ValueError("На этом сервере уже выполняется установка. Дождитесь её завершения") from error
        return _view(rows[0])


def _require_credentials(spec: InstallSpec, secrets: dict) -> None:
    """Проверяет наличие секретов до любых изменений сервера."""
    if not (secrets.get("ssh_password") or secrets.get("ssh_private_key")):
        raise ValueError("Введите SSH-пароль или приватный ключ")
    if spec.transport == "cdn_vk":
        if not spec.cloud.get("project_id"):
            raise ValueError("Введите ID проекта VK Cloud")
        if spec.cloud.get("auth_mode", "token") == "service_account":
            for field, label in (
                ("vk_user_domain", "домен пользователя VK Cloud (OS_USER_DOMAIN_NAME)"),
                ("vk_username", "логин сервисной учётной записи VK Cloud"),
                ("vk_password", "пароль сервисной учётной записи VK Cloud"),
            ):
                if not isinstance(secrets.get(field), str) or not secrets[field].strip():
                    raise ValueError("Введите " + label)
        elif not isinstance(secrets.get("vk_token"), str) or not secrets["vk_token"].strip():
            raise ValueError("Введите токен VK Cloud")
    if spec.transport in {"cdn_yandex", "cdn_yandex_v2"}:
        try:
            key = json.loads(secrets.get("yandex_key", ""))
            if not all(key.get(name) for name in ("id", "service_account_id", "private_key")):
                raise ValueError
        except (ValueError, TypeError, AttributeError) as error:
            raise ValueError("Введите JSON авторизованного ключа сервисного аккаунта Яндекс") from error
    if "psiphon" in spec.addons:
        from .addons import psiphon_config

        psiphon_config(secrets)


def _require_change_credentials(spec: InstallSpec, secrets: dict, operations: list[str]) -> bool:
    """Требует доступы только к затрагиваемым системам."""
    remote = (
        bool(set(operations) & {"connection", "prepare", "remote"})
        or (
            spec.role in ENTRY_ROLES
            and "verify" in operations
            or spec.transport == "hysteria2"
            and "verify" in operations
        )
        or (spec.transport == "cdn_yandex_v2" and bool(set(operations) & {"cloud", "verify"}))
    )
    cloud = "cloud" in operations and spec.transport.startswith("cdn_")
    if remote and not (secrets.get("ssh_password") or secrets.get("ssh_private_key")):
        raise ValueError("Для этих изменений введите SSH-пароль или ключ")
    if cloud:
        cloud_spec = copy.deepcopy(spec)
        cloud_spec.addons = []
        _require_credentials(cloud_spec, {**secrets, "ssh_password": "unused"})
    return remote or cloud


async def retry_job(job_id: str, owner_id: int) -> dict:
    """Продолжает ту же установку с сохранёнными идентификаторами."""
    await _authorize(owner_id)
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id)
        if _deleting(row):
            row = await _row(session, job_id, owner_id, lock=True)
            if not _deleting(row):
                raise ValueError("Состояние удаления изменилось. Откройте карточку установки заново")
            if not _idle_deletable(row):
                raise ValueError("Дождитесь остановки удаления и освобождения текущего этапа")
            await _guard_dependents(session, row)
            artifacts = vault.open(row.id, row.encrypted_artifacts)
            if not isinstance(artifacts.get("deletion"), dict):
                raise InstallError(
                    "panel_cleanup", "План удаления недоступен; можно удалить только запись из бота", retryable=False
                )
            if _full_deletion(artifacts):
                await _guard_remote_owner(session, row, artifacts)
                secrets = {}
                if not row.secrets_expire_at or row.secrets_expire_at > datetime.utcnow():
                    secrets = (
                        vault.open(row.id, row.encrypted_secrets) if _deletion_requires_credentials(artifacts) else {}
                    )
                _require_deletion_credentials(InstallSpec.from_dict(row.params), secrets, artifacts)
            row.status, row.error, row.next_retry_at = "queued", None, datetime.utcnow()
            operations = artifacts["deletion"].get("operations", [])
            pending = next((step for step in operations if step not in artifacts["deletion"].get("done", [])), "record")
            row.stage, row.retryable, row.pause_requested = "delete:" + pending, True, False
            row.lease_token, row.lease_until = None, None
            try:
                await session.commit()
            except IntegrityError as error:
                await session.rollback()
                raise ValueError("На этом сервере уже выполняется другая операция") from error
            return _view(row, include_credentials=False)
        row = await _assignment_row(session, job_id, owner_id, None)
        _not_deleting(row)
        if row.status not in {"failed", "waiting_dns", "warning", "paused"}:
            return _view(row)
        if not row.retryable and row.status not in {"failed", "paused"}:
            raise ValueError("Исправьте параметры через «Изменить настройки», затем примените изменения")
        spec = InstallSpec.from_dict(row.params)
        if spec.fingerprint() != row.fingerprint:
            raise InstallError("snapshot", "Параметры установки не совпадают с сохранённым снимком", retryable=False)
        artifacts = vault.open(row.id, row.encrypted_artifacts)
        secrets = vault.open(row.id, row.encrypted_secrets)
        required = True
        from .attachment import validate_attachment_retry

        attachment_retry = await validate_attachment_retry(session, row, artifacts, globals())
        if attachment_retry:
            required = False
        elif artifacts.get("edit"):
            edit = artifacts["edit"]
            effective = InstallSpec.from_dict(edit["after"])
            await _guard_extra_exit_configuration(session, row, effective)
            required = _require_change_credentials(effective, secrets, edit["operations"])
            if "verify" in edit["operations"]:
                await _require_cascade_access(session, row, effective)
        else:
            await _guard_extra_exit_configuration(session, row, spec)
            _require_credentials(spec, secrets)
            await _require_cascade_access(session, row, spec)
        if required and row.secrets_expire_at and row.secrets_expire_at <= datetime.utcnow():
            raise ValueError("Срок хранения ключей истёк. Введите их повторно")
        artifacts.pop("dns_wait", None)
        if row.status == "warning" and not attachment_retry:
            artifacts["done"] = [stage for stage in artifacts.get("done", []) if stage != "verify"]
            artifacts.pop("warnings", None)
        if row.stage == "verify":
            artifacts.pop("verify_started_at", None)
        if artifacts.get("edit"):
            artifacts["edit"].pop("verify_started_at", None)
        row.encrypted_artifacts = vault.seal(row.id, artifacts)
        row.status, row.error, row.next_retry_at = "queued", None, datetime.utcnow()
        row.retryable = True
        row.pause_requested = False
        try:
            await session.commit()
        except IntegrityError as error:
            await session.rollback()
            raise ValueError("На этом сервере уже выполняется другая установка") from error
        return _view(row)


async def cancel_job(job_id: str, owner_id: int) -> dict:
    """Останавливает работу и удаляет сохранённые SSH-доступы."""
    await _authorize(owner_id)
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id)
        paired = await _pair_rows(session, row, lock=True)
        unfinished = len(paired) == 2 and not vault.open(paired[0].id, paired[0].encrypted_artifacts).get("installed")
        for item in paired if unfinished else [row]:
            if item.id != row.id and item.status in {"succeeded", "warning"}:
                continue
            item.status = "cancel_requested" if item.lease_token else "canceled"
            item.pause_requested = False
            item.next_retry_at = None
            item.encrypted_secrets, item.secrets_expire_at = None, None
        await session.commit()
        return _view(row)


async def pause_job(job_id: str, owner_id: int) -> dict:
    """Приостанавливает ввод-вывод, сохраняя доступы и контрольные точки."""
    await _authorize(owner_id)
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id)
        paired = await _pair_rows(session, row, lock=True)
        if row.status in {"canceled", "cancel_requested"}:
            raise ValueError("Отменённую установку нельзя приостановить")
        unfinished = len(paired) == 2 and not vault.open(paired[0].id, paired[0].encrypted_artifacts).get("installed")
        for item in paired if unfinished else [row]:
            if (
                item.status in {"succeeded", "warning", "draft", "failed", "paused", "canceled", "cancel_requested"}
                and not item.lease_token
            ):
                continue
            if item.lease_token:
                item.pause_requested = True
            else:
                item.status, item.next_retry_at = "paused", None
                item.pause_requested = False
        await session.commit()
        return _view(row)


def _editable(row) -> None:
    """Не допускает изменение параметров одновременно с вводом-выводом."""
    _not_deleting(row)
    if (
        row.lease_token
        or row.pause_requested
        or row.status not in {"draft", "paused", "failed", "waiting_dns", "succeeded", "warning"}
    ):
        raise ValueError("Сначала приостановите установку и дождитесь освобождения текущего этапа")


async def preview_changes(job_id: str, owner_id: int, *, params: dict) -> dict:
    """Сохраняет проверяемый план выбранных изменений на пятнадцать минут."""
    from .changes import STEP_LABELS, build_change_plan

    await _authorize(owner_id)
    snapshot = await _read_ssh_setup(job_id, owner_id)
    new = _ssh_setup_spec(snapshot, params, complete=True)
    await _resolve_ssh_pin(new)
    await _authorize(owner_id)
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id, lock=True)
        _check_ssh_setup(row, snapshot)
        artifacts = vault.open(row.id, row.encrypted_artifacts)
        edit = artifacts.get("edit") or {}
        old = (
            InstallSpec.from_dict(row.params) if row.fingerprint else InstallSpec.from_dict(row.params, complete=False)
        )
        visible = InstallSpec.from_dict(edit.get("after") or row.params, complete=bool(row.fingerprint))
        if old.role in EXIT_ROLES:
            artifacts["dependent_entries"] = []
            try:
                await _guard_dependents(session, row)
            except ValueError:
                artifacts["dependent_entries"] = [row.id]
        plan = build_change_plan(old, new, artifacts, visible=visible)
        if not plan["changes"]:
            raise ValueError("Параметры не изменились")
        if edit:
            applied = set(edit.get("changed", []))
            effective = dict(artifacts)
            previous = InstallSpec.from_dict(edit["after"])
            previous_plan = build_change_plan(previous, new, effective, visible=visible)
            plan["operations"] = [
                step for step in STEP_LABELS if step in {*plan["operations"], *previous_plan["operations"]}
            ]
            plan["steps"] = [STEP_LABELS[step] for step in plan["operations"]]
            plan["changed"] = sorted(set(plan["changed"]) | applied | set(previous_plan["changed"]))
            if "cascade_routes" in plan["changed"] and {"node", "remote"}.issubset(plan["operations"]):
                plan["operations"].remove("node")
                plan["operations"].insert(plan["operations"].index("remote"), "node")
                plan["steps"] = [STEP_LABELS[step] for step in plan["operations"]]
            plan["requires_replacement"] = plan["requires_replacement"] or previous_plan["requires_replacement"]
            plan["warnings"] = list(dict.fromkeys([*plan["warnings"], *previous_plan["warnings"]]))
        if "verify" in plan["operations"]:
            await _require_cascade_access(session, row, new)
        token = uuid.uuid4().hex
        artifacts["edit_preview"] = {
            "token": token,
            "before": row.params,
            "after": new.to_dict(),
            "edit_id": edit.get("id"),
            "plan": plan,
            "expires_at": time.time() + 900,
        }
        row.encrypted_artifacts = vault.seal(row.id, artifacts)
        if row.status == "waiting_dns":
            row.status, row.next_retry_at = "paused", None
        await session.commit()
        return {**plan, "token": token, "params": new.to_dict()}


async def apply_changes(job_id: str, owner_id: int, *, params: dict, token: str, message_id: int | None = None) -> dict:
    """Ставит только подтверждённые изменения в устойчивую очередь."""
    from .changes import is_installed
    from .remote import owner_id as remote_owner_id

    await _authorize(owner_id)
    async with async_session_maker() as session:
        row = await _assignment_row(session, job_id, owner_id, params)
        _editable(row)
        artifacts = vault.open(row.id, row.encrypted_artifacts)
        preview, previous_edit = artifacts.get("edit_preview") or {}, artifacts.get("edit") or {}
        visible = previous_edit.get("after") or row.params
        spec = InstallSpec.from_dict({**visible, **params})
        if (
            not token
            or token != preview.get("token")
            or preview.get("expires_at", 0) < time.time()
            or preview.get("before") != row.params
            or preview.get("after") != spec.to_dict()
            or preview.get("edit_id") != previous_edit.get("id")
        ):
            raise ValueError("План изменений устарел. Откройте предварительный просмотр заново")
        await _guard_exit_reference(session, row, spec)
        if row.status == "draft":
            row.params, row.address = spec.to_dict(), spec.address
            artifacts.pop("edit_preview", None)
            row.encrypted_artifacts = vault.seal(row.id, artifacts)
            await session.commit()
            return _view(row)
        plan = preview["plan"]
        if "verify" in plan["operations"]:
            await _require_cascade_access(session, row, spec)
        secrets = vault.open(row.id, row.encrypted_secrets)
        required = _require_change_credentials(spec, secrets, plan["operations"])
        if required and row.secrets_expire_at and row.secrets_expire_at <= datetime.utcnow():
            raise ValueError("Срок хранения SSH-доступов истёк; введите их повторно")
        old = InstallSpec.from_dict(row.params)
        if old.role in EXIT_ROLES:
            from .changes import build_change_plan

            current = dict(artifacts)
            try:
                await _guard_dependents(session, row)
            except ValueError:
                current["dependent_entries"] = [row.id]
            build_change_plan(old, spec, current)
        artifacts.setdefault("remote_owner_id", remote_owner_id(old))
        old_config = artifacts.get("profile_config", {})
        if not artifacts.get("inbound_tag") and old_config.get("inbounds"):
            artifacts["inbound_tag"] = old_config["inbounds"][0].get("tag")
        artifacts["edit"] = {
            "id": uuid.uuid4().hex,
            "before": row.params,
            "after": spec.to_dict(),
            "previous_target": previous_edit.get("after"),
            "changed": plan["changed"],
            "operations": plan["operations"],
            "done": [],
            "applied_specs": previous_edit.get("applied_specs", {}),
            "requires_replacement": plan["requires_replacement"],
            "resume_install": previous_edit.get("resume_install", not is_installed(artifacts)),
        }
        artifacts.pop("edit_preview", None)
        artifacts.pop("dns_wait", None)
        row.encrypted_artifacts = vault.seal(row.id, artifacts)
        row.status, row.stage, row.error, row.retryable = "queued", "edit", None, True
        row.pause_requested, row.next_retry_at = False, datetime.utcnow()
        if message_id:
            row.progress_message_id = message_id
        try:
            await session.commit()
        except IntegrityError as error:
            await session.rollback()
            raise ValueError("На этом сервере уже выполняется другая операция") from error
        return _view(row)


def _deleting(row, artifacts: dict | None = None) -> bool:
    """Распознаёт удаление даже при недоступном зашифрованном плане."""
    if (row.stage or "").startswith("delete:"):
        return True
    if artifacts is None:
        with suppress(InstallError):
            artifacts = vault.open(row.id, row.encrypted_artifacts)
    return isinstance(artifacts, dict) and isinstance(artifacts.get("deletion"), dict)


def _not_deleting(row) -> None:
    """Запрещает устаревшим действиям возобновлять установку при удалении."""
    if _deleting(row):
        raise ValueError("Для этой записи уже выбрано удаление. Доступны повтор удаления или удаление только из бота")


def _idle_deletable(row) -> bool:
    """Разрешает удаление только полностью остановленной записи."""
    expired_cleanup = _deleting(row) and row.lease_until and row.lease_until <= datetime.utcnow()
    return bool(
        row.status in DELETABLE_STATUSES
        and not row.pause_requested
        and ((not row.lease_token and not row.lease_until) or expired_cleanup)
    )


def _has_panel_changes(row, artifacts: dict, *, unknown: bool = False) -> bool:
    """Учитывает подтверждённые объекты и потерянные ответы панели."""
    if unknown:
        return True
    if any(
        artifacts.get(key)
        for key in (
            "profile_uuid",
            "inbound_uuid",
            "node_uuid",
            "host_uuid",
            "cascade",
            "retained_cascades",
            "panel_updates",
            "panel_cleanup",
            "profile_create_intent",
            "node_create_intent",
            "host_create_intent",
            "cascade_routes",
            "retired_cascade_routes",
        )
    ):
        return True
    stages = {"panel_profile", "panel_node", "panel_squad", "panel_host"}
    if stages.intersection(artifacts.get("done", [])):
        return True
    stage = (row.stage or "").removeprefix("edit:").removeprefix("delete:")
    return (
        stage == "panel"
        or stage.startswith("panel_")
        or bool(set((artifacts.get("edit") or {}).get("done", [])) & {"profile", "node", "squad", "host"})
    )


def _approved_specs(row, artifacts: dict) -> list[dict]:
    """Собирает сохранённые варианты параметров без сетевых запросов."""
    result = [row.params or {}]
    edit = artifacts.get("edit") or {}
    result.extend(edit.get(key) for key in ("before", "after", "previous_target"))
    result.extend((edit.get("applied_specs") or {}).values())
    return [item for item in result if isinstance(item, dict)]


def _exit_ids(params: dict) -> set[str]:
    """Собирает связи входа со всеми выходными серверами."""
    return {
        item["exit_install_id"]
        for item in [params, *params.get("cascade_routes", [])]
        if isinstance(item, dict) and isinstance(item.get("exit_install_id"), str)
    }


def _route_states(artifacts: dict) -> list[dict]:
    """Собирает текущие и сохранённые снимки направлений каскада."""
    return [
        artifacts,
        *(artifacts.get("cascade_routes") or {}).values(),
        *artifacts.get("retired_cascade_routes", []),
    ]


async def _guard_exit_reference(session, row, spec: InstallSpec) -> None:
    """Фиксирует новую связь с выходом до удаления его записи."""
    if spec.role not in ENTRY_ROLES:
        return
    artifacts = vault.open(row.id, row.encrypted_artifacts)
    pair = await _pair_rows(session, row)
    paired_exit = pair[1] if len(pair) == 2 and row.id == pair[0].id else None
    squad_uuid = spec.squad_uuid or (paired_exit.params.get("squad_uuid") if paired_exit else None)
    for index, route in enumerate(spec.cascade_specs()):
        if not route.exit_install_id:
            continue
        if route.exit_install_id == row.id:
            raise ValueError("Входная нода не может ссылаться на себя")
        if (
            index == 0
            and route.role != "haproxy_entry"
            and any(route.exit_install_id in _exit_ids(item) for item in _approved_specs(row, artifacts))
        ):
            continue
        candidate = await _row(session, route.exit_install_id, row.owner_id)
        expected_role = "haproxy_exit" if route.role == "haproxy_entry" else "exit"
        if (candidate.params or {}).get("role") != expected_role:
            raise ValueError("Выберите существующую выходную ноду этого администратора")
        candidate = await _row(session, route.exit_install_id, row.owner_id, lock=True)
        if (candidate.params or {}).get("role") != expected_role or _deleting(candidate):
            raise ValueError("Выходная нода удаляется или больше недоступна для каскада")
        target_spec = InstallSpec.from_dict(candidate.params, complete=False)
        if target_spec.address:
            _validate_cascade_addresses(route, target_spec)
        if index and (
            candidate.status not in {"succeeded", "warning"}
            or candidate.params.get("panel_ref") != route.panel_ref
            or candidate.params.get("address") == route.address
        ):
            raise ValueError("Выберите установленный выход на другом сервере той же панели")
        if route.role == "haproxy_entry" and (
            candidate.status not in {"succeeded", "warning"}
            and not (paired_exit is not None and candidate.id == paired_exit.id and candidate.status == "draft")
            or candidate.params.get("panel_ref") != route.panel_ref
            or candidate.params.get("address") == route.address
            or candidate.params.get("squad_uuid") != squad_uuid
            or not any(
                ipaddress.ip_address(route.transit_address()) in ipaddress.ip_network(source)
                for source in candidate.params.get("haproxy_sources", [])
            )
        ):
            raise ValueError(
                "Выберите выход HAProxy на другом сервере той же панели с общим клиентским сквадом и доступом с входного IP"
            )


async def _assignment_row(session, job_id: str, owner_id: int, params: dict | None):
    """Блокирует новую связь входа с выходом в едином порядке идентификаторов."""
    row = await _row(session, job_id, owner_id)

    def target(value):
        artifacts = vault.open(value.id, value.encrypted_artifacts) if params is not None else {}
        visible = (artifacts.get("edit") or {}).get("after") or value.params or {}
        proposed = {**visible, **(params or {})}
        return _exit_ids(proposed) if params is not None and proposed.get("role") in ENTRY_ROLES else set()

    exit_ids = target(row)
    identifiers = {job_id, *exit_ids}
    parent_id = vault.open(row.id, row.encrypted_artifacts).get("extra_exit_for")
    if parent_id:
        await _row(session, parent_id, owner_id)
        identifiers.add(parent_id)
    paired_ids = {item.id for item in await _pair_rows(session, row)}
    identifiers.update(paired_ids)
    locked = await session.execute(
        select(RemnawaveInstall)
        .where(RemnawaveInstall.id.in_(identifiers))
        .order_by(RemnawaveInstall.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    locked.scalars().all()
    row = await _row(session, job_id, owner_id)
    if (
        target(row) != exit_ids
        or {item.id for item in await _pair_rows(session, row)} != paired_ids
        or vault.open(row.id, row.encrypted_artifacts).get("extra_exit_for") != parent_id
    ):
        raise ValueError("Параметры выхода изменились. Повторите действие")
    return row


def _dependency_error(row, own: dict, other, artifacts: dict, *, known: bool = True) -> str | None:
    """Определяет ссылку другой установки на удаляемый выход."""
    own_specs = _approved_specs(row, own)
    is_exit = any(item.get("role") in EXIT_ROLES for item in own_specs)
    addresses = {item.get(key) for item in own_specs for key in ("address", "cascade_address") if item.get(key)}
    if not known:
        if row.id in _exit_ids(other.params or {}) or is_exit:
            return "Нельзя проверить связи каскада: сохранённые параметры другой установки недоступны"
        return None
    if any(row.id in _exit_ids(item) for item in _approved_specs(other, artifacts)):
        return "Выходная нода используется другой установкой каскада. Сначала удалите или измените входную ноду"
    cascades = [
        item
        for state in _route_states(artifacts)
        if not (
            state in artifacts.get("retired_cascade_routes", [])
            and state.get("host_removed")
            and (
                not state.get("cascade")
                and not state.get("retained_cascades")
                or (state.get("panel_cleanup") or {}).get("completed")
            )
        )
        for item in [
            state.get("cascade"),
            *state.get("retained_cascades", []),
            state.get("haproxy"),
            *state.get("haproxy_targets", []),
        ]
    ]
    contexts = (artifacts.get("cleanup_cascade_contexts") or {}).values()
    if any(isinstance(item, dict) and item.get("exit_install_id") == row.id for item in [*cascades, *contexts]):
        return "Выходная нода используется сохранённым техническим каскадом"
    if is_exit and any(isinstance(item, dict) and item.get("address") in addresses for item in cascades):
        return "Выходная нода используется техническим каскадом без полного идентификатора"
    return None


def _batch_waiter(row, own: dict, other) -> bool:
    """Разрешает входу удаляться перед ожидающим выходом той же пачки."""
    if (
        other.status != "queued"
        or other.stage != "delete:waiting"
        or other.lease_token
        or other.lease_until
        or other.pause_requested
    ):
        return False
    try:
        saved = vault.open(other.id, other.encrypted_artifacts)
    except InstallError:
        return False
    first, second = own.get("deletion") or {}, saved.get("deletion") or {}
    return bool(
        first.get("batch_id")
        and first.get("batch_id") == second.get("batch_id")
        and row.id in second.get("wait_for", [])
        and _full_deletion(own)
        and _full_deletion(saved)
    )


def _pending_batch_dependency(row, dependency, batch_id: str) -> bool:
    """Проверяет ожидаемое удаление входа той же подтверждённой пачки."""
    if (
        not batch_id
        or dependency.owner_id != row.owner_id
        or dependency.status not in _ACTIVE
        or dependency.pause_requested
        or not _deleting(dependency)
    ):
        return False
    try:
        saved = vault.open(dependency.id, dependency.encrypted_artifacts)
    except InstallError:
        return False
    return _full_deletion(saved) and (saved.get("deletion") or {}).get("batch_id") == batch_id


async def _guard_dependents(session, row, *, ignore_ids: set[str] | None = None) -> None:
    """Сохраняет выход, пока на него ссылается любая запись каскада."""
    ignore_ids = ignore_ids or set()
    own = {}
    with suppress(InstallError):
        own = vault.open(row.id, row.encrypted_artifacts)
    for other in await _pair_rows(session, row):
        if (
            other.id != row.id
            and other.id not in ignore_ids
            and (other.status in _ACTIVE or other.lease_token)
            and not _batch_waiter(row, own, other)
        ):
            raise ValueError("Сначала остановите установку связанного сервера каскада и дождитесь завершения этапа")
    others = (await session.execute(select(RemnawaveInstall).where(RemnawaveInstall.id != row.id))).scalars()
    for other in others:
        if other.id in ignore_ids:
            continue
        known = True
        try:
            artifacts = vault.open(other.id, other.encrypted_artifacts)
        except InstallError:
            artifacts, known = {}, False
        error = _dependency_error(row, own, other, artifacts, known=known)
        if error:
            raise ValueError(error)


async def _guard_remote_owner(session, row, artifacts: dict) -> None:
    """Не позволяет старой записи удалить ресурсы другой установки на том же VPS."""
    addresses = {str(item.get("address") or "").strip() for item in _approved_specs(row, artifacts)} - {""}
    remote_owner = artifacts.get("remote_owner_id")
    others = (await session.execute(select(RemnawaveInstall).where(RemnawaveInstall.id != row.id))).scalars()
    for other in others:
        known = True
        try:
            saved = vault.open(other.id, other.encrypted_artifacts)
        except InstallError:
            saved, known = {}, False
        same_address = any(
            str(item.get("address") or "").strip() in addresses for item in _approved_specs(other, saved)
        )
        same_owner = remote_owner and saved.get("remote_owner_id") == remote_owner
        if not same_address and not same_owner:
            continue
        remote_changes = any(
            saved.get(key) for key in ("remote_owner_id", "remote_deployed", "installed", "node_uuid", "exit_ip_owned")
        ) or bool(set(saved.get("done", [])) & {"docker", "addons", "verify"})
        if not known or remote_changes or other.status in _ACTIVE or other.lease_token:
            raise ValueError(
                "На этом VPS есть другая запись установки. Сначала проверьте её и удалите ненужную запись только из бота"
            )


def _deletion_digest(row) -> str:
    """Привязывает подтверждение к состоянию записи, исключая привязку меню."""
    value = {
        key: getattr(row, key)
        for key in (
            "id",
            "owner_id",
            "params",
            "address",
            "status",
            "stage",
            "fingerprint",
            "encrypted_artifacts",
            "encrypted_secrets",
            "secrets_expire_at",
            "lease_token",
            "lease_until",
            "pause_requested",
            "retryable",
        )
    }
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()


def _deletion_token(row) -> str:
    """Выдаёт подтверждение удаления сроком на пятнадцать минут."""
    payload = f"{int(time.time()) + 900}.{_deletion_digest(row)}"
    return payload + "." + hmac.new(_DELETION_KEY, payload.encode(), hashlib.sha256).hexdigest()


def _check_deletion_token(row, token: str) -> None:
    """Отказывает при устаревшем или изменённом подтверждении."""
    try:
        expires, digest, signature = token.split(".")
        payload = expires + "." + digest
        valid = (
            int(expires) >= time.time()
            and hmac.compare_digest(digest, _deletion_digest(row))
            and hmac.compare_digest(signature, hmac.new(_DELETION_KEY, payload.encode(), hashlib.sha256).hexdigest())
        )
    except (ValueError, AttributeError, TypeError):
        valid = False
    if not valid:
        raise ValueError("Подтверждение удаления устарело. Откройте его заново")


def _full_deletion(artifacts: dict) -> bool:
    """Отличает очистку сервера от удаления объектов панели."""
    return "server_cleanup" in (artifacts.get("deletion") or {}).get("operations", [])


def _deletion_requires_credentials(artifacts: dict) -> bool:
    """Определяет необходимость сохранённых SSH- и облачных доступов."""
    if not _full_deletion(artifacts):
        return False
    if not (artifacts.get("remote_cleanup") or {}).get("completed"):
        return True
    cloud = bool(
        artifacts.get("cloud")
        or artifacts.get("cloud_pending")
        or any(
            item.get("kind") == "cloud" for item in artifacts.get("retained_resources", []) if isinstance(item, dict)
        )
    )
    return cloud and not (artifacts.get("cloud_cleanup") or {}).get("completed")


def _require_deletion_credentials(spec: InstallSpec, secrets: dict, artifacts: dict) -> None:
    """Проверяет доступы только к незавершённым этапам удаления."""
    if not _full_deletion(artifacts):
        return
    if not (artifacts.get("remote_cleanup") or {}).get("completed"):
        if not (secrets.get("ssh_password") or secrets.get("ssh_private_key")):
            raise ValueError("Для полного удаления обновите SSH-пароль или приватный ключ")
        if not spec.host_fingerprint:
            raise ValueError("Для полного удаления необходим подтверждённый ключ SSH-сервера")
    if not (artifacts.get("cloud_cleanup") or {}).get("completed"):
        from .cloud_cleanup import required_cloud_secrets

        missing = required_cloud_secrets(spec, artifacts, secrets) - {name for name, value in secrets.items() if value}
        if missing:
            raise ValueError("Для удаления CDN обновите облачные доступы: " + ", ".join(sorted(missing)))


async def update_deletion_credentials(job_id: str, owner_id: int, *, secrets_patch: dict) -> dict:
    """Обновляет доступы для подготовки и продолжения полного удаления."""
    await _authorize(owner_id)
    allowed = _SECRET_FIELDS - {"psiphon_config"}
    if not isinstance(secrets_patch, dict) or not secrets_patch or set(secrets_patch) - allowed:
        raise ValueError("Для удаления можно обновить только SSH- и облачные доступы")
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id, lock=True)
        artifacts = vault.open(row.id, row.encrypted_artifacts)
        if not _idle_deletable(row) or (_deleting(row, artifacts) and not _full_deletion(artifacts)):
            raise ValueError("Сначала остановите полное удаление и дождитесь освобождения текущего этапа")
        if not _deleting(row, artifacts):
            InstallSpec.from_dict(row.params)
        previous = {}
        if row.encrypted_secrets and (not row.secrets_expire_at or row.secrets_expire_at > datetime.utcnow()):
            previous = vault.open(row.id, row.encrypted_secrets)
        previous.update(_secrets(secrets_patch))
        row.encrypted_secrets = vault.seal(row.id, previous)
        row.secrets_expire_at = datetime.utcnow() + timedelta(days=1)
        row.updated_at = datetime.utcnow()
        await session.commit()
        return _view(row)


async def prepare_deletion(job_id: str, owner_id: int) -> dict:
    """Проверяет локальное удаление без SSH, панели и расшифровки доступов."""
    await _authorize(owner_id)
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id)
        await _pair_rows(session, row, lock=True)
        if not _idle_deletable(row):
            raise ValueError("Сначала остановите установку и дождитесь освобождения текущего этапа")
        await _guard_dependents(session, row)
        artifacts, known = {}, not bool(row.encrypted_artifacts)
        with suppress(InstallError):
            artifacts = vault.open(row.id, row.encrypted_artifacts)
            known = True
        can_remove_server, server_cleanup_error = False, None
        if known:
            try:
                spec = InstallSpec.from_dict(row.params)
                if not spec.host_fingerprint or artifacts.get("install_id") not in {None, row.id}:
                    raise ValueError("Не подтверждены сервер или принадлежность снимка установки")
                await _guard_remote_owner(session, row, artifacts)
                can_remove_server = True
            except (ValueError, InstallError) as error:
                server_cleanup_error = str(error)
        else:
            server_cleanup_error = "Снимок установки недоступен. Можно удалить только запись из бота"
        return {
            "token": _deletion_token(row),
            "has_panel_changes": _has_panel_changes(row, artifacts, unknown=not known),
            "can_remove_server": can_remove_server,
            "server_cleanup_error": server_cleanup_error,
            "resources": {
                key: artifacts[key] for key in ("profile_uuid", "node_uuid", "host_uuid") if artifacts.get(key)
            },
        }


async def delete_job(
    job_id: str,
    owner_id: int,
    *,
    remove_panel: bool = False,
    remove_server: bool = False,
    token: str,
    message_id: int | None = None,
) -> dict | None:
    """Удаляет запись либо ставит подтверждённую очистку ресурсов в очередь."""
    await _authorize(owner_id)
    if (
        type(remove_panel) is not bool
        or type(remove_server) is not bool
        or (remove_server and not remove_panel)
        or (message_id is not None and (type(message_id) is not int or message_id <= 0))
    ):
        raise ValueError("Некорректные параметры удаления")
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id)
        await _pair_rows(session, row, lock=True)
        if not _idle_deletable(row):
            raise ValueError("Сначала остановите установку и дождитесь освобождения текущего этапа")
        _check_deletion_token(row, token)
        await _guard_dependents(session, row)
        if not remove_panel:
            await _unlink_pair(session, row)
            await session.delete(row)
            await session.commit()
            return None
        artifacts = vault.open(row.id, row.encrypted_artifacts)
        spec = InstallSpec.from_dict(row.params, complete=remove_server)
        operations = (
            ["server_cleanup", "cloud_cleanup", "panel_cleanup", "record"]
            if remove_server
            else ["panel_cleanup", "record"]
        )
        deletion = artifacts.setdefault("deletion", {"operations": operations, "done": []})
        if deletion.get("operations") != operations:
            raise ValueError("Для этой записи уже выбран другой вариант удаления. Продолжите его из карточки")
        if remove_server:
            if artifacts.get("install_id") not in {None, row.id}:
                raise ValueError("Снимок относится к другой установке")
            secrets = {}
            if not row.secrets_expire_at or row.secrets_expire_at > datetime.utcnow():
                secrets = vault.open(row.id, row.encrypted_secrets)
            _require_deletion_credentials(spec, secrets, artifacts)
            await _guard_remote_owner(session, row, artifacts)
        row.encrypted_artifacts = vault.seal(row.id, artifacts)
        row.status, row.stage, row.error, row.retryable = "queued", "delete:" + operations[0], None, True
        row.lease_token, row.lease_until = None, None
        row.next_retry_at = datetime.utcnow()
        if message_id is not None:
            row.progress_message_id = message_id
        try:
            await session.commit()
        except IntegrityError as error:
            await session.rollback()
            raise ValueError("На этом сервере уже выполняется другая операция") from error
        return _view(row, include_credentials=False)


def _bulk_ids(job_ids: list[str]) -> list[str]:
    """Проверяет ограниченный набор выбранных установок."""
    if (
        not isinstance(job_ids, list)
        or not job_ids
        or len(job_ids) > MAX_BULK_DELETE
        or any(not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value) for value in job_ids)
    ):
        raise ValueError(f"Выберите от 1 до {MAX_BULK_DELETE} установок")
    return sorted(set(job_ids))


def _bulk_item(row) -> dict:
    """Возвращает название выбранной установки без доступов."""
    params = row.params or {}
    return {
        "id": row.id,
        "name": str(params.get("host_remark") or params.get("name") or params.get("address") or "Новая нода"),
        "address": str(params.get("address") or ""),
    }


async def _bulk_rows(session, owner_id: int, identifiers: list[str]) -> list:
    """Блокирует выбранные установки и связанные пары в едином порядке."""
    rows = (
        (
            await session.execute(
                select(RemnawaveInstall).where(
                    RemnawaveInstall.id.in_(identifiers), RemnawaveInstall.owner_id == owner_id
                )
            )
        )
        .scalars()
        .all()
    )
    if len(rows) != len(identifiers):
        raise InstallError("permission", "Одна из выбранных установок недоступна или уже удалена", retryable=False)
    locked_ids = set(identifiers)
    for row in rows:
        locked_ids.update(item.id for item in await _pair_rows(session, row))
    locked = (
        (
            await session.execute(
                select(RemnawaveInstall)
                .where(RemnawaveInstall.id.in_(locked_ids))
                .order_by(RemnawaveInstall.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    result = {row.id: row for row in locked if row.id in identifiers and row.owner_id == owner_id}
    if len(result) != len(identifiers):
        raise ValueError("Список выбранных установок изменился. Выберите ноды заново")
    current_ids = set(identifiers)
    for row in result.values():
        current_ids.update(item.id for item in await _pair_rows(session, row))
    if current_ids != locked_ids:
        raise ValueError("Связи выбранных каскадов изменились. Выберите ноды заново")
    return [result[identifier] for identifier in identifiers]


def _bulk_digest(rows: list, remove_server: bool) -> str:
    """Привязывает подтверждение к режиму и состоянию всех выбранных нод."""
    payload = {"full": remove_server, "rows": [[row.id, _deletion_digest(row)] for row in rows]}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _bulk_token(rows: list, remove_server: bool) -> str:
    """Выдаёт общее подтверждение удаления сроком на пятнадцать минут."""
    payload = f"{int(time.time()) + 900}.{_bulk_digest(rows, remove_server)}"
    return payload + "." + hmac.new(_DELETION_KEY, payload.encode(), hashlib.sha256).hexdigest()


def _check_bulk_token(rows: list, remove_server: bool, token: str) -> None:
    """Проверяет режим, состав и состояние подтверждённого удаления."""
    try:
        expires, digest, signature = token.split(".")
        payload = expires + "." + digest
        valid = (
            int(expires) >= time.time()
            and hmac.compare_digest(digest, _bulk_digest(rows, remove_server))
            and hmac.compare_digest(signature, hmac.new(_DELETION_KEY, payload.encode(), hashlib.sha256).hexdigest())
        )
    except (ValueError, AttributeError, TypeError):
        valid = False
    if not valid:
        raise ValueError("Подтверждение удаления устарело. Проверьте выбранные ноды заново")


async def _prepare_bulk_rows(session, rows: list, remove_server: bool) -> tuple[dict, dict, list, list]:
    """Проверяет всю пачку и порядок удаления без изменения записей."""
    identifiers = {row.id for row in rows}
    artifacts, known, errors = {}, {}, []
    for row in rows:
        saved, available = {}, not bool(row.encrypted_artifacts)
        with suppress(InstallError):
            saved = vault.open(row.id, row.encrypted_artifacts)
            available = True
        artifacts[row.id], known[row.id] = saved, available
        try:
            if not _idle_deletable(row):
                raise ValueError("Сначала остановите установку и дождитесь освобождения текущего этапа")
            await _guard_dependents(session, row, ignore_ids=identifiers)
            if remove_server:
                if not available:
                    raise ValueError("Снимок установки недоступен. Можно удалить только запись из бота")
                spec = InstallSpec.from_dict(row.params)
                if saved.get("install_id") not in {None, row.id}:
                    raise ValueError("Снимок относится к другой установке")
                operations = ["server_cleanup", "cloud_cleanup", "panel_cleanup", "record"]
                saved = copy.deepcopy(saved)
                deletion = saved.setdefault("deletion", {"operations": operations, "done": []})
                if deletion.get("operations") != operations:
                    raise ValueError("Для этой записи уже выбран другой вариант удаления. Продолжите его из карточки")
                secrets = {}
                if _deletion_requires_credentials(saved) and (
                    not row.secrets_expire_at or row.secrets_expire_at > datetime.utcnow()
                ):
                    secrets = vault.open(row.id, row.encrypted_secrets)
                _require_deletion_credentials(spec, secrets, saved)
                await _guard_remote_owner(session, row, saved)
                artifacts[row.id] = saved
        except (InstallError, ValueError) as error:
            errors.append({**_bulk_item(row), "error": str(error)})
    dependencies = {
        row.id: {
            other.id
            for other in rows
            if other.id != row.id
            and _dependency_error(row, artifacts[row.id], other, artifacts[other.id], known=known[other.id])
        }
        for row in rows
    }
    ordered, remaining = [], set(identifiers)
    while remaining:
        ready = sorted(identifier for identifier in remaining if not dependencies[identifier] & remaining)
        if not ready:
            errors.extend(
                {**_bulk_item(row), "error": "Связи выбранных каскадов образуют цикл. Проверьте направления нод"}
                for row in rows
                if row.id in remaining and not any(item["id"] == row.id for item in errors)
            )
            break
        ordered.extend(ready)
        remaining.difference_update(ready)
    return artifacts, dependencies, ordered, errors


async def prepare_bulk_deletion(owner_id: int, job_ids: list[str], *, remove_server: bool = False) -> dict:
    """Готовит подтверждение выбранных удалений без сетевых изменений."""
    await _authorize(owner_id)
    identifiers = _bulk_ids(job_ids)
    if type(remove_server) is not bool:
        raise ValueError("Некорректный режим удаления")
    async with async_session_maker() as session:
        rows = await _bulk_rows(session, owner_id, identifiers)
        _, _, _, errors = await _prepare_bulk_rows(session, rows, remove_server)
        return {
            "items": [_bulk_item(row) for row in rows],
            "token": "" if errors else _bulk_token(rows, remove_server),
            "errors": errors,
        }


async def delete_jobs(owner_id: int, job_ids: list[str], *, token: str, remove_server: bool = False) -> dict:
    """Удаляет выбранные записи либо ставит полную очистку в устойчивую очередь."""
    await _authorize(owner_id)
    identifiers = _bulk_ids(job_ids)
    if type(remove_server) is not bool:
        raise ValueError("Некорректный режим удаления")
    async with async_session_maker() as session:
        rows = await _bulk_rows(session, owner_id, identifiers)
        _check_bulk_token(rows, remove_server, token)
        artifacts, dependencies, ordered, errors = await _prepare_bulk_rows(session, rows, remove_server)
        if errors:
            raise ValueError(f"Нельзя удалить «{errors[0]['name']}»: {errors[0]['error']}")
        by_id = {row.id: row for row in rows}
        if not remove_server:
            for identifier in ordered:
                row = by_id[identifier]
                await _guard_dependents(session, row)
                await _unlink_pair(session, row)
                await session.delete(row)
                await session.flush()
            await session.commit()
            return {"removed": ordered, "queued": []}
        batch_id = uuid.uuid4().hex
        for identifier in ordered:
            row, saved = by_id[identifier], artifacts[identifier]
            saved["deletion"].update(batch_id=batch_id, wait_for=sorted(dependencies[identifier]))
            row.encrypted_artifacts = vault.seal(row.id, saved)
            row.status, row.stage = "queued", "delete:waiting" if dependencies[identifier] else "delete:server_cleanup"
            row.error, row.retryable, row.pause_requested = None, True, False
            row.lease_token, row.lease_until, row.progress_message_id = None, None, None
            row.next_retry_at = datetime.utcnow()
        try:
            await session.commit()
        except IntegrityError as error:
            await session.rollback()
            raise ValueError("На одном из выбранных серверов уже выполняется другая операция") from error
        return {"removed": [], "queued": ordered}


async def list_panel_options(panel_ref: str) -> dict:
    """Возвращает доступные сквады выбранной панели."""
    from .panel import InstallerPanel

    async with InstallerPanel(InstallSpec(panel_ref=panel_ref)) as panel:
        await panel.ensure_version()
        return {"squads": await panel.list_squads()}


async def manage_node(job_id: str, owner_id: int, action: str, params: dict | None = None) -> dict:
    """Применяет отдельное изменение дополнения через общий план."""
    from .types import ADDONS

    params = params or {}
    if action not in {"shaping", "addon"}:
        raise ValueError("Неизвестная операция управления нодой")
    job = await get_job(job_id, owner_id)
    current = copy.deepcopy(job.get("pending_params") or job["params"])
    if action == "shaping":
        current["shaping"] = params
    else:
        name, enabled = params.get("name"), params.get("enabled")
        if name not in ADDONS or type(enabled) is not bool:
            raise ValueError("Выберите дополнение и действие")
        current["addons"] = [item for item in current.get("addons", []) if item != name]
        if enabled:
            current["addons"].append(name)
    preview = await preview_changes(job_id, owner_id, params=current)
    return await apply_changes(job_id, owner_id, params=current, token=preview["token"])


async def reinstall_job(
    job_id: str, owner_id: int, *, addons: list[str] | None = None, shaping: dict | None = None
) -> dict:
    """Повторяет установку собственных ресурсов с выбранными дополнениями."""
    await _authorize(owner_id)
    async with async_session_maker() as session:
        row = await _row(session, job_id, owner_id, lock=True)
        _not_deleting(row)
        if row.status not in {"succeeded", "warning"}:
            raise ValueError("Переустановка доступна только после завершения установки")
        params = copy.deepcopy(row.params)
        if addons is not None:
            if not isinstance(addons, list) or not set(params.get("addons", [])).issubset(set(addons)):
                raise ValueError("Для удаления дополнений используйте отдельное действие в карточке ноды")
            params["addons"] = addons
        if shaping is not None:
            params["shaping"] = shaping
        spec = InstallSpec.from_dict(params)
        _require_credentials(spec, vault.open(row.id, row.encrypted_secrets))
        if row.secrets_expire_at and row.secrets_expire_at <= datetime.utcnow():
            raise ValueError("Перед переустановкой введите SSH- и облачные доступы повторно")
        artifacts = vault.open(row.id, row.encrypted_artifacts)
        required = (
            ("haproxy",)
            if spec.role == "haproxy_entry"
            else ("profile_uuid", "inbound_uuid", "node_uuid", "node_secret")
        )
        if not all(artifacts.get(key) for key in required):
            raise ValueError("В снимке отсутствуют подтверждённые ресурсы установленной ноды")
        artifacts["done"] = [] if spec.role == "haproxy_entry" else ["keys", "panel_profile", "panel_node"]
        artifacts.pop("verify_started_at", None)
        artifacts.pop("management", None)
        artifacts.pop("warnings", None)
        if isinstance(artifacts.get("last_edit"), dict):
            artifacts["last_edit"].pop("progress", None)
        row.params, row.fingerprint = spec.to_dict(), spec.fingerprint()
        row.encrypted_artifacts = vault.seal(row.id, artifacts)
        row.status, row.stage, row.error, row.retryable = "queued", "docker", None, True
        row.next_retry_at = datetime.utcnow()
        try:
            await session.commit()
        except IntegrityError as error:
            await session.rollback()
            raise ValueError("На сервере выполняется другая операция") from error
        return _view(row)


async def _save(job_id: str, token: str, *, artifacts=None, log=None, **values: Any) -> bool:
    """Сохраняет этап только действующему владельцу аренды."""
    from .attachment import attachment_child_id, synchronize_attachment

    async with async_session_maker() as session:
        row = await _row(session, job_id)
        current = artifacts
        if current is None:
            current = {}
            with suppress(InstallError):
                current = vault.open(row.id, row.encrypted_artifacts)
        child_id = attachment_child_id(current)
        if child_id:
            locked = await session.execute(
                select(RemnawaveInstall)
                .where(RemnawaveInstall.id.in_({job_id, child_id}))
                .order_by(RemnawaveInstall.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            locked.scalars().all()
            row = await _row(session, job_id)
        else:
            row = await _row(session, job_id, lock=True)
        if row.lease_token != token or row.status == "cancel_requested" or row.pause_requested:
            raise asyncio.CancelledError
        if artifacts is not None:
            row.encrypted_artifacts = vault.seal(row.id, artifacts)
        if log:
            previous_logs = row.logs or []
            if not previous_logs or previous_logs[-1] != log:
                row.logs = [*previous_logs, log][-30:]
        if values.get("status") == "failed" and _deleting(row):
            values.update(lease_token=None, lease_until=None)
        for name, value in values.items():
            if name == "error" and isinstance(value, str):
                value = value[:512]
            setattr(row, name, value)
        if child_id:
            await synchronize_attachment(session, row, child_id, globals())
        row.updated_at = datetime.utcnow()
        await session.commit()
        return True


async def _heartbeat(job_id: str, token: str, task: asyncio.Task, bot=None) -> None:
    """Продлевает аренду, обновляет карточку и передаёт отмену."""
    while True:
        await asyncio.sleep(5)
        try:
            async with async_session_maker() as session:
                row = await _row(session, job_id, lock=True)
                if row.lease_token != token or row.status == "cancel_requested" or row.pause_requested:
                    task.cancel()
                    return
                if row.status != "running":
                    return
                row.lease_until = datetime.utcnow() + timedelta(seconds=_LEASE_SECONDS)
                refresh = bot is not None and row.progress_message_id is not None
                await session.commit()
            if refresh:
                await _notify(bot, job_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            task.cancel()
            return


async def _notify(bot, job_id: str) -> None:
    """Обновляет только привязанную карточку, сохраняя очередь меню."""
    if bot is None:
        return
    try:
        async with async_session_maker() as session:
            row = await _row(session, job_id, lock=True)
            if row.progress_message_id is None:
                return
            view, chat_id = _view(row, include_credentials=not _deleting(row)), row.chat_id
            if view.get("extra_exit_attachment", {}).get("status") == "queued":
                from .attachment import enrich_attachment

                view = await enrich_attachment(
                    session, view, vault.open(row.id, row.encrypted_artifacts), row.owner_id, globals()
                )
            from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=text, callback_data=f"rwi:{action}:{job_id}:{value}")]
                    for text, action, value in job_actions(view)
                ]
            )
            await bot.edit_message_text(
                job_status_text(view),
                chat_id=chat_id,
                message_id=view["progress_message_id"],
                reply_markup=keyboard,
                parse_mode="HTML",
                request_timeout=10,
            )
    except Exception:
        return


async def _execute_changes(snapshot: dict, checkpoint, log) -> dict:
    """Применяет только подтверждённые изменения существующих ресурсов."""
    from .changes import STEP_LABELS, changed_fields
    from .checks import check_origin_dns
    from .cloud import update_cdn
    from .panel import InstallerPanel
    from .profiles import build_profile
    from .remote import RemoteServer, apply_remote_changes, owner_id, preflight, prepare_remote_changes

    artifacts, secrets = snapshot["artifacts"], snapshot["secrets"]
    edit = artifacts["edit"]
    old, new = InstallSpec.from_dict(edit["before"]), InstallSpec.from_dict(edit["after"])
    remote_owner = artifacts.setdefault("remote_owner_id", owner_id(old))
    old._owner_id = new._owner_id = remote_owner
    changed = set(edit["changed"])
    operations = edit["operations"]
    panel_needed = bool(set(operations) & {"cascade", "profile", "node", "cloud", "verify", "squad", "host"})
    remote_needed = (
        bool(set(operations) & {"connection", "prepare", "remote"})
        or (
            new.role in ENTRY_ROLES
            and "verify" in operations
            or new.transport == "hysteria2"
            and "verify" in operations
        )
        or (new.transport == "cdn_yandex_v2" and bool(set(operations) & {"cloud", "verify"}))
    )
    async with AsyncExitStack() as stack:
        panel = await stack.enter_async_context(InstallerPanel(old, checkpoint=checkpoint)) if panel_needed else None
        if panel:
            await panel.ensure_version()
        remote = await stack.enter_async_context(RemoteServer(new, secrets)) if remote_needed else None
        if remote and set(operations) & {"prepare", "remote"}:
            checking = copy.deepcopy(new)
            checking.addons = [addon for addon in new.addons if addon not in old.addons]
            checking.shaping = new.shaping if "shaping" in changed else {}
            await preflight(remote, checking)
        routes_checked = False
        for step in operations:
            if step in edit["done"]:
                continue
            await log(STEP_LABELS[step], stage="edit:" + step)
            previous = InstallSpec.from_dict(edit.get("applied_specs", {}).get(step) or edit["before"])
            previous._owner_id = remote_owner
            if step == "connection":
                await log("Изменённый SSH-доступ подтверждён")
            elif step == "prepare":
                if needs_certificate(new) and changed & {
                    "domain",
                    "transport",
                }:
                    if new.transport == "cdn_yandex_v2":
                        await check_origin_dns(new, artifacts)
                    else:
                        await check_origin_dns(new)
                await prepare_remote_changes(remote, previous, new, artifacts, changed, checkpoint=checkpoint)
            elif step == "cascade":
                await _prepare_cascade_routes(
                    snapshot, new, artifacts, checkpoint, panel, previous=previous, log=log, remote=remote
                )
                routes_checked = remote is not None
            elif step == "profile":
                if remote and new.role in ENTRY_ROLES and not routes_checked:
                    await _check_cascade_routes(remote, new, artifacts, snapshot=snapshot, panel=panel)
                    routes_checked = True
                await panel.update_profile(new, artifacts, build_profile(new, artifacts), previous_spec=previous)
            elif step == "remote":
                if new.role in ENTRY_ROLES and not routes_checked:
                    await _check_cascade_routes(remote, new, artifacts, snapshot=snapshot, panel=panel)
                await apply_remote_changes(remote, previous, new, artifacts, changed, log, checkpoint=checkpoint)
                routes_checked = False
                if "addons" in changed and artifacts.get("profile_uuid"):
                    await panel.update_profile(new, artifacts, build_profile(new, artifacts), previous_spec=new)
            elif step == "node":
                await panel.update_node(previous, new, artifacts)
            elif step == "cloud":
                if new.transport == "cdn_yandex_v2":
                    from .cdn_probe import verify_cdn_chain
                    from .remote import confirm_yandex_cname, sync_yandex_http_origin

                    await update_cdn(
                        previous,
                        new,
                        secrets,
                        artifacts,
                        checkpoint,
                        allow_recreate=edit["requires_replacement"],
                        origin_sync=lambda target, state: sync_yandex_http_origin(remote, target, state),
                        cname_check=lambda target, state: confirm_yandex_cname(remote, target, state),
                    )
                    await verify_cdn_chain(remote, new, artifacts, panel, checkpoint, log)
                else:
                    await update_cdn(
                        previous, new, secrets, artifacts, checkpoint, allow_recreate=edit["requires_replacement"]
                    )
            elif step == "verify":
                if new.role in ENTRY_ROLES:
                    await _check_cascade_routes(remote, new, artifacts, snapshot=snapshot, panel=panel)
                if not await panel.check_online(new, artifacts):
                    started = edit.setdefault("verify_started_at", time.time())
                    await checkpoint(artifacts)
                    if time.time() - started < 180:
                        raise InstallWaitingError("Ожидание подключения ноды после изменения настроек", retry_after=30)
                    from .diagnostics import connection_failure

                    message = await connection_failure(panel, remote, new, artifacts, checkpoint)
                    raise InstallError("verify", "Изменения применены. " + message)
                if new.role == "haproxy_entry":
                    from .haproxy import check_haproxy

                    await check_haproxy(remote, new, artifacts)
                if new.transport == "hysteria2":
                    from .checks import check_hysteria

                    await check_hysteria(remote, new)
                if new.transport == "cdn_yandex_v2":
                    from .cdn_probe import verify_cdn_chain

                    await verify_cdn_chain(remote, new, artifacts, panel, checkpoint, log)
                if new.role in ENTRY_ROLES:
                    await _verify_cascade_chain(snapshot, new, artifacts, panel, checkpoint, log)
            elif step == "squad":
                if new.role == "haproxy_entry":
                    await panel.add_to_squad(new, artifacts)
                else:
                    await panel.move_to_squad(previous, new, artifacts)
            elif step == "host":
                await panel.update_host(previous, new, artifacts)
            edit["done"].append(step)
            edit.setdefault("applied_specs", {})[step] = new.to_dict()
            await checkpoint(artifacts)
    if edit["resume_install"]:
        done = set(artifacts.get("done", []))
        if not artifacts.get("profile_uuid"):
            done -= {"keys", "panel_profile"}
            if "transport" in changed:
                artifacts.pop("keys_generated", None)
        if not artifacts.get("node_uuid"):
            done.discard("panel_node")
        if not artifacts.get("remote_deployed"):
            done -= {"docker", "addons", "verify", "cdn", "panel_squad", "panel_host"}
        for operation, stage in {
            "cloud": "cdn",
            "verify": "verify",
            "squad": "panel_squad",
            "host": "panel_host",
        }.items():
            if operation in edit["done"]:
                done.add(stage)
        artifacts["done"] = [stage for stage in _STAGES if stage in done]
    return {"params": new.to_dict(), "fingerprint": new.fingerprint(), "resume_install": edit["resume_install"]}


async def _check_cascade_targets(snapshot: dict, spec: InstallSpec, remote=None, panel=None) -> dict:
    """Проверяет все выходы до изменения действующих хостов и доступов."""
    targets = {}

    async def checked(_state):
        return None

    for route in spec.cascade_specs():
        target = await _snapshot(route.exit_install_id, snapshot["owner_id"], include_secrets=False)
        target_spec = InstallSpec.from_dict(target["params"])
        if route.role == "haproxy_entry":
            scratch = {}
            await _prepare_haproxy_target(snapshot, route, scratch, checked, target_snapshot=target)
            if panel is not None and not await panel.check_online(route, scratch):
                raise InstallError("cascade", "Выходная нода HAProxy сейчас недоступна", retryable=False)
        else:
            if (
                target["status"] not in {"succeeded", "warning"}
                or target_spec.role != "exit"
                or target_spec.address == route.address
            ):
                raise InstallError("cascade", "Выберите установленный выход каскада на другом сервере", retryable=False)
            _validate_cascade_addresses(route, target_spec)
            if panel is not None:
                await panel.check_cascade_exit(target_spec, target["artifacts"])
        if remote is not None:
            from .remote import check_cascade_connection

            await check_cascade_connection(remote, route, target_spec.transit_address(), target_spec.client_port)
        targets[route.exit_install_id] = target
    return targets


async def _prepare_cascade_routes(
    snapshot, spec, artifacts, checkpoint, panel, *, previous=None, log=None, remote=None
) -> None:
    """Подготавливает выходы и сохраняет каждый маршрут в общем снимке."""
    targets = await _check_cascade_targets(snapshot, spec, remote, panel)
    routes = spec.cascade_specs()
    scopes = artifacts.setdefault("cascade_routes", {}) if spec.cascade_routes else artifacts.get("cascade_routes", {})
    current = {route.exit_install_id: route for route in routes}
    previous_routes = previous.cascade_specs() if previous else []
    callback = getattr(panel, "checkpoint", None)

    async def save_root(_state):
        await checkpoint(artifacts)

    async def route_log(_stage):
        if log is not None:
            await log("Удаление отключённого направления каскада", stage="cascade")

    try:
        panel.checkpoint = save_root
        for index, before in enumerate(previous_routes):
            after = current.get(before.exit_install_id)
            if after is not None and before.client_port == after.client_port:
                continue
            state = artifacts if index == 0 else scopes.get(before.exit_install_id)
            if not state:
                continue
            disabled = copy.deepcopy(before)
            disabled.publish_host = False
            async with panel._route_scope(artifacts, state) as host_state:
                if index and after is None:
                    await panel.retire_host(before, host_state)
                    if before.role == "entry" and (host_state.get("cascade") or host_state.get("retained_cascades")):
                        from .panel_cleanup import cleanup_panel

                        await cleanup_panel(before, host_state, panel.checkpoint, route_log, cascade_only=True)
                else:
                    await panel.update_host(before, disabled, host_state)
            if index and after is None and before.exit_install_id in scopes:
                state["params"] = before.to_dict()
                state["exit_install_id"] = before.exit_install_id
                retired = artifacts.setdefault("retired_cascade_routes", [])
                if state not in retired:
                    retired.append(copy.deepcopy(state))
                scopes.pop(before.exit_install_id)
            await checkpoint(artifacts)
        for index, route in enumerate(routes):
            state = artifacts if index == 0 else scopes.setdefault(route.exit_install_id, {})
            if index:
                state["exit_install_id"] = route.exit_install_id
                state["params"] = route.to_dict()
            if route.role == "haproxy_entry":
                await _prepare_haproxy_target(
                    snapshot, route, state, save_root, target_snapshot=targets[route.exit_install_id]
                )
                continue
            exit_snapshot = targets[route.exit_install_id]
            exit_spec = InstallSpec.from_dict(exit_snapshot["params"])
            if (
                exit_snapshot["status"] not in {"succeeded", "warning"}
                or exit_spec.role != "exit"
                or exit_spec.address == route.address
            ):
                raise InstallError("cascade", "Выберите установленный выход каскада на другом сервере", retryable=False)
            _validate_cascade_addresses(route, exit_spec)
            existing = state.get("cascade")
            if existing and (
                existing.get("exit_install_id") not in (None, route.exit_install_id)
                or existing.get("exit_install_id") is None
                and index == 0
                and previous is not None
                and previous.exit_install_id != route.exit_install_id
            ):
                history = state.setdefault("retained_cascades", [])
                if existing not in history:
                    history.append(copy.deepcopy(existing))
                state.pop("cascade", None)
                await checkpoint(artifacts)
            state["cascade"] = await panel.ensure_cascade(
                exit_spec, exit_snapshot["artifacts"], state, checkpoint=save_root
            )
            await checkpoint(artifacts)
    finally:
        panel.checkpoint = callback


async def _prepare_haproxy_target(
    snapshot: dict, spec: InstallSpec, artifacts: dict, checkpoint, *, target_snapshot: dict | None = None
) -> None:
    """Закрепляет проверенный выход, сохраняя прежние цели для восстановления."""
    from .panel import _uuid

    if spec.role != "haproxy_entry" or not spec.exit_install_id or spec.exit_install_id == snapshot["id"]:
        raise InstallError("cascade", "Выберите отдельный установленный выход HAProxy", retryable=False)
    if target_snapshot is None:
        target_snapshot = await _snapshot(spec.exit_install_id, snapshot["owner_id"], include_secrets=False)
    target_spec = InstallSpec.from_dict(target_snapshot["params"])
    target_artifacts = target_snapshot["artifacts"]
    _validate_cascade_addresses(spec, target_spec)
    if (
        target_snapshot["status"] not in {"succeeded", "warning"}
        or target_spec.role != "haproxy_exit"
        or target_spec.panel_ref != spec.panel_ref
        or target_spec.address == spec.address
        or not target_artifacts.get("installed")
        or not target_artifacts.get("remote_deployed")
        or target_artifacts.get("install_id") != target_snapshot["id"]
        or not spec.squad_uuid
        or spec.squad_uuid != target_spec.squad_uuid
        or target_artifacts.get("squad_uuid") != target_spec.squad_uuid
        or not any(
            ipaddress.ip_address(spec.transit_address()) in ipaddress.ip_network(source)
            for source in target_spec.haproxy_sources
        )
    ):
        raise InstallError(
            "cascade", "Выход HAProxy, его клиентский сквад или доступ с входного IP не подтверждены", retryable=False
        )
    config_inbounds = (target_artifacts.get("profile_config") or {}).get("inbounds") or []
    if (
        not isinstance(config_inbounds, list)
        or len(config_inbounds) != 1
        or not isinstance(config_inbounds[0], dict)
        or config_inbounds[0].get("port") != target_spec.client_port
        or (config_inbounds[0].get("streamSettings") or {}).get("tcpSettings", {}).get("acceptProxyProtocol")
        is not True
    ):
        raise InstallError("cascade", "Выход HAProxy не подтвердил приём PROXY protocol", retryable=False)
    if not all(target_artifacts.get(key) for key in ("public_key", "short_id")):
        raise InstallError("cascade", "Не сохранены ключи Reality выходной ноды HAProxy", retryable=False)
    target = {
        "exit_install_id": target_snapshot["id"],
        "panel_ref": target_spec.panel_ref,
        "name": target_spec.name,
        "address": target_spec.transit_address(),
        "node_address": target_spec.address,
        "port": target_spec.client_port,
        "profile_uuid": _uuid(target_artifacts.get("profile_uuid"), "профиль выхода HAProxy"),
        "inbound_uuid": _uuid(target_artifacts.get("inbound_uuid"), "инбаунд выхода HAProxy"),
        "node_uuid": _uuid(target_artifacts.get("node_uuid"), "нода выхода HAProxy"),
        "public_key": target_artifacts["public_key"],
        "short_id": target_artifacts["short_id"],
        "reality_domain": target_spec.reality_server_name(),
        "squad_uuid": target_spec.squad_uuid,
    }
    previous = artifacts.get("haproxy")
    if previous and previous != target:
        history = artifacts.setdefault("haproxy_targets", [])
        if previous not in history:
            history.append(copy.deepcopy(previous))
    artifacts["haproxy"] = target
    await checkpoint(artifacts)


async def _check_cascade_routes(
    remote, spec: InstallSpec, artifacts: dict, *, snapshot: dict | None = None, panel=None
) -> None:
    """Проверяет новую связь между серверами до публикации профиля."""
    if snapshot is not None:
        await _check_cascade_targets(snapshot, spec, panel=panel)
    for index, route in enumerate(spec.cascade_specs()):
        state = artifacts if index == 0 else (artifacts.get("cascade_routes") or {}).get(route.exit_install_id, {})
        target = state.get("haproxy" if route.role == "haproxy_entry" else "cascade") or {}
        address = target.get("address", "")
        from .remote import check_cascade_connection

        await check_cascade_connection(remote, route, address, target.get("port"))


async def _verify_cascade_chain(snapshot, spec, artifacts, panel, checkpoint, log) -> None:
    """Подтверждает полный путь через все выходы каскада."""
    if spec.role not in ENTRY_ROLES or spec.transport not in TCP_REALITY_TRANSPORTS:
        return
    from .chain import verify_cascade_chain

    targets = await _check_cascade_targets(snapshot, spec, panel=panel)
    await verify_cascade_chain(snapshot, spec, artifacts, panel, checkpoint, log, targets, _snapshot)


async def _execute(snapshot: dict, checkpoint, log) -> dict | None:
    """Выполняет установку по сохранённым контрольным точкам."""
    from .addons import install_addons, validate_addons
    from .checks import check_origin_dns
    from .cloud import configure_cdn
    from .panel import InstallerPanel
    from .profiles import build_profile, generate_keys
    from .remote import RemoteServer, deploy_node, preflight, prepare_encryption, prepare_exit_ip

    spec = InstallSpec.from_dict(snapshot["params"])
    if spec.fingerprint() != snapshot["fingerprint"]:
        raise InstallError("snapshot", "Параметры установки были изменены после подтверждения", retryable=False)
    secrets, artifacts = snapshot["secrets"], snapshot["artifacts"]
    if artifacts.get("edit"):
        artifacts["secrets"] = secrets
        return await _execute_changes(snapshot, checkpoint, log)
    from .remote import owner_id

    spec._owner_id = artifacts.setdefault("remote_owner_id", owner_id(spec))
    _require_credentials(spec, secrets)
    validate_addons(spec, secrets)
    artifacts.setdefault("install_id", snapshot["id"])
    artifacts.setdefault("done", [])
    artifacts["secrets"] = secrets
    async with InstallerPanel(spec, checkpoint=checkpoint) as panel:
        await panel.ensure_version()
        async with RemoteServer(spec, secrets) as remote:
            await preflight(remote, spec)
            if spec.transport == "cdn_yandex_v2":
                await check_origin_dns(spec, artifacts)
            else:
                await check_origin_dns(spec)
            await prepare_exit_ip(remote, spec, artifacts, checkpoint=checkpoint)
            if spec.role in ENTRY_ROLES:
                await _prepare_cascade_routes(snapshot, spec, artifacts, checkpoint, panel, log=log, remote=remote)
            confirmed_runtime = "docker" in artifacts["done"]
            previous_update = artifacts.get("node_image_update") or {}
            resuming_runtime = bool(
                previous_update.get("target_image") == NODE_IMAGE
                and previous_update.get("params_fingerprint") == snapshot["fingerprint"]
                and previous_update.get("runtime_only") is True
            )
            runtime_upgrade = bool(
                spec.role != "haproxy_entry"
                and (
                    (confirmed_runtime or resuming_runtime or artifacts.get("remote_deployed"))
                    and artifacts.get("deployed_node_image") != NODE_IMAGE
                )
            )
            if runtime_upgrade:
                confirmed_runtime = confirmed_runtime or resuming_runtime
                artifacts["node_image_update"] = {
                    "target_image": NODE_IMAGE,
                    "params_fingerprint": snapshot["fingerprint"],
                    "runtime_only": confirmed_runtime,
                }
                artifacts["done"] = [stage for stage in artifacts["done"] if stage not in {"docker", "verify"}]
                artifacts.pop("verify_started_at", None)
                await checkpoint(artifacts)
            verified_now = False
            chain_verified_now = False
            cdn_verified_now = False
            for stage in _STAGES:
                if spec.role == "haproxy_entry" and stage in {"keys", "panel_profile", "panel_node", "cdn"}:
                    continue
                if stage == "chain_verify" and (
                    spec.role not in ENTRY_ROLES or spec.transport not in TCP_REALITY_TRANSPORTS
                ):
                    continue
                if stage in artifacts["done"]:
                    continue
                await log("Этап: " + stage, stage=stage)
                if stage == "keys":
                    if not artifacts.get("keys_generated"):
                        artifacts.update(generate_keys(spec))
                        artifacts["keys_generated"] = True
                        await checkpoint(artifacts)
                    if spec.transport == "vless_encryption":
                        await prepare_encryption(remote, spec, artifacts, checkpoint)
                elif stage == "panel_profile":
                    await panel.ensure_profile(spec, artifacts, build_profile(spec, artifacts))
                elif stage == "panel_node":
                    await panel.ensure_node(spec, artifacts)
                    await panel.fetch_node_secret(artifacts)
                elif stage == "docker":
                    if spec.role == "haproxy_entry":
                        from .haproxy import deploy_haproxy

                        await deploy_haproxy(remote, spec, artifacts, log, checkpoint=checkpoint)
                    else:
                        await deploy_node(
                            remote,
                            spec,
                            artifacts,
                            log,
                            checkpoint=checkpoint,
                            runtime_only=runtime_upgrade and confirmed_runtime,
                        )
                        artifacts["deployed_node_image"] = NODE_IMAGE
                        artifacts.pop("node_image_update", None)
                elif stage == "addons":
                    await install_addons(remote, spec, artifacts, log, checkpoint=checkpoint)
                    if spec.role != "haproxy_entry":
                        await panel.update_profile(spec, artifacts, build_profile(spec, artifacts))
                elif stage == "cdn" and spec.transport.startswith("cdn_"):
                    if spec.transport == "cdn_yandex_v2":
                        from .cdn_probe import verify_cdn_chain
                        from .remote import confirm_yandex_cname, sync_yandex_http_origin

                        await configure_cdn(
                            spec,
                            secrets,
                            artifacts,
                            checkpoint,
                            origin_sync=lambda target, state: sync_yandex_http_origin(remote, target, state),
                            cname_check=lambda target, state: confirm_yandex_cname(remote, target, state),
                        )
                        await verify_cdn_chain(remote, spec, artifacts, panel, checkpoint, log)
                        cdn_verified_now = True
                    else:
                        await configure_cdn(spec, secrets, artifacts, checkpoint)
                elif stage == "panel_squad":
                    if spec.transport == "cdn_yandex_v2" and not cdn_verified_now:
                        from .cdn_probe import verify_cdn_chain

                        await verify_cdn_chain(remote, spec, artifacts, panel, checkpoint, log)
                        cdn_verified_now = True
                    await panel.add_to_squad(spec, artifacts)
                elif stage == "chain_verify":
                    await _verify_cascade_chain(snapshot, spec, artifacts, panel, checkpoint, log)
                    chain_verified_now = True
                elif stage == "panel_host" and spec.publish_host:
                    if spec.transport == "cdn_yandex_v2" and not cdn_verified_now:
                        from .cdn_probe import verify_cdn_chain

                        await verify_cdn_chain(remote, spec, artifacts, panel, checkpoint, log)
                        cdn_verified_now = True
                    if not verified_now and not await panel.check_online(spec, artifacts):
                        raise InstallError("verify", "Нода отключилась во время ожидания DNS; хост ещё не опубликован")
                    if spec.role in ENTRY_ROLES and not verified_now:
                        await _check_cascade_routes(remote, spec, artifacts, snapshot=snapshot, panel=panel)
                    if spec.role == "haproxy_entry":
                        from .haproxy import check_haproxy

                        await check_haproxy(remote, spec, artifacts)
                        await panel.add_to_squad(spec, artifacts)
                    if spec.role in ENTRY_ROLES and not chain_verified_now:
                        await _verify_cascade_chain(snapshot, spec, artifacts, panel, checkpoint, log)
                        chain_verified_now = True
                    await panel.ensure_host(spec, artifacts)
                elif stage == "verify":
                    if spec.role in ENTRY_ROLES:
                        await _check_cascade_routes(remote, spec, artifacts, snapshot=snapshot, panel=panel)
                    if not await panel.check_online(spec, artifacts):
                        started = artifacts.setdefault("verify_started_at", time.time())
                        await checkpoint(artifacts)
                        if time.time() - started < 180:
                            raise InstallWaitingError("Ожидание подтверждения подключения ноды панелью", retry_after=30)
                        from .diagnostics import connection_failure

                        raise InstallError(
                            "verify", await connection_failure(panel, remote, spec, artifacts, checkpoint)
                        )
                    if spec.role == "haproxy_entry":
                        from .haproxy import check_haproxy

                        await check_haproxy(remote, spec, artifacts)
                    if spec.transport == "hysteria2":
                        from .checks import check_hysteria

                        await check_hysteria(remote, spec)
                    if spec.transport == "cdn_yandex_v2" and "cdn" in artifacts["done"]:
                        from .cdn_probe import verify_cdn_chain

                        await verify_cdn_chain(remote, spec, artifacts, panel, checkpoint, log)
                        cdn_verified_now = True
                    verified_now = True
                artifacts["done"].append(stage)
                await checkpoint(artifacts)
            artifacts["installed"] = True
            await checkpoint(artifacts)


async def _cleanup_cascade_contexts(snapshot: dict, checkpoint) -> None:
    """Восстанавливает старые связи каскада только по однозначному снимку выхода."""
    artifacts = snapshot["artifacts"]
    cascades = [
        item
        for state in _route_states(artifacts)
        for item in [state.get("cascade"), *state.get("retained_cascades", [])]
        if item
    ]
    unresolved = [
        item
        for item in cascades
        if isinstance(item, dict) and not all(item.get(key) for key in ("panel_ref", "exit_install_id", "inbound_uuid"))
    ]
    if not unresolved:
        return
    candidates = []
    async with async_session_maker() as session:
        rows = (
            await session.execute(select(RemnawaveInstall).where(RemnawaveInstall.owner_id == snapshot["owner_id"]))
        ).scalars()
        for row in rows:
            if row.id == snapshot["id"]:
                continue
            try:
                saved = vault.open(row.id, row.encrypted_artifacts)
            except InstallError:
                continue
            if saved.get("install_id") != row.id or not saved.get("inbound_uuid"):
                continue
            for params in _approved_specs(row, saved):
                if params.get("role") != "exit":
                    continue
                candidates.append({
                    "address": params.get("cascade_address") or params.get("address"),
                    "port": params.get("client_port", 443),
                    "public_key": saved.get("public_key"),
                    "panel_ref": params.get("panel_ref"),
                    "exit_install_id": row.id,
                    "inbound_uuid": saved["inbound_uuid"],
                    **{key: saved[key] for key in ("profile_uuid", "node_uuid") if saved.get(key)},
                })
    contexts = artifacts.setdefault("cleanup_cascade_contexts", {})
    edit = artifacts.get("edit") or {}
    entry_specs = [
        snapshot["params"],
        *[edit.get(key) for key in ("before", "after", "previous_target")],
        *(edit.get("applied_specs") or {}).values(),
    ]
    exit_ids = {exit_id for item in entry_specs if isinstance(item, dict) for exit_id in _exit_ids(item)}
    for cascade in unresolved:
        nonce = cascade.get("nonce")
        if not isinstance(nonce, str) or not nonce:
            raise InstallError(
                "panel_cleanup",
                "У старого каскада отсутствует идентификатор владельца; запись сохранена",
                retryable=False,
            )
        complete = all(cascade.get(key) for key in ("address", "port", "public_key"))
        matches = {
            json.dumps(
                {key: value for key, value in item.items() if key not in {"address", "port", "public_key"}},
                sort_keys=True,
            )
            for item in candidates
            if all(cascade.get(key) is None or item[key] == cascade[key] for key in ("address", "port", "public_key"))
            and (complete or (len(exit_ids) == 1 and item["exit_install_id"] in exit_ids))
        }
        if len(matches) != 1:
            raise InstallError(
                "panel_cleanup",
                "Не удалось однозначно определить собственную выходную ноду старого каскада; запись сохранена",
                retryable=False,
            )
        context = json.loads(matches.pop())
        if contexts.get(nonce) not in (None, context):
            raise InstallError(
                "panel_cleanup",
                "Сохранённая связь каскада противоречит выходной ноде; запись сохранена",
                retryable=False,
            )
        contexts[nonce] = context
    await checkpoint(artifacts)


async def _finish_deletion(job_id: str, token: str) -> tuple[int, int | None]:
    """Удаляет запись после очистки и сохраняет адрес открытого меню."""
    async with async_session_maker() as session:
        row = await _row(session, job_id)
        await _pair_rows(session, row, lock=True)
        if row.lease_token != token or row.status != "running" or row.pause_requested:
            raise asyncio.CancelledError
        await _authorize(row.owner_id)
        await _guard_dependents(session, row)
        artifacts = vault.open(row.id, row.encrypted_artifacts)
        if not (artifacts.get("panel_cleanup") or {}).get("completed"):
            raise InstallError("panel_cleanup", "Очистка панели не подтверждена; запись сохранена", retryable=False)
        if _full_deletion(artifacts):
            await _guard_remote_owner(session, row, artifacts)
            for key, label in (("remote_cleanup", "Сервера"), ("cloud_cleanup", "CDN")):
                if not (artifacts.get(key) or {}).get("completed"):
                    raise InstallError(key, f"Очистка {label} не подтверждена; запись сохранена", retryable=False)
        anchor = row.chat_id, row.progress_message_id
        await _unlink_pair(session, row)
        await session.delete(row)
        await session.commit()
        return anchor


async def _notify_deleted(
    bot, anchor: tuple[int, int | None], *, full: bool = False, warnings: list[str] | None = None
) -> None:
    """Показывает успех только после фиксации удаления записи."""
    if bot is None or anchor[1] is None:
        return
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

    with suppress(Exception):
        text = (
            "Нода удалена с VPS, из Remnawave и бота; ресурсы CDN очищены"
            if full
            else "Запись и объекты панели удалены"
        )
        if full:
            text += ". Виртуальная машина и DNS-записи у регистратора сохраняются"
        if warnings:
            text += "\n" + "\n".join(warnings)
        await bot.edit_message_text(
            text,
            chat_id=anchor[0],
            message_id=anchor[1],
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="Все установки", callback_data="rwi:list::")]]
            ),
            request_timeout=10,
        )


async def _execute_deletion(snapshot: dict, checkpoint, log) -> None:
    """Очищает выбранные ресурсы с сохранением каждого этапа."""
    from .panel_cleanup import cleanup_panel

    artifacts = snapshot["artifacts"]
    if not isinstance(artifacts.get("deletion"), dict):
        raise InstallError("panel_cleanup", "План удаления недоступен; запись сохранена", retryable=False)
    identifier = artifacts.get("install_id")
    if identifier and identifier != snapshot["id"]:
        raise InstallError(
            "panel_cleanup", "Снимок объектов относится к другой установке; запись сохранена", retryable=False
        )
    if not identifier:
        if any(
            artifacts.get(key)
            for key in (
                "profile_uuid",
                "inbound_uuid",
                "node_uuid",
                "host_uuid",
                "cascade",
                "retained_cascades",
                "cascade_routes",
                "retired_cascade_routes",
            )
        ):
            raise InstallError(
                "panel_cleanup",
                "В снимке объектов отсутствует идентификатор установки; запись сохранена",
                retryable=False,
            )
        artifacts["install_id"] = snapshot["id"]
        await checkpoint(artifacts)
    await _cleanup_cascade_contexts(snapshot, checkpoint)

    async def panel_log(stage):
        label = build_progress("running", stage, artifacts, _STAGES, snapshot["params"])["current"]
        await log(label, stage=stage)

    full = _full_deletion(artifacts)
    spec = InstallSpec.from_dict(snapshot["params"], complete=full)
    if full:
        from .cloud_cleanup import cleanup_cloud
        from .remote import RemoteServer, owner_id
        from .remote_cleanup import cleanup_remote

        _require_deletion_credentials(spec, snapshot["secrets"], artifacts)
        spec._owner_id = artifacts.get("remote_owner_id") or owner_id(spec)
        await cleanup_panel(spec, artifacts, checkpoint, panel_log, preflight_only=True)
        await log("Проверка ресурсов CDN", stage="delete:cloud_cleanup")
        await cleanup_cloud(spec, snapshot["secrets"], artifacts, checkpoint, panel_log, preflight_only=True)
        if not (artifacts.get("remote_cleanup") or {}).get("completed"):
            await log("Удаление ноды с VPS", stage="delete:server_cleanup")
            async with RemoteServer(spec, snapshot["secrets"]) as remote:
                await cleanup_remote(remote, spec, artifacts, checkpoint, panel_log)
            if not (artifacts.get("remote_cleanup") or {}).get("completed"):
                raise InstallError("server_cleanup", "Очистка VPS не подтверждена; запись сохранена", retryable=False)
        done = artifacts["deletion"].setdefault("done", [])
        if "server_cleanup" not in done:
            done.append("server_cleanup")
        await checkpoint(artifacts)
        await log("Удаление ресурсов CDN", stage="delete:cloud_cleanup")
        await cleanup_cloud(spec, snapshot["secrets"], artifacts, checkpoint, panel_log)
        if not (artifacts.get("cloud_cleanup") or {}).get("completed"):
            raise InstallError("cloud_cleanup", "Очистка CDN не подтверждена; запись сохранена", retryable=False)
        if "cloud_cleanup" not in done:
            done.append("cloud_cleanup")
        await checkpoint(artifacts)

    await cleanup_panel(spec, artifacts, checkpoint, panel_log)
    if not (artifacts.get("panel_cleanup") or {}).get("completed"):
        raise InstallError(
            "panel_cleanup", "Панель не подтвердила завершение очистки; запись сохранена", retryable=False
        )
    done = artifacts["deletion"].setdefault("done", [])
    if "panel_cleanup" not in done:
        done.append("panel_cleanup")
    await checkpoint(artifacts)
    await log("Удаление записи из бота", stage="delete:record")


async def process_job(job_id: str, bot=None) -> None:
    """Захватывает задачу, выполняет ввод-вывод и закрывает аренду."""
    token, now = uuid.uuid4().hex, datetime.utcnow()
    deletion, removed = False, False
    async with async_session_maker() as session:
        row = await _row(session, job_id)
        paired = await _pair_rows(session, row, lock=True)
        if row.status not in _ACTIVE or (row.lease_until and row.lease_until > now):
            return
        if row.pause_requested:
            row.status, row.pause_requested, row.lease_token, row.lease_until = "paused", False, None, None
            row.next_retry_at = None
            await session.commit()
            return
        if row.status == "cancel_requested":
            row.status, row.lease_token, row.lease_until = "canceled", None, None
            await session.commit()
            return
        deletion = _deleting(row)
        if deletion:
            artifacts = {}
            with suppress(InstallError):
                artifacts = vault.open(row.id, row.encrypted_artifacts)
            cleanup = artifacts.get("deletion") or {}
            waiting = cleanup.get("wait_for") or []
            if waiting:
                dependencies = (
                    (await session.execute(select(RemnawaveInstall).where(RemnawaveInstall.id.in_(waiting))))
                    .scalars()
                    .all()
                )
                if dependencies:
                    blocked = any(
                        not _pending_batch_dependency(row, dependency, cleanup.get("batch_id"))
                        for dependency in dependencies
                    )
                    row.stage = "delete:waiting"
                    row.status = "failed" if blocked else "queued"
                    row.next_retry_at = None if blocked else now + timedelta(seconds=10)
                    row.error = (
                        "Сначала завершите удаление входных нод этой пачки, затем повторите удаление выхода"
                        if blocked
                        else None
                    )
                    await session.commit()
                    return
        if len(paired) == 2 and row.id == paired[0].id and not deletion:
            artifacts = vault.open(row.id, row.encrypted_artifacts)
            exit_row = paired[1]
            if not artifacts.get("installed") and (
                exit_row.status not in {"succeeded", "warning"} or exit_row.pause_requested or _deleting(exit_row)
            ):
                row.stage = "waiting_exit"
                if exit_row.status in _ACTIVE and not exit_row.pause_requested and not _deleting(exit_row):
                    row.status, row.next_retry_at = "queued", now + timedelta(seconds=10)
                    row.error = None
                else:
                    row.status, row.next_retry_at = "failed", None
                    row.error = "Сервер 2 — выход каскада — не готов. Откройте его карточку и завершите установку, затем повторите установку входа"
                await session.commit()
                await _notify(bot, job_id)
                return
        row.status, row.lease_token, row.lease_until = "running", token, now + timedelta(seconds=_LEASE_SECONDS)
        row.attempt_count += 1
        row.error, row.next_retry_at = None, None
        await session.commit()
    snapshot, heartbeat = None, None
    try:
        snapshot = await _snapshot(job_id, include_secrets=False) if deletion else await _snapshot(job_id)
        if deletion and _deletion_requires_credentials(snapshot["artifacts"]):
            snapshot = await _snapshot(job_id)
        await _authorize(snapshot["owner_id"])
        artifacts, secrets = snapshot["artifacts"], snapshot["secrets"]

        async def checkpoint(value):
            cleaned = {key: item for key, item in value.items() if key != "secrets"}
            await _save(job_id, token, artifacts=cleaned)

        async def log(message, *, stage=None):
            values = {"stage": stage} if stage else {}
            cleaned = {key: item for key, item in artifacts.items() if key != "secrets"}
            await _save(job_id, token, artifacts=cleaned, log=_redact(message, secrets, artifacts), **values)

        heartbeat = asyncio.create_task(_heartbeat(job_id, token, asyncio.current_task(), bot=bot))
        if deletion:
            async with async_session_maker() as session:
                current = await _row(session, job_id, lock=True)
                if current.lease_token != token or current.pause_requested or current.status != "running":
                    raise asyncio.CancelledError
                await _guard_dependents(session, current)
                if _full_deletion(artifacts):
                    await _guard_remote_owner(session, current, artifacts)
            await _execute_deletion(snapshot, checkpoint, log)
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat
            heartbeat = None
            anchor = await _finish_deletion(job_id, token)
            removed = True
            await _notify_deleted(
                bot,
                anchor,
                full=_full_deletion(artifacts),
                warnings=list((artifacts.get("remote_cleanup") or {}).get("warnings", [])),
            )
            return
        attachment = artifacts.get("extra_exit_attachment") or {}
        if attachment.get("status") in {"pending", "authorized"} and artifacts.get("installed"):
            result = None
        else:
            result = await _execute(snapshot, checkpoint, log)
        warnings = snapshot["artifacts"].get("warnings", [])
        values = {}
        if result:
            edit = artifacts.pop("edit")
            artifacts["last_edit"] = {"fields": edit["changed"], "finished_at": time.time()}
            if edit.get("extra_exit_child"):
                artifacts["last_edit"]["extra_exit_child"] = edit["extra_exit_child"]
            if not result["resume_install"]:
                artifacts["last_edit"]["progress"] = {
                    "operations": list(edit.get("operations", [])),
                    "done": list(edit.get("done", [])),
                }
            artifacts.pop("dns_wait", None)
            values.update(
                params=result["params"], fingerprint=result["fingerprint"], address=result["params"]["address"]
            )
        resume = bool(result and result["resume_install"])
        if (
            (artifacts.get("extra_exit_attachment") or {}).get("status") in {"authorized", "pending"}
            and artifacts.get("installed")
            and not resume
        ):
            from .attachment import finish_attachment

            await finish_attachment(job_id, token, artifacts, values, globals())
            return
        await _save(
            job_id,
            token,
            artifacts={key: value for key, value in artifacts.items() if key != "secrets"},
            status="queued" if resume else "warning" if warnings else "succeeded",
            stage="preflight" if resume else "done",
            next_retry_at=datetime.utcnow() if resume else None,
            dns_records=[],
            error=_redact("; ".join(warnings), secrets, artifacts) if warnings else None,
            **values,
        )
    except InstallWaitingError as error:
        safe = _redact(
            error.message, snapshot["secrets"] if snapshot else {}, snapshot["artifacts"] if snapshot else {}
        )
        next_retry = datetime.utcnow() + timedelta(seconds=max(30, error.retry_after))
        if error.records and snapshot:
            marker = json.dumps(error.records, sort_keys=True)
            waiting = snapshot["artifacts"].get("dns_wait", {})
            if waiting.get("records") != marker:
                waiting = {"records": marker, "started_at": time.time()}
                snapshot["artifacts"]["dns_wait"] = waiting
            if time.time() - waiting["started_at"] >= 3600:
                next_retry = None
                safe += ". Автопроверка приостановлена; нажмите «Проверить» после изменения DNS"
            await checkpoint(snapshot["artifacts"])
        await _save(
            job_id,
            token,
            status="waiting_dns",
            error=safe,
            dns_records=error.records,
            next_retry_at=next_retry,
        )
    except (InstallError, ValueError) as error:
        safe = _redact(str(error), snapshot["secrets"] if snapshot else {}, snapshot["artifacts"] if snapshot else {})
        await _save(
            job_id,
            token,
            status="failed",
            error=safe,
            retryable=getattr(error, "retryable", True),
            stage=("delete:" if deletion else "") + getattr(error, "step", "validation").removeprefix("delete:"),
        )
    except asyncio.CancelledError:
        if removed:
            raise
        async with async_session_maker() as session:
            row = await _row(session, job_id, lock=True)
            if row.lease_token == token:
                if row.status == "cancel_requested":
                    row.status, row.stage = "canceled", "delete:stopped" if deletion else "stopped"
                elif row.pause_requested:
                    row.status, row.pause_requested = "paused", False
                    row.next_retry_at = None
                else:
                    row.status, row.error = (
                        "failed",
                        "Работа прервана. Проверьте состояние сервера и нажмите «Повторить»",
                    )
                await session.commit()
        raise
    except Exception:
        await _save(
            job_id,
            token,
            status="failed",
            error="Непредвиденная ошибка установщика. Сохранённые этапы доступны для повторного запуска",
            **({"stage": "delete:panel_cleanup"} if deletion else {}),
        )
    finally:
        if heartbeat:
            heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat
        if not removed:
            attachment_child = None
            async with async_session_maker() as session:
                row = (
                    await session.execute(
                        select(RemnawaveInstall).where(RemnawaveInstall.id == job_id).with_for_update()
                    )
                ).scalar_one_or_none()
                if row is not None and row.lease_token == token:
                    from .attachment import attachment_child_id

                    with suppress(InstallError):
                        attachment_child = attachment_child_id(vault.open(row.id, row.encrypted_artifacts))
                    if row.status == "cancel_requested":
                        row.status, row.stage = "canceled", "delete:stopped" if deletion else "stopped"
                    elif row.pause_requested:
                        row.status, row.pause_requested, row.next_retry_at = "paused", False, None
                    row.lease_token, row.lease_until = None, None
                await session.commit()
            await _notify(bot, job_id)
            if attachment_child:
                await _notify(bot, attachment_child)


def _due_jobs_query(now: datetime):
    """Выбирает готовые задачи раньше ожидающих удалений каскада."""
    return (
        select(RemnawaveInstall.id)
        .where(
            RemnawaveInstall.status.in_(_ACTIVE),
            or_(RemnawaveInstall.status != "waiting_dns", RemnawaveInstall.next_retry_at.is_not(None)),
            or_(RemnawaveInstall.lease_until.is_(None), RemnawaveInstall.lease_until <= now),
            or_(RemnawaveInstall.next_retry_at.is_(None), RemnawaveInstall.next_retry_at <= now),
        )
        .order_by(
            case((RemnawaveInstall.stage == "delete:waiting", 1), else_=0),
            RemnawaveInstall.created_at,
            RemnawaveInstall.id,
        )
        .limit(10)
    )


async def installer_loop(bot, sessionmaker=None) -> None:
    """Возобновляет устойчивую очередь и удаляет просроченные доступы."""
    from logger import logger

    active: dict[str, asyncio.Task] = {}
    try:
        while True:
            for job_id, task in list(active.items()):
                if task.done():
                    with suppress(asyncio.CancelledError, Exception):
                        task.result()
                    del active[job_id]
            try:
                now = datetime.utcnow()
                async with async_session_maker() as session:
                    await session.execute(
                        update(RemnawaveInstall)
                        .where(
                            RemnawaveInstall.secrets_expire_at <= now,
                            RemnawaveInstall.status.not_in(["running", "cancel_requested"]),
                        )
                        .values(encrypted_secrets=None, secrets_expire_at=None)
                    )
                    due = (await session.execute(_due_jobs_query(now))).scalars().all()
                    await session.commit()
                for job_id in due:
                    if len(active) >= 2:
                        break
                    if job_id not in active:
                        active[job_id] = asyncio.create_task(
                            process_job(job_id, bot), name="remnawave-install:" + job_id
                        )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("[RemnawaveInstaller] Очередь временно недоступна")
            await asyncio.sleep(5)
    finally:
        for task in active.values():
            task.cancel()
        await asyncio.gather(*active.values(), return_exceptions=True)
