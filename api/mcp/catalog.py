import importlib
import inspect
import re

from dataclasses import replace

from api.admin_permissions import _allows_admin_action
from api.shared.modules_state import MODULES_DIR, available_module_names
from core.executor import run_io
from filters.permissions import ALL_ACTION_PERMISSIONS, ALL_PERMISSIONS
from logger import logger
from utils.modules_manager import manager

from . import actions, administration, finance, providers, reports, subscriptions, support
from .tools import (
    TOOLS as CORE_TOOLS,
    Arguments,
    Confirmed,
    Tool,
)


TOOLS = CORE_TOOLS.copy()


def permitted(tool, access, permissions):
    """Проверяет роль и права одинаково для веба и MCP."""
    return (not tool.full or access.is_super) and _allows_admin_action(access, permissions, tool.permissions)


def available(owner):
    """Проверяет состояние и наличие точки входа расширения."""
    return manager.is_installed_and_available(owner) and providers.trusted(owner)


def module_tools(owner):
    """Проверяет весь набор одного расширения до его регистрации."""
    module = importlib.import_module(f"modules.{owner}.mcp")
    if getattr(module, "__file__", None):
        version = providers.checksum(owner)
        if getattr(module, "_solo_mcp_version", version) != version or not providers.trusted(owner):
            raise ValueError("Обновлённое расширение требует перезапуска API")
        module._solo_mcp_version = version
    definitions = module.get_mcp_tools()
    if not isinstance(definitions, list | tuple) or len(definitions) > 64:
        raise ValueError("Неверный список инструментов")
    items = {}
    kinds = {}
    for entry in definitions:
        if not isinstance(entry, Tool) or not re.fullmatch("[a-z][a-z0-9_]{0,25}", entry.scope):
            raise ValueError("Неверное объявление")
        if not entry.permissions or set(entry.permissions).difference(ALL_PERMISSIONS, ALL_ACTION_PERMISSIONS):
            raise ValueError("Неизвестное право")
        if not issubclass(entry.arguments, Confirmed if entry.write else Arguments):
            raise ValueError("Неверная схема")
        if entry.preview is not None and (not entry.write or not inspect.iscoroutinefunction(entry.preview)):
            raise ValueError("Неверная проверка операции")
        if "approval_id" in entry.arguments.model_fields:
            raise ValueError("Зарезервированный аргумент")
        if not inspect.iscoroutinefunction(entry.run) or not entry.run.__doc__:
            raise ValueError("Неверный обработчик")
        if kinds.setdefault(entry.scope, entry.write) != entry.write:
            raise ValueError("Запись требует отдельного разрешения")
        kind = "write" if entry.write else "read"
        if entry.arguments.model_config.get("extra") != "forbid" or not entry.arguments.model_config.get("strict"):
            raise ValueError("Модель должна строго проверять аргументы")
        if type(entry.write) is not bool or type(entry.full) is not bool or not isinstance(entry.label, str):
            raise ValueError("Неверные атрибуты операции")
        inspect.signature(entry.run).bind(None, None, None)
        item = replace(entry, owner=owner, scope=f"module.{owner}.{kind}_{entry.scope}")
        if not re.fullmatch("[a-z][a-z0-9_]{0,63}", item.name) or item.name in items or item.name in TOOLS:
            raise ValueError("Неверное имя инструмента")
        item.describe()
        items[item.name] = item
    return items


def discover():
    """Собирает текущий каталог без изменения глобального реестра."""
    catalog = TOOLS.copy()
    try:
        owners = available_module_names()
    except OSError:
        logger.warning("[MCP] Каталог дополнений недоступен")
        return catalog
    for owner in owners:
        if not re.fullmatch("[a-z][a-z0-9_]{0,47}", owner):
            continue
        try:
            if not available(owner):
                continue
            items = module_tools(owner)
            if set(items).intersection(catalog):
                raise ValueError("Занятое имя")
            catalog.update(items)
        except Exception as exc:
            logger.warning("[MCP] Пропущено расширение {} ({})", owner, type(exc).__name__)
    return catalog


async def current_tools():
    """Читает состояние дополнений за пределами цикла событий."""
    return await run_io(discover)
