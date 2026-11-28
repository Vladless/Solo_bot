import asyncio
import copy
import hashlib
import ipaddress
import json
import re
import time
import uuid

from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

import httpx
import jwt

from .types import InstallError, InstallSpec, InstallWaitingError, _domain


VK_API = "https://msk.cloud.vk.ru/api/cdn/api/v1"
VK_KEYSTONE = "https://infra.mail.ru/infra/identity/v3/auth/tokens"
YANDEX_CDN = "https://cdn.api.cloud.yandex.net/cdn/v1"
YANDEX_CERTIFICATES = "https://certificate-manager.api.cloud.yandex.net/certificate-manager/v1"
YANDEX_IAM = "https://iam.api.cloud.yandex.net/iam/v1/tokens"
YANDEX_RESOURCES = "https://resource-manager.api.cloud.yandex.net/resource-manager/v1"
YANDEX_OPERATIONS = "https://operation.api.cloud.yandex.net/operations"
DOH = ("https://dns.google/resolve", "https://cloudflare-dns.com/dns-query")
Checkpoint = Callable[[dict], Awaitable[None]]
OriginSync = Callable[[InstallSpec, dict], Awaitable[None]]
CnameCheck = Callable[[InstallSpec, dict], Awaitable[bool]]
YANDEX_TRANSPORTS = frozenset({"cdn_yandex", "cdn_yandex_v2"})
CDN_TRANSPORTS = frozenset({"cdn_vk", *YANDEX_TRANSPORTS})


def _yandex_v2_source(spec: InstallSpec) -> str:
    """Фиксирует IP источника без обращения к клиентскому DNS."""
    address = ipaddress.ip_address(spec.address)
    if address.version != 4:
        raise InstallError("cloud", "CDN Яндекс 2 поддерживает только IPv4 источника", retryable=False)
    return f"{address}:7443"


def _yandex_v2_options(spec: InstallSpec) -> dict:
    """Задаёт отдельные параметры одноимённого источника и CDN."""
    return {
        "hostOptions": {"host": {"enabled": True, "value": spec.domain}},
        "customServerName": {"enabled": True, "value": spec.domain},
        "edgeCacheSettings": {"enabled": False},
        "browserCacheSettings": {"enabled": True, "value": "0"},
        "allowedHttpMethods": {"enabled": True, "value": ["GET", "HEAD", "OPTIONS"]},
        "redirectOptions": {"redirectHttpToHttps": {"enabled": True, "value": False}},
    }


def _yandex_v2_settings_match(resource: dict, spec: InstallSpec) -> bool:
    """Сверяет подтверждённые облаком параметры второго варианта."""
    options = resource.get("options") or {}
    browser = options.get("browserCacheSettings") or {}
    methods = options.get("allowedHttpMethods") or {}
    redirect = (options.get("redirectOptions") or {}).get("redirectHttpToHttps") or {}
    return bool(
        options.get("hostOptions") == {"host": {"enabled": True, "value": spec.domain}}
        and options.get("customServerName") == {"enabled": True, "value": spec.domain}
        and (options.get("edgeCacheSettings") or {}).get("enabled") is False
        and (
            browser.get("enabled") is False or browser.get("enabled") is True and str(browser.get("value", "0")) == "0"
        )
        and methods.get("enabled") is True
        and set(methods.get("value") or []) == {"GET", "HEAD", "OPTIONS"}
        and not (redirect.get("enabled") is True and redirect.get("value") is True)
        and resource.get("originProtocol") == "HTTPS"
        and (resource.get("tls") or {}).get("profile") == "PROFILE_SECURE"
    )


def _http_client() -> httpx.AsyncClient:
    """Создаёт клиент без общих заголовков авторизации."""
    return httpx.AsyncClient(timeout=30, follow_redirects=False)


def _identifier(value) -> str:
    """Проверяет идентификатор облачного ресурса."""
    if (
        isinstance(value, bool)
        or not isinstance(value, str | int)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", str(value))
    ):
        raise InstallError("cloud", "Облако не вернуло корректный идентификатор ресурса")
    return str(value)


def _dns_name(value: str) -> str:
    """Нормализует имя записи DNS."""
    return value.lower().rstrip(".")


def _vk_project_id(spec: InstallSpec) -> str:
    """Проверяет проект перед обращением к VK Cloud."""
    value = spec.cloud.get("project_id", "")
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise InstallError("cloud_auth", "Укажите ID проекта VK Cloud")
    return value


async def _cname_visible(client: httpx.AsyncClient, record: dict) -> bool:
    """Сверяет конкретную CNAME-запись через публичные DNS."""

    async def ask(endpoint: str) -> bool:
        try:
            result = await client.get(
                endpoint,
                params={"name": record["name"], "type": "CNAME"},
                headers={"Accept": "application/dns-json"},
                timeout=10,
            )
            payload = result.json() if result.status_code == 200 else {}
            return any(
                isinstance(item, dict)
                and item.get("type") == 5
                and _dns_name(str(item.get("name") or "")) == _dns_name(record["name"])
                and _dns_name(str(item.get("data") or "")) == _dns_name(record["value"])
                for item in payload.get("Answer", [])
            )
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            return False

    return any(await asyncio.gather(*(ask(endpoint) for endpoint in DOH)))


async def _closest_yandex_nameservers(client: httpx.AsyncClient, name: str) -> list[str]:
    """Ищет ближайшую DNS-зону ограниченным числом запросов."""
    labels = _domain(name).split(".")

    async def ask(endpoint: str, candidate: str) -> list[str]:
        try:
            response = await client.get(
                endpoint,
                params={"name": candidate, "type": "NS"},
                headers={"Accept": "application/dns-json"},
                timeout=10,
            )
            payload = response.json() if response.status_code == 200 else {}
            if payload.get("Status") != 0:
                return []
            result = []
            for item in payload.get("Answer", []):
                if (
                    isinstance(item, dict)
                    and item.get("type") == 2
                    and _dns_name(str(item.get("name") or "")) == candidate
                ):
                    result.append(_domain(str(item.get("data") or "")))
            return result
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            return []

    for offset in range(min(4, len(labels) - 1)):
        candidate = ".".join(labels[offset:])
        results = await asyncio.gather(*(ask(endpoint, candidate) for endpoint in DOH))
        servers = sorted({server for result in results for server in result})
        if servers:
            return servers[:4]
    return []


async def _probe_cdn(client: httpx.AsyncClient, spec: InstallSpec, path: str) -> int:
    """Проверяет HTTPS-цепочку CDN до транспорта."""
    try:
        response = await client.get(
            f"https://{spec.cdn_domain}{path}",
            params={"_token": str(time.time_ns())} if spec.transport == "cdn_vk" else None,
            follow_redirects=spec.transport == "cdn_yandex",
            timeout=15,
        )
        return response.status_code
    except httpx.HTTPError:
        return 0


async def _probe_yandex_v2(client: httpx.AsyncClient, spec: InstallSpec, endpoint: str, health: dict) -> dict:
    """Проверяет точное тело origin через CDN с правильным SNI."""
    try:
        response = await client.get(
            f"https://{endpoint}{health['health_path']}",
            headers={"Host": spec.domain},
            extensions={"sni_hostname": spec.domain},
            follow_redirects=False,
            timeout=15,
        )
        return {"http_status": response.status_code, "body_matches": response.content == health["health_body"].encode()}
    except httpx.HTTPError:
        return {"http_status": 0, "body_matches": False}


class _Cloud:
    def __init__(
        self,
        client: httpx.AsyncClient,
        spec: InstallSpec,
        secrets: dict,
        artifacts: dict,
        checkpoint: Checkpoint | None,
        *,
        origin_sync: OriginSync | None = None,
        cname_check: CnameCheck | None = None,
    ) -> None:
        self.client = client
        self.spec = spec
        self.secrets = secrets
        self.artifacts = artifacts
        self.state = artifacts.setdefault("cloud", {})
        self.checkpoint = checkpoint
        self.origin_sync = origin_sync
        self.cname_check = cname_check
        self.iam_token = ""
        self.vk_token = ""
        self.vk_token_expires_at = 0.0
        self.vk_token_project = ""

    async def save(self) -> None:
        """Сохраняет артефакты перед продолжением установки."""
        if self.checkpoint:
            await self.checkpoint(self.artifacts)

    async def request(
        self,
        method: str,
        url: str,
        *,
        body: dict | None = None,
        params: dict | None = None,
        headers: dict | None = None,
        auth: str = "",
    ):
        """Выполняет запрос без раскрытия токенов в ошибках."""
        request_headers = dict(headers or {})
        if auth == "vk":
            project_id = _vk_project_id(self.spec)
            if self.state.get("project_id") not in {None, project_id}:
                raise InstallError("cloud", "Проект сохранённого CDN VK отличается от выбранного", retryable=False)
            if not url.startswith(VK_API + "/"):
                raise InstallError("cloud", "Некорректный адрес API VK Cloud", retryable=False)
            url = f"{VK_API}/projects/{quote(project_id, safe='')}/{url.removeprefix(VK_API + '/')}"
            request_headers["X-Auth-Token"] = await self.vk_auth_token()
        if auth == "yandex":
            if not self.iam_token:
                await self.refresh_iam()
            request_headers["Authorization"] = f"Bearer {self.iam_token}"
        try:
            response = await self.client.request(method, url, json=body, params=params, headers=request_headers)
            if response.status_code == 401 and auth == "yandex":
                await self.refresh_iam()
                request_headers["Authorization"] = f"Bearer {self.iam_token}"
                response = await self.client.request(method, url, json=body, params=params, headers=request_headers)
            elif (
                response.status_code == 401
                and auth == "vk"
                and self.spec.cloud.get("auth_mode", "token") == "service_account"
            ):
                await self.refresh_vk()
                request_headers["X-Auth-Token"] = self.vk_token
                response = await self.client.request(method, url, json=body, params=params, headers=request_headers)
        except (asyncio.CancelledError, InstallError):
            raise
        except httpx.HTTPError as error:
            raise InstallError("cloud", "Облако недоступно; созданные ресурсы сохранены для повтора") from error
        if response.status_code in {401, 403}:
            message = (
                "Проверьте права сервисной учётной записи VK Cloud в указанном проекте"
                if auth == "vk" and self.spec.cloud.get("auth_mode", "token") == "service_account"
                else "Проверьте токен VK Cloud и его доступ к указанному проекту"
                if auth == "vk"
                else "Проверьте ключ сервисного аккаунта и его права editor на каталог"
            )
            raise InstallError("cloud_auth", message)
        if not 200 <= response.status_code < 300:
            path = httpx.URL(url).path
            raise InstallError("cloud", f"Облачный API отклонил запрос: HTTP {response.status_code}, {method} {path}")
        if not response.content:
            return {}
        try:
            payload = response.json()
        except ValueError as error:
            raise InstallError("cloud", "Облако вернуло некорректный JSON") from error
        if not isinstance(payload, dict | list):
            raise InstallError("cloud", "Облако вернуло некорректный ответ")
        return payload

    async def vk_auth_token(self) -> str:
        """Возвращает ручной или временный токен VK Cloud."""
        mode = self.spec.cloud.get("auth_mode", "token")
        if mode == "token":
            token = self.secrets.get("vk_token")
            if not isinstance(token, str) or not token.strip():
                raise InstallError("cloud_auth", "Укажите действующий токен VK Cloud")
            return token.strip()
        if mode != "service_account":
            raise InstallError("cloud_auth", "Выберите способ доступа к VK Cloud")
        if (
            not self.vk_token
            or self.vk_token_expires_at - time.time() <= 60
            or self.vk_token_project != _vk_project_id(self.spec)
        ):
            await self.refresh_vk()
        return self.vk_token

    async def refresh_vk(self) -> None:
        """Получает временный токен СУЗ для выбранного проекта."""
        project_id = _vk_project_id(self.spec)
        values = {name: self.secrets.get(name) for name in ("vk_username", "vk_password", "vk_user_domain")}
        if any(not isinstance(value, str) or not value.strip() for value in values.values()):
            raise InstallError("cloud_auth", "Укажите логин, пароль и домен сервисной учётной записи VK Cloud")
        body = {
            "auth": {
                "identity": {
                    "methods": ["password"],
                    "password": {
                        "user": {
                            "name": values["vk_username"].strip(),
                            "domain": {"name": values["vk_user_domain"].strip()},
                            "password": values["vk_password"],
                        }
                    },
                },
                "scope": {"project": {"id": project_id}},
            }
        }
        self.vk_token, self.vk_token_expires_at, self.vk_token_project = "", 0.0, ""
        try:
            response = await self.client.post(VK_KEYSTONE, json=body, follow_redirects=False)
        except httpx.HTTPError:
            raise InstallError("cloud_auth", "Сервис авторизации VK Cloud недоступен; повторите попытку") from None
        if response.status_code in {401, 403}:
            raise InstallError(
                "cloud_auth", "Проверьте логин, пароль, домен и доступ сервисной учётной записи VK Cloud к проекту"
            )
        if not 200 <= response.status_code < 300:
            raise InstallError("cloud_auth", f"Авторизация VK Cloud отклонена: HTTP {response.status_code}")
        try:
            token = response.headers.get("X-Subject-Token", "").strip()
            payload = response.json()["token"]
            if not token or any(not 33 <= ord(character) <= 126 for character in token):
                raise ValueError
            if not isinstance(payload, dict) or payload.get("project", {}).get("id") != project_id:
                raise ValueError
            expires = datetime.fromisoformat(payload["expires_at"].replace("Z", "+00:00"))
            if expires.tzinfo is None or expires.utcoffset() is None:
                raise ValueError
            expires_at = expires.astimezone(timezone.utc).timestamp()
            if expires_at <= time.time():
                raise ValueError
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            raise InstallError("cloud_auth", "VK Cloud не вернул действующий токен для выбранного проекта") from None
        self.vk_token, self.vk_token_expires_at, self.vk_token_project = token, expires_at, project_id

    async def refresh_iam(self) -> None:
        """Обменивает авторизованный ключ на временный IAM-токен."""
        value = self.secrets.get("yandex_key")
        try:
            key = json.loads(value) if isinstance(value, str) else value
            if not isinstance(key, dict) or not all(
                isinstance(key.get(name), str) and key[name] for name in ("id", "service_account_id", "private_key")
            ):
                raise ValueError
            issued = int(time.time())
            token = jwt.encode(
                {"iss": key["service_account_id"], "aud": YANDEX_IAM, "iat": issued, "exp": issued + 3600},
                key["private_key"],
                algorithm="PS256",
                headers={"kid": key["id"]},
            )
        except (ValueError, TypeError, jwt.PyJWTError) as error:
            raise InstallError(
                "cloud_auth", "Некорректный авторизованный JSON-ключ сервисного аккаунта Яндекса"
            ) from error
        result = await self.request("POST", YANDEX_IAM, body={"jwt": token})
        iam = result.get("iamToken") if isinstance(result, dict) else None
        if not isinstance(iam, str) or not iam:
            raise InstallError("cloud_auth", "Яндекс не вернул IAM-токен")
        self.iam_token = iam

    async def wait_dns(self, records: list[dict]) -> None:
        """Приостанавливает задачу до появления заданных записей."""
        self.state["dns_records"] = records
        missing = [record for record in records if not await _cname_visible(self.client, record)]
        await self.save()
        if (
            missing
            and self.spec.transport == "cdn_yandex_v2"
            and self.cname_check is not None
            and records == [{"type": "CNAME", "name": self.spec.cdn_domain, "value": self.state.get("cname_target")}]
        ):
            self.state["cname_nameservers"] = await _closest_yandex_nameservers(self.client, self.spec.cdn_domain)
            await self.save()
            if self.state["cname_nameservers"] and await self.cname_check(self.spec, self.artifacts):
                return
        if missing:
            raise InstallWaitingError(
                "Пропишите CNAME-записи у регистратора и нажмите «Проверить»", records=records, retry_after=60
            )

    async def wait_delivery(self) -> dict:
        """Ожидает раскатки CDN с сохранением срока ожидания."""
        path = self.artifacts.get("xhttp_path")
        if not isinstance(path, str) or not re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)+", path):
            raise InstallError("cloud", "В снимке отсутствует корректный путь XHTTP", retryable=False)
        self.state.setdefault("delivery_started_at", time.time())
        if self.spec.transport == "cdn_yandex_v2":
            health = self.artifacts.get("yandex_v2_origin") or {}
            if (
                not re.fullmatch(r"/solobot-cdn-health-[a-f0-9]{16}", str(health.get("health_path", "")))
                or health.get("health_body") != "solobot cdn origin ok\n"
            ):
                raise InstallError("cloud", "Origin не сохранил параметры проверки CDN Яндекс 2", retryable=False)
            probe = await _probe_yandex_v2(self.client, self.spec, _domain(self.state.get("cname_target", "")), health)
            status = probe["http_status"]
            self.state["delivery_body_matches"] = probe["body_matches"]
            self.state["ready"] = status == 200 and probe["body_matches"]
            self.state["ready_delivery"] = self.state["ready"]
        else:
            status = await _probe_cdn(self.client, self.spec, path)
            self.state["ready"] = status in ({400} if self.spec.transport == "cdn_vk" else {200, 400})
        self.state["last_http_status"] = status
        await self.save()
        if self.state["ready"]:
            self.state["dns_records"] = []
            await self.save()
            return self.state
        limit = 1800 if self.spec.transport == "cdn_vk" else 10800
        if time.time() - self.state["delivery_started_at"] >= limit:
            self.state.pop("delivery_started_at", None)
            await self.save()
            hint = "; проверьте порт origin в файрволе хостера" if status in {502, 504} else ""
            raise InstallError("cloud", f"CDN не завершил раскатку: HTTP {status}{hint}")
        raise InstallWaitingError(f"Ожидается раскатка CDN, последний ответ HTTP {status}", retry_after=30)

    async def list_yandex(self, url: str, key: str, params: dict) -> list[dict]:
        """Читает все страницы списка ресурсов Яндекса."""
        items = []
        page_token = ""
        seen = set()
        while True:
            payload = await self.request(
                "GET",
                url,
                params={**params, "pageSize": 100, **({"pageToken": page_token} if page_token else {})},
                auth="yandex",
            )
            page = payload.get(key, []) if isinstance(payload, dict) else None
            if not isinstance(page, list) or any(not isinstance(item, dict) for item in page):
                raise InstallError("cloud", "Некорректный список ресурсов Яндекса")
            items.extend(page)
            page_token = payload.get("nextPageToken")
            if not page_token:
                return items
            if page_token in seen:
                raise InstallError("cloud", "Яндекс повторил страницу списка ресурсов")
            seen.add(page_token)

    async def yandex_create(self, kind: str, url: str, body: dict, *, method: str = "POST") -> dict:
        """Создаёт ресурс с устойчивым ключом идемпотентности."""
        operations = self.state.setdefault("operations", {})
        requests = self.state.setdefault("requests", {})
        details = self.state.setdefault("request_bodies", {})
        if kind not in requests:
            requests[kind] = str(uuid.uuid4())
            details[kind] = {"method": method, "url": url, "body": copy.deepcopy(body)}
            await self.save()
        if kind not in operations:
            result = await self.request(
                method, url, body=body, auth="yandex", headers={"Idempotency-Key": requests[kind]}
            )
            if not isinstance(result, dict) or type(result.get("done")) is not bool:
                raise InstallError("cloud", "Яндекс не вернул операцию создания ресурса")
            operations[kind] = {"id": _identifier(result.get("id")), "started_at": time.time()}
            await self.save()
        else:
            result = await self.request(
                "GET", f"{YANDEX_OPERATIONS}/{quote(operations[kind]['id'], safe='')}", auth="yandex"
            )
        if result.get("error"):
            raise InstallError(
                "cloud", f"Операция Яндекса завершилась ошибкой: код {result['error'].get('code', 'неизвестен')}"
            )
        if result.get("done") is not True:
            if time.time() - operations[kind]["started_at"] > 300:
                raise InstallError("cloud", "Операция Яндекса не завершилась за пять минут; её ID сохранён")
            raise InstallWaitingError("Яндекс создаёт ресурс; операция сохранена", retry_after=10)
        resource = result.get("response")
        if not isinstance(resource, dict):
            raise InstallError("cloud", "Яндекс не вернул результат операции")
        self.state[kind + "_id"] = _identifier(resource.get("id"))
        await self.save()
        return resource

    async def yandex_v2_folder(self) -> str:
        """Выбирает каталог ключа перед общим поиском каталогов."""
        folder_id = self.state.get("folder_id") or self.spec.cloud.get("folder_id")
        if not folder_id:
            key = self.secrets["yandex_key"]
            key = json.loads(key) if isinstance(key, str) else key
            account_id = _identifier(key["service_account_id"])
            try:
                account = await self.request(
                    "GET", f"https://iam.api.cloud.yandex.net/iam/v1/serviceAccounts/{account_id}", auth="yandex"
                )
                folder_id = account.get("folderId")
            except InstallError as error:
                if error.step != "cloud_auth":
                    raise
        if not folder_id:
            clouds = await self.list_yandex(f"{YANDEX_RESOURCES}/clouds", "clouds", {})
            if not clouds:
                raise InstallError("cloud", "Сервисному аккаунту недоступны облака; укажите каталог")
            folders = await self.list_yandex(
                f"{YANDEX_RESOURCES}/folders", "folders", {"cloudId": _identifier(clouds[0].get("id"))}
            )
            if not folders:
                raise InstallError("cloud", "Сервисному аккаунту недоступны каталоги")
            folder_id = folders[0].get("id")
        self.state["folder_id"] = _identifier(folder_id)
        await self.save()
        return self.state["folder_id"]

    async def sync_yandex_v2_origin(self) -> None:
        """Передаёт сохранённую HTTP-проверку управляемому origin."""
        if self.origin_sync is None:
            raise InstallError("cloud", "Для CDN Яндекс 2 требуется синхронизация HTTP origin", retryable=False)
        await self.save()
        await self.origin_sync(self.spec, self.artifacts)
        await self.save()

    def yandex_v2_challenges(self, certificate: dict) -> list[dict]:
        """Проверяет безопасные пути HTTP-проверок своего домена."""
        challenges = []
        for item in certificate.get("challenges", []):
            if not isinstance(item, dict) or not isinstance(item.get("httpChallenge"), dict):
                continue
            value = item["httpChallenge"]
            parsed = urlsplit(str(value.get("url") or ""))
            content = value.get("content")
            try:
                valid_port = parsed.port in {None, 80}
            except ValueError:
                valid_port = False
            if (
                parsed.scheme != "http"
                or parsed.hostname != self.spec.domain
                or not valid_port
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
                or not re.fullmatch(r"/\.well-known/acme-challenge/[A-Za-z0-9_-]{1,256}", parsed.path)
                or not isinstance(content, str)
                or not 0 < len(content) <= 16384
                or "\x00" in content
            ):
                raise InstallError("cloud", "Яндекс вернул некорректную HTTP-проверку сертификата", retryable=False)
            challenges.append({"path": parsed.path, "content": content})
        return challenges

    def owns_yandex_v2_resource(self, resource: dict) -> bool:
        """Проверяет собственный ресурс до изменения его настроек."""
        return bool(
            str(resource.get("id")) == self.state["resource_id"]
            and resource.get("folderId") == self.state["folder_id"]
            and resource.get("cname") == self.spec.cdn_domain
            and str(resource.get("originGroupId")) == self.state["origin_group_id"]
            and resource.get("secondaryHostnames", []) == []
            and (resource.get("labels") or {}).get("solo-installer") == self.state["nonce"]
            and ((resource.get("sslCertificate") or {}).get("data") or {}).get("cm", {}).get("id")
            == self.state["certificate_id"]
        )

    async def configure_yandex_v2(self) -> dict:
        """Настраивает отдельный CDN с HTTP-проверкой и IP источником."""
        source = _yandex_v2_source(self.spec)
        await self.refresh_iam()
        folder_id = await self.yandex_v2_folder()
        name = "solo-" + self.state["nonce"]
        group_name = self.state.get("origin_group_name", name)
        if self.state.get("origin_source") not in {None, source}:
            raise InstallError(
                "cloud", "IP сохранённого origin изменился; примените изменение установки", retryable=False
            )
        self.state.setdefault("origin_source", source)
        self.state.setdefault("origin_source_intents", [source])
        await self.save()
        if self.state.get("origin_group_id"):
            group = await self.request(
                "GET",
                f"{YANDEX_CDN}/originGroups/{_identifier(self.state['origin_group_id'])}",
                params={"folderId": folder_id},
                auth="yandex",
            )
        else:
            group = await self.yandex_create(
                "origin_group",
                f"{YANDEX_CDN}/originGroups",
                {
                    "folderId": folder_id,
                    "name": group_name,
                    "useNext": True,
                    "origins": [{"source": source, "enabled": True, "backup": False}],
                    "providerType": "ourcdn",
                },
            )
        if (
            group.get("folderId") != folder_id
            or group.get("name") != group_name
            or str(group.get("id")) != self.state["origin_group_id"]
            or group.get("useNext") is not True
            or [item.get("source") for item in group.get("origins", [])] != [source]
            or group["origins"][0].get("enabled") is not True
            or group["origins"][0].get("backup") is not False
        ):
            raise InstallError("cloud", "Сохранённая группа IP origin изменена вне установщика", retryable=False)
        if not self.state.get("certificate_id"):
            await self.yandex_create(
                "certificate",
                f"{YANDEX_CERTIFICATES}/certificates/requestNew",
                {
                    "folderId": folder_id,
                    "name": name,
                    "domains": [self.spec.cdn_domain],
                    "challengeType": "HTTP",
                    "labels": {"solo-installer": self.state["nonce"]},
                },
            )
        certificate = await self.request(
            "GET",
            f"{YANDEX_CERTIFICATES}/certificates/{_identifier(self.state['certificate_id'])}",
            params={"view": "FULL"},
            auth="yandex",
        )
        if (
            certificate.get("folderId") != folder_id
            or certificate.get("name") != name
            or certificate.get("domains") != [self.spec.cdn_domain]
            or (certificate.get("labels") or {}).get("solo-installer") != self.state["nonce"]
        ):
            raise InstallError("cloud", "Сохранённый HTTP-сертификат не соответствует установке", retryable=False)
        if certificate.get("status") in {"INVALID", "REVOKED", "FAILED", "RENEWAL_FAILED"}:
            raise InstallError("cloud", "Яндекс отклонил HTTP-проверку сертификата")
        self.state["http_challenges"] = self.yandex_v2_challenges(certificate)
        await self.sync_yandex_v2_origin()
        if certificate.get("status") != "ISSUED":
            started = self.state.setdefault("certificate_wait_started_at", time.time())
            await self.save()
            if time.time() - started > 10800:
                raise InstallError("cloud", "HTTP-сертификат Яндекса не выпущен за три часа")
            raise InstallWaitingError(
                "Ожидается выпуск HTTP-сертификата Яндекса; проверка размещена на origin", retry_after=30
            )
        self.state.pop("certificate_wait_started_at", None)
        if self.state.get("resource_id"):
            resource = await self.request(
                "GET", f"{YANDEX_CDN}/resources/{_identifier(self.state['resource_id'])}", auth="yandex"
            )
        else:
            resource = await self.yandex_create(
                "resource",
                f"{YANDEX_CDN}/resources",
                {
                    "folderId": folder_id,
                    "cname": self.spec.cdn_domain,
                    "origin": {"originGroupId": self.state["origin_group_id"]},
                    "secondaryHostnames": {"values": []},
                    "originProtocol": "HTTPS",
                    "active": True,
                    "providerType": "ourcdn",
                    "labels": {"solo-installer": self.state["nonce"]},
                    "options": _yandex_v2_options(self.spec),
                    "tls": {"profile": "PROFILE_SECURE"},
                    "sslCertificate": {"type": "CM", "data": {"cm": {"id": self.state["certificate_id"]}}},
                },
            )
        if not self.owns_yandex_v2_resource(resource):
            raise InstallError("cloud", "Сохранённый CDN Яндекс 2 изменён вне установщика", retryable=False)
        if not _yandex_v2_settings_match(resource, self.spec):
            self.state["ready"] = False
            self.state["ready_delivery"] = False
            self.state.setdefault("settings_wait_started_at", time.time())
            options = _yandex_v2_options(self.spec)
            await self.yandex_create(
                "edit_resource_" + _change_target(self.spec, self.artifacts)[:16],
                f"{YANDEX_CDN}/resources/{_identifier(self.state['resource_id'])}",
                {
                    "options": options,
                    "tls": {"profile": "PROFILE_SECURE"},
                    "updateMask": ",".join([*("options." + key for key in options), "tls.profile"]),
                },
                method="PATCH",
            )
            resource = await self.request(
                "GET", f"{YANDEX_CDN}/resources/{_identifier(self.state['resource_id'])}", auth="yandex"
            )
            if not self.owns_yandex_v2_resource(resource):
                raise InstallError("cloud", "Связи CDN Яндекс 2 изменились во время настройки", retryable=False)
            if not _yandex_v2_settings_match(resource, self.spec):
                await self.save()
                if time.time() - self.state["settings_wait_started_at"] >= 900:
                    raise InstallError("cloud", "Яндекс не подтвердил параметры CDN Яндекс 2 за пятнадцать минут")
                raise InstallWaitingError("Яндекс применяет параметры CDN Яндекс 2", retry_after=30)
        self.state.pop("settings_wait_started_at", None)
        try:
            self.state["cname_target"] = _domain(resource.get("providerCname", ""))
        except (ValueError, AttributeError):
            raise InstallWaitingError("Яндекс готовит CNAME ресурса CDN", retry_after=30) from None
        await self.wait_dns([{"type": "CNAME", "name": self.spec.cdn_domain, "value": self.state["cname_target"]}])
        return await self.wait_delivery()

    async def configure_yandex(self) -> dict:
        """Создаёт CDN и сертификат Яндекса с двумя DNS-паузами."""
        await self.refresh_iam()
        folder_id = self.state.get("folder_id") or self.spec.cloud.get("folder_id")
        if not folder_id:
            clouds = await self.list_yandex(f"{YANDEX_RESOURCES}/clouds", "clouds", {})
            if not clouds:
                raise InstallError("cloud", "Сервисному аккаунту недоступны облака; укажите каталог")
            folders = await self.list_yandex(
                f"{YANDEX_RESOURCES}/folders", "folders", {"cloudId": _identifier(clouds[0].get("id"))}
            )
            if not folders:
                raise InstallError("cloud", "Сервисному аккаунту недоступны каталоги")
            folder_id = folders[0].get("id")
        folder_id = _identifier(folder_id)
        self.state["folder_id"] = folder_id
        await self.save()
        await self.request(
            "GET", f"{YANDEX_CDN}/resources", params={"folderId": folder_id, "pageSize": 1}, auth="yandex"
        )
        name = "solo-" + self.state["nonce"]
        group_name = self.state.get("origin_group_name", name)
        source = f"{self.spec.domain}:7443"
        if self.state.get("origin_group_id"):
            group = await self.request(
                "GET",
                f"{YANDEX_CDN}/originGroups/{_identifier(self.state['origin_group_id'])}",
                params={"folderId": folder_id},
                auth="yandex",
            )
        else:
            group = await self.yandex_create(
                "origin_group",
                f"{YANDEX_CDN}/originGroups",
                {
                    "folderId": folder_id,
                    "name": group_name,
                    "useNext": True,
                    "origins": [{"source": source, "enabled": True, "backup": False}],
                    "providerType": "ourcdn",
                },
            )
        if (
            group.get("folderId") != folder_id
            or group.get("name") != group_name
            or [item.get("source") for item in group.get("origins", [])] != [source]
        ):
            raise InstallError(
                "cloud", "Сохранённая группа источников изменена; чужие ресурсы не затронуты", retryable=False
            )
        if not self.state.get("certificate_id"):
            await self.yandex_create(
                "certificate",
                f"{YANDEX_CERTIFICATES}/certificates/requestNew",
                {
                    "folderId": folder_id,
                    "name": name,
                    "domains": [self.spec.cdn_domain],
                    "challengeType": "DNS",
                    "labels": {"solo-installer": self.state["nonce"]},
                },
            )
        certificate = await self.request(
            "GET",
            f"{YANDEX_CERTIFICATES}/certificates/{_identifier(self.state['certificate_id'])}",
            params={"view": "FULL"},
            auth="yandex",
        )
        if (
            certificate.get("folderId") != folder_id
            or certificate.get("name") != name
            or certificate.get("domains") != [self.spec.cdn_domain]
        ):
            raise InstallError("cloud", "Сохранённый сертификат не соответствует установке", retryable=False)
        if certificate.get("status") != "ISSUED":
            if certificate.get("status") in {"INVALID", "REVOKED", "FAILED"}:
                raise InstallError("cloud", "Яндекс отклонил выпуск сертификата; проверьте Certificate Manager")
            records = [
                {"type": "CNAME", "name": item["dnsChallenge"]["name"], "value": item["dnsChallenge"]["value"]}
                for item in certificate.get("challenges", [])
                if isinstance(item, dict)
                and isinstance(item.get("dnsChallenge"), dict)
                and item["dnsChallenge"].get("type") == "CNAME"
                and item["dnsChallenge"].get("name")
                and item["dnsChallenge"].get("value")
            ]
            if not records:
                raise InstallWaitingError("Яндекс готовит DNS-проверку сертификата", retry_after=10)
            await self.wait_dns(records)
            self.state.setdefault("certificate_wait_started_at", time.time())
            await self.save()
            if time.time() - self.state["certificate_wait_started_at"] > 10800:
                self.state.pop("certificate_wait_started_at", None)
                await self.save()
                raise InstallError("cloud", "Сертификат Яндекса не выпущен за три часа")
            raise InstallWaitingError(
                "DNS подтверждён; ожидается выпуск сертификата Яндекса", records=records, retry_after=60
            )
        if self.state.get("resource_id"):
            resource = await self.request(
                "GET", f"{YANDEX_CDN}/resources/{_identifier(self.state['resource_id'])}", auth="yandex"
            )
        else:
            resource = await self.yandex_create(
                "resource",
                f"{YANDEX_CDN}/resources",
                {
                    "folderId": folder_id,
                    "cname": self.spec.cdn_domain,
                    "origin": {"originGroupId": self.state["origin_group_id"]},
                    "secondaryHostnames": {"values": []},
                    "originProtocol": "HTTPS",
                    "active": True,
                    "providerType": "ourcdn",
                    "labels": {"solo-installer": self.state["nonce"]},
                    "options": {
                        "hostOptions": {"host": {"enabled": True, "value": self.spec.domain}},
                        "allowedHttpMethods": {"enabled": True, "value": ["GET", "HEAD", "OPTIONS"]},
                        "disableCache": {"enabled": True, "value": True},
                        "edgeCacheSettings": {"enabled": False},
                        "browserCacheSettings": {"enabled": True, "value": "0"},
                        "compressionOptions": {"gzipOn": {"enabled": True, "value": False}},
                        "redirectOptions": {"redirectHttpToHttps": {"enabled": True, "value": True}},
                    },
                    "sslCertificate": {"type": "CM", "data": {"cm": {"id": self.state["certificate_id"]}}},
                },
            )
        if (
            resource.get("folderId") != folder_id
            or resource.get("cname") != self.spec.cdn_domain
            or str(resource.get("originGroupId")) != self.state["origin_group_id"]
        ):
            raise InstallError("cloud", "Сохранённый CDN-ресурс не соответствует установке", retryable=False)
        target = resource.get("providerCname")
        if not isinstance(target, str) or not target:
            raise InstallWaitingError("Яндекс готовит CNAME ресурса CDN", retry_after=30)
        self.state["cname_target"] = target
        await self.wait_dns([{"type": "CNAME", "name": self.spec.cdn_domain, "value": target}])
        return await self.wait_delivery()

    @staticmethod
    def vk_items(payload) -> list[dict]:
        """Читает список объектов API VK CDN."""
        items = payload.get("results") if isinstance(payload, dict) else payload
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise InstallError("cloud", "VK Cloud вернул некорректный список ресурсов")
        return items

    async def vk_ensure(self, kind: str, endpoint: str, body: dict, matches: Callable[[dict], bool]) -> dict:
        """Восстанавливает собственный объект VK после потери ответа."""
        identifier = self.state.get(kind + "_id")
        if identifier:
            return await self.request("GET", f"{VK_API}/{endpoint}/{_identifier(identifier)}", auth="vk")
        items = self.vk_items(await self.request("GET", f"{VK_API}/{endpoint}", auth="vk"))
        owned = [item for item in items if matches(item)]
        if len(owned) > 1:
            raise InstallError("cloud", "Найдено несколько объектов VK одной установки", retryable=False)
        if owned:
            result = owned[0]
        else:
            intents = self.state.setdefault("intents", {})
            if intents.get(kind):
                raise InstallError(
                    "cloud", "Результат прошлого запроса VK неизвестен; проверьте ресурс вручную, дубликат не создан"
                )
            intents[kind] = True
            await self.save()
            try:
                result = await self.request("POST", f"{VK_API}/{endpoint}", body=body, auth="vk")
            except InstallError as error:
                if error.step == "cloud_auth":
                    intents.pop(kind, None)
                    await self.save()
                raise
        if not isinstance(result, dict):
            raise InstallError("cloud", "VK Cloud не вернул созданный объект")
        self.state[kind + "_id"] = _identifier(result.get("id"))
        await self.save()
        return result

    @staticmethod
    def vk_target(payload) -> str:
        """Проверяет выданную VK цель CNAME аккаунта."""
        value = payload.get("cname") if isinstance(payload, dict) else None
        if not isinstance(value, str):
            raise InstallError("cloud", "VK Cloud не вернул корректную цель CNAME")
        try:
            return _domain(value)
        except ValueError as error:
            raise InstallError("cloud", "VK Cloud не вернул корректную цель CNAME") from error

    async def configure_vk(self) -> dict:
        """Создаёт VK CDN и продолжает установку после DNS-паузы."""
        project_id = _vk_project_id(self.spec)
        if self.state.get("project_id") not in {None, project_id}:
            raise InstallError("cloud", "Проект сохранённого CDN VK отличается от выбранного", retryable=False)
        if not self.state.get("project_id") and any(self.state.get(key) for key in ("origin_group_id", "resource_id")):
            raise InstallError(
                "cloud", "У сохранённых ресурсов VK не указан проект; подтвердите замену CDN", retryable=False
            )
        self.state["project_id"] = project_id
        await self.save()
        client = await self.request("GET", f"{VK_API}/clients/me", auth="vk")
        target = self.vk_target(client)
        self.state["cname_target"] = target
        name = "solo-" + self.state["nonce"]
        group_name = self.state.get("origin_group_name", name)
        source = self.spec.domain
        group = await self.vk_ensure(
            "origin_group",
            "originGroups",
            {
                "name": group_name,
                "useNext": True,
                "origins": [{"source": source, "enabled": True, "backup": False}],
            },
            lambda item: item.get("name") == group_name,
        )
        if group.get("name") != group_name or [item.get("source") for item in group.get("origins", [])] != [source]:
            raise InstallError("cloud", "Сохранённая группа VK не соответствует установке", retryable=False)
        resource = await self.vk_ensure(
            "resource",
            "resources",
            {
                "cname": self.spec.cdn_domain,
                "originGroup": int(self.state["origin_group_id"]),
                "originProtocol": "HTTPS",
                "secondaryHostnames": [],
                "options": {
                    "host_header": {"enabled": True, "value": self.spec.cdn_domain},
                    "edge_cache_settings": {"enabled": False, "default": "0"},
                    "browser_cache_settings": {"enabled": True, "value": "0"},
                    "gzipOn": {"enabled": True, "value": False},
                    "brotli_compression": {"enabled": False, "value": ["text/html"]},
                    "cors": {"enabled": False, "value": []},
                    "ignoreQueryString": {"enabled": False, "value": False},
                },
            },
            lambda item: item.get("cname") == self.spec.cdn_domain
            and str(item.get("originGroup")) == self.state["origin_group_id"],
        )
        if (
            resource.get("cname") != self.spec.cdn_domain
            or str(resource.get("originGroup")) != self.state["origin_group_id"]
        ):
            raise InstallError("cloud", "Сохранённый ресурс VK не соответствует установке", retryable=False)
        await self.wait_dns([{"type": "CNAME", "name": self.spec.cdn_domain, "value": target}])
        resource_id = _identifier(self.state["resource_id"])
        if not self.state.get("certificate_requested"):
            await self.save()
            await self.request("POST", f"{VK_API}/resources/{resource_id}/ssl/le/issue", auth="vk")
            self.state["certificate_requested"] = True
            await self.save()
        if not self.state.get("cache_purged"):
            await self.save()
            await self.request("POST", f"{VK_API}/resources/{resource_id}/purge", body={"paths": []}, auth="vk")
            self.state["cache_purged"] = True
            await self.save()
        return await self.wait_delivery()


async def configure_cdn(
    spec: InstallSpec,
    secrets: dict,
    artifacts: dict,
    checkpoint: Checkpoint | None = None,
    *,
    origin_sync: OriginSync | None = None,
    cname_check: CnameCheck | None = None,
) -> dict:
    """Настраивает выбранный CDN без повторного создания ресурсов."""
    if spec.transport not in CDN_TRANSPORTS:
        raise InstallError("cloud", "CDN выбран для неподдерживаемого транспорта", retryable=False)
    state = artifacts.setdefault("cloud", {})
    if spec.transport == "cdn_yandex_v2":
        if origin_sync is None or spec.domain != spec.cdn_domain:
            raise InstallError("cloud", "CDN Яндекс 2 требует один домен и синхронизацию HTTP origin", retryable=False)
        if state.get("variant") not in {None, "cdn_yandex_v2"} or (
            state.get("variant") is None
            and any(
                state.get(key) for key in ("resource_id", "origin_group_id", "certificate_id", "operations", "requests")
            )
        ):
            raise InstallError(
                "cloud", "Ресурсы прежнего варианта CDN нельзя использовать как CDN Яндекс 2", retryable=False
            )
        state["variant"] = state["transport"] = "cdn_yandex_v2"
    elif state.get("variant") == "cdn_yandex_v2":
        raise InstallError("cloud", "Ресурсы CDN Яндекс 2 принадлежат другому варианту установки", retryable=False)
    provider = "vk" if spec.transport == "cdn_vk" else "yandex"
    if state.get("provider") not in {None, provider}:
        raise InstallError("cloud", "Провайдер сохранённой установки изменился", retryable=False)
    if state.get("domain") not in {None, spec.cdn_domain}:
        raise InstallError("cloud", "Домен сохранённой установки изменился", retryable=False)
    state.setdefault("provider", provider)
    state.setdefault("domain", spec.cdn_domain)
    state.setdefault("origin_domain", spec.domain)
    state.setdefault("nonce", uuid.uuid4().hex[:24])
    async with _http_client() as client:
        cloud = _Cloud(client, spec, secrets, artifacts, checkpoint, origin_sync=origin_sync, cname_check=cname_check)
        await cloud.save()
        if spec.transport == "cdn_yandex_v2":
            return await cloud.configure_yandex_v2()
        return await cloud.configure_vk() if provider == "vk" else await cloud.configure_yandex()


def cloud_change_plan(previous_spec: InstallSpec, spec: InstallSpec) -> dict:
    """Определяет точечную замену неизменяемых ресурсов CDN."""
    previous_cdn = previous_spec.transport in CDN_TRANSPORTS
    current_cdn = spec.transport in CDN_TRANSPORTS
    reasons = []
    if current_cdn and previous_spec.transport != spec.transport:
        reasons.append("провайдер CDN")
    if current_cdn and previous_spec.cdn_domain != spec.cdn_domain:
        reasons.append("основной CNAME")
    if spec.transport in YANDEX_TRANSPORTS and previous_spec.cloud.get("folder_id", "") != spec.cloud.get(
        "folder_id", ""
    ):
        reasons.append("каталог облака")
    if spec.transport == "cdn_vk" and previous_spec.cloud.get("project_id", "") != spec.cloud.get("project_id", ""):
        reasons.append("проект VK Cloud")
    return {
        "requires_replacement": bool(reasons),
        "recreate": bool(reasons),
        "reason": ", ".join(reasons),
        "retained": ["прежний CDN-ресурс", "прежний сертификат"]
        if previous_cdn and (reasons or not current_cdn)
        else [],
    }


def _change_target(spec: InstallSpec, artifacts: dict) -> str:
    """Связывает изменение облака с точным набором параметров."""
    cloud = {key: value for key, value in spec.cloud.items() if key != "auth_mode"}
    value = [spec.transport, spec.domain, spec.cdn_domain, cloud, artifacts.get("xhttp_path")]
    if spec.transport == "cdn_yandex_v2":
        value.append(spec.address)
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _retain_cloud(artifacts: dict, state: dict) -> None:
    """Сохраняет прежние ресурсы без автоматического удаления."""
    if not any(
        state.get(key) for key in ("resource_id", "origin_group_id", "certificate_id", "operations", "requests")
    ):
        return
    retained = artifacts.setdefault("retained_resources", [])
    identity = tuple(
        state.get(key)
        for key in ("provider", "project_id", "resource_id", "origin_group_id", "certificate_id", "nonce")
    )
    if any(
        tuple(
            item.get(key)
            for key in ("provider", "project_id", "resource_id", "origin_group_id", "certificate_id", "nonce")
        )
        == identity
        for item in retained
    ):
        return
    retained.append({
        "kind": "cloud",
        **{
            key: copy.deepcopy(state[key])
            for key in (
                "provider",
                "variant",
                "transport",
                "domain",
                "origin_domain",
                "origin_source",
                "origin_source_intents",
                "origin_group_name",
                "origin_intents",
                "resource_id",
                "origin_group_id",
                "certificate_id",
                "folder_id",
                "project_id",
                "nonce",
                "operations",
                "requests",
                "request_bodies",
            )
            if key in state
        },
        "status": "retained",
    })


async def _settle_yandex_updates(cloud: _Cloud, target: str) -> None:
    """Дожидается прежних записей перед изменением их назначения."""
    state = cloud.state
    operations, requests = state.setdefault("operations", {}), state.setdefault("requests", {})
    details = state.setdefault("request_bodies", {})
    previous = [kind for kind in requests if kind.startswith("edit_") and not kind.endswith(target[:16])]
    for kind in previous:
        operation = operations.get(kind)
        if operation:
            result = await cloud.request("GET", f"{YANDEX_OPERATIONS}/{quote(operation['id'], safe='')}", auth="yandex")
        else:
            request = details.get(kind)
            if not request or request.get("method") != "PATCH":
                raise InstallError("cloud", "Сначала восстановите неизвестный результат предыдущего изменения Яндекса")
            await cloud.save()
            result = await cloud.request(
                "PATCH",
                request["url"],
                body=request["body"],
                auth="yandex",
                headers={"Idempotency-Key": requests[kind]},
            )
            if not isinstance(result, dict) or type(result.get("done")) is not bool:
                raise InstallError("cloud", "Яндекс не вернул предыдущую операцию изменения")
            operations[kind] = {"id": _identifier(result.get("id")), "started_at": time.time()}
            await cloud.save()
        if result.get("done") is not True:
            raise InstallWaitingError("Яндекс завершает предыдущее изменение; новый план сохранён", retry_after=10)
        operations.pop(kind, None)
        requests.pop(kind, None)
        details.pop(kind, None)
        state.pop(kind + "_id", None)
        await cloud.save()


async def _update_existing_cdn(cloud: _Cloud, previous_spec: InstallSpec, target: str) -> None:
    """Обновляет подтверждённые источники и параметры своего CDN."""
    state, spec = cloud.state, cloud.spec
    if spec.transport == "cdn_yandex_v2":
        await _update_existing_yandex_v2(cloud, target)
        return
    provider = "vk" if spec.transport == "cdn_vk" else "yandex"
    if state.get("provider") != provider or state.get("domain") != spec.cdn_domain:
        raise InstallError("cloud", "Сохранённый CDN не соответствует изменяемой установке", retryable=False)
    if provider == "vk" and state.get("project_id") != spec.cloud.get("project_id"):
        raise InstallError("cloud", "Проект сохранённого CDN VK отличается от выбранного", retryable=False)
    group_id, resource_id = _identifier(state.get("origin_group_id")), _identifier(state.get("resource_id"))
    name = state.get("origin_group_name", "solo-" + str(state.get("nonce", "")))
    if not re.fullmatch(r"solo-[a-f0-9]{24}", name):
        raise InstallError("cloud", "Не подтверждена принадлежность группы CDN", retryable=False)
    if provider == "yandex":
        await _settle_yandex_updates(cloud, target)
        folder_id = _identifier(state.get("folder_id"))
        group = await cloud.request(
            "GET", f"{YANDEX_CDN}/originGroups/{group_id}", params={"folderId": folder_id}, auth=provider
        )
        resource = await cloud.request("GET", f"{YANDEX_CDN}/resources/{resource_id}", auth=provider)
        source = spec.domain + ":7443"
        if (
            group.get("folderId") != folder_id
            or resource.get("folderId") != folder_id
            or resource.get("labels", {}).get("solo-installer") != state.get("nonce")
        ):
            raise InstallError("cloud", "Каталог или метка ресурса Яндекса изменены", retryable=False)
        origin_group = resource.get("originGroupId")
    else:
        group = await cloud.request("GET", f"{VK_API}/originGroups/{group_id}", auth=provider)
        resource = await cloud.request("GET", f"{VK_API}/resources/{resource_id}", auth=provider)
        source = spec.domain
        origin_group = resource.get("originGroup")
    origins = group.get("origins")
    approved_domains = {previous_spec.domain, spec.domain, state.get("origin_domain")}
    approved_domains.update(state.get("origin_intents", []))
    edit = cloud.artifacts.get("edit") or {}
    for value in [edit.get("before"), edit.get("previous_target"), *(edit.get("applied_specs") or {}).values()]:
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
            approved_domains.add(candidate.domain)
    approved_sources = {
        domain + (":7443" if provider == "yandex" else "")
        for domain in approved_domains
        if isinstance(domain, str) and domain
    }
    if (
        group.get("name") != name
        or str(group.get("id")) != group_id
        or not isinstance(origins, list)
        or len(origins) != 1
        or not isinstance(origins[0], dict)
        or origins[0].get("source") not in approved_sources
        or str(resource.get("id")) != resource_id
        or resource.get("cname") != spec.cdn_domain
        or str(origin_group) != group_id
    ):
        raise InstallError("cloud", "Объекты CDN изменены вне установщика; обновление остановлено", retryable=False)
    if state.get("edit_target") != target:
        state.pop("delivery_started_at", None)
        state["control_update_started_at"] = time.time()
    state["ready"] = False
    state["edit_target"] = target
    await cloud.save()

    operation = "edit_group_" + target[:16]
    if origins[0]["source"] != source or operation in state.get("operations", {}):
        actual_domain = origins[0]["source"].removesuffix(":7443") if provider == "yandex" else origins[0]["source"]
        state["origin_intents"] = [actual_domain, spec.domain]
        state["origin_update_pending"] = True
        await cloud.save()
        if provider == "yandex":
            await cloud.yandex_create(
                operation,
                f"{YANDEX_CDN}/originGroups",
                {
                    "folderId": folder_id,
                    "originGroupId": group_id,
                    "groupName": name,
                    "useNext": group.get("useNext", True),
                    "origins": [{"source": source, "enabled": True, "backup": False}],
                },
                method="PATCH",
            )
        else:
            await cloud.request(
                "PUT",
                f"{VK_API}/originGroups/{group_id}",
                body={
                    "name": name,
                    "useNext": group.get("useNext", True),
                    "origins": [{"source": source, "enabled": True, "backup": False}],
                },
                auth=provider,
            )
    options = copy.deepcopy(resource.get("options") or {})
    desired_options = copy.deepcopy(options)
    if provider == "yandex":
        desired_options["hostOptions"] = {"host": {"enabled": True, "value": spec.domain}}
    else:
        desired_options["host_header"] = {"enabled": True, "value": spec.cdn_domain}
    operation = "edit_resource_" + target[:16]
    if options != desired_options or operation in state.get("operations", {}):
        await cloud.save()
        if provider == "yandex":
            await cloud.yandex_create(
                operation,
                f"{YANDEX_CDN}/resources/{resource_id}",
                {
                    "options": desired_options,
                    "updateMask": "options",
                },
                method="PATCH",
            )
        else:
            await cloud.request(
                "PUT",
                f"{VK_API}/resources/{resource_id}",
                body={
                    "originGroup": int(group_id),
                    "originProtocol": resource.get("originProtocol", "HTTPS"),
                    "secondaryHostnames": resource.get("secondaryHostnames", []),
                    "options": desired_options,
                },
                auth=provider,
            )
    if provider == "yandex":
        confirmed_group = await cloud.request(
            "GET", f"{YANDEX_CDN}/originGroups/{group_id}", params={"folderId": folder_id}, auth=provider
        )
        confirmed_resource = await cloud.request("GET", f"{YANDEX_CDN}/resources/{resource_id}", auth=provider)
        desired_host = desired_options["hostOptions"]
        actual_host = confirmed_resource.get("options", {}).get("hostOptions")
    else:
        confirmed_group = await cloud.request("GET", f"{VK_API}/originGroups/{group_id}", auth=provider)
        confirmed_resource = await cloud.request("GET", f"{VK_API}/resources/{resource_id}", auth=provider)
        desired_host = desired_options["host_header"]
        actual_host = confirmed_resource.get("options", {}).get("host_header")
    if [item.get("source") for item in confirmed_group.get("origins", [])] != [source] or actual_host != desired_host:
        if time.time() - state.setdefault("control_update_started_at", time.time()) >= 900:
            raise InstallError("cloud", "Облако не подтвердило выбранные настройки за пятнадцать минут")
        await cloud.save()
        raise InstallWaitingError("Облако применяет новые настройки; прежние идентификаторы сохранены", retry_after=30)
    state["origin_domain"] = spec.domain
    state["origin_intents"] = [spec.domain]
    state.pop("origin_update_pending", None)
    await cloud.save()


async def _update_existing_yandex_v2(cloud: _Cloud, target: str) -> None:
    """Меняет только сохранённый IP собственных источников второго варианта."""
    state, spec = cloud.state, cloud.spec
    if (
        state.get("provider") != "yandex"
        or state.get("variant") != "cdn_yandex_v2"
        or state.get("domain") != spec.cdn_domain
    ):
        raise InstallError("cloud", "Не подтверждён вариант изменяемого CDN Яндекс 2", retryable=False)
    await _settle_yandex_updates(cloud, target)
    folder_id = _identifier(state.get("folder_id"))
    group_id = _identifier(state.get("origin_group_id"))
    resource_id = _identifier(state.get("resource_id"))
    group = await cloud.request(
        "GET", f"{YANDEX_CDN}/originGroups/{group_id}", params={"folderId": folder_id}, auth="yandex"
    )
    resource = await cloud.request("GET", f"{YANDEX_CDN}/resources/{resource_id}", auth="yandex")
    name = state.get("origin_group_name", "solo-" + str(state.get("nonce", "")))
    sources = {state.get("origin_source"), *(state.get("origin_source_intents") or [])}
    origins = group.get("origins")
    if (
        not re.fullmatch(r"solo-[a-f0-9]{24}", name)
        or group.get("name") != name
        or group.get("folderId") != folder_id
        or str(group.get("id")) != group_id
        or group.get("useNext") is not True
        or not isinstance(origins, list)
        or len(origins) != 1
        or not isinstance(origins[0], dict)
        or not state.get("origin_source")
        or origins[0].get("source") not in sources
        or origins[0].get("enabled") is not True
        or origins[0].get("backup") is not False
        or not cloud.owns_yandex_v2_resource(resource)
    ):
        raise InstallError("cloud", "IP origin или связи CDN Яндекс 2 изменены вне установщика", retryable=False)
    source = _yandex_v2_source(spec)
    if state.get("edit_target") != target:
        state.pop("delivery_started_at", None)
        state.pop("settings_wait_started_at", None)
        state["control_update_started_at"] = time.time()
    state.update(ready=False, ready_delivery=False, edit_target=target)
    await cloud.save()
    operation = "edit_group_" + target[:16]
    if origins[0]["source"] != source or operation in state.get("requests", {}):
        state["origin_source_intents"] = sorted({origins[0]["source"], source})
        await cloud.save()
        await cloud.yandex_create(
            operation,
            f"{YANDEX_CDN}/originGroups",
            {
                "folderId": folder_id,
                "originGroupId": group_id,
                "groupName": name,
                "useNext": group.get("useNext", True),
                "origins": [{"source": source, "enabled": True, "backup": False}],
            },
            method="PATCH",
        )
        group = await cloud.request(
            "GET", f"{YANDEX_CDN}/originGroups/{group_id}", params={"folderId": folder_id}, auth="yandex"
        )
        if [item.get("source") for item in group.get("origins", [])] != [source]:
            if time.time() - state["control_update_started_at"] >= 900:
                raise InstallError("cloud", "Яндекс не подтвердил новый IP origin за пятнадцать минут")
            raise InstallWaitingError("Яндекс применяет новый IP origin", retry_after=30)
    state.update(origin_source=source, origin_source_intents=[source], origin_domain=spec.domain)
    await cloud.save()


async def update_cdn(
    previous_spec: InstallSpec,
    spec: InstallSpec,
    secrets: dict,
    artifacts: dict,
    checkpoint: Checkpoint | None = None,
    *,
    allow_recreate: bool = False,
    origin_sync: OriginSync | None = None,
    cname_check: CnameCheck | None = None,
) -> dict:
    """Применяет точечное изменение CDN, сохраняя прежний ресурс."""
    if spec.transport not in CDN_TRANSPORTS:
        _retain_cloud(artifacts, artifacts.get("cloud") or {})
        _retain_cloud(artifacts, (artifacts.get("cloud_pending") or {}).get("state") or {})
        artifacts.pop("cloud", None)
        artifacts.pop("cloud_pending", None)
        if checkpoint:
            await checkpoint(artifacts)
        return {"ready": True, "disabled": True}
    target = _change_target(spec, artifacts)
    current = artifacts.get("cloud") or {}
    if spec.transport == "cdn_yandex_v2" and origin_sync is None:
        raise InstallError("cloud", "Для CDN Яндекс 2 требуется синхронизация HTTP origin", retryable=False)
    if (
        previous_spec.transport in YANDEX_TRANSPORTS
        and spec.transport in YANDEX_TRANSPORTS
        and previous_spec.transport != spec.transport
        and previous_spec.cdn_domain == spec.cdn_domain
        and current.get("resource_id")
    ):
        raise InstallError(
            "cloud", "Для смены варианта Яндекс CDN выберите новый домен; прежний ресурс сохранён", retryable=False
        )
    pending = artifacts.get("cloud_pending")
    if pending and pending.get("target") != target:
        if not allow_recreate:
            raise InstallError(
                "cloud", "Подтвердите новый план: незавершённые ресурсы CDN будут сохранены отдельно", retryable=False
            )
        _retain_cloud(artifacts, pending.get("state") or {})
        artifacts.pop("cloud_pending", None)
        pending = None
        if checkpoint:
            await checkpoint(artifacts)
    if current.get("edit_target") == target and current.get("ready"):
        return current
    plan = cloud_change_plan(previous_spec, spec)
    if plan["requires_replacement"] or pending:
        if not pending and not allow_recreate:
            raise InstallError(
                "cloud", "Требуется подтверждение замены только ресурсов CDN: " + plan["reason"], retryable=False
            )
        if not pending:
            state = {}
            same_folder = previous_spec.cloud.get("folder_id", "") == spec.cloud.get("folder_id", "")
            same_project = current.get("project_id") == spec.cloud.get("project_id")
            if (
                current.get("resource_id")
                and previous_spec.transport == spec.transport
                and current.get("origin_domain", previous_spec.domain) == spec.domain
                and same_folder
                and (spec.transport != "cdn_vk" or same_project)
                and not current.get("origin_update_pending")
            ):
                state.update({
                    key: current[key] for key in ("origin_group_id", "folder_id", "project_id") if current.get(key)
                })
                state["origin_group_name"] = current.get("origin_group_name", "solo-" + str(current.get("nonce", "")))
            pending = {"target": target, "state": state}
            artifacts["cloud_pending"] = pending
            if checkpoint:
                await checkpoint(artifacts)
        shadow = {**artifacts, "cloud": pending["state"]}

        async def save_pending(value: dict) -> None:
            pending["state"] = value["cloud"]
            if spec.transport == "cdn_yandex_v2" and "yandex_v2_origin" in value:
                artifacts["yandex_v2_origin"] = copy.deepcopy(value["yandex_v2_origin"])
            if checkpoint:
                await checkpoint(artifacts)

        result = await configure_cdn(
            spec, secrets, shadow, save_pending, origin_sync=origin_sync, cname_check=cname_check
        )
        if result.get("ready") is not True:
            raise InstallError("cloud", "Новый ресурс CDN ещё не готов")
        _retain_cloud(artifacts, current)
        result.update(edit_target=target, origin_domain=spec.domain)
        artifacts["cloud"] = result
        artifacts.pop("cloud_pending", None)
        if checkpoint:
            await checkpoint(artifacts)
        return result
    if not current.get("resource_id"):
        return await configure_cdn(
            spec, secrets, artifacts, checkpoint, origin_sync=origin_sync, cname_check=cname_check
        )
    async with _http_client() as client:
        cloud = _Cloud(client, spec, secrets, artifacts, checkpoint, origin_sync=origin_sync, cname_check=cname_check)
        await _update_existing_cdn(cloud, previous_spec, target)
        if spec.transport == "cdn_yandex_v2":
            return await cloud.configure_yandex_v2()
        return await cloud.configure_vk() if spec.transport == "cdn_vk" else await cloud.configure_yandex()
