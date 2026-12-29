import asyncio
import hashlib
import os
import secrets
import time

from pathlib import Path

import orjson

from cryptography.fernet import Fernet, InvalidToken

from core.executor import run_io
from logger import logger

from . import tokens


def cipher():
    """Открывает ключ очереди под общей блокировкой."""
    external = os.environ.get("SOLO_MCP_APPROVAL_KEY")
    if external:
        return Fernet(external.encode())
    path = tokens.DIRECTORY / ".approval-key"
    if not path.exists():
        tokens.save_json(path, Fernet.generate_key())
    if path.stat().st_mode & 0o077:
        raise PermissionError("Ключ MCP доступен другим пользователям")
    return Fernet(path.read_bytes())


def generation(owner):
    """Связывает заявку с версией кода и состоянием дополнений."""
    from utils.modules_manager import STATE_FILE

    if not owner:
        return ""
    from api.shared.modules_state import MODULES_DIR

    from . import providers

    state = Path(STATE_FILE)
    entry = MODULES_DIR / owner / "mcp.py"
    if not entry.is_file() or not providers.trusted(owner):
        return None
    stamp = state.stat().st_mtime_ns if state.exists() else 0
    return f"{providers.marker(owner).stat().st_mtime_ns}:{stamp}:{entry.stat().st_mtime_ns}:{hashlib.sha256(entry.read_bytes()).hexdigest()}"


def save(path, item):
    """Шифрует и аутентифицирует всю заявку."""
    tokens.save_json(path, cipher().encrypt(orjson.dumps(item)))


def active():
    """Очищает недействительные заявки под блокировкой."""
    now = time.time()
    grants = {}
    paths = list(tokens.DIRECTORY.glob("approval-*.json"))
    if not paths:
        return
    box = cipher()
    for path in paths:
        try:
            item = orjson.loads(box.decrypt(path.read_bytes()))
            key = item["token_id"]
            if path.name != f"approval-{item['id']}.json" or item["expires"] <= now or not tokens.enabled():
                path.unlink()
                continue
            if key not in grants:
                grants[key] = tokens.Grant.model_validate_json(tokens.token_path(key).read_bytes())
            grant = grants[key]
            if (
                grant.expires <= now
                or item["revision"] != grant.revision
                or item["scope"] not in grant.scopes
                or item["admin"] != str(grant.admin)
                or item["generation"] != generation(item["owner"])
            ):
                path.unlink()
                continue
        except (InvalidToken, ValueError, KeyError, TypeError, FileNotFoundError):
            path.unlink(missing_ok=True)
            logger.warning("[MCP] Удалена нечитаемая или отозванная заявка")
            continue
        yield path, item


def cleanup():
    """Удаляет истёкшие заявки даже при отсутствии вызовов."""
    if tokens.DIRECTORY.is_dir():
        with tokens.locked():
            list(active())


async def cleanup_loop(bot, sessionmaker):
    """Проверяет срок хранения очереди каждую минуту."""
    while True:
        await run_io(cleanup)
        await asyncio.sleep(60)


def inventory():
    """Возвращает только отображаемую часть заявок."""
    if not tokens.DIRECTORY.exists():
        return []
    with tokens.locked():
        items = []
        for _, item in active():
            visible = {k: item[k] for k in ("id", "admin", "tool", "token_id", "expires")}
            visible["reviewer"] = "approved" if item["reviewer"] else None
            visible["arguments"] = orjson.dumps(item["arguments"], option=orjson.OPT_INDENT_2).decode()
            visible["summary"] = (
                orjson.dumps(item["summary"], option=orjson.OPT_INDENT_2).decode() if item["summary"] else ""
            )
            items.append(visible)
        return sorted(items, key=lambda item: item["expires"])


def decide(approval_id, approved, reviewer, metadata):
    """Фиксирует решение оператора или отзывает заявку."""
    with tokens.locked():
        for path, item in active():
            if item["id"] != approval_id:
                continue
            metadata.update(token_id=item["token_id"], tool=item["tool"])
            if not approved:
                path.unlink()
            elif item["reviewer"] is None:
                item["reviewer"] = reviewer
                save(path, item)
            else:
                raise ValueError
            return
        raise ValueError


def authorize(token_id, grant, tool, args, approval_id, snapshot=None):
    """Создаёт заявку или атомарно изымает согласие на точный вызов."""
    binding = {
        "token_id": token_id,
        "revision": grant.revision,
        "admin": str(grant.admin),
        "scope": tool.scope,
        "tool": tool.name,
        "owner": tool.owner,
        "arguments": args.model_dump(mode="json", exclude_unset=True),
        "effective": args.model_dump(mode="json"),
    }
    with tokens.locked():
        current = tokens.Grant.model_validate_json(tokens.token_path(token_id).read_bytes())
        if not tokens.enabled() or current != grant or grant.expires <= time.time():
            raise ValueError
        binding["generation"] = generation(tool.owner)
        if binding["generation"] is None:
            raise ValueError
        items = list(active())
        count = 0
        for path, item in items:
            if item["token_id"] != token_id:
                continue
            count += 1
            if any(item[key] != value for key, value in binding.items()):
                continue
            if approval_id is None and item["snapshot"] == snapshot:
                return item["id"], item["expires"]
            if approval_id == item["id"] and item["reviewer"] is not None and item["expires"] > time.time():
                path.unlink()
                return item
        if approval_id is not None or not snapshot or count >= 10 or len(items) >= 50:
            raise ValueError
        key = secrets.token_hex(16)
        expires = min(int(time.time()) + 600, grant.expires)
        item = dict(binding, id=key, reviewer=None, expires=expires, snapshot=snapshot, summary=snapshot["summary"])
        save(tokens.DIRECTORY / f"approval-{key}.json", item)
        return key, expires


def valid(item, grant):
    """Повторно проверяет токен и версию перед изменением данных."""
    with tokens.locked():
        current = tokens.Grant.model_validate_json(tokens.token_path(item["token_id"]).read_bytes())
        return (
            tokens.enabled()
            and current == grant
            and item["expires"] > time.time()
            and item["generation"] == generation(item["owner"])
        )
