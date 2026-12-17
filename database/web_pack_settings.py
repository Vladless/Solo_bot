import uuid

from collections.abc import Iterator
from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from database.models import WebPackOption, WebPackPreference, WebPageVariant, WebPageVariantBlock, WebTheme


@dataclass
class PackOverrides:
    """Сохранённые переопределения одной области до миграции."""

    version: int
    values: dict
    revision: str = ""
    variant: WebPageVariant | None = None
    block_type: str | None = None


async def _legacy_values(session: AsyncSession, pack_id: str) -> dict:
    """Читает прежнюю тему, не создавая страниц при публичном запросе."""
    tokens = await session.scalar(
        select(WebPageVariant.theme_tokens)
        .where(WebPageVariant.page_slug == "landing")
        .order_by(WebPageVariant.is_active.desc(), WebPageVariant.created_at, WebPageVariant.variant_key)
        .limit(1)
    )
    if tokens is None:
        tokens = await session.scalar(select(WebTheme.tokens).where(WebTheme.page_slug == "landing"))
    bucket = tokens.get("packSettings") if isinstance(tokens, dict) else None
    own = bucket.get(pack_id) if isinstance(bucket, dict) else None
    return own if isinstance(own, dict) else {}


async def read_pack_overrides(
    session: AsyncSession, pack_id: str, version: int, identity_id: str | None, *, for_update: bool
) -> PackOverrides:
    """Читает нужную версию, не применяя новые настройки к старой сборке."""
    model = WebPackPreference if identity_id is not None else WebPackOption
    query = (
        select(model.schema_version, model.revision, model.overrides)
        .where(model.pack_id == pack_id, model.schema_version <= version)
        .order_by(model.schema_version.desc())
        .limit(1)
    )
    if identity_id is not None:
        query = query.where(WebPackPreference.identity_id == identity_id)
    if for_update:
        query = query.with_for_update()
    row = (await session.execute(query)).one_or_none()
    if row:
        return PackOverrides(row.schema_version, row.overrides, row.revision)
    return PackOverrides(1, {} if identity_id is not None else await _legacy_values(session, pack_id))


def block_types(blocks: list) -> Iterator[tuple[str, str]]:
    """Учитывает экземпляры во вложенных группах, включая скрытые."""
    stack = []
    for block in blocks:
        if block.id:
            yield block.id, block.type
        stack.append(block.data)
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            children = item.get("blocks")
            if isinstance(children, list):
                for child in children:
                    if (
                        isinstance(child, dict)
                        and isinstance(child.get("id"), str)
                        and child["id"]
                        and isinstance(child.get("type"), str)
                        and isinstance(child.get("data"), dict)
                    ):
                        yield child["id"], child["type"]
            stack.extend(item.values())


async def read_variant_overrides(
    session: AsyncSession,
    pack_id: str,
    version: int,
    slug: str,
    variant_key: str,
    block_id: str,
    types: set[str],
    *,
    for_update: bool,
) -> PackOverrides | None:
    """Находит конкретный вариант и проверяет принадлежность блока набору."""
    location = (WebPageVariant.page_slug == slug, WebPageVariant.variant_key == variant_key)
    variant = None
    block_type = None
    if for_update:
        variant = await session.scalar(
            select(WebPageVariant)
            .options(load_only(WebPageVariant.id, WebPageVariant.pack_overrides))
            .where(*location)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if variant is None:
            return None
        versions = (variant.pack_overrides or {}).get(pack_id, {}).get(block_id, {})
        if block_id:
            rows = await session.scalars(
                select(WebPageVariantBlock).where(WebPageVariantBlock.variant_id == variant.id)
            )
            found = [kind for key, kind in block_types(rows.all()) if key == block_id]
            if len(found) != 1 or found[0] not in types:
                return None
            block_type = found[0]
    else:
        versions = await session.scalar(select(WebPageVariant.pack_overrides[pack_id][block_id]).where(*location)) or {}
    source = max((int(v) for v in versions if int(v) <= version), default=1)
    row = versions.get(str(source), {})
    if row and block_id and row.get("type") not in types:
        row = {}
        source = 1
    return PackOverrides(source, row.get("values", {}), row.get("revision", ""), variant, block_type)


async def write_pack_overrides(
    session: AsyncSession,
    pack_id: str,
    identity_id: str | None,
    block_id: str,
    old: PackOverrides,
    version: int,
    values: dict,
) -> PackOverrides | None:
    """Материализует миграцию и предотвращает две конкурентные первые записи."""
    revision = str(uuid.uuid4())
    if old.variant is not None:
        packs = dict(old.variant.pack_overrides or {})
        scopes = dict(packs.get(pack_id, {}))
        versions = dict(scopes.get(block_id, {}))
        versions[str(version)] = {"revision": revision, "values": values}
        if block_id:
            versions[str(version)]["type"] = old.block_type
        scopes[block_id] = versions
        packs[pack_id] = scopes
        old.variant.pack_overrides = packs
        await session.flush()
    else:
        model = WebPackPreference if identity_id is not None else WebPackOption
        keys = {"pack_id": pack_id, "schema_version": version}
        if identity_id is not None:
            keys["identity_id"] = identity_id
        if old.revision and old.version == version:
            write = update(model).filter_by(**keys, revision=old.revision)
        else:
            write = insert(model).values(**keys).on_conflict_do_nothing()
        result = await session.execute(write.values(revision=revision, overrides=values).returning(model.revision))
        if result.scalar_one_or_none() is None:
            return None
    return PackOverrides(version, values, revision, old.variant)


def copied_variant_overrides(options: dict | None, new_ids: dict[str, str]) -> dict | None:
    """Переносит переопределения при клонировании с заменой идентификаторов верхнего уровня."""
    if not options:
        return None
    return {
        pack: {new_ids.get(key, key): versions for key, versions in scopes.items()} for pack, scopes in options.items()
    }


async def assign_block_ids(session: AsyncSession, previous: list, incoming: list) -> None:
    """Сохраняет ID своих блоков и принимает новые UUID без конфликтов между вариантами."""
    known = {block.id: block.type for block in previous}
    candidates = set()
    for block in incoming:
        if block.id and block.id not in known:
            try:
                if str(uuid.UUID(block.id)) == block.id:
                    candidates.add(block.id)
            except ValueError:
                continue
    if candidates:
        taken = await session.scalars(select(WebPageVariantBlock.id).where(WebPageVariantBlock.id.in_(candidates)))
        candidates.difference_update(taken)
    for block in incoming:
        if known.get(block.id) == block.type:
            del known[block.id]
        elif block.id in candidates:
            candidates.remove(block.id)
        else:
            block.id = str(uuid.uuid4())


def retained_variant_overrides(options: dict, previous: list, incoming: list) -> dict:
    """Убирает настройки удалённых блоков и экземпляров, сменивших тип."""
    old = dict(block_types(previous))
    retained = {key for key, kind in block_types(incoming) if old.get(key) == kind}
    return {
        pack: {key: values for key, values in scopes.items() if not key or key in retained}
        for pack, scopes in options.items()
    }
