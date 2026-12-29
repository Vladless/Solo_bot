import hashlib
import json
import re
import stat
import tempfile
import zipfile

from pathlib import Path, PureWindowsPath
from urllib.parse import unquote

from .editor_choices import PickerError, validate_screen_pickers
from .external_widgets import external_widget_sources
from .pack_editor import EditorExtensionError, validate_screen_controls
from .pack_flow import flow_resume_fields, validate_pack_seed_flows
from .pack_settings import validate_settings_update
from .pack_shell import validate_pack_shell
from .pack_state import validate_state_update
from .user_forms import validate_form_blocks


MANIFEST_NAME = "manifest.json"
PACK_ID_MAX_LEN = 64
HOST_API_VERSION = 20
HOST_API_MIN_VERSION = 14
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_EXTRACTED_BYTES = 256 * 1024 * 1024
MAX_ENTRIES = 4096
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_SEED_BYTES = 32 * 1024 * 1024


def is_safe_pack_id(value: str) -> bool:
    """Идентификатор пака становится именем каталога — пускаем только безопасные."""
    raw = (value or "").strip()
    if not raw or len(raw) > PACK_ID_MAX_LEN:
        return False
    return all(ch.isalnum() or ch in "-_" for ch in raw)


def _interface_only(manifest: dict) -> bool:
    """Распознаёт исполняемый набор без блоков по возможностям веба."""
    entry = manifest.get("entry")
    if manifest.get("elements") != [] or not isinstance(entry, str) or not entry.strip():
        return False
    requires = manifest.get("requires")
    web = requires.get("web") if isinstance(requires, dict) else None
    return isinstance(web, dict) and any(
        type(web.get(key)) is int and web[key] == 1
        for key in (
            "slots",
            "navigation.screens",
            "resources.indicators",
            "flow.actions",
            "flow.data",
            "flow.resume.server",
            "forms.user",
            "widgets.external",
            "editor.extensions",
            "shell",
            "flow.steps",
            "flow.conditions",
            "flow.events",
            "settings.scoped",
            "layout.templates",
            "layout.regions",
        )
    )


def _host_api_supported(required: object) -> bool:
    """Набор новее сайта ставить нельзя: его блоки всё равно не загрузятся, а рабочая копия будет затёрта."""
    try:
        value = required if isinstance(required, float) else int(required)
    except (TypeError, ValueError):
        return False
    return HOST_API_MIN_VERSION <= value <= HOST_API_VERSION


def _block_types(manifest: dict | None) -> set[str]:
    if not manifest or not str(manifest.get("entry") or "").strip():
        return set()
    elements = manifest.get("elements")
    if not isinstance(elements, list):
        return set()
    return {
        item["type"]
        for item in elements
        if isinstance(item, dict) and isinstance(item.get("type"), str) and item["type"].strip()
    }


def _has_runtime(manifest: dict) -> bool:
    """Проверяет, есть ли в поставке исполняемые блоки или самостоятельный интерфейс."""
    return bool(_block_types(manifest)) or _interface_only(manifest)


class _InvalidPackError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _check_entries(
    archive: zipfile.ZipFile, report: dict, *, require_manifest: bool = True
) -> dict[str, zipfile.ZipInfo]:
    """Проверяет размеры и пути до чтения содержимого архива."""
    entries = archive.infolist()
    if len(entries) > MAX_ENTRIES:
        raise _InvalidPackError("entry_limit", "В архиве больше 4096 записей")
    files = {item.filename: item for item in entries if not item.is_dir()}
    report["files"] = len(files)
    report["bytes"] = sum(item.file_size for item in entries)
    if report["bytes"] > MAX_EXTRACTED_BYTES:
        raise _InvalidPackError("size_limit", "Суммарный размер после распаковки превышает 256 МиБ")
    names = set()
    for item in entries:
        name = item.filename
        path = Path(name)
        if (
            item.orig_filename != name
            or "\\" in name
            or path.is_absolute()
            or PureWindowsPath(name).drive
            or not path.parts
            or ".." in path.parts
            or len(path.parts) > 64
            or stat.S_ISLNK(item.external_attr >> 16)
        ):
            raise _InvalidPackError("unsafe_path", "Архив содержит недопустимый путь или символическую ссылку")
        if path in names:
            raise _InvalidPackError("duplicate_path", "Несколько записей архива ссылаются на один путь")
        names.add(path)
    if require_manifest and MANIFEST_NAME not in files:
        raise _InvalidPackError("manifest_missing", "В архиве нет manifest.json")
    if MANIFEST_NAME in files and files[MANIFEST_NAME].file_size > MAX_MANIFEST_BYTES:
        raise _InvalidPackError("manifest_limit", "Размер manifest.json превышает 2 МиБ")
    return files


def _check_local_assets(manifest: dict, entry: str, files: dict[str, zipfile.ZipInfo]) -> None:
    """Сверяет локальные ресурсы относительно каталога бандла."""
    traits = manifest.get("traits")
    if not isinstance(traits, dict) or not entry:
        return
    styles, fonts = traits.get("styles"), traits.get("fonts")
    paths = list(styles) if isinstance(styles, list) else []
    if isinstance(fonts, list):
        paths.extend(
            font.get("src")
            for font in fonts
            if isinstance(font, dict) and font.get("family") and not font.get("googleParams")
        )
    for item in paths:
        path = str(item or "").strip()
        if not path or ".." in path or re.match(r"[a-z]+:", path, re.IGNORECASE):
            continue
        path = unquote(path.split("?", 1)[0].split("#", 1)[0]).lstrip("/")
        if (Path(entry).parent / path).as_posix() not in files:
            raise _InvalidPackError("asset_missing", "Локальный стиль или шрифт из traits отсутствует в архиве")


def _check_manifest(
    manifest: dict, files: dict[str, zipfile.ZipInfo], expected_pack_id: str | None, report: dict
) -> None:
    """Проверяет контракт архива с вебом и объявленные файлы."""
    pack_id = str(manifest.get("id") or "").strip()
    if not is_safe_pack_id(pack_id):
        raise _InvalidPackError("invalid_id", "Недопустимый id набора")
    if expected_pack_id is not None and pack_id != expected_pack_id:
        raise _InvalidPackError("id_mismatch", "id в манифесте не совпал с запрошенным")
    report["pack_id"] = pack_id
    report["version"] = str(manifest.get("version") or "").strip()
    entry = str(manifest.get("entry") or "").strip().lstrip("/")
    seed = str(manifest.get("seed") or "").strip().lstrip("/")
    if not entry and not seed:
        raise _InvalidPackError("empty_manifest", "В манифесте нет ни бандла, ни дизайна")
    if entry and entry not in files:
        raise _InvalidPackError("bundle_missing", "Бандл из манифеста отсутствует в архиве")
    if entry and not files[entry].file_size:
        raise _InvalidPackError("bundle_empty", "Бандл из манифеста пуст")
    if seed and seed not in files:
        raise _InvalidPackError("seed_missing", "Файл дизайна из манифеста отсутствует в архиве")
    if seed and files[seed].file_size > MAX_SEED_BYTES:
        raise _InvalidPackError("seed_limit", "Размер файла дизайна превышает 32 МиБ")
    assets = manifest.get("assets", [])
    if not isinstance(assets, list) or any(not isinstance(asset, str) or asset not in files for asset in assets):
        raise _InvalidPackError("asset_missing", "Ресурс из манифеста отсутствует в архиве")
    required = manifest.get("hostApiVersion")
    if entry and not _host_api_supported(required):
        version = str(required) if re.fullmatch(r"[0-9.]{1,16}", str(required)) else "неизвестную"
        raise _InvalidPackError(
            "host_api",
            f"Набор собран под версию сайта {version}, эта версия понимает {HOST_API_MIN_VERSION}-{HOST_API_VERSION}",
        )
    try:
        external_widget_sources(manifest)
    except ValueError as exc:
        raise _InvalidPackError("widget_invalid", str(exc)) from exc
    try:
        validate_screen_controls(manifest)
    except EditorExtensionError as exc:
        raise _InvalidPackError("editor_invalid", str(exc)) from exc
    try:
        validate_pack_shell(manifest)
    except ValueError as exc:
        raise _InvalidPackError("shell_invalid", str(exc)) from exc
    if entry and not _has_runtime(manifest):
        raise _InvalidPackError("blocks_missing", "В манифесте нет блоков с указанным типом")
    _check_local_assets(manifest, entry, files)
    try:
        validate_screen_pickers(manifest)
        validate_settings_update(None, manifest, restoring=False)
    except EditorExtensionError as exc:
        raise _InvalidPackError("editor_invalid", str(exc)) from exc
    except PickerError as exc:
        raise _InvalidPackError("picker_invalid", str(exc)) from exc
    except ValueError as exc:
        raise _InvalidPackError("settings_invalid", "Проверьте версию и описание схемы настроек набора") from exc
    try:
        validate_state_update(None, manifest, restoring=False)
    except ValueError as exc:
        raise _InvalidPackError("state_invalid", str(exc)) from exc
    try:
        flow_resume_fields(manifest)
    except ValueError as exc:
        raise _InvalidPackError("flow_invalid", str(exc)) from exc


def design_page_count(design: dict) -> int:
    """Считает страницы дизайна без служебных разделов."""
    return sum(1 for key, blocks in design.items() if not key.startswith("_") and isinstance(blocks, list))


def pack_contents_sha256(folder: Path, names: set[str]) -> str:
    """Вычисляет отпечаток извлечённых файлов без метаданных упаковки."""
    digest = hashlib.sha256()
    for name in sorted(names):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        with (folder / name).open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


def _check_contents(staged: Path, manifest: dict, files: dict[str, zipfile.ZipInfo]) -> tuple[str, int]:
    """Проверяет извлечённые файлы и вычисляет отпечаток без метаданных упаковки."""
    seen = set()
    for name in sorted(files):
        path = staged / name
        info = path.stat()
        if info.st_ino in seen or info.st_size != files[name].file_size:
            raise _InvalidPackError("duplicate_path", "Извлечённые файлы не совпадают с содержимым архива")
        seen.add(info.st_ino)
    digest = pack_contents_sha256(staged, {Path(name).as_posix() for name in files})
    if json.loads((staged / MANIFEST_NAME).read_text(encoding="utf-8")) != manifest:
        raise _InvalidPackError("manifest_invalid", "Манифест в архиве неоднозначен")
    seed = str(manifest.get("seed") or "").strip().lstrip("/")
    pages = 0
    if seed:
        try:
            design = json.loads((staged / seed).read_text(encoding="utf-8"))
        except (ValueError, RecursionError) as exc:
            raise _InvalidPackError("seed_invalid", "Файл дизайна повреждён") from exc
        if not isinstance(design, dict):
            raise _InvalidPackError("seed_invalid", "Файл дизайна должен содержать объект JSON")
        pages = design_page_count(design)
        try:
            validate_pack_seed_flows(manifest, design)
        except ValueError as exc:
            raise _InvalidPackError("flow_invalid", str(exc)) from exc
        requires = manifest.get("requires")
        web = requires.get("web") if isinstance(requires, dict) else None
        if isinstance(web, dict) and web.get("forms.user") == 1:
            try:
                validate_form_blocks(design)
            except ValueError as exc:
                raise _InvalidPackError("form_invalid", str(exc)) from exc
    return digest, pages


def check_pack_archive(archive: Path, *, expected_pack_id: str | None = None, extract_to: Path | None = None) -> dict:
    """Проверяет локальный архив без сервера и по запросу оставляет проверенные файлы в новом каталоге."""
    report = {
        "ok": False,
        "pack_id": expected_pack_id or "",
        "version": "",
        "sha256": "",
        "manifest": None,
        "removedTypes": [],
        "usage": {"blocks": 0, "pages": []},
        "issues": [],
        "files": 0,
        "bytes": 0,
        "archiveBytes": 0,
    }
    try:
        if not archive.is_file():
            raise _InvalidPackError("archive_missing", "Архив не найден")
        report["archiveBytes"] = archive.stat().st_size
        if report["archiveBytes"] > MAX_ARCHIVE_BYTES:
            raise _InvalidPackError("archive_limit", "Размер архива превышает 128 МиБ")
        with zipfile.ZipFile(archive) as zf:
            files = _check_entries(zf, report)
            try:
                manifest = json.loads(zf.read(MANIFEST_NAME).decode("utf-8"))
                json.dumps(manifest, ensure_ascii=False, allow_nan=False).encode("utf-8")
            except (ValueError, RecursionError) as exc:
                raise _InvalidPackError("manifest_invalid", "Файл manifest.json повреждён") from exc
            if not isinstance(manifest, dict):
                raise _InvalidPackError("manifest_invalid", "Файл manifest.json должен содержать объект JSON")
            _check_manifest(manifest, files, expected_pack_id, report)
            with tempfile.TemporaryDirectory(dir=extract_to.parent if extract_to else None) as tmp:
                staged = Path(tmp) / "files"
                zf.extractall(staged)
                fingerprint, pages = _check_contents(staged, manifest, files)
                if extract_to is not None:
                    if extract_to.exists() or extract_to.is_symlink():
                        raise _InvalidPackError("target_exists", "Каталог распаковки уже существует")
                    staged.rename(extract_to)
        report.update(ok=True, manifest=manifest, sha256=fingerprint, pages=pages)
    except _InvalidPackError as exc:
        report["issues"].append({"code": exc.code, "message": str(exc)})
    except Exception:
        report["issues"].append({"code": "archive_invalid", "message": "Не удалось прочитать или распаковать архив"})
    return report
