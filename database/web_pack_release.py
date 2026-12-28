import json
import uuid

from copy import deepcopy
from datetime import UTC, datetime

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from database.models import (
    WebBlock,
    WebFlow,
    WebFlowBookmark,
    WebPackOption,
    WebPackRelease,
    WebPage,
    WebPageVariant,
    WebPageVariantBlock,
    WebTheme,
)


async def lock_release(session: AsyncSession) -> None:
    """Замораживает правки и новые ссылки на Flow до завершения переключения."""
    try:
        await session.execute(
            text(
                "LOCK TABLE web_pack_releases, web_pack_options, web_pages, web_themes, web_blocks, "
                "web_page_variants, web_page_variant_blocks, web_flows IN EXCLUSIVE MODE NOWAIT"
            )
        )
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) == "55P03":
            raise ValueError("Сейчас изменяется дизайн или настройка набора. Повторите проверку.") from error
        raise


async def release_markers(session: AsyncSession) -> dict[str, str]:
    """Читает привязки к архивам без содержимого снимков."""
    rows = await session.execute(select(WebPackRelease.pack_id, WebPackRelease.marker))
    return dict(rows.all())


async def get_release(session: AsyncSession, pack_id: str) -> WebPackRelease | None:
    return await session.get(WebPackRelease, pack_id, populate_existing=True)


async def save_release(session: AsyncSession, pack_id: str, *, marker: str, snapshot: dict) -> WebPackRelease:
    """Заменяет предыдущий снимок в транзакции активации."""
    values = {"marker": marker, "taken_at": datetime.now(UTC), "snapshot": snapshot}
    write = insert(WebPackRelease).values(pack_id=pack_id, **values)
    write = write.on_conflict_do_update(
        index_elements=[WebPackRelease.pack_id], set_={key: write.excluded[key] for key in values}
    )
    return await session.scalar(write.returning(WebPackRelease).execution_options(populate_existing=True))


def _records(query):
    rows = query.subquery()
    return select(func.jsonb_agg(rows.table_valued(), type_=JSONB)).scalar_subquery()


def _overrides(values: dict | None, *, renew: bool) -> dict | None:
    """Исключает ревизии из сравнения и выдаёт новые при возврате настроек."""
    result = deepcopy(values) if renew else values
    for scopes in (result or {}).values():
        for versions in scopes.values():
            for record in versions.values():
                if renew:
                    record["revision"] = str(uuid.uuid4())
                else:
                    record.pop("revision", None)
    return result


async def capture_release(session: AsyncSession, pack_id: str | None) -> dict:
    """Читает дизайн и все схемы настроек набора из одного снимка PostgreSQL."""
    variant = WebPageVariant
    flow = WebFlow
    option = WebPackOption
    if pack_id is None:
        options_query = select(option.pack_id, option.schema_version, option.overrides).order_by(
            option.pack_id, option.schema_version
        )
    else:
        options_query = (
            select(option.schema_version, option.overrides)
            .where(option.pack_id == pack_id)
            .order_by(option.schema_version)
        )
    query = select(
        _records(select(WebPage).order_by(WebPage.slug)),
        _records(select(WebTheme)),
        _records(select(WebBlock).order_by(WebBlock.order, WebBlock.id)),
        _records(
            select(
                variant.page_slug,
                variant.id,
                variant.variant_key,
                variant.name,
                variant.is_active,
                variant.created_at,
                variant.theme_tokens,
                variant.pack_overrides,
            ).order_by(variant.variant_key, variant.id)
        ),
        _records(select(WebPageVariantBlock).order_by(WebPageVariantBlock.order, WebPageVariantBlock.id)),
        _records(select(flow.id, flow.name, flow.nodes, flow.edges, flow.entry_node_id).order_by(flow.id)),
        _records(options_query),
    )
    page_rows, themes, blocks, variants, children, flows, options = (await session.execute(query)).one()
    pages = {
        row["slug"]: {"title": row["title"], "theme": None, "blocks": [], "variants": []} for row in page_rows or []
    }
    for theme in themes or []:
        pages[theme["page_slug"]]["theme"] = theme["tokens"]
    for block in blocks or []:
        pages[block.pop("page_slug")]["blocks"].append(block)
    by_id = {}
    for row in variants or []:
        row["pack_overrides"] = _overrides(row["pack_overrides"], renew=False)
        row["blocks"] = []
        pages[row.pop("page_slug")]["variants"].append(row)
        by_id[row["id"]] = row
    for block in children or []:
        by_id[block.pop("variant_id")]["blocks"].append(block)
    return {"format": 1, "pack_id": pack_id, "pages": pages, "flows": flows or [], "options": options or []}


def _removed_flows(current: dict, target: dict) -> set[str]:
    return {f["id"] for f in current["flows"]} - {f["id"] for f in target["flows"]}


async def check_release_restore(session: AsyncSession, pack_id: str | None, current: dict, target: dict) -> None:
    """Защищает сохранённые шаги пользователей от каскадного удаления."""
    if not (
        isinstance(target, dict)
        and target.get("format") == 1
        and "pack_id" in target
        and target["pack_id"] == pack_id
        and isinstance(target.get("pages"), dict)
        and isinstance(target.get("flows"), list)
        and isinstance(target.get("options"), list)
    ):
        raise ValueError("Снимок набора повреждён или создан другой версией ядра.")
    removed = _removed_flows(current, target)
    if removed and await session.scalar(
        select(select(WebFlowBookmark).where(WebFlowBookmark.flow_id.in_(removed)).exists())
    ):
        raise ValueError("Откат удалил бы сценарий Flow с сохранёнными шагами пользователей.")


def _same(left, right) -> bool:
    """Сравнивает JSON с учётом различия между числом и логическим значением."""
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


async def _restore_pages(session: AsyncSession, current: dict, target: dict) -> None:
    """Возвращает изменённые варианты с исходными ID, включая перенесённые блоки."""
    changed = {slug for slug in current.keys() | target.keys() if not _same(current.get(slug), target.get(slug))}
    if not changed:
        return
    old = {v["id"]: (slug, v) for slug in changed for v in current.get(slug, {}).get("variants", [])}
    saved = {v["id"]: (slug, v) for slug in changed for v in target.get(slug, {}).get("variants", [])}
    variants = {key for key in old.keys() | saved.keys() if not _same(old.get(key), saved.get(key))}
    if variants:
        await session.execute(delete(WebPageVariant).where(WebPageVariant.id.in_(variants)))
    if removed := current.keys() - target.keys():
        await session.execute(delete(WebPage).where(WebPage.slug.in_(removed)))
    legacy = {s for s in changed if not _same(current.get(s, {}).get("blocks"), target.get(s, {}).get("blocks"))}
    if legacy:
        await session.execute(delete(WebBlock).where(WebBlock.page_slug.in_(legacy)))
    for slug in changed & target.keys():
        page = target[slug]
        if slug not in current:
            await session.execute(insert(WebPage).values(slug=slug, title=page["title"]))
        elif current[slug]["title"] != page["title"]:
            await session.execute(update(WebPage).where(WebPage.slug == slug).values(title=page["title"]))
        if not _same(current.get(slug, {}).get("theme"), page["theme"]):
            await session.execute(delete(WebTheme).where(WebTheme.page_slug == slug))
            if page["theme"] is not None:
                await session.execute(insert(WebTheme).values(page_slug=slug, tokens=page["theme"]))
        if slug in legacy and page["blocks"]:
            await session.execute(WebBlock.__table__.insert(), [dict(b, page_slug=slug) for b in page["blocks"]])
    rows = []
    children = []
    for key in variants & saved.keys():
        slug, variant = saved[key]
        row = dict(variant, page_slug=slug)
        row["created_at"] = datetime.fromisoformat(row["created_at"]) if row["created_at"] else None
        row["pack_overrides"] = _overrides(row["pack_overrides"], renew=True)
        children.extend(dict(b, variant_id=key) for b in row.pop("blocks"))
        rows.append(row)
    if rows:
        await session.execute(WebPageVariant.__table__.insert(), rows)
    if children:
        await session.execute(WebPageVariantBlock.__table__.insert(), children)


async def restore_release(session: AsyncSession, pack_id: str | None, current: dict, target: dict) -> None:
    """Восстанавливает проверенный снимок под блокировкой без фиксации транзакции."""
    await check_release_restore(session, pack_id, current, target)
    await _restore_pages(session, current["pages"], target["pages"])
    flows = {f["id"]: f for f in current["flows"]}
    if removed := _removed_flows(current, target):
        await session.execute(delete(WebFlow).where(WebFlow.id.in_(removed)))
    for flow in target["flows"]:
        fid = flow["id"]
        if fid not in flows:
            await session.execute(insert(WebFlow).values(**flow))
        elif not _same(flows[fid], flow):
            await session.execute(update(WebFlow).where(WebFlow.id == fid).values(**flow, version=WebFlow.version + 1))
    if not _same(current["options"], target["options"]):
        if pack_id is None:
            await session.execute(delete(WebPackOption))
        else:
            await session.execute(delete(WebPackOption).where(WebPackOption.pack_id == pack_id))
        if target["options"]:
            await session.execute(
                WebPackOption.__table__.insert(),
                [
                    dict(row, pack_id=pack_id if pack_id is not None else row["pack_id"], revision=str(uuid.uuid4()))
                    for row in target["options"]
                ],
            )
