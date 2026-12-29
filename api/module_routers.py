import importlib

from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, HTTPException
from fastapi.routing import APIRoute

from core.executor import run_io
from logger import logger
from utils.core_features import is_core_replaced_module
from utils.modules_manager import manager


MODULES_DIR = Path(__file__).resolve().parents[1] / "modules"


def _available(name: str) -> bool:
    """Проверяет состояние модуля и наличие его точки входа."""
    return manager.is_available(name) and (MODULES_DIR / name / "api.py").is_file()


async def available_extension_refs(app: FastAPI) -> frozenset[str]:
    """Возвращает только зарегистрированные и включённые операции этого приложения."""
    catalog = getattr(app.state, "extension_refs", {})
    core = getattr(app.state, "core_resource_refs", frozenset())
    if not catalog:
        return core
    return core | await run_io(
        lambda: frozenset(ref for owner, refs in catalog.items() if _available(owner) for ref in refs)
    )


def _module_dependency(name: str):
    """Проверяет доступность дополнения при каждом веб-запросе."""

    async def require_module_enabled() -> None:
        """Блокирует запросы отключённого или удалённого дополнения."""
        if not await run_io(_available, name):
            raise HTTPException(status_code=404, detail="Модуль недоступен")

    return require_module_enabled


def load_module_api_routers(version: int, *, operations: dict | None = None) -> list[APIRouter]:
    """Находит необязательные API-дополнения без привязки к их именам."""
    routers = []
    if not MODULES_DIR.is_dir():
        return routers
    for directory in sorted(MODULES_DIR.iterdir()):
        name = directory.name
        if not name.isidentifier() or is_core_replaced_module(name) or not (directory / "api.py").is_file():
            continue
        try:
            module = importlib.import_module(f"modules.{name}.api")
        except Exception as exc:
            logger.warning("[Modules:API] Не удалось загрузить {}: {}", name, type(exc).__name__)
            continue
        if operations is not None:
            try:
                from api.extensions import module_operations

                describe = getattr(module, "get_web_operations", None)
                if describe is not None:
                    operations.update(module_operations(name, describe(version)))
            except Exception as exc:
                logger.warning("[Modules:API] Операции {} не подключены: {}", name, type(exc).__name__)
        try:
            get_routers = getattr(module, "get_api_routers", None)
            if get_routers is None:
                continue
            for router in get_routers(version):
                if not isinstance(router, APIRouter):
                    raise TypeError("API-дополнение должно возвращать APIRouter")
                guarded = APIRouter(dependencies=[Depends(_module_dependency(name))])
                guarded.include_router(router)
                routers.append(guarded)
        except Exception as exc:
            logger.warning("[Modules:API] Не удалось загрузить {}: {}", name, type(exc).__name__)
    return routers


def register_module_api_routers(app: FastAPI, default_router: APIRouter, version: int) -> None:
    """Подключает дополнения и убирает затенённые маршруты ядра."""
    overrides = set()
    operations = {} if version == 2 else None
    routers = load_module_api_routers(version, operations=operations)
    if operations is not None:
        from api.extensions import module_operations
        from api.shared.core_resources import core_resources
        from api.shared.extension_operations import build_extension_router
        from api.shared.resource_events import router as events_router

        core = module_operations("core", core_resources())
        app.state.core_resource_refs = frozenset(f"{name}@{v}" for name, v in core)
        for key in core.keys() & operations.keys():
            logger.warning("[Modules:API] Ресурс {}@{} уже зарегистрирован ядром", *key)
            del operations[key]
        refs: dict[str, set[str]] = {}
        for (name, operation_version), entry in operations.items():
            refs.setdefault(entry.owner, set()).add(f"{name}@{operation_version}")
        app.state.extension_refs = refs
        app.include_router(build_extension_router(operations, _available, core=core))
        app.include_router(events_router)
    for router in routers:
        app.include_router(router)
        for route in router.routes:
            if isinstance(route, APIRoute):
                overrides.update((route.path, method) for method in route.methods)
    default_start = len(app.router.routes)
    app.include_router(default_router)
    app.router.routes[default_start:] = [
        route
        for route in app.router.routes[default_start:]
        if not isinstance(route, APIRoute)
        or not route.methods
        or not all((route.path, method) in overrides for method in route.methods)
    ]
