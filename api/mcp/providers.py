import hashlib
import re

from pathlib import Path

from api.shared.modules_state import MODULES_DIR, available_module_names
from utils.modules_manager import manager

from . import tokens


def checksum(owner):
    """Проверяет расположение и вычисляет SHA-256 точки входа."""
    if not re.fullmatch("[a-z][a-z0-9_]{0,47}", owner):
        raise ValueError
    path = MODULES_DIR / owner / "mcp.py"
    if path.resolve() != path or not path.is_file():
        raise ValueError
    return hashlib.sha256(path.read_bytes()).hexdigest()


def marker(owner):
    """Выбирает приватный файл доверенной версии."""
    if not re.fullmatch("[a-z][a-z0-9_]{0,47}", owner):
        raise ValueError
    return tokens.DIRECTORY / f".provider-{owner}"


def trusted(owner):
    """Проверяет доверие до импорта расширения."""
    try:
        return marker(owner).read_text() == checksum(owner)
    except (OSError, ValueError):
        return False


def inventory():
    """Показывает дополнения до загрузки их кода MCP."""
    items = []
    for owner in available_module_names():
        try:
            if manager.is_installed_and_available(owner):
                items.append({"name": owner, "sha256": checksum(owner), "trusted": trusted(owner)})
        except (OSError, ValueError):
            continue
    return items


def set_trust(owner, sha256, enable):
    """Привязывает разрешение к проверенному файлу или отзывает его."""
    tokens.DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tokens.locked():
        path = marker(owner)
        if enable:
            if checksum(owner) != sha256 or not manager.is_installed_and_available(owner):
                raise ValueError
            tokens.save_json(path, sha256.encode())
        else:
            path.unlink(missing_ok=True)
