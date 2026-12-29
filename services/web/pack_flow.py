import json
import re

from collections.abc import Iterator
from itertools import pairwise

from .navigation import is_screen_identifier
from .pack_state import validate_state_literal


_Scope = tuple[str, str, str]
_NUMERIC = {"selectedTariffId", "selectedDeviceLimit", "selectedTrafficGb"}
_TEXT = {"selectedTariffName", "selectedLocation"}
_RESERVED = {"__proto__", "prototype", "constructor"}


def _identifier(value: object) -> bool:
    return isinstance(value, str) and value not in _RESERVED and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value) is not None


def _resume_field(pack_id: str, field: object) -> bool:
    """Разрешает выбор пользователя и только собственные результаты набора."""
    if not isinstance(field, str):
        return False
    if field in _NUMERIC or field in _TEXT:
        return True
    owner, _, name = field.partition(":")
    step, _, key = name.partition(".")
    return owner == pack_id and _identifier(step) and _identifier(key)


def flow_resume_fields(manifest: dict) -> frozenset[str] | None:
    """Проверяет явное разрешение сохранять отдельные значения на сервере."""
    requires = manifest.get("requires")
    web = requires.get("web") if isinstance(requires, dict) else None
    if not isinstance(web, dict) or "flow.resume.server" not in web:
        return None
    version = web["flow.resume.server"]
    if type(version) is not int or version != 1:
        raise ValueError("Неподдерживаемая версия flow.resume.server")
    pack_id = manifest.get("id")
    if not _identifier(pack_id) or not isinstance(manifest.get("entry"), str) or not manifest["entry"].strip():
        raise ValueError("Для сохранения Flow нужен исполняемый набор с допустимым идентификатором")
    options = manifest.get("flowResume")
    if not isinstance(options, dict) or options.keys() != {"fields"}:
        raise ValueError("Укажите разрешённые поля в flowResume.fields")
    fields = options["fields"]
    if (
        not isinstance(fields, list)
        or len(fields) > 64
        or not all(_resume_field(pack_id, field) for field in fields)
        or len(set(fields)) != len(fields)
    ):
        raise ValueError("В flowResume.fields допустимо до 64 уникальных полей выбора и результатов набора")
    return frozenset(fields)


def load_flow_resume(pack_id: str) -> tuple[str, frozenset[str]] | None:
    """Читает разрешённые поля и идентификатор одной активной установки."""
    from . import packs

    if not _identifier(pack_id):
        return None
    directory = packs.packs_dir()
    with packs._pack_lock(directory, shared=True):
        root = directory.resolve() / pack_id
        path = root / packs.MANIFEST_NAME
        if root.is_symlink() or path.is_symlink():
            return None
        manifest = packs.read_manifest(path)
        if not manifest or manifest.get("id") != pack_id:
            return None
        fields = flow_resume_fields(manifest)
        if fields is None:
            return None
        entry = root / manifest["entry"].strip().lstrip("/")
        if not entry.is_file() or entry.resolve() != entry:
            return None
        version = manifest.get("version")
        build = manifest.get("buildId")
        key = [
            version if isinstance(version, str) else "0",
            build.strip() if isinstance(build, str) else "",
            packs.installed_pack_revision(pack_id),
        ]
        return json.dumps(key, ensure_ascii=False, separators=(",", ":")), fields


def _safe_value(value: object, depth: int) -> bool:
    """Ограничивает глубину и исключает небезопасные ключи и числа."""
    if depth > 12:
        return False
    if isinstance(value, list):
        return all(_safe_value(item, depth + 1) for item in value)
    if isinstance(value, dict):
        return all(
            key not in _RESERVED and "\x00" not in key and _safe_value(item, depth + 1) for key, item in value.items()
        )
    if isinstance(value, str):
        return "\x00" not in value
    return value is None or isinstance(value, bool) or (type(value) in (float, int) and abs(value) <= 2**53 - 1)


def validate_bookmark_data(fields: frozenset[str], data: dict) -> None:
    """Принимает только объявленные значения в пределах 64 КиБ."""
    if not data.keys() <= fields or not _safe_value(data, 0):
        raise ValueError("Недопустимые поля закладки")
    if any(type(data[field]) not in (int, float) for field in _NUMERIC.intersection(data)):
        raise ValueError("Неверный тип числа в закладке")
    if any(not isinstance(data[field], str) for field in _TEXT.intersection(data)):
        raise ValueError("Неверный тип строки в закладке")
    if len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()) > 64 * 1024:
        raise ValueError("Превышен размер данных закладки")


def validate_bookmark_path(pack_id: str, nodes: list, edges: list, bookmark: dict) -> None:
    """Сверяет путь с графом без повторного запуска действий или условий."""
    history = bookmark["history"]
    skipped = bookmark["skippedSteps"]
    if history[-1] != bookmark["nodeId"] or skipped != sorted(set(skipped)):
        raise ValueError("Неверная история шагов")
    graph = {}
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("id"), str) or node["id"] in graph:
            raise ValueError("Неоднозначный узел сценария")
        graph[node["id"]] = node
    if any(key not in graph or graph[key].get("enabled", True) is not True for key in history):
        raise ValueError("Шаг сценария отсутствует или отключён")
    if any(index >= len(history) - 1 or graph[history[index]].get("type") != "pack" for index in skipped):
        raise ValueError("Недопустимый пропущенный шаг")
    transitions = {
        (edge["source"], edge["target"])
        for edge in edges
        if isinstance(edge, dict) and isinstance(edge.get("source"), str) and isinstance(edge.get("target"), str)
    }
    if any(pair not in transitions for pair in pairwise(history)):
        raise ValueError("Переход отсутствует в сценарии")
    current = graph[history[-1]]
    config = current.get("stepConfig", current.get("step_config"))
    step = config.get("stepType", config.get("step_type")) if isinstance(config, dict) else None
    owner, _, name = bookmark["step"].partition(":")
    if current.get("type") != "pack" or step != bookmark["step"] or owner != pack_id or not _identifier(name):
        raise ValueError("Недоступный шаг набора")


def _conditions(slot: str, owner: str, source: object) -> Iterator[tuple[_Scope, object]]:
    """Находит условия набора в отдельной проверке или группе."""
    if not isinstance(source, dict):
        return
    conditions = source.get("conditions") if "operator" not in source else [source]
    if not isinstance(conditions, list):
        return
    for index, condition in enumerate(conditions):
        if isinstance(condition, dict) and condition.get("operator") == "pack" and condition.get("value") is not None:
            yield (f"{slot}:{index}", owner, str(condition.get("field"))), condition["value"]


def _pack_params(nodes: list, edges: list) -> Iterator[tuple[_Scope, object]]:
    """Учитывает запись БД и имена полей API, сохраняя встроенные действия как есть."""
    for node in nodes:
        if not isinstance(node, dict):
            continue
        owner = str(node.get("id"))
        for kind in ("action", "step"):
            config = node.get(kind + "Config", node.get(kind + "_config"))
            if not isinstance(config, dict):
                continue
            ref = config.get(kind + "Type", config.get(kind + "_type"))
            if isinstance(ref, str) and ":" in ref:
                yield (kind, owner, ref), config.get("params", {})
        yield from _conditions("skip", owner, node.get("autoSkipIf", node.get("auto_skip_if")))
    for edge in edges:
        if not isinstance(edge, dict):
            continue
        owner = str(edge.get("id"))
        yield from _conditions("edge", owner, edge.get("condition"))
        yield from _conditions("group", owner, edge.get("conditionGroup", edge.get("condition_group")))


def validate_pack_flow_data(
    nodes: list, edges: list, *, previous_nodes: list | None = None, previous_edges: list | None = None
) -> None:
    """Проверяет новые данные набора, не требуя переписать сохранённые значения."""
    previous = None
    for scope, params in _pack_params(nodes, edges):
        if not isinstance(params, dict):
            raise ValueError("Для параметров набора в Flow нужен объект")
        for key, value in params.items():
            if not isinstance(value, dict | list):
                continue
            try:
                if not is_screen_identifier(key) or key == "prototype":
                    raise ValueError("Недопустимое имя параметра набора в Flow")
                validate_state_literal(value)
            except ValueError:
                if previous is None:
                    previous = dict(_pack_params(previous_nodes or [], previous_edges or []))
                saved = previous.get(scope)
                if not isinstance(saved, dict) or key not in saved:
                    raise
                if json.dumps(saved[key], sort_keys=True) != json.dumps(value, sort_keys=True):
                    raise


def validate_pack_seed_flows(manifest: dict, design: dict) -> None:
    """Проверяет сценарии архива при явном подключении структурированных полей."""
    requires = manifest.get("requires")
    web = requires.get("web") if isinstance(requires, dict) else None
    if not isinstance(web, dict) or type(web.get("flow.data")) is not int or web["flow.data"] != 1:
        return
    flows = design.get("_flows", [])
    if not isinstance(flows, list):
        raise ValueError("Ожидался список сценариев Flow в дизайне")
    for flow in flows:
        if (
            not isinstance(flow, dict)
            or not isinstance(flow.get("nodes", []), list)
            or not isinstance(flow.get("edges", []), list)
        ):
            raise ValueError("Ожидался сценарий со списком узлов и переходов")
        validate_pack_flow_data(flow.get("nodes", []), flow.get("edges", []))
