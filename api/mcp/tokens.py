import hashlib
import os
import re
import secrets
import time

from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import BaseModel, ConfigDict, Field


DIRECTORY = (
    Path(__file__).resolve().parents[2] / ("data" if os.getenv("SOLOBOT_IN_DOCKER") == "1" else "storage") / "mcp"
)
SCOPES = (
    "users",
    "subscriptions",
    "payments",
    "tariffs",
    "servers",
    "statistics",
    "extend",
    "freeze",
    "reports",
    "diagnostics",
    "catalog",
    "coupons",
    "gifts",
    "support",
    "modules",
    "module_control",
    "user_admin",
    "user_edit",
    "user_bans",
    "balance_edit",
    "subscription_admin",
    "alias_edit",
    "expiry_edit",
    "tariff_change",
    "devices_edit",
    "traffic_edit",
    "traffic_reset",
    "location_edit",
    "reissue",
    "hardware_edit",
    "hardware_reset",
    "pricing",
    "tariff_create",
    "server_edit",
    "coupon_create",
    "operations",
    "maintenance",
    "broadcasts",
    "broadcast_cancel",
    "campaigns",
    "web_admin",
    "error_edit",
    "news",
    "news_edit",
    "audit",
    "billing",
    "support_admin",
    "ticket_edit",
    "refund_review",
    "autopay_review",
    "ticket_history",
    "ticket_manage",
    "ticket_reply",
    "settings_view",
    "issuance_options",
    "issuance",
    "trial_restore",
    "autorenew",
    "autorenew_stop",
    "hardware",
    "user_delete",
    "subscription_delete",
    "message_send",
    "broadcast_send",
    "broadcast_schedule",
    "news_delete",
    "error_delete",
    "tariff_delete",
    "coupon_delete",
    "gift_delete",
    "trials_reset",
    "backup",
    "restart",
    "identity_detach",
    "domain_change",
    "bulk_preview",
    "bulk_apply",
    "bulk_delete",
    "audit_drain",
)


SUBSCRIPTION_WRITES = frozenset({
    "subscription_delete",
    "extend",
    "freeze",
    "alias_edit",
    "expiry_edit",
    "tariff_change",
    "devices_edit",
    "traffic_edit",
    "traffic_reset",
    "location_edit",
    "reissue",
    "hardware_edit",
    "hardware_reset",
})


def requirements(scope: str) -> list[str]:
    """Возвращает права для предварительной проверки операции."""
    if scope in {"hardware_edit", "hardware_reset"}:
        return ["subscriptions", "hardware"]
    if scope in SUBSCRIPTION_WRITES or scope == "hardware":
        return ["subscriptions"]
    if scope in {"bulk_apply", "bulk_delete"}:
        return ["bulk_preview"]
    if scope == "issuance":
        return ["issuance_options"]
    if scope in {"ticket_manage", "ticket_reply"}:
        return ["support_admin", "ticket_history"]
    if scope == "autorenew_stop":
        return ["autorenew"]
    return []


class Grant(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    admin: int = Field(gt=0, le=2**63 - 1)
    name: str = Field(default="", max_length=64)
    revision: int = 0
    scopes: list[str]
    expires: int
    tools: list[str] | None = None
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


def enabled() -> bool:
    """Закрывает доступ при недоступности каталога."""
    try:
        return (DIRECTORY / "enabled").is_file()
    except OSError:
        return False


def issue(admin: int, scopes: list[str], days: int, name: str = "", tools: list[str] | None = None) -> str:
    """Создаёт отдельный токен и сохраняет только хеш секрета."""
    validate_scopes(scopes)
    if not 1 <= days <= 365:
        raise ValueError("Проверьте права и срок действия")
    token_id = secrets.token_hex(8)
    token = f"solo_{token_id}.{secrets.token_urlsafe(32)}"
    grant = Grant(
        admin=admin,
        name=name.strip(),
        tools=tools,
        scopes=sorted(set(scopes)),
        expires=int(time.time()) + days * 86400,
        digest=hashlib.sha256(token.encode()).hexdigest(),
    )
    DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = DIRECTORY / f"{token_id}.json"
    with locked():
        if path.exists():
            raise FileExistsError
        save(path, grant)
    return token


def authenticate(header: str) -> tuple[str, Grant] | None:
    """Проверяет токен, срок и отзыв при каждом запросе."""
    scheme, _, token = header.partition(" ")
    match = re.fullmatch(r"solo_([a-f0-9]{16})\.[A-Za-z0-9_-]{43}", token)
    if scheme.lower() != "bearer" or not match:
        return None
    token_id = match[1]
    try:
        grant = Grant.model_validate_json((DIRECTORY / f"{token_id}.json").read_bytes())
    except (OSError, ValueError):
        return None
    if grant.expires <= time.time() or not secrets.compare_digest(
        grant.digest, hashlib.sha256(token.encode()).hexdigest()
    ):
        return None
    return token_id, grant


def validate_scopes(scopes: list[str]) -> None:
    """Проверяет набор разрешений для CLI и веба."""
    if (
        not scopes
        or len(scopes) != len(set(scopes))
        or any(
            not re.fullmatch(r"module\.[a-z][a-z0-9_]{0,47}\.[a-z][a-z0-9_]{0,31}", key)
            for key in set(scopes).difference(SCOPES)
        )
    ):
        raise ValueError("Проверьте выбранные права")
    for scope in scopes:
        missing = set(requirements(scope)).difference(scopes)
        if missing:
            raise ValueError(f"Для {scope} нужны права {', '.join(sorted(missing))}")


@contextmanager
def locked():
    """Синхронизирует замену и отзыв файла между процессами."""
    import fcntl

    with (DIRECTORY / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def save(path: Path, grant: Grant):
    """Атомарно публикует полностью записанный файл."""
    save_json(path, grant.model_dump_json().encode())


def save_json(path: Path, data: bytes):
    """Атомарно заменяет приватный файл MCP."""
    with NamedTemporaryFile(dir=DIRECTORY, delete=False) as tmp:
        tmp.write(data)
    try:
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


SUFFIX_PATTERN = r"^[A-Za-z0-9_-]{0,64}$"


def endpoint_suffix() -> str | None:
    """Возвращает пустую строку для стандартного адреса, при ошибке закрывает доступ."""
    try:
        value = (DIRECTORY / "endpoint").read_bytes()
    except FileNotFoundError:
        return ""
    except OSError:
        return None
    if not value.isascii() or not re.fullmatch(SUFFIX_PATTERN, value.decode("ascii")):
        return None
    return value.decode("ascii") or None


def set_endpoint(expected: str | None, suffix: str):
    """Атомарно меняет путь и защищает от перезаписи из устаревшей вкладки."""
    if not re.fullmatch(SUFFIX_PATTERN, suffix):
        raise ValueError
    DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    with locked():
        if endpoint_suffix() != expected:
            raise ValueError
        path = DIRECTORY / "endpoint"
        if suffix:
            save_json(path, suffix.encode("ascii"))
        else:
            path.unlink(missing_ok=True)


def set_enabled(value: bool):
    """Переключает доступ без изменения токенов."""
    marker = DIRECTORY / "enabled"
    if value:
        DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not DIRECTORY.exists():
        return
    with locked():
        if value:
            marker.touch(mode=0o600)
        else:
            marker.unlink(missing_ok=True)
            for path in DIRECTORY.glob("approval-*.json"):
                path.unlink()


def token_path(token_id: str) -> Path:
    """Проверяет идентификатор перед обращением к файлу."""
    if not re.fullmatch("[a-f0-9]{16}", token_id):
        raise ValueError("Неверный ID токена")
    return DIRECTORY / f"{token_id}.json"


def revoke(token_id: str):
    """Отзывает токен без возможности восстановления при параллельной правке."""
    with locked():
        token_path(token_id).unlink()


def update(token_id: str, revision: int, scopes: list[str], name: str, tools: list[str] | None = None):
    """Меняет права и название, сохраняя владельца и дату истечения."""
    validate_scopes(scopes)
    with locked():
        path = token_path(token_id)
        grant = Grant.model_validate_json(path.read_bytes())
        if grant.revision != revision or grant.expires <= time.time():
            raise ValueError("Обновите список токенов")
        grant.scopes = sorted(scopes)
        grant.name = name.strip()
        if tools is not None:
            grant.tools = tools
        grant.revision += 1
        save(path, grant)


def inventory():
    """Возвращает только безопасные поля токенов."""
    items = []
    for path in sorted(DIRECTORY.glob("*.json")):
        if not re.fullmatch("[a-f0-9]{16}", path.stem):
            continue
        try:
            grant = Grant.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            continue
        except ValueError:
            items.append({"id": path.stem, "invalid": True})
            continue
        items.append({
            "id": path.stem,
            "name": grant.name,
            "admin": str(grant.admin),
            "scopes": grant.scopes,
            "tools": grant.tools,
            "expires": grant.expires,
            "expired": grant.expires <= time.time(),
            "revision": grant.revision,
        })
    return items
