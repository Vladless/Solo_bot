import hashlib
import hmac
import json

from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from core.executor import run_io
from database import web_pack_release as db
from database.site_revision import bump_site_revision

from .pack_archive import _block_types, _has_runtime
from .pack_release_files import (
    ReleaseCommitUnknownError,
    ReleaseFiles,
    activate_pack_release,
    recover_pack_releases,
    release_binding,
    release_files,
)
from .pack_settings import _manifest_schema, migrate_overrides
from .packs import (
    PackInstallResult,
    PackRevisionConflictError,
    _refuse_replacement,
    download_and_check_pack,
)


_STALE = "Сборка, настройки или дизайн изменились. Повторите проверку набора."
_MISSING = "Для этой установки нет совместной копии кода, настроек и дизайна."
_SECTIONS = {
    "Версия API": ("hostApiVersion",),
    "Зависимости": ("requires", "optional"),
    "Блоки": ("elements",),
    "Навигация": ("destinations", "screens"),
    "Настройки": ("settingsSchema",),
    "Данные": ("stateModels",),
    "Сценарии Flow": ("flowResume", "flow"),
    "Оболочка": ("shell",),
    "Редактор": ("editor",),
    "Внешние виджеты": ("externalWidgets", "frameSources"),
    "Оформление": ("seed", "traits", "assets"),
    "Переводы": ("strings",),
}


def _digest(data: object) -> str:
    """Учитывает отличия логических значений от чисел в сохранённом JSON."""
    encoded = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _block_names(blocks: list) -> Iterator[str]:
    """Находит типы блоков, включая вложенные группы и модальные окна."""
    stack = [{"blocks": blocks}]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            children = item.get("blocks")
            if isinstance(children, list):
                for block in children:
                    if (
                        isinstance(block, dict)
                        and isinstance(block.get("data"), dict)
                        and isinstance(block.get("type"), str)
                    ):
                        yield block["type"]
            stack.extend(item.values())


@dataclass
class _Design:
    counts: dict[str, Counter[str]]
    chrome: dict[str, set[str]]

    @classmethod
    def read(cls, snapshot: dict) -> "_Design":
        counts = {}
        chrome = {}
        for slug, page in snapshot["pages"].items():
            counts[slug] = Counter()
            chrome[slug] = set()
            for variant in page["variants"] or [page]:
                counts[slug].update(_block_names(variant["blocks"]))
                theme = variant.get("theme_tokens") or variant.get("theme")
                value = theme.get("chromePack") if isinstance(theme, dict) else None
                if isinstance(value, str) and value.strip():
                    chrome[slug].add(value.strip())
        return cls(counts, chrome)

    def usage(self, types: set[str], owner: str = "") -> dict:
        affected = {
            slug for slug, counts in self.counts.items() if types.intersection(counts) or owner in self.chrome[slug]
        }
        return {
            "blocks": sum(self.counts[slug][key] for slug in affected for key in types),
            "pages": sorted(affected),
        }

    def dependencies(self, owners: dict[str, set[str]]) -> dict[str, list[str]]:
        """Фиксирует только те сторонние наборы, которые использует этот дизайн."""
        used = set().union(*self.counts.values())
        chrome = set().union(*self.chrome.values())
        return {key: sorted(types & used) for key, types in owners.items() if key in chrome or types & used}


def _local_settings(snapshot: dict) -> dict:
    pack_id = snapshot["pack_id"]
    result = {}
    for slug, page in snapshot["pages"].items():
        for variant in [page, *page["variants"]]:
            theme = variant.get("theme_tokens") or variant.get("theme")
            bucket = theme.get("packSettings") if isinstance(theme, dict) else None
            legacy = bucket.get(pack_id) if isinstance(bucket, dict) else None
            local = (variant.get("pack_overrides") or {}).get(pack_id)
            if legacy or local:
                result[f"{slug}/{variant.get('id', '')}"] = [legacy, local]
    return result


def _check_settings(snapshot: dict, manifest: dict) -> None:
    """Пробует те же миграции, что и API настроек, без записи значений."""
    schema = _manifest_schema(manifest)
    if not schema:
        return
    version = schema["version"]
    options = [row for row in snapshot["options"] if row["schema_version"] <= version]
    if options:
        row = max(options, key=lambda item: item["schema_version"])
        migrate_overrides(schema, "pack", row["overrides"], row["schema_version"])
    for legacy, local in _local_settings(snapshot).values():
        if legacy and not options and isinstance(legacy, dict):
            migrate_overrides(schema, "pack", legacy, 1, legacy=True)
        for key, versions in (local or {}).items():
            source = max((int(v) for v in versions if int(v) <= version), default=0)
            if source:
                record = versions[str(source)]
                if not key or record.get("type") in _block_types(manifest):
                    migrate_overrides(schema, "block" if key else "variant", record["values"], source)


def _schema_version(manifest: dict) -> int:
    schema = manifest.get("settingsSchema")
    version = schema.get("version") if isinstance(schema, dict) else None
    return version if type(version) is int and version > 0 else 0


def _changed_keys(before: dict, after: dict) -> list[str]:
    return sorted(key for key in before.keys() | after.keys() if _digest(before.get(key)) != _digest(after.get(key)))


@dataclass
class _Review:
    current: dict
    target: dict | None = None
    marker: str = ""
    taken_at: str = ""

    def inspect(self, files: ReleaseFiles, manifest: dict, sha256: str) -> tuple[dict, dict, dict]:
        """Сопоставляет конкретные файлы и состояние сайта, не раскрывая значения настроек."""
        old = files.current
        saved = self.target
        design = _Design.read(self.current)
        projected = _Design.read(saved) if saved is not None else design
        dependencies = design.dependencies(files.other_types)
        can_snapshot = bool(files.can_archive and _has_runtime(manifest) and files.sha256 != sha256)
        if saved is not None:
            if not can_snapshot or not self.marker or not hmac.compare_digest(self.marker, files.binding):
                raise PackRevisionConflictError(_MISSING)
            for owner, names in saved["dependencies"].items():
                if owner not in files.other_types or set(names) - files.other_types[owner]:
                    raise PackRevisionConflictError(f"Для возврата дизайна нужны блоки или оболочка набора «{owner}».")
        before = _block_types(old)
        after = _block_types(manifest)
        usage = design.usage(before, self.current["pack_id"])
        removed_usage = projected.usage(before - after)
        pages = usage["pages"]
        flows = []
        settings_changed = _digest(old.get("settingsSchema")) != _digest(manifest.get("settingsSchema"))
        if saved is not None:
            pages = _changed_keys(self.current["pages"], saved["pages"])
            live = {row["id"]: row for row in self.current["flows"]}
            previous = {row["id"]: row for row in saved["flows"]}
            flows = [(live.get(key) or previous[key])["name"] for key in _changed_keys(live, previous)]
            settings_changed = _digest([self.current["options"], _local_settings(self.current)]) != _digest([
                saved["options"],
                _local_settings(saved),
            ])
        mode = "restore" if saved is not None else "update"
        fingerprint = _digest([
            1,
            mode,
            files.binding,
            files.sha256,
            sha256,
            self.current,
            dependencies,
            saved,
            self.marker,
            self.taken_at,
        ])
        impact = {
            "mode": mode,
            "canSnapshot": can_snapshot,
            "fingerprint": fingerprint,
            "fromVersion": str(old.get("version") or "").strip(),
            "toVersion": str(manifest.get("version") or "").strip(),
            "fromBuildId": str(old.get("buildId") or ""),
            "toBuildId": str(manifest.get("buildId") or ""),
            "addedTypes": sorted(after - before),
            "removedTypes": sorted(before - after),
            "changedSections": [
                name
                for name, keys in _SECTIONS.items()
                if any(_digest(old.get(k)) != _digest(manifest.get(k)) for k in keys)
            ],
            "fromSchema": _schema_version(old),
            "toSchema": _schema_version(manifest),
            "settingsChanged": settings_changed,
            "pages": pages,
            "blocks": usage["blocks"],
            "flows": flows,
            "takenAt": self.taken_at,
        }
        try:
            _check_settings(saved if saved is not None else self.current, manifest)
        except (ValueError, KeyError, TypeError) as exc:
            raise PackRevisionConflictError("Сохранённые настройки не соответствуют схеме этой версии.") from exc
        return impact, removed_usage, dependencies


async def _review(session: AsyncSession, pack_id: str, restoring: bool) -> _Review:
    current = await db.capture_release(session, pack_id)
    if not restoring:
        return _Review(current)
    release = await db.get_release(session, pack_id)
    if release is None:
        raise PackRevisionConflictError(_MISSING)
    await db.check_release_restore(session, pack_id, current, release.snapshot)
    if not isinstance(release.snapshot.get("dependencies"), dict):
        raise PackRevisionConflictError(_MISSING)
    return _Review(current, release.snapshot, release.marker, release.taken_at.isoformat())


async def check_release(session: AsyncSession, pack_id: str, *, restoring: bool, version: str) -> dict | None:
    """Проверяет обновление из каталога либо возврат локальной сборки и её дизайна."""
    if restoring:
        files = await run_io(lambda: release_files(pack_id, restoring=True))
        report = files.previous
        if not report or report["version"] != version:
            raise PackRevisionConflictError(_STALE)
    else:
        report = await download_and_check_pack(pack_id)
        if not report or not report["manifest"]:
            return report
        files = await run_io(release_files, pack_id)
    if not report["manifest"]:
        return report
    if not files.current:
        raise PackRevisionConflictError(_STALE)
    manifest = report["manifest"]
    refusal = _refuse_replacement(files.current, manifest, restoring=restoring)
    if refusal and not any(issue["code"] == refusal[0] for issue in report["issues"]):
        report["issues"].append({"code": refusal[0], "message": "Сборка несовместима с текущей установкой."})
    review = await _review(session, pack_id, restoring)
    impact, usage, _ = await run_io(review.inspect, files, manifest, report["sha256"])
    report.update(impact=impact, removedTypes=impact["removedTypes"], usage=usage)
    if usage["blocks"]:
        report["issues"].append({
            "code": "blocks_in_use",
            "message": "В итоговом дизайне останутся блоки, которых нет в этой версии набора.",
        })
    report["ok"] = not report["issues"]
    return report


async def _committed_marker(session: AsyncSession, pack_id: str) -> str:
    """Читает метку, когда предыдущая транзакция уже завершилась."""
    await session.execute(text("LOCK TABLE web_pack_releases IN SHARE MODE NOWAIT"))
    return (await db.release_markers(session)).get(pack_id, "")


async def _commit_release(session: AsyncSession, pack_id: str, binding: str) -> None:
    """Сверяет результат COMMIT при потере ответа от PostgreSQL."""
    try:
        await session.commit()
    except Exception as error:
        try:
            await session.rollback()
            async with AsyncSession(bind=session.bind) as probe:
                committed = await _committed_marker(probe, pack_id) == binding
        except Exception as exc:
            raise ReleaseCommitUnknownError(
                "Не удалось подтвердить фиксацию версии. При запуске ядро сверит журнал с базой данных."
            ) from exc
        if not committed:
            raise PackRevisionConflictError("Сохранить версию не удалось. Повторите проверку.") from error


async def apply_release(
    session: AsyncSession,
    pack_id: str,
    token: str,
    *,
    restoring: bool,
    fingerprint: str,
    audit: Callable[[dict], Awaitable[None]],
) -> PackInstallResult:
    """Повторяет проверку под блокировками и сохраняет обратную точку возврата."""
    await db.lock_release(session)
    review = await _review(session, pack_id, restoring)
    snapshot = review.current

    def validate(files: ReleaseFiles, manifest: dict, sha256: str) -> None:
        impact, usage, dependencies = review.inspect(files, manifest, sha256)
        if not impact["canSnapshot"] or usage["blocks"] or not hmac.compare_digest(fingerprint, impact["fingerprint"]):
            raise PackRevisionConflictError(_STALE)
        snapshot["dependencies"] = dependencies

    async def commit(files: ReleaseFiles, manifest: dict, sha256: str, binding: str) -> None:
        if review.target is not None:
            await db.restore_release(session, pack_id, snapshot, review.target)
        await db.save_release(session, pack_id, marker=binding, snapshot=snapshot)
        await bump_site_revision(session, defer_cache=True)
        await audit({"from": files.current.get("version"), "to": manifest.get("version"), "sha256": sha256})
        await _commit_release(session, pack_id, binding)

    return await activate_pack_release(pack_id, token, restoring=restoring, validate=validate, commit=commit)


async def mark_previous_releases(session: AsyncSession, packs: list[dict]) -> None:
    """Помечает только пары из снимка и соответствующей ему локальной копии."""
    candidates = [pack for pack in packs if pack["previousVersion"]]
    if candidates:
        markers = await db.release_markers(session)
        for pack in candidates:
            marker = markers.get(pack["id"])
            if marker and hmac.compare_digest(marker, await run_io(release_binding, pack["id"])):
                pack["previousRelease"] = True


async def recover_releases() -> None:
    """Завершает прерванные переключения по метке зафиксированной транзакции."""
    from database.db import async_session_maker

    async def read_binding(pack_id: str) -> str:
        async with async_session_maker() as session:
            return await _committed_marker(session, pack_id)

    await recover_pack_releases(read_binding)
