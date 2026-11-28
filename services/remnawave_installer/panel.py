import asyncio
import copy
import ipaddress
import re
import uuid

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any
from urllib.parse import quote

from .defaults import get_install_defaults as get_install_defaults
from .profiles import reality_public_key
from .types import NODE_VERSION, PANEL_MIN_VERSION, TCP_REALITY_TRANSPORTS, InstallError, InstallSpec


Checkpoint = Callable[[dict], Awaitable[None]]
_SQUAD_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


def _route_artifacts(spec: InstallSpec, artifacts: dict) -> list[tuple[InstallSpec, dict]]:
    """Сопоставляет направления с собственными артефактами."""
    routes = spec.cascade_specs()
    return [
        (
            route,
            artifacts
            if index == 0
            else artifacts.setdefault("cascade_routes", {}).setdefault(route.exit_install_id, {}),
        )
        for index, route in enumerate(routes)
    ]


def _inbound_ids(spec: InstallSpec, artifacts: dict) -> list[str]:
    """Возвращает собственные инбаунды активных направлений."""
    return [_uuid(child.get("inbound_uuid"), "инбаунд") for _, child in _route_artifacts(spec, artifacts)]


def _uuid(value: Any, label: str) -> str:
    """Проверяет идентификатор объекта панели."""
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError) as error:
        raise InstallError("panel", f"Панель вернула некорректный UUID: {label}") from error


def _host_identity_matches(host: Any, expected: dict) -> bool:
    """Сверяет адрес и привязку хоста независимо от оформления."""
    if not isinstance(host, dict) or not isinstance(expected, dict):
        return False
    inbound, binding = host.get("inbound"), expected.get("inbound")
    return bool(
        isinstance(inbound, dict)
        and isinstance(binding, dict)
        and host.get("address") == expected.get("address")
        and type(host.get("port")) is int
        and host.get("port") == expected.get("port")
        and all(
            binding.get(key) and inbound.get(key) == binding[key]
            for key in ("configProfileUuid", "configProfileInboundUuid")
        )
    )


def _cdn_transport_matches(host: dict, expected: dict) -> bool:
    """Сверяет фактические клиентские параметры проверенного CDN."""
    fields = (
        "address",
        "port",
        "inbound",
        "nodes",
        "sni",
        "host",
        "alpn",
        "fingerprint",
        "securityLayer",
        "path",
        "xhttpExtraParams",
        "overrideSniFromAddress",
        "keepSniBlank",
    )
    return all(host.get(key) == expected[key] for key in fields if key in expected)


def _listens_on(inbound: dict, address: str) -> bool:
    """Проверяет доступность нужного IP в настройках инбаунда."""
    try:
        listener = ipaddress.ip_address(inbound.get("listen", "::"))
        target = ipaddress.ip_address(address)
    except (ValueError, TypeError):
        return False
    if not listener.is_unspecified:
        return listener == target
    stream = inbound.get("streamSettings") or {}
    if not isinstance(stream, dict):
        return False
    sockopt = stream.get("sockopt") or {}
    if not isinstance(sockopt, dict):
        return False
    return target.version == 6 or sockopt.get("v6only") is not True


def _validate_cascade_profile(profile: dict, target: dict, *, proxy_protocol: bool, step: str) -> None:
    """Сверяет живой транспорт выхода с сохранёнными параметрами."""
    config = profile.get("config") if isinstance(profile, dict) else None
    configured = config.get("inbounds") if isinstance(config, dict) else None
    metadata = profile.get("inbounds") if isinstance(profile, dict) else None
    inbound = configured[0] if isinstance(configured, list) and len(configured) == 1 else None
    stream = inbound.get("streamSettings") if isinstance(inbound, dict) else None
    tcp = stream.get("rawSettings", stream.get("tcpSettings")) if isinstance(stream, dict) else None
    reality = stream.get("realitySettings") if isinstance(stream, dict) else None
    names = reality.get("serverNames") if isinstance(reality, dict) else None
    short_ids = reality.get("shortIds") if isinstance(reality, dict) else None
    try:
        public_key = reality_public_key(reality.get("privateKey")) if isinstance(reality, dict) else None
    except (ValueError, TypeError):
        public_key = None
    if (
        not isinstance(profile, dict)
        or profile.get("uuid") != target.get("profile_uuid")
        or not isinstance(metadata, list)
        or len(metadata) != 1
        or not isinstance(metadata[0], dict)
        or metadata[0].get("uuid") != target.get("inbound_uuid")
        or metadata[0].get("profileUuid") != target.get("profile_uuid")
        or not isinstance(inbound, dict)
        or metadata[0].get("tag") != inbound.get("tag")
        or target.get("inbound_tag")
        and inbound.get("tag") != target["inbound_tag"]
        or inbound.get("protocol") != "vless"
        or inbound.get("port") != target.get("port")
        or not _listens_on(inbound, target.get("address"))
        or not isinstance(stream, dict)
        or stream.get("network") not in {"tcp", "raw"}
        or stream.get("security") != "reality"
        or proxy_protocol
        and (not isinstance(tcp, dict) or tcp.get("acceptProxyProtocol") is not True)
        or not proxy_protocol
        and isinstance(tcp, dict)
        and tcp.get("acceptProxyProtocol") is True
        or not isinstance(names, list)
        or target.get("server_name") not in names
        or not isinstance(short_ids, list)
        or not target.get("short_id")
        or target["short_id"] not in short_ids
        or not public_key
        or public_key != target.get("public_key")
    ):
        raise InstallError(
            step,
            "Профиль выхода HAProxy не подтвердил TCP Reality и PROXY protocol"
            if proxy_protocol
            else "Профиль выхода каскада изменён вне установщика; проверьте адрес, порт и параметры Reality",
            retryable=False,
        )


def _node_online(node: dict) -> bool:
    """Подтверждает готовность ноды получать конфигурацию и пользователей."""
    versions = node.get("versions") or {}
    return bool(
        isinstance(versions, dict)
        and node.get("isConnected") is True
        and node.get("isDisabled") is False
        and node.get("isConnecting") is False
        and versions.get("node") == NODE_VERSION
        and versions.get("xray")
    )


def _node_version(value: Any) -> str | None:
    """Ограничивает диагностику безопасным номером версии."""
    if not isinstance(value, str) or len(value) > 64:
        return None
    match = re.fullmatch(r"v?([0-9]+(?:\.[0-9]+){1,3})(?:[-+][A-Za-z0-9][A-Za-z0-9._+-]{0,32})?", value)
    return match[1] if match else None


def _node_failure(node: dict) -> str:
    """Классифицирует ошибку панели без раскрытия её текста."""
    if _node_online(node):
        return "none"
    if node.get("isDisabled") is True:
        return "disabled"
    if node.get("isConnecting") is True:
        return "connecting"
    status = node.get("lastStatusMessage")
    status = status[:4096].lower() if isinstance(status, str) else ""
    for failure, patterns in (
        ("timeout", (r"timed?\s*out", r"timeout", r"etimedout")),
        ("connection_refused", (r"econnrefused", r"connection refused")),
        ("no_route", (r"no route", r"network.*unreachable", r"host.*unreachable", r"ehostunreach", r"enetunreach")),
        ("tls", (r"certificate", r"\btls\b", r"\bssl\b", r"handshake")),
        (
            "authentication",
            (
                r"unauthori[sz]ed",
                r"authentication",
                r"forbidden",
                r"invalid.*secret",
                r"\b(?:http|status(?: code)?)\s*[:=]?\s*(?:401|403)\b",
            ),
        ),
        (
            "xray_configuration",
            (r"xray.*(?:error|failed|invalid|config)", r"(?:failed|invalid).*config", r"failed.*xray", r"xray_core"),
        ),
    ):
        if any(re.search(pattern, status) for pattern in patterns):
            return failure
    versions = node.get("versions")
    if node.get("isConnected") is True and isinstance(versions, dict):
        if versions.get("node") != NODE_VERSION:
            return "node_version_mismatch"
        if not versions.get("xray"):
            return "xray_not_running"
    return "not_connected"


def _approved_specs(artifacts: dict, previous_spec: InstallSpec, spec: InstallSpec) -> list[InstallSpec]:
    """Читает подтверждённые варианты текущего изменения."""
    edit = artifacts.get("edit") or {}
    approved = [previous_spec, spec]
    values = [edit.get("before"), edit.get("previous_target"), *(edit.get("applied_specs") or {}).values()]
    for value in values:
        if not isinstance(value, dict):
            continue
        try:
            candidate = InstallSpec.from_dict(value)
        except (ValueError, TypeError):
            continue
        if (
            candidate.panel_ref == previous_spec.panel_ref
            and candidate.address == previous_spec.address
            and candidate.role == previous_spec.role
        ):
            approved.append(candidate)
    return approved


async def list_panel_options() -> list[dict]:
    """Возвращает настроенные панели без ключей доступа."""
    from database import async_session_maker, get_servers

    async with async_session_maker() as session:
        grouped = await get_servers(session, include_enabled=True)
    panels: dict[str, set[str]] = {}
    for cluster, servers in grouped.items():
        for server in servers:
            if str(server.get("panel_type") or "").lower() != "remnawave":
                continue
            api_url = str(server.get("api_url") or "").strip().rstrip("/")
            if api_url:
                panels.setdefault(api_url, set()).add(str(cluster))
    return [{"panel_ref": url, "name": ", ".join(sorted(names))} for url, names in sorted(panels.items())]


async def _resolve_panel_url(panel_ref: str) -> str:
    """Находит единственную настроенную панель."""
    from database import async_session_maker, get_servers

    async with async_session_maker() as session:
        grouped = await get_servers(session, include_enabled=True)
    matched = set()
    for cluster, servers in grouped.items():
        for server in servers:
            if str(server.get("panel_type") or "").lower() != "remnawave":
                continue
            api_url = str(server.get("api_url") or "").strip().rstrip("/")
            if api_url and panel_ref in {str(cluster), str(server.get("server_name")), api_url}:
                matched.add(api_url)
    if len(matched) != 1:
        raise InstallError("panel", "Настроенная панель не найдена или выбор неоднозначен", retryable=False)
    return matched.pop()


async def list_squad_options(panel_ref: str) -> list[dict]:
    """Возвращает сквады выбранной настроенной панели."""
    async with InstallerPanel(InstallSpec(panel_ref=panel_ref)) as panel:
        await panel.ensure_version()
        return [{"uuid": item["uuid"], "name": item["name"]} for item in await panel.list_squads()]


@asynccontextmanager
async def _open_panel(spec: InstallSpec):
    """Открывает клиент с существующей авторизацией панели."""
    from panels.remnawave_runtime import remnawave_api
    from settings.config import REMNAWAVE_LOGIN, REMNAWAVE_PASSWORD

    api_url = await _resolve_panel_url(spec.panel_ref)
    async with remnawave_api(api_url) as api:
        if not await api.login(REMNAWAVE_LOGIN, REMNAWAVE_PASSWORD):
            raise InstallError("panel", "Не удалось авторизоваться в настроенной панели")
        yield api


class InstallerPanel:
    def __init__(self, spec: InstallSpec, checkpoint: Checkpoint | None = None) -> None:
        self.spec = spec
        self.checkpoint = checkpoint
        self.api = None
        self._context = None
        self._version_checked = False

    async def __aenter__(self) -> "InstallerPanel":
        self._context = _open_panel(self.spec)
        self.api = await self._context.__aenter__()
        return self

    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        if self._context is not None:
            await self._context.__aexit__(exc_type, exc_value, traceback)
        self.api = None
        self._version_checked = False

    async def _save(self, artifacts: dict, checkpoint: Checkpoint | None = None) -> None:
        """Сохраняет снимок до следующего внешнего изменения."""
        callback = checkpoint or self.checkpoint
        if callback:
            await callback(artifacts)

    @asynccontextmanager
    async def probe_access(
        self, inbound_uuid: str, artifacts: dict, checkpoint: Checkpoint | None = None
    ) -> AsyncIterator[dict[str, str]]:
        """Ограничивает проверочный доступ одним инбаундом."""
        from .probe_access import managed_probe_access

        async with managed_probe_access(self, inbound_uuid, artifacts, checkpoint) as access:
            yield access

    @asynccontextmanager
    async def _route_scope(self, artifacts: dict, child: dict):
        """Сохраняет направление внутри общей установки."""
        if child is artifacts:
            yield artifacts
            return
        callback = self.checkpoint
        shared = {"install_id": artifacts.get("install_id"), "profile_uuid": artifacts.get("profile_uuid")}
        scoped = {**shared, **child}

        async def save(value):
            child.update({key: item for key, item in value.items() if key not in shared})
            if callback:
                await callback(artifacts)

        self.checkpoint = save
        try:
            yield scoped
        finally:
            child.update({key: item for key, item in scoped.items() if key not in shared})
            self.checkpoint = callback

    @staticmethod
    def _bind_inbounds(spec: InstallSpec, artifacts: dict, profile: dict, config: dict) -> None:
        """Подтверждает UUID собственных инбаундов по тегам."""
        metadata = profile.get("inbounds")
        configured = config.get("inbounds")
        if not isinstance(metadata, list) or not isinstance(configured, list) or len(metadata) != len(configured):
            raise InstallError("panel_profile", "Панель не вернула все инбаунды профиля")
        tags = [item.get("tag") for item in configured if isinstance(item, dict)]
        if (
            len(tags) != len(configured)
            or len(set(tags)) != len(tags)
            or not all(isinstance(tag, str) and tag for tag in tags)
        ):
            raise InstallError("panel_profile", "Теги инбаундов профиля некорректны", retryable=False)
        if len(tags) != len(spec.cascade_specs()):
            raise InstallError("panel_profile", "Состав профиля не соответствует направлениям", retryable=False)
        for (_, child), tag in zip(_route_artifacts(spec, artifacts), tags, strict=True):
            matches = [item for item in metadata if isinstance(item, dict) and item.get("tag") == tag]
            if len(matches) != 1 or matches[0].get("profileUuid") != profile.get("uuid"):
                raise InstallError("panel_profile", "Инбаунд профиля не определён однозначно")
            identifier = _uuid(matches[0].get("uuid"), "инбаунд")
            if child.get("inbound_uuid") and child["inbound_uuid"] != identifier:
                raise InstallError("panel_profile", "UUID сохранённого инбаунда изменился", retryable=False)
            if child.get("inbound_tag") and child["inbound_tag"] != tag:
                raise InstallError("panel_profile", "Тег сохранённого инбаунда изменился", retryable=False)
            child.update(inbound_uuid=identifier, inbound_tag=tag)

    @staticmethod
    def _update_intents(artifacts: dict, kind: str, identifier: str) -> list[dict]:
        """Возвращает сохранённые разрешённые записи одного объекта."""
        update = (artifacts.get("panel_updates") or {}).get(kind) or {}
        return update.get("approved", []) if update.get("uuid") == identifier else []

    async def _record_update(self, artifacts: dict, kind: str, identifier: str, *bodies: dict) -> None:
        """Фиксирует ожидаемую запись до обращения к панели."""
        artifacts.setdefault("panel_updates", {})[kind] = {"uuid": identifier, "approved": copy.deepcopy(list(bodies))}
        await self._save(artifacts)

    async def _call(self, method: str, path: str, body: dict | None = None, *, missing: bool = False):
        """Запрашивает панель без вывода секретных ответов."""
        if self.api is None:
            raise InstallError("panel", "Клиент панели не открыт")
        try:
            response = await self.api._request(method, path, json=body)
        except (asyncio.CancelledError, InstallError):
            raise
        except Exception as error:
            raise InstallError("panel", f"Панель недоступна при {method} {path}") from error
        if response.status_code == 404 and missing:
            return None
        expected = 201 if method == "POST" else 200
        if response.status_code != expected:
            raise InstallError("panel", f"Панель отклонила {method} {path}: HTTP {response.status_code}")
        try:
            payload = response.json()
        except (ValueError, TypeError) as error:
            raise InstallError("panel", "Панель вернула некорректный JSON") from error
        if not isinstance(payload, dict) or "response" not in payload:
            raise InstallError("panel", "Ответ панели Remnawave имеет некорректный формат")
        return payload["response"]

    async def ensure_version(self) -> str:
        """Проверяет минимальную поддерживаемую версию панели."""
        payload = await self._call("GET", "/system/metadata")
        version = payload.get("version") if isinstance(payload, dict) else None
        version_text = version.strip() if isinstance(version, str) and len(version) <= 128 else ""
        parsed = re.fullmatch(
            r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
            r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
            r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?",
            version_text,
        )
        if parsed is None:
            raise InstallError("panel", "Панель вернула некорректную версию Remnawave", retryable=False)
        if tuple(int(part) for part in parsed.groups()) < PANEL_MIN_VERSION:
            minimum = ".".join(str(part) for part in PANEL_MIN_VERSION)
            raise InstallError("panel", f"Для установки поддерживается Remnawave {minimum} и новее", retryable=False)
        self._version_checked = True
        return version

    async def _ready(self) -> None:
        """Проверяет контракт перед изменением панели."""
        if not self._version_checked:
            await self.ensure_version()

    async def list_profiles(self) -> list[dict]:
        """Читает профили по текущему контракту."""
        data = await self._call("GET", "/config-profiles")
        profiles = data.get("configProfiles") if isinstance(data, dict) else None
        if not isinstance(profiles, list) or any(not isinstance(item, dict) for item in profiles):
            raise InstallError("panel_profile", "Панель вернула некорректный список профилей")
        return profiles

    async def list_squads(self) -> list[dict]:
        """Читает доступные внутренние сквады."""
        data = await self._call("GET", "/internal-squads")
        squads = data.get("internalSquads") if isinstance(data, dict) else None
        if not isinstance(squads, list) or any(not isinstance(item, dict) for item in squads):
            raise InstallError("panel_host", "Панель вернула некорректный список сквадов")
        return squads

    async def fetch_node_secret(self, artifacts: dict, checkpoint: Checkpoint | None = None) -> str:
        """Получает сертификат ноды один раз на задачу."""
        await self._ready()
        if artifacts.get("node_secret"):
            return artifacts["node_secret"]
        await self._save(artifacts, checkpoint)
        result = await self._call("GET", "/keygen")
        secret = result.get("secretKey") if isinstance(result, dict) else None
        if not isinstance(secret, str) or not secret.strip():
            raise InstallError("panel_node", "Панель не вернула сертификат ноды")
        artifacts["node_secret"] = secret
        await self._save(artifacts, checkpoint)
        return secret

    async def ensure_profile(self, spec: InstallSpec, artifacts: dict, config: dict) -> dict:
        """Создаёт собственный профиль и сохраняет UUID инбаунда."""
        await self._ready()
        inbounds = config.get("inbounds")
        if not isinstance(inbounds, list) or not inbounds or any(not isinstance(item, dict) for item in inbounds):
            raise InstallError("panel_profile", "Профиль установки должен содержать инбаунды", retryable=False)
        tag = inbounds[0].get("tag")
        if not isinstance(tag, str) or not tag:
            raise InstallError("panel_profile", "У инбаунда отсутствует тег", retryable=False)
        profile_uuid = artifacts.get("profile_uuid")
        if profile_uuid:
            profile = await self._call("GET", f"/config-profiles/{_uuid(profile_uuid, 'профиль')}")
        else:
            profiles = await self.list_profiles()
            matching = [item for item in profiles if item.get("name") == spec.profile_name]
            if matching:
                install_id = artifacts.get("install_id")
                if len(matching) != 1 or not isinstance(install_id, str) or not tag.endswith("_" + install_id[:10]):
                    raise InstallError(
                        "panel_profile", "Имя профиля уже занято; чужой профиль не изменён", retryable=False
                    )
                profile = await self._call("GET", f"/config-profiles/{_uuid(matching[0].get('uuid'), 'профиль')}")
                if not isinstance(profile, dict) or profile.get("config") != config:
                    raise InstallError(
                        "panel_profile", "Конфигурация занятого профиля не соответствует задаче", retryable=False
                    )
            else:
                await self._save(artifacts)
                profile = await self._call("POST", "/config-profiles", {"name": spec.profile_name, "config": config})
            if not isinstance(profile, dict):
                raise InstallError("panel_profile", "Панель не вернула созданный профиль")
            artifacts["profile_uuid"] = _uuid(profile.get("uuid"), "профиль")
            await self._save(artifacts)
        if not isinstance(profile, dict) or profile.get("name") != spec.profile_name:
            raise InstallError("panel_profile", "Сохранённый профиль не соответствует задаче", retryable=False)
        if profile.get("config") != config:
            raise InstallError("panel_profile", "Конфигурация своего профиля изменена вне установщика", retryable=False)
        profile_uuid = _uuid(profile.get("uuid"), "профиль")
        self._bind_inbounds(spec, artifacts, profile, config)
        artifacts["profile_uuid"] = profile_uuid
        artifacts["profile_config"] = copy.deepcopy(config)
        artifacts["xhttp_extra"] = inbounds[0].get("streamSettings", {}).get("xhttpSettings", {}).get("extra", {})
        await self._save(artifacts)
        return {"profile_uuid": profile_uuid, "inbound_uuid": artifacts["inbound_uuid"]}

    async def update_profile(
        self, spec: InstallSpec, artifacts: dict, config: dict, *, previous_spec: InstallSpec | None = None
    ) -> dict:
        """Изменяет собственный профиль с сохранением инбаунда."""
        await self._ready()
        profile_uuid = _uuid(artifacts.get("profile_uuid"), "профиль")
        inbound_uuid = _uuid(artifacts.get("inbound_uuid"), "инбаунд")
        saved = await self._call("GET", f"/config-profiles/{profile_uuid}")
        configured = config.get("inbounds")
        previous_spec = previous_spec or spec
        approved_names = {item.profile_name for item in _approved_specs(artifacts, previous_spec, spec)}
        intents = self._update_intents(artifacts, "profile", profile_uuid)
        approved_names.update(item.get("name") for item in intents)
        if (
            not isinstance(saved, dict)
            or saved.get("uuid") != profile_uuid
            or saved.get("name") not in approved_names
            or not isinstance(configured, list)
            or not configured
            or any(not isinstance(item, dict) for item in configured)
            or not isinstance(saved.get("inbounds"), list)
            or not saved["inbounds"]
        ):
            raise InstallError("panel_profile", "Обновление чужого или изменённого профиля запрещено", retryable=False)
        matches = [
            item for item in saved.get("inbounds", []) if isinstance(item, dict) and item.get("uuid") == inbound_uuid
        ]
        if len(matches) != 1 or not matches[0].get("tag") or matches[0].get("profileUuid") != profile_uuid:
            raise InstallError("panel_profile", "Сохранённый инбаунд профиля изменён", retryable=False)
        tag = artifacts.get("inbound_tag") or matches[0]["tag"]
        if matches[0]["tag"] != tag:
            raise InstallError("panel_profile", "Сохранённый инбаунд профиля изменён", retryable=False)
        config = copy.deepcopy(config)
        config["inbounds"][0]["tag"] = tag
        approved_configs = [config, *(item.get("config") for item in intents)]
        if artifacts.get("profile_config") is not None:
            approved_configs.append(artifacts["profile_config"])
        if saved.get("config") not in approved_configs:
            raise InstallError(
                "panel_profile", "Профиль изменён вне установщика; обновление остановлено", retryable=False
            )
        previous_inbounds = (saved.get("config") or {}).get("inbounds")
        previous_tags = [item.get("tag") for item in previous_inbounds or [] if isinstance(item, dict)]
        owned = [
            artifacts,
            *(artifacts.get("cascade_routes") or {}).values(),
            *artifacts.get("retired_cascade_routes", []),
        ]
        identifiers = {}
        for item in owned:
            if item.get("inbound_tag") and item.get("inbound_uuid"):
                identifiers.setdefault(item["inbound_tag"], set()).add(item["inbound_uuid"])
        if (
            not isinstance(previous_inbounds, list)
            or len(previous_tags) != len(saved["inbounds"])
            or set(previous_tags) != {item.get("tag") for item in saved["inbounds"] if isinstance(item, dict)}
            or any(
                not isinstance(item, dict)
                or item.get("profileUuid") != profile_uuid
                or (identifiers.get(item.get("tag")) and item.get("uuid") not in identifiers[item["tag"]])
                for item in saved["inbounds"]
            )
        ):
            raise InstallError("panel_profile", "Состав собственного профиля изменён вне установщика", retryable=False)
        body = {"uuid": profile_uuid, "name": spec.profile_name, "config": config}
        if saved.get("name") == spec.profile_name and saved.get("config") == config:
            self._bind_inbounds(spec, artifacts, saved, config)
            artifacts.update(inbound_tag=tag, profile_config=config)
            await self._record_update(artifacts, "profile", profile_uuid, body)
            return {"profile_uuid": profile_uuid, "inbound_uuid": inbound_uuid}
        await self._record_update(
            artifacts,
            "profile",
            profile_uuid,
            {"uuid": profile_uuid, "name": saved["name"], "config": saved["config"]},
            body,
        )
        updated = await self._call("PATCH", "/config-profiles", body)
        matches = [
            item
            for item in (updated or {}).get("inbounds", [])
            if isinstance(item, dict) and item.get("uuid") == inbound_uuid
        ]
        if (
            len(matches) != 1
            or matches[0].get("tag") != tag
            or updated.get("uuid") != profile_uuid
            or updated.get("name") != spec.profile_name
            or updated.get("config") != config
        ):
            raise InstallError("panel_profile", "Обновление собственного профиля не подтверждено")
        self._bind_inbounds(spec, artifacts, updated, config)
        artifacts.update(inbound_tag=tag, profile_config=config)
        await self._record_update(artifacts, "profile", profile_uuid, body)
        return {"profile_uuid": profile_uuid, "inbound_uuid": inbound_uuid}

    async def update_node(self, previous_spec: InstallSpec, spec: InstallSpec, artifacts: dict) -> dict:
        """Меняет параметры собственной ноды без создания новой."""
        await self._ready()
        node_uuid = _uuid(artifacts.get("node_uuid"), "нода")
        node = await self._call("GET", f"/nodes/{node_uuid}")
        approved = _approved_specs(artifacts, previous_spec, spec)
        candidates = [
            {"uuid": node_uuid, "name": item.name, "address": item.address, "port": item.node_port} for item in approved
        ]
        candidates.extend(self._update_intents(artifacts, "node", node_uuid))
        if not isinstance(node, dict) or not any(
            all(node.get(key) == value for key, value in item.items()) for item in candidates
        ):
            raise InstallError("panel_node", "Параметры ноды не относятся к подтверждённому изменению", retryable=False)
        actual = copy.copy(spec)
        actual.name, actual.address, actual.node_port = node["name"], node["address"], node["port"]
        profile = node.get("configProfile") or {}
        current_ids = [item.get("uuid") for item in profile.get("activeInbounds", []) if isinstance(item, dict)]
        known_ids = {artifacts.get("inbound_uuid")}
        known_ids.update(item.get("inbound_uuid") for item in (artifacts.get("cascade_routes") or {}).values())
        known_ids.update(item.get("inbound_uuid") for item in artifacts.get("retired_cascade_routes", []))
        if (
            profile.get("activeConfigProfileUuid") != artifacts.get("profile_uuid")
            or not current_ids
            or len(current_ids) != len(profile.get("activeInbounds", []))
            or len(set(current_ids)) != len(current_ids)
            or artifacts.get("inbound_uuid") not in current_ids
            or any(identifier not in known_ids for identifier in current_ids)
        ):
            raise InstallError("panel_node", "Состав инбаундов ноды изменён вне установщика", retryable=False)
        desired_profile = {
            "activeConfigProfileUuid": artifacts["profile_uuid"],
            "activeInbounds": _inbound_ids(spec, artifacts),
        }
        body = {"uuid": node_uuid, "name": spec.name, "address": spec.address, "port": spec.node_port}
        if set(current_ids) != set(desired_profile["activeInbounds"]):
            body["configProfile"] = desired_profile
        if any(node.get(key) != value for key, value in body.items()):
            before = {key: node[key] for key in body}
            await self._record_update(artifacts, "node", node_uuid, before, body)
            node = await self._call("PATCH", "/nodes", body)
        self._validate_node(spec, artifacts, node)
        await self._record_update(artifacts, "node", node_uuid, body)
        return {"node_uuid": node_uuid}

    async def ensure_node(self, spec: InstallSpec, artifacts: dict) -> dict:
        """Создаёт только собственную ноду панели."""
        await self._ready()
        profile_uuid = _uuid(artifacts.get("profile_uuid"), "профиль")
        inbound_uuids = _inbound_ids(spec, artifacts)
        if artifacts.get("node_uuid"):
            node = await self._call("GET", f"/nodes/{_uuid(artifacts['node_uuid'], 'нода')}")
        else:
            nodes = await self._call("GET", "/nodes")
            if not isinstance(nodes, list) or any(not isinstance(item, dict) for item in nodes):
                raise InstallError("panel_node", "Панель вернула некорректный список нод")
            collisions = [
                node for node in nodes if node.get("name") == spec.name or node.get("address") == spec.address
            ]
            owned = []
            for candidate in collisions:
                try:
                    candidate_uuid = _uuid(candidate.get("uuid"), "нода")
                    self._validate_node(spec, {**artifacts, "node_uuid": candidate_uuid}, candidate)
                except InstallError:
                    continue
                owned.append(candidate)
            if len(owned) == 1:
                node = owned[0]
            elif collisions:
                raise InstallError(
                    "panel_node", "Имя или адрес ноды уже занят; существующая нода не изменена", retryable=False
                )
            else:
                await self._save(artifacts)
                node = await self._call(
                    "POST",
                    "/nodes",
                    {
                        "name": spec.name,
                        "address": spec.address,
                        "port": spec.node_port,
                        "configProfile": {"activeConfigProfileUuid": profile_uuid, "activeInbounds": inbound_uuids},
                    },
                )
            if not isinstance(node, dict):
                raise InstallError("panel_node", "Панель не вернула созданную ноду")
            artifacts["node_uuid"] = _uuid(node.get("uuid"), "нода")
            await self._save(artifacts)
        self._validate_node(spec, artifacts, node)
        return {"node_uuid": artifacts["node_uuid"]}

    @staticmethod
    def _validate_node(spec: InstallSpec, artifacts: dict, node: Any, *, check_name: bool = True) -> None:
        """Проверяет принадлежность ноды текущей установке."""
        if not isinstance(node, dict):
            raise InstallError("panel_node", "Панель не вернула ноду")
        profile = node.get("configProfile") or {}
        inbounds = profile.get("activeInbounds") or []
        ids = [item.get("uuid") for item in inbounds if isinstance(item, dict)]
        if (
            node.get("uuid") != artifacts.get("node_uuid")
            or check_name
            and node.get("name") != spec.name
            or node.get("address") != spec.address
            or node.get("port") != spec.node_port
            or profile.get("activeConfigProfileUuid") != artifacts.get("profile_uuid")
            or len(ids) != len(inbounds)
            or len(set(ids)) != len(ids)
            or set(ids) != set(_inbound_ids(spec, artifacts))
        ):
            raise InstallError("panel_node", "Сохранённая нода не соответствует задаче", retryable=False)

    async def ensure_host(self, spec: InstallSpec, artifacts: dict) -> dict:
        """Публикует хост после готовности транспорта."""
        if spec.cascade_routes:
            for route, child in _route_artifacts(spec, artifacts):
                async with self._route_scope(artifacts, child) as scoped:
                    await self.ensure_host(route, scoped)
            return {"host_uuid": artifacts["host_uuid"]} if artifacts.get("host_uuid") else {}
        await self._ready()
        if not spec.publish_host or spec.role in {"exit", "haproxy_exit"}:
            return {}
        if not artifacts.get("host_uuid") and (artifacts.get("host_recovery") or {}).get("status") in {
            "missing",
            "ambiguous",
            "changed",
            "unavailable",
        }:
            return {}
        cdn = spec.transport.startswith("cdn_")
        if cdn and not artifacts.get("cloud", {}).get("ready"):
            raise InstallError("panel_host", "CDN ещё не готов к публикации")
        if spec.transport == "cdn_yandex_v2":
            from .cdn_probe import verification_current

            if not verification_current(spec, artifacts):
                raise InstallError("panel_host", "Сначала подтвердите клиентское подключение через Яндекс CDN 2")
        body = self._host_body(spec, artifacts)
        address = body["address"]
        created = False
        if artifacts.get("host_uuid"):
            host = await self._call("GET", f"/hosts/{_uuid(artifacts['host_uuid'], 'хост')}")
        else:
            hosts = await self._call("GET", "/hosts")
            if not isinstance(hosts, list) or any(not isinstance(item, dict) for item in hosts):
                raise InstallError("panel_host", "Панель вернула некорректный список хостов")
            collisions = [
                host
                for host in hosts
                if host.get("address") == address
                and host.get("port") == body["port"]
                and (spec.transport != "cdn_yandex_v2" or host.get("sni") == body["sni"])
            ]
            owned = [host for host in collisions if _host_identity_matches(host, body)]
            if len(owned) == 1:
                host = owned[0]
            elif collisions:
                raise InstallError("panel_host", "Адрес хоста уже опубликован; чужой хост не изменён", retryable=False)
            else:
                await self._save(artifacts)
                host = await self._call("POST", "/hosts", body)
                created = True
            if not isinstance(host, dict):
                raise InstallError("panel_host", "Панель не вернула созданный хост")
            artifacts["host_uuid"] = _uuid(host.get("uuid"), "хост")
            await self._save(artifacts)
        if (
            not isinstance(host, dict)
            or host.get("uuid") != artifacts.get("host_uuid")
            or not _host_identity_matches(host, body)
            or created
            and any(host.get(key) != value for key, value in body.items())
        ):
            raise InstallError("panel_host", "Сохранённый хост не соответствует задаче", retryable=False)
        if spec.transport == "cdn_yandex_v2" and not _cdn_transport_matches(host, body):
            raise InstallError(
                "panel_host", "Параметры хоста CDN изменены: клиентское подключение не подтверждено", retryable=False
            )
        artifacts["host_snapshot"] = copy.deepcopy(host)
        if artifacts.get("host_recovery"):
            artifacts["host_recovery"] = {"status": "bound", "expected": body}
        await self._save(artifacts)
        return {"host_uuid": artifacts["host_uuid"]}

    @staticmethod
    def _host_body(spec: InstallSpec, artifacts: dict) -> dict:
        """Собирает управляемые поля хоста панели."""
        target = artifacts
        if spec.role == "haproxy_entry":
            targets = [artifacts.get("haproxy"), *(artifacts.get("haproxy_targets") or [])]
            target = next(
                (
                    item
                    for item in targets
                    if isinstance(item, dict) and item.get("exit_install_id") == spec.exit_install_id
                ),
                None,
            )
            if target is None or target.get("panel_ref") != spec.panel_ref:
                raise InstallError(
                    "panel_host", "Не подтверждена выходная нода HAProxy на выбранной панели", retryable=False
                )
        cdn = spec.transport.startswith("cdn_")
        endpoint = spec.cdn_domain
        if spec.transport == "cdn_yandex_v2":
            from .types import _domain

            cloud = artifacts.get("cloud") or {}
            snapshot = artifacts.get("host_snapshot") or {}
            saved_endpoint = (
                cloud.get("cname_target")
                if cloud.get("domain") == spec.cdn_domain
                else snapshot.get("address")
                if snapshot.get("sni") == spec.cdn_domain
                else ""
            )
            try:
                endpoint = _domain(saved_endpoint or "")
            except ValueError:
                raise InstallError("panel_host", "Не сохранён служебный адрес Яндекс CDN 2") from None
        address = (
            spec.address
            if spec.role == "haproxy_entry"
            else endpoint
            if cdn
            else spec.domain
            if spec.transport == "vless_tcp_selfsteal"
            else spec.address
        )
        body = {
            "remark": spec.host_remark,
            "address": address,
            "port": 443 if cdn else spec.client_port,
            "isDisabled": not spec.publish_host or spec.role in {"exit", "haproxy_exit"},
            "inbound": {
                "configProfileUuid": _uuid(target.get("profile_uuid"), "профиль"),
                "configProfileInboundUuid": _uuid(target.get("inbound_uuid"), "инбаунд"),
            },
        }
        if spec.role == "haproxy_entry":
            body.update(sni=target.get("reality_domain") or spec.reality_server_name(), fingerprint="firefox")
        elif cdn:
            body.update(
                path=artifacts.get("xhttp_path"),
                sni=spec.cdn_domain,
                host=spec.cdn_domain,
                alpn="h2" if spec.transport == "cdn_vk" else "h2,http/1.1",
                fingerprint="firefox",
                securityLayer="TLS",
                xhttpExtraParams=artifacts.get("xhttp_extra", {}),
            )
            if spec.transport == "cdn_yandex_v2":
                body["nodes"] = [_uuid(artifacts.get("node_uuid"), "нода CDN")]
                body.update(overrideSniFromAddress=False, keepSniBlank=False)
        elif spec.transport == "hysteria2":
            body.update(sni=spec.domain, alpn="h3", securityLayer="TLS")
        return body

    async def update_host(self, previous_spec: InstallSpec, spec: InstallSpec, artifacts: dict) -> dict:
        """Изменяет или отключает собственный хост без дубликатов."""
        if spec.cascade_routes:
            previous = {route.exit_install_id: route for route in previous_spec.cascade_specs()}
            for index, (route, child) in enumerate(_route_artifacts(spec, artifacts)):
                before = previous_spec.cascade_specs()[0] if index == 0 else previous.get(route.exit_install_id, route)
                async with self._route_scope(artifacts, child) as scoped:
                    await self.update_host(before, route, scoped)
            return {"host_uuid": artifacts["host_uuid"]} if artifacts.get("host_uuid") else {}
        await self._ready()
        previous = self._host_body(previous_spec, artifacts)
        if previous_spec.transport == "cdn_yandex_v2":
            saved = artifacts.get("host_snapshot") or {}
            if saved.get("uuid") == artifacts.get("host_uuid") and saved.get("inbound") == previous["inbound"]:
                previous = {**previous, **{key: copy.deepcopy(saved[key]) for key in previous if key in saved}}
        desired = self._host_body(spec, artifacts)
        if not artifacts.get("host_uuid") and (artifacts.get("host_recovery") or {}).get("status") in {
            "missing",
            "ambiguous",
            "changed",
            "unavailable",
        }:
            if previous == desired:
                return {}
            raise InstallError(
                "panel_host",
                "Хост подписки не привязан к этому направлению. Проверьте его в панели перед изменением публикации",
                retryable=False,
            )
        if not artifacts.get("host_uuid"):
            hosts = await self._call("GET", "/hosts")
            if not isinstance(hosts, list) or any(not isinstance(item, dict) for item in hosts):
                raise InstallError("panel_host", "Панель вернула некорректный список хостов")
            collisions = [
                item
                for item in hosts
                if any(
                    item.get("address") == body["address"]
                    and item.get("port") == body["port"]
                    and (candidate.transport != "cdn_yandex_v2" or item.get("sni") == body.get("sni"))
                    for body, candidate in ((previous, previous_spec), (desired, spec))
                )
            ]
            owned = [
                item for item in collisions if any(_host_identity_matches(item, body) for body in (previous, desired))
            ]
            if len(owned) == 1:
                artifacts["host_uuid"] = _uuid(owned[0].get("uuid"), "хост")
                await self._save(artifacts)
            elif collisions:
                raise InstallError("panel_host", "Адрес хоста занят изменённым или чужим хостом", retryable=False)
            elif not spec.publish_host:
                return {}
            else:
                return await self.ensure_host(spec, artifacts)
        host_uuid = _uuid(artifacts["host_uuid"], "хост")
        host = await self._call("GET", f"/hosts/{host_uuid}")
        approved = [self._host_body(item, artifacts) for item in _approved_specs(artifacts, previous_spec, spec)]
        approved.extend(self._update_intents(artifacts, "host", host_uuid))
        if (
            not isinstance(host, dict)
            or host.get("uuid") != host_uuid
            or not any(_host_identity_matches(host, body) for body in (previous, desired, *approved))
        ):
            raise InstallError("panel_host", "Обновление чужого или изменённого хоста запрещено", retryable=False)
        if previous_spec.transport == "cdn_yandex_v2" and not any(
            _cdn_transport_matches(host, body) for body in (previous, desired)
        ):
            raise InstallError("panel_host", "Клиентские параметры хоста CDN изменены вне установщика", retryable=False)
        if spec.publish_host and spec.transport.startswith("cdn_"):
            cloud = artifacts.get("cloud") or {}
            if not cloud.get("ready") or cloud.get("domain") != spec.cdn_domain:
                raise InstallError("panel_host", "Новый CDN ещё не готов к публикации")
            if spec.transport == "cdn_yandex_v2":
                from .cdn_probe import verification_current

                if not verification_current(spec, artifacts):
                    raise InstallError("panel_host", "Клиентская проверка Яндекс CDN 2 ещё не подтверждена")
        reset_transport = previous_spec.transport != spec.transport and (
            previous_spec.transport.startswith("cdn_") or previous_spec.transport == "hysteria2"
        )
        reset_fields = {
            "path": None,
            "sni": None,
            "host": None,
            "alpn": None,
            "fingerprint": None,
            "securityLayer": "DEFAULT",
            "xhttpExtraParams": None,
        }
        if reset_transport:
            desired = {
                **reset_fields,
                **desired,
            }
        desired = {
            key: value if previous.get(key) != value or reset_transport and key in reset_fields else host[key]
            for key, value in desired.items()
            if previous.get(key) != value or reset_transport and key in reset_fields or key in host
        }
        if any(host.get(key) != value for key, value in desired.items()):
            await self._record_update(artifacts, "host", host_uuid, {key: host.get(key) for key in desired}, desired)
            host = await self._call("PATCH", "/hosts", {"uuid": host_uuid, **desired})
        if not isinstance(host, dict) or any(host.get(key) != value for key, value in desired.items()):
            raise InstallError("panel_host", "Изменение хоста не подтверждено панелью")
        if spec.transport == "cdn_yandex_v2" and not _cdn_transport_matches(host, self._host_body(spec, artifacts)):
            raise InstallError("panel_host", "Панель не подтвердила проверенные клиентские параметры CDN")
        artifacts["host_snapshot"] = copy.deepcopy(host)
        if artifacts.get("host_recovery"):
            artifacts["host_recovery"] = {"status": "bound", "expected": self._host_body(spec, artifacts)}
        await self._record_update(artifacts, "host", host_uuid, desired)
        return {"host_uuid": host_uuid}

    async def retire_host(self, spec: InstallSpec, artifacts: dict) -> None:
        """Удаляет подтверждённый хост снятого направления."""
        from .panel_cleanup import _delete

        await self._ready()
        identifier = artifacts.get("host_uuid")
        if artifacts.get("host_removed") and not identifier:
            return
        if identifier:
            host = await self._call("GET", f"/hosts/{_uuid(identifier, 'хост')}", missing=True)
            if host is None:
                artifacts["host_removed"] = True
                await self._save(artifacts)
                return
            if artifacts.get("host_removed"):
                raise InstallError("panel_host", "Удалённый хост направления появился снова", retryable=False)
        disabled = copy.copy(spec)
        disabled.publish_host = False
        await self.update_host(spec, disabled, artifacts)
        if artifacts.get("host_uuid"):
            await _delete(self, f"/hosts/{_uuid(artifacts['host_uuid'], 'хост')}")
        artifacts["host_removed"] = True
        await self._save(artifacts)

    async def move_to_squad(self, previous_spec: InstallSpec, spec: InstallSpec, artifacts: dict) -> None:
        """Переносит свой инбаунд между сквадами, сохраняя остальные."""
        if spec.cascade_routes or previous_spec.cascade_routes:
            previous = {route.exit_install_id: route for route in previous_spec.cascade_specs()}
            active = set()
            for index, (route, child) in enumerate(_route_artifacts(spec, artifacts)):
                active.add(child.get("inbound_uuid"))
                before = previous_spec.cascade_specs()[0] if index == 0 else previous.get(route.exit_install_id, route)
                async with self._route_scope(artifacts, child) as scoped:
                    await self.move_to_squad(before, route, scoped)
            for child in artifacts.get("retired_cascade_routes", []):
                identifier = child.get("exit_install_id")
                if identifier not in previous or child.get("inbound_uuid") in active or not child.get("inbound_uuid"):
                    continue
                detached = copy.copy(previous[identifier])
                detached.squad_uuid = None
                async with self._route_scope(artifacts, child) as scoped:
                    await self.move_to_squad(previous[identifier], detached, scoped)
            return
        if spec.role == "haproxy_entry":
            await self.add_to_squad(spec, artifacts)
            return
        await self._ready()
        if previous_spec.panel_ref != spec.panel_ref:
            raise InstallError("panel_squad", "Перенос между панелями требует отдельной миграции", retryable=False)
        inbound_uuid = _uuid(artifacts.get("inbound_uuid"), "инбаунд")
        previous = _uuid(previous_spec.squad_uuid, "сквад") if previous_spec.squad_uuid else None
        desired = _uuid(spec.squad_uuid, "сквад") if spec.squad_uuid and spec.role != "exit" else None
        panel_key = str(getattr(self.api, "base_url", spec.panel_ref)).rstrip("/")
        squads = {}
        async with AsyncExitStack() as stack:
            for squad_uuid in sorted({item for item in (previous, desired) if item}):
                lock = _SQUAD_LOCKS.setdefault((panel_key, squad_uuid), asyncio.Lock())
                await stack.enter_async_context(lock)
                squad = await self._call("GET", f"/internal-squads/{squad_uuid}")
                if (
                    not isinstance(squad, dict)
                    or squad.get("uuid") != squad_uuid
                    or not isinstance(squad.get("inbounds"), list)
                ):
                    raise InstallError("panel_squad", "Панель не вернула выбранный сквад")
                ids = [_uuid(item.get("uuid"), "инбаунд") for item in squad["inbounds"] if isinstance(item, dict)]
                if len(ids) != len(squad["inbounds"]) or len(ids) != len(set(ids)):
                    raise InstallError("panel_squad", "Панель вернула некорректный состав сквада")
                squads[squad_uuid] = ids
            for squad_uuid, include in ((desired, True), (previous, False)):
                if squad_uuid is None or (not include and previous == desired):
                    continue
                ids = squads[squad_uuid]
                updated_ids = (
                    [*ids, inbound_uuid]
                    if include and inbound_uuid not in ids
                    else [item for item in ids if item != inbound_uuid]
                    if not include
                    else ids
                )
                if updated_ids != ids:
                    await self._save(artifacts)
                    result = await self._call(
                        "PATCH", "/internal-squads", {"uuid": squad_uuid, "inbounds": updated_ids}
                    )
                    actual = [item.get("uuid") for item in (result or {}).get("inbounds", []) if isinstance(item, dict)]
                    if result.get("uuid") != squad_uuid or actual != updated_ids:
                        raise InstallError("panel_squad", "Изменение состава сквада не подтверждено")
                    squads[squad_uuid] = updated_ids
                    await self._save(artifacts)
            artifacts["squad_uuid"] = desired
            await self._save(artifacts)

    async def add_to_squad(self, spec: InstallSpec, artifacts: dict) -> None:
        """Дополняет выбранный сквад, сохраняя его инбаунды."""
        if spec.cascade_routes:
            for route, child in _route_artifacts(spec, artifacts):
                async with self._route_scope(artifacts, child) as scoped:
                    await self.add_to_squad(route, scoped)
            return
        await self._ready()
        if spec.role == "haproxy_entry":
            target = artifacts.get("haproxy") or {}
            if target.get("exit_install_id") != spec.exit_install_id or target.get("panel_ref") != spec.panel_ref:
                raise InstallError("panel_squad", "Выход HAProxy изменился; проверьте связь каскада", retryable=False)
            if not spec.squad_uuid or spec.squad_uuid != target.get("squad_uuid"):
                raise InstallError("panel_squad", "Выберите клиентский сквад выходной ноды HAProxy", retryable=False)
            if target.get("squad_uuid"):
                squad = await self._call("GET", f"/internal-squads/{_uuid(target['squad_uuid'], 'сквад')}")
                inbounds = squad.get("inbounds") if isinstance(squad, dict) else None
                if (
                    not isinstance(squad, dict)
                    or squad.get("uuid") != target.get("squad_uuid")
                    or not isinstance(inbounds, list)
                    or not any(
                        isinstance(item, dict) and item.get("uuid") == target.get("inbound_uuid") for item in inbounds
                    )
                ):
                    raise InstallError(
                        "panel_squad", "Инбаунд выхода HAProxy отсутствует в его клиентском скваде", retryable=False
                    )
            return
        if not spec.squad_uuid or spec.role == "exit":
            return
        squad_uuid = _uuid(spec.squad_uuid, "сквад")
        inbound_uuid = _uuid(artifacts.get("inbound_uuid"), "инбаунд")
        panel_key = str(getattr(self.api, "base_url", spec.panel_ref)).rstrip("/")
        lock = _SQUAD_LOCKS.setdefault((panel_key, squad_uuid), asyncio.Lock())
        async with lock:
            squad = await self._call("GET", f"/internal-squads/{squad_uuid}")
            if not isinstance(squad, dict) or not isinstance(squad.get("inbounds"), list):
                raise InstallError("panel_host", "Панель не вернула инбаунды выбранного сквада")
            current = [
                _uuid(item.get("uuid"), "инбаунд сквада") for item in squad["inbounds"] if isinstance(item, dict)
            ]
            if len(current) != len(squad["inbounds"]):
                raise InstallError("panel_host", "Панель вернула некорректные инбаунды сквада")
            if inbound_uuid not in current:
                await self._save(artifacts)
                updated = await self._call(
                    "PATCH", "/internal-squads", {"uuid": squad_uuid, "inbounds": [*current, inbound_uuid]}
                )
                confirmed = {item.get("uuid") for item in (updated or {}).get("inbounds", []) if isinstance(item, dict)}
                if not {*current, inbound_uuid}.issubset(confirmed):
                    raise InstallError("panel_host", "Добавление инбаунда в сквад не подтверждено")
            artifacts["squad_uuid"] = squad_uuid
            await self._save(artifacts)

    async def check_online(self, spec: InstallSpec, artifacts: dict) -> bool:
        """Подтверждает подключение ноды с нужным профилем."""
        if spec.role == "haproxy_entry" and spec.cascade_routes:
            results = []
            for route, child in _route_artifacts(spec, artifacts):
                async with self._route_scope(artifacts, child) as scoped:
                    results.append(await self.check_online(route, scoped))
            return all(results)
        return _node_online(await self._read_node_state(spec, artifacts))

    async def _read_node_state(self, spec: InstallSpec, artifacts: dict) -> dict:
        """Читает состояние только подтверждённой ноды панели."""
        await self._ready()
        target = artifacts.get("haproxy") if spec.role == "haproxy_entry" else artifacts
        target = target or {}
        node = await self._call("GET", f"/nodes/{_uuid(target.get('node_uuid'), 'нода')}")
        if spec.role == "haproxy_entry":
            profile = node.get("configProfile") if isinstance(node, dict) else None
            inbounds = profile.get("activeInbounds") if isinstance(profile, dict) else None
            if (
                target.get("exit_install_id") != spec.exit_install_id
                or target.get("panel_ref") != spec.panel_ref
                or not isinstance(node, dict)
                or node.get("uuid") != target.get("node_uuid")
                or node.get("address") != (target.get("node_address") or target.get("address"))
                or not isinstance(profile, dict)
                or profile.get("activeConfigProfileUuid") != target.get("profile_uuid")
                or not isinstance(inbounds, list)
                or any(not isinstance(item, dict) for item in inbounds)
                or [item.get("uuid") for item in inbounds] != [target.get("inbound_uuid")]
            ):
                raise InstallError("verify", "Выходная нода HAProxy изменилась вне установщика", retryable=False)
            saved = await self._call("GET", f"/config-profiles/{_uuid(target.get('profile_uuid'), 'профиль')}")
            _validate_cascade_profile(
                saved, {**target, "server_name": target.get("reality_domain")}, proxy_protocol=True, step="verify"
            )
        else:
            self._validate_node(spec, artifacts, node, check_name=False)
        return node

    async def node_diagnostics(self, spec: InstallSpec, artifacts: dict) -> list[dict]:
        """Возвращает безопасные причины недоступности проверенных нод."""
        routes = (
            [
                (
                    route,
                    artifacts if index == 0 else (artifacts.get("cascade_routes") or {}).get(route.exit_install_id, {}),
                )
                for index, route in enumerate(spec.cascade_specs())
            ]
            if spec.role == "haproxy_entry"
            else [(spec, artifacts)]
        )
        result = []
        for route, state in routes:
            node = await self._read_node_state(route, state)
            target = state.get("haproxy") or {} if route.role == "haproxy_entry" else {}
            expected = target.get("node_port") if route.role == "haproxy_entry" else route.node_port
            name = target.get("name") if route.role == "haproxy_entry" else route.name
            if (
                not isinstance(name, str)
                or not name
                or len(name) > 100
                or any(ord(char) < 32 or ord(char) == 127 for char in name)
            ):
                name = route.host_remark or route.name
            actual = node.get("port")
            versions = node.get("versions") or {}
            versions = versions if isinstance(versions, dict) else {}
            result.append({
                "role": "haproxy_exit" if route.role == "haproxy_entry" else route.role,
                "name": name,
                "expected_port": expected if type(expected) is int and 1 <= expected <= 65535 else None,
                "actual_port": actual if type(actual) is int and 1 <= actual <= 65535 else None,
                **{
                    key: node.get(key) if type(node.get(key)) is bool else None
                    for key in ("isConnected", "isDisabled", "isConnecting")
                },
                "node_version": _node_version(versions.get("node")),
                "xray_version": _node_version(versions.get("xray")),
                "failure": _node_failure(node),
            })
        return result

    async def ensure_cascade(
        self,
        exit_spec: InstallSpec,
        exit_artifacts: dict,
        artifacts: dict,
        checkpoint: Checkpoint | None = None,
    ) -> dict:
        """Создаёт отдельный доступ только к выходу каскада."""
        if exit_spec.role != "exit" or exit_spec.transport not in TCP_REALITY_TRANSPORTS:
            raise InstallError("cascade", "Для выхода каскада нужна выходная нода TCP Reality", retryable=False)
        if not all(exit_artifacts.get(name) for name in ("inbound_uuid", "public_key", "short_id", "node_uuid")):
            raise InstallError("cascade", "Параметры выходной ноды неполны", retryable=False)
        if not await self._same_panel(exit_spec):
            async with InstallerPanel(exit_spec) as panel:
                return await panel._create_cascade(exit_spec, exit_artifacts, artifacts, checkpoint or self.checkpoint)
        return await self._create_cascade(exit_spec, exit_artifacts, artifacts, checkpoint)

    async def _same_panel(self, spec: InstallSpec) -> bool:
        """Сравнивает настроенные адреса панелей."""
        if spec.panel_ref == self.spec.panel_ref:
            return True
        return await _resolve_panel_url(spec.panel_ref) == await _resolve_panel_url(self.spec.panel_ref)

    async def check_cascade_exit(self, exit_spec: InstallSpec, exit_artifacts: dict) -> None:
        """Проверяет живой выход каскада на нужной панели без изменений."""
        if not await self._same_panel(exit_spec):
            async with InstallerPanel(exit_spec) as panel:
                await panel._check_cascade_exit(exit_spec, exit_artifacts)
            return
        await self._check_cascade_exit(exit_spec, exit_artifacts)

    async def _check_cascade_exit(self, exit_spec: InstallSpec, exit_artifacts: dict) -> None:
        """Сверяет профиль и ноду выхода с параметрами установки."""
        if exit_spec.role != "exit" or exit_spec.transport not in TCP_REALITY_TRANSPORTS:
            raise InstallError("cascade", "Для выхода каскада нужна выходная нода TCP Reality", retryable=False)
        await self._ready()
        profile_uuid = _uuid(exit_artifacts.get("profile_uuid"), "профиль выхода")
        config = exit_artifacts.get("profile_config") or {}
        saved_inbounds = config.get("inbounds") if isinstance(config, dict) else None
        saved_inbound = saved_inbounds[0] if isinstance(saved_inbounds, list) and len(saved_inbounds) == 1 else None
        if not isinstance(saved_inbound, dict) or not saved_inbound.get("tag"):
            raise InstallError("cascade", "Не сохранён профиль выходной ноды", retryable=False)
        profile = await self._call("GET", f"/config-profiles/{profile_uuid}")
        _validate_cascade_profile(
            profile,
            {
                "profile_uuid": profile_uuid,
                "inbound_uuid": exit_artifacts.get("inbound_uuid"),
                "inbound_tag": exit_artifacts.get("inbound_tag") or saved_inbound["tag"],
                "address": exit_spec.transit_address(),
                "port": exit_spec.client_port,
                "server_name": exit_spec.reality_server_name(),
                "public_key": exit_artifacts.get("public_key"),
                "short_id": exit_artifacts.get("short_id"),
            },
            proxy_protocol=False,
            step="cascade",
        )
        node = await self._call("GET", f"/nodes/{_uuid(exit_artifacts.get('node_uuid'), 'выходная нода')}")
        self._validate_node(exit_spec, exit_artifacts, node)
        if not _node_online(node):
            raise InstallError(
                "cascade", "Выходная нода не подтвердила подключение к панели и готовность принимать пользователей"
            )

    async def _create_cascade(
        self, exit_spec: InstallSpec, exit_artifacts: dict, artifacts: dict, checkpoint: Checkpoint | None
    ) -> dict:
        """Создаёт приватный сквад и технического пользователя."""
        await self._check_cascade_exit(exit_spec, exit_artifacts)
        cascade = artifacts.setdefault("cascade", {})
        if not cascade.get("nonce"):
            cascade["nonce"] = uuid.uuid4().hex[:22]
            cascade["uuid"] = str(uuid.uuid4())
        provenance = {
            "panel_ref": exit_spec.panel_ref,
            "exit_install_id": exit_artifacts.get("install_id"),
            "inbound_uuid": _uuid(exit_artifacts["inbound_uuid"], "выходной инбаунд"),
        }
        if any(cascade.get(key) not in (None, value) for key, value in provenance.items()):
            raise InstallError("cascade", "Выход сохранённого каскада изменился вне установщика", retryable=False)
        cascade.update(provenance)
        await self._save(artifacts, checkpoint)
        name = "cascade_" + cascade["nonce"]
        inbound_uuid = _uuid(exit_artifacts["inbound_uuid"], "выходной инбаунд")
        squad = None
        if cascade.get("squad_uuid"):
            squad = await self._call("GET", f"/internal-squads/{_uuid(cascade['squad_uuid'], 'сквад каскада')}")
        else:
            for item in await self.list_squads():
                if item.get("name") == name:
                    squad = item
                    break
            if squad is None:
                await self._save(artifacts, checkpoint)
                squad = await self._call("POST", "/internal-squads", {"name": name, "inbounds": [inbound_uuid]})
            cascade["squad_uuid"] = _uuid((squad or {}).get("uuid"), "сквад каскада")
            await self._save(artifacts, checkpoint)
        if (
            not isinstance(squad, dict)
            or squad.get("name") != name
            or [item.get("uuid") for item in squad.get("inbounds", [])] != [inbound_uuid]
        ):
            raise InstallError("cascade", "Приватный сквад каскада изменён; доступ не расширен", retryable=False)
        user = await self._call("GET", f"/users/by-username/{quote(name, safe='')}", missing=True)
        if user is None:
            await self._save(artifacts, checkpoint)
            user = await self._call(
                "POST",
                "/users",
                {
                    "username": name,
                    "vlessUuid": cascade["uuid"],
                    "expireAt": "2099-01-01T00:00:00.000Z",
                    "status": "ACTIVE",
                    "trafficLimitBytes": 0,
                    "trafficLimitStrategy": "NO_RESET",
                    "activeInternalSquads": [cascade["squad_uuid"]],
                    "description": "Remnawave node installer: private cascade",
                },
            )
            cascade["user_id"] = user.get("id") if isinstance(user, dict) else None
            await self._save(artifacts, checkpoint)
        squads = user.get("activeInternalSquads") if isinstance(user, dict) else None
        squad_ids = [item.get("uuid") if isinstance(item, dict) else item for item in squads or []]
        if (
            not isinstance(user, dict)
            or type(user.get("id")) is not int
            or user.get("vlessUuid") != cascade["uuid"]
            or user.get("username") != name
            or squad_ids != [cascade["squad_uuid"]]
            or user.get("externalSquadUuid")
            or user.get("status") != "ACTIVE"
        ):
            raise InstallError("cascade", "Технический пользователь каскада не подтверждён", retryable=False)
        cascade.update(
            user_id=user["id"],
            address=str(ipaddress.ip_address(exit_spec.transit_address())),
            port=exit_spec.client_port,
            public_key=exit_artifacts["public_key"],
            short_id=exit_artifacts["short_id"],
            server_name=exit_spec.reality_server_name(),
        )
        await self._save(artifacts, checkpoint)
        return cascade
