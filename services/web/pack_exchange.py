import hashlib
import json
import zipfile

from dataclasses import dataclass, field
from pathlib import Path

from .pack_archive import (
    MANIFEST_NAME,
    MAX_ARCHIVE_BYTES,
    MAX_MANIFEST_BYTES,
    _InvalidPackError,
    _block_types,
    _check_entries,
    check_pack_archive,
    design_page_count,
)


_META = ("meta.json", "pack.json")
_BLOCKS = ("blocks.json", "blueprints.json")
_DESIGN = ("design.json", "site.json", "install.json")
_WIRING = ("wiring.json",)
_PAYLOAD = _BLOCKS + _DESIGN + _WIRING
CONSTRUCTOR_FILES = _META + _PAYLOAD


@dataclass(slots=True)
class PackExchange:
    """Отделяет открытый отчёт от данных для импорта и проверки в CLI."""

    report: dict
    blueprints: list = field(default_factory=list, repr=False)
    design: dict = field(default_factory=dict, repr=False)
    wiring: dict = field(default_factory=dict, repr=False)
    catalog: dict | None = field(default=None, repr=False)


def block_slugs(blueprints: list) -> set[str]:
    """Считает только блоки, которые конструктор добавит или обновит."""
    return {
        str(block["slug"]).strip()
        for block in blueprints
        if isinstance(block, dict) and str(block.get("slug") or "").strip() and str(block.get("runtime") or "").strip()
    }


def screen_ids(wiring: dict) -> set[str]:
    """Собирает идентификаторы экранов, которые попадут в настройки сайта."""
    screens = wiring.get("screens")
    if not isinstance(screens, list):
        return set()
    return {
        str(screen["id"]).strip()
        for screen in screens
        if isinstance(screen, dict) and str(screen.get("id") or "").strip()
    }


def _is_catalog(zf: zipfile.ZipFile, files: dict[str, zipfile.ZipInfo]) -> bool:
    """Не допускает импорта файлов поставки через механизм обмена дизайнами."""
    if MANIFEST_NAME not in files:
        return False
    if not any(name in files for name in _PAYLOAD):
        return True
    try:
        manifest = json.loads(zf.read(MANIFEST_NAME).decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return True
    return not isinstance(manifest, dict) or "entry" in manifest or "seed" in manifest


def _read(zf: zipfile.ZipFile, names: tuple[str, ...]) -> dict:
    """Читает первый файл в порядке приоритета старого импортёра."""
    available = zf.namelist()
    name = next((name for name in names if name in available), None)
    if name is None:
        return {}
    if names == _META and zf.getinfo(name).file_size > MAX_MANIFEST_BYTES:
        raise _InvalidPackError("metadata_limit", f"Размер {name} превышает 2 МиБ")
    try:
        value = json.loads(zf.read(name).decode("utf-8-sig"))
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError) as exc:
        raise _InvalidPackError("constructor_invalid", f"Файл {name} повреждён") from exc
    if names == _BLOCKS and isinstance(value, list):
        return {"blueprints": value}
    if isinstance(value, dict):
        return value
    raise _InvalidPackError("constructor_invalid", f"Проверьте структуру файла {name}")


def _text(value: object) -> str:
    """Ограничивает публичные метаданные текстовыми и числовыми полями."""
    return str(value).strip() if type(value) in (str, int, float) else ""


def _design_object(value: object, key: str) -> dict:
    """Принимает объекты и старые списки пар, поддерживаемые установщиком."""
    if isinstance(value, dict):
        return value
    try:
        return dict(value)
    except (TypeError, ValueError) as exc:
        raise _InvalidPackError("constructor_invalid", f"Поле {key} в дизайне должно содержать объект") from exc


def _prepare_design(design: dict) -> None:
    """Проверяет структуру страниц и восполняет данные старых блоков в памяти."""
    if design.get("_theme"):
        _design_object(design["_theme"], "_theme")
    for slug, blocks in design.items():
        if slug.startswith("_") or not isinstance(blocks, list):
            continue
        if len(slug) > 64 or "\0" in slug:
            raise _InvalidPackError("constructor_invalid", "Недопустимый идентификатор страницы в дизайне")
        for block in blocks:
            kind = block.get("type") if isinstance(block, dict) else None
            if not isinstance(kind, str) or not kind.strip() or len(kind) > 64 or "\0" in kind:
                raise _InvalidPackError(
                    "constructor_invalid", "Каждому блоку страницы нужен строковый type до 64 символов"
                )
            value = block.get("data")
            block["data"] = {} if value is None else _design_object(value, "data")


def _constructor(zf: zipfile.ZipFile, report: dict, filename: str) -> PackExchange:
    """Проверяет все части импорта до первой записи в базу."""
    report["kind"] = "constructor"
    meta = _read(zf, _META)
    wiring = _read(zf, _WIRING)
    design = _read(zf, _DESIGN)
    blueprints = _read(zf, _BLOCKS).get("blueprints", [])
    if not isinstance(blueprints, list):
        raise _InvalidPackError("constructor_invalid", "Для blueprints нужен список блоков")
    _prepare_design(design)
    slugs = block_slugs(blueprints)
    pages = design_page_count(design)
    if not slugs and not pages and not wiring:
        raise _InvalidPackError("constructor_empty", "В архиве нет блоков, страниц дизайна или настроек экранов")
    base_name = (filename or "Набор").replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0].replace(".solopack", "")
    report.update(
        ok=True,
        name=_text(meta.get("name")) or base_name.strip() or "Импортированный набор",
        description=_text(meta.get("description")),
        version=_text(meta.get("version")),
        blocks=len(slugs),
        pages=pages,
        screens=len(screen_ids(wiring)),
    )
    return PackExchange(report, blueprints=blueprints, design=design, wiring=wiring)


def _catalog(archive: Path, report: dict, extract_to: Path | None) -> PackExchange:
    """Сверяет поставку с установщиком и возвращает только сводку для веба."""
    report["kind"] = "catalog"
    catalog = check_pack_archive(archive, extract_to=extract_to)
    if catalog["ok"]:
        manifest = catalog["manifest"]
        report.update(
            ok=True,
            id=catalog["pack_id"],
            name=_text(manifest.get("name")) or catalog["pack_id"],
            description=_text(manifest.get("description")),
            version=_text(manifest.get("version")),
            blocks=len(_block_types(manifest)),
            pages=catalog["pages"],
            screens=len(screen_ids(manifest)),
        )
    else:
        report["issues"] = catalog["issues"]
    return PackExchange(report, catalog=catalog)


def inspect_pack_exchange(archive: Path, filename: str = "", *, extract_to: Path | None = None) -> PackExchange:
    """Распознаёт формат архива без установки набора и выполнения его кода."""
    report = {
        "ok": False,
        "kind": "unknown",
        "name": "",
        "description": "",
        "id": "",
        "version": "",
        "blocks": 0,
        "pages": 0,
        "screens": 0,
        "files": 0,
        "bytes": 0,
        "archiveBytes": 0,
        "fingerprint": "",
        "issues": [],
    }
    try:
        if not archive.is_file():
            raise _InvalidPackError("archive_missing", "Архив не найден")
        report["archiveBytes"] = archive.stat().st_size
        if report["archiveBytes"] > MAX_ARCHIVE_BYTES:
            raise _InvalidPackError("archive_limit", "Размер архива превышает 128 МиБ")
        with archive.open("rb") as stream:
            report["fingerprint"] = hashlib.file_digest(stream, "sha256").hexdigest()
            stream.seek(0)
            with zipfile.ZipFile(stream) as zf:
                files = _check_entries(zf, report, require_manifest=False)
                if _is_catalog(zf, files):
                    return _catalog(archive, report, extract_to)
                if not any(name in files for name in CONSTRUCTOR_FILES):
                    raise _InvalidPackError(
                        "manifest_missing", "В корне архива нет манифеста набора или файлов экспорта конструктора"
                    )
                return _constructor(zf, report, filename)
    except _InvalidPackError as exc:
        report["issues"].append({"code": exc.code, "message": str(exc)})
    except Exception:
        report["issues"].append({"code": "archive_invalid", "message": "Не удалось прочитать ZIP-архив набора"})
    return PackExchange(report)
