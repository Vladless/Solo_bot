from __future__ import annotations

import re

from collections.abc import Iterator
from copy import copy
from dataclasses import dataclass, field

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.executor import run_io
from database.models import WebPageVariant, WebPageVariantBlock
from services.web.navigation import is_navigation_intent, is_screen_identifier


KNOWN_PAGE_SLUGS: tuple[str, ...] = (
    "landing",
    "tariffs",
    "faq",
    "login",
    "register",
    "forgot-password",
    "login-telegram-callback",
    "dashboard",
    "dashboard-keys",
    "dashboard-profile",
    "dashboard-instructions",
    "dashboard-referrals",
    "dashboard-partners",
    "dashboard-gifts",
    "dashboard-notifications",
    "checkout",
    "gift-entry",
    "referral-entry",
    "partner-entry",
    "payment-success",
    "payment-failure",
    "custom-elements",
    "info",
)

CORE_SUPPORT_BLOCK_TYPES = ("defaultSupport",)
DAILY_BONUS_BLOCK_TYPES = ("defaultDailyBonus",)
_ROLE_INTENTS = {"support": "support", "billing": "billing", "dailyBonus": "bonus.daily", "bonus.daily": "bonus.daily"}
_BINDING_PRIORITY = 2**31
_BINDING_KEYS = ("cabinetTabGroup", "cabinetTabId", "screenGroup", "screenId")


async def active_pack_frame_sources(session: AsyncSession) -> list[str]:
    """Находит разрешения набора из опубликованной глобальной темы сайта."""
    from services.web.packs import pack_frame_sources

    pack_id = await session.scalar(
        select(WebPageVariant.theme_tokens["chromePack"].as_string())
        .where(WebPageVariant.page_slug == "landing", WebPageVariant.is_active.is_(True))
        .order_by(WebPageVariant.created_at, WebPageVariant.variant_key)
        .limit(1)
    )
    return pack_frame_sources(pack_id.strip()) if isinstance(pack_id, str) else []


async def active_widget_sources(session: AsyncSession, frame_sources: list[str]) -> list[str]:
    """Собирает ссылки на виджеты из видимых блоков опубликованных вариантов."""
    from services.web.packs import published_widget_sources

    block, variant = WebPageVariantBlock, WebPageVariant
    data = block.data
    query = (
        select(
            data["widgetRef"].as_string(),
            data["hidden"],
            data["uiVisibility"].as_string(),
            data["desktopHidden"],
            data["mobileHidden"],
            data["mobileStaged"],
        )
        .join(variant, variant.id == block.variant_id)
        .where(variant.is_active.is_(True), block.type == "externalWidget")
        .order_by(variant.page_slug, variant.variant_key, block.order, block.id)
    )
    references = [
        ref
        for ref, hidden, visibility, desktop_hidden, mobile_hidden, staged in await session.execute(query)
        if isinstance(ref, str)
        and ref
        and not hidden
        and visibility != "hide"
        and not (desktop_hidden and (mobile_hidden or staged))
    ]
    return await run_io(published_widget_sources, references, frame_sources) if references else []


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


@dataclass(frozen=True, slots=True)
class _ScreenDestination:
    owner: str
    screen: str
    slug: str
    intent: str
    priority: int
    presentation: str | None
    types: frozenset[str]


def _available_screen(destination: dict, operations: frozenset[str], manifest: dict) -> bool:
    """Проверяет зависимости экрана и владельца по каталогу текущего API."""
    when = destination.get("when", [])
    if isinstance(when, str):
        when = [when]
    required = manifest.get("requires", {})
    if not isinstance(required, dict) or not isinstance(when, list):
        return False
    api = required.get("api", {})
    return (
        isinstance(api, dict)
        and all(type(version) is int and f"{name}@{version}" in operations for name, version in api.items())
        and all(isinstance(ref, str) and ref in operations for ref in when)
    )


def _navigation_catalog(
    operations: frozenset[str] | None = None,
) -> tuple[dict[str, dict[str, int]], list[_ScreenDestination]]:
    """Собирает назначения блоков и самостоятельных экранов набора."""
    from services.web.packs import list_installed_packs

    catalog = {name: {"support": 0} for name in CORE_SUPPORT_BLOCK_TYPES}
    catalog.update({name: {"bonus.daily": 0} for name in DAILY_BONUS_BLOCK_TYPES})
    screens = []
    try:
        packs = list_installed_packs(include_revision=True)
    except Exception:
        return catalog, screens
    for manifest in packs:
        elements = manifest.get("elements")
        if not isinstance(elements, list):
            continue
        owned = set()
        for element in elements:
            name = _text(element.get("type")) if isinstance(element, dict) else ""
            if not name:
                continue
            owned.add(name)
            if name.endswith("DailyBonus"):
                catalog.setdefault(name, {})["bonus.daily"] = 0
            roles = element.get("roles")
            if isinstance(roles, list):
                for role in roles:
                    intent = _ROLE_INTENTS.get(_text(role))
                    if intent:
                        catalog.setdefault(name, {})[intent] = 0
        contributions = manifest.get("contributions")
        destinations = contributions.get("destinations") if isinstance(contributions, dict) else None
        if not isinstance(destinations, list):
            continue
        owner = _text(manifest.get("id"))
        types = frozenset(owned)
        for destination in destinations:
            if not isinstance(destination, dict):
                continue
            name = _text(destination.get("type"))
            intent = _text(destination.get("intent"))
            priority = destination.get("priority", 0)
            if not is_navigation_intent(intent):
                continue
            if type(priority) is not int or not -_BINDING_PRIORITY <= priority < _BINDING_PRIORITY:
                continue
            if name in owned:
                catalog.setdefault(name, {})[intent] = priority
            elif not name and operations is not None:
                screen = destination.get("screen")
                slug = destination.get("slug", "dashboard")
                presentation = destination.get("presentation")
                if (
                    is_screen_identifier(owner)
                    and is_screen_identifier(screen)
                    and isinstance(slug, str)
                    and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", slug)
                    and slug
                    not in {
                        "api",
                        "admin",
                        "logout",
                        "login-telegram-callback",
                        "connect",
                        "support",
                        "dashboard-contests",
                    }
                    and presentation in (None, "page", "modal", "drawer")
                    and _available_screen(destination, operations, manifest)
                ):
                    screens.append(_ScreenDestination(owner, screen, slug, intent, priority, presentation, types))
    return catalog, screens


def support_block_types() -> list[str]:
    """Типы поддержки для клиентов, запрашивающих размещение по типам."""
    catalog, _ = _navigation_catalog()
    return [name for name, intents in catalog.items() if "support" in intents]


@dataclass(slots=True, eq=False, repr=False, match_args=False)
class BlockLocation:
    """Где стоит блок: страница сайта и вкладка кабинета."""

    type: str
    slug: str
    tab_group: str | None
    tab_id: str | None
    data: dict | None = None
    block_id: str = field(default="", kw_only=True)
    variant_key: str = field(default="", kw_only=True)
    priority: int = field(default=0, init=False)
    pack_screen: str | None = field(default=None, kw_only=True)
    presentation: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        """Выделяет отдельный словарь для каждого блока без данных."""
        self.data = self.data or {}

    @property
    def screen_group(self) -> str | None:
        """Группа внутреннего экрана блока."""
        value = self.data.get("screenGroup")
        return (value.strip() or None) if isinstance(value, str) else None

    @property
    def screen_id(self) -> str | None:
        """Имя внутреннего экрана блока."""
        value = self.data.get("screenId")
        return (value.strip() or None) if isinstance(value, str) else None


def _walk_block(block: dict, slug: str, variant_key: str, fallback_id: str) -> Iterator[BlockLocation]:
    """Наследует адрес и видимость группы, не заходя в закрытые окна."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", slug):
        return
    stack = [(block, fallback_id, {}, True, True)]
    while stack:
        current, path, parent, desktop, mobile = stack.pop()
        if not isinstance(current, dict) or not (name := _text(current.get("type"))):
            continue
        data = current.get("data")
        if not isinstance(data, dict) or data.get("hidden") is True or data.get("uiVisibility") == "hide":
            continue
        desktop = desktop and data.get("desktopHidden") is not True
        mobile = mobile and data.get("mobileHidden") is not True and data.get("mobileStaged") is not True
        if not (desktop or mobile):
            continue
        overrides = data.get("mobileOverrides")
        overrides = overrides if isinstance(overrides, dict) else {}
        own = {key: _text(data.get(key)) or _text(overrides.get(key)) for key in _BINDING_KEYS}
        if any(own[key] and own[key] != value for key, value in parent.items()):
            continue
        inherited = {**parent, **{key: value for key, value in own.items() if value}}
        if inherited.get("screenId") and ":" in inherited.get("screenGroup", ""):
            continue
        tab_id = inherited.get("cabinetTabId")
        tab_group = inherited.get("cabinetTabGroup")
        if not tab_id and slug.startswith("dashboard-"):
            tab_id = slug.removeprefix("dashboard-")
            tab_group = tab_group or "cabinet"
        elif not tab_id and slug == "dashboard" and inherited.get("screenGroup"):
            candidate = re.sub(r"-(flow|screen|section)$", "", inherited["screenGroup"])
            if f"dashboard-{candidate}" in KNOWN_PAGE_SLUGS:
                tab_id = candidate
                tab_group = tab_group or "cabinet"
        block_id = _text(current.get("id")) or path
        yield BlockLocation(
            name, slug, tab_group, tab_id, {**data, **inherited}, block_id=block_id, variant_key=variant_key
        )
        children = data.get("blocks")
        if name == "group" and isinstance(children, list):
            for index in reversed(range(len(children))):
                stack.append((children[index], f"{block_id}/{index}", inherited, desktop, mobile))


@dataclass(slots=True)
class _Published:
    blocks: list[BlockLocation] = field(default_factory=list)
    pages: dict[str, tuple[str, str]] = field(default_factory=dict)
    landing_pack: str = ""


async def _published_locations(
    session: AsyncSession,
    types: list[str],
    ab_bucket: str | None,
    *,
    bindings: bool = False,
    skip_slug: str | None = None,
    screens: list[_ScreenDestination] | None = None,
) -> _Published:
    """Выбирает вариант каждой страницы до поиска блоков, как при открытии страницы."""
    bucket = _text(ab_bucket).lower()
    index = ord(bucket) - ord("a") if len(bucket) == 1 and bucket.isalpha() else 0
    variant = WebPageVariant
    block = WebPageVariantBlock
    order = (variant.created_at, variant.variant_key)
    variants = select(
        variant.id,
        variant.page_slug,
        variant.variant_key,
        func.row_number().over(partition_by=variant.page_slug, order_by=order).label("position"),
        func.count().over(partition_by=variant.page_slug).label("total"),
    ).where(variant.is_active.is_(True))
    if screens:
        chrome = variant.theme_tokens["chromePack"].as_string()
        variants = variants.add_columns(
            chrome.label("chrome_pack"),
            func.first_value(chrome).over(partition_by=variant.page_slug, order_by=order).label("primary_pack"),
        )
        types = list(set(types).union(*(screen.types for screen in screens)))
    active = variants.subquery()
    targets = block.type.in_([*types, "group"])
    if bindings:
        targets = or_(targets, block.data["navigationIntent"].as_string().is_not(None))
    query = (
        select(active.c.page_slug, active.c.variant_key, block.id, block.type, block.data)
        .join(block, and_(block.variant_id == active.c.id, targets), isouter=bool(screens))
        .where(active.c.position == index % active.c.total + 1)
        .order_by(active.c.page_slug, block.order, block.id)
    )
    if screens:
        query = query.add_columns(active.c.chrome_pack, active.c.primary_pack)
    if skip_slug and not (screens and skip_slug == "landing"):
        query = query.where(active.c.page_slug != skip_slug)
    published = _Published()
    for slug, key, block_id, name, data, *packs in await session.execute(query):
        if packs:
            published.pages[slug] = (key, _text(packs[0]))
            if slug == "landing":
                published.landing_pack = _text(packs[1])
        if name and slug != skip_slug:
            row = {"id": block_id, "type": name, "data": data}
            published.blocks.extend(_walk_block(row, slug, key, block_id))
    return published


async def find_block_locations(
    session: AsyncSession, types: list[str], *, ab_bucket: str | None = None
) -> list[BlockLocation]:
    """Первое видимое место каждого типа в порядке запроса."""
    wanted = list(dict.fromkeys(item.strip() for item in types if _text(item)))
    if not wanted:
        return []
    found = {}
    published = await _published_locations(session, wanted, ab_bucket)
    for block in published.blocks:
        found.setdefault(block.type, block)
    return [found[key] for key in wanted if key in found]


def _rank_destinations(
    published: _Published,
    catalog: dict[str, dict[str, int]],
    screens: list[_ScreenDestination],
) -> dict[str, list[BlockLocation]]:
    """Ставит явное назначение выше манифеста и убирает дубли старых маршрутов кабинета."""
    result: dict[str, list[BlockLocation]] = {}
    visible: dict[str, set[str]] = {}
    for block in published.blocks:
        if screens:
            visible.setdefault(block.slug, set()).add(block.type)
        intents = dict(catalog.get(block.type, {}))
        explicit = _text(block.data.get("navigationIntent"))
        if is_navigation_intent(explicit):
            intents[explicit] = _BINDING_PRIORITY
        for intent, priority in intents.items():
            candidate = copy(block)
            candidate.priority = priority
            result.setdefault(intent, []).append(candidate)
    for screen in screens:
        if screen.slug not in published.pages and screen.slug not in KNOWN_PAGE_SLUGS:
            continue
        variant, chrome = published.pages.get(screen.slug, ("", ""))
        local = screen.intent.startswith(f"{screen.owner}.") and screen.intent not in _ROLE_INTENTS.values()
        active = screen.owner == (chrome or published.landing_pack)
        if not local and not active and screen.types.isdisjoint(visible.get(screen.slug, ())):
            continue
        address = f"{screen.owner}:{screen.screen}"
        candidate = BlockLocation(
            "packScreen",
            screen.slug,
            None,
            None,
            block_id=address,
            variant_key=variant,
            pack_screen=address,
            presentation=screen.presentation,
        )
        candidate.priority = screen.priority
        result.setdefault(screen.intent, []).append(candidate)
    for intent, candidates in result.items():
        direct = [block for block in candidates if not block.slug.startswith("dashboard-")]
        if direct and any(item.pack_screen for item in candidates):
            direct.extend(
                item
                for item in candidates
                if item.slug.startswith("dashboard-") and (item.pack_screen or item.priority == _BINDING_PRIORITY)
            )
        result[intent] = sorted(direct or candidates, key=lambda block: (-block.priority, block.slug))
    return result


async def find_navigation_locations(
    session: AsyncSession, intent: str, *, ab_bucket: str | None = None, screen_operations: frozenset[str] | None = None
) -> list[BlockLocation]:
    """Ищет опубликованные адреса назначения в порядке приоритета."""
    if not is_navigation_intent(intent):
        return []
    catalog, screens = await run_io(_navigation_catalog, screen_operations)
    screens = [item for item in screens if item.intent == intent]
    types = [name for name, intents in catalog.items() if intent in intents]
    published = await _published_locations(session, types, ab_bucket, bindings=True, screens=screens)
    return _rank_destinations(published, catalog, screens).get(intent, [])


async def preview_navigation_conflicts(
    session: AsyncSession,
    slug: str,
    blocks: list[dict],
    *,
    ab_bucket: str | None = None,
    theme_tokens: dict | None = None,
    screen_operations: frozenset[str] = frozenset(),
) -> list[dict]:
    """Проверяет конфликтующие назначения при замене одной страницы без записи в базу."""
    catalog, screens = await run_io(_navigation_catalog, screen_operations)
    published = await _published_locations(
        session, list(catalog), ab_bucket, bindings=True, skip_slug=slug, screens=screens
    )
    published.pages[slug] = ("", _text((theme_tokens or {}).get("chromePack")))
    update_landing = slug == "landing" and _text(ab_bucket).lower() in {"", "a"}
    if update_landing:
        published.landing_pack = published.pages[slug][1]
    for index, block in enumerate(sorted(blocks, key=lambda item: item.get("order", 0))):
        published.blocks.extend(_walk_block(block, slug, "", str(index)))
    conflicts = []
    for intent, candidates in _rank_destinations(published, catalog, screens).items():
        tied = [item for item in candidates if item.priority == candidates[0].priority]
        edited = next((item for item in tied if item.slug == slug), None)
        if not edited and update_landing:
            edited = next(
                (item for item in tied if item.pack_screen and not published.pages.get(item.slug, ("", ""))[1]), None
            )
        if len(tied) < 2 or edited is None:
            continue
        shown = tied[:10]
        if edited not in shown:
            shown[-1] = edited
        conflicts.append({
            "intent": intent,
            "locations": [
                {
                    "slug": item.slug,
                    "block_id": item.block_id,
                    "type": item.type,
                    "tab_id": item.tab_id,
                    "tab_group": item.tab_group,
                    "screen_group": item.screen_group,
                    "screen_id": item.screen_id,
                    **({"pack_screen": item.pack_screen} if item.pack_screen else {}),
                    **({"presentation": item.presentation} if item.presentation else {}),
                }
                for item in shown
            ],
        })
        if len(conflicts) >= 20:
            break
    return conflicts


def slug_to_path(slug: str) -> str:
    """Путь страницы по её slug — зеркало slugToPath в web-app/lib/web-page-registry.ts."""
    clean = (slug or "").strip()
    if not clean or clean == "landing":
        return "/"
    if clean == "dashboard":
        return "/dashboard"
    if clean == "login-telegram-callback":
        return "/login/telegram-callback"
    if clean.startswith("dashboard-"):
        tail = clean[len("dashboard-") :]
        return f"/dashboard/{tail}" if tail else "/dashboard"
    return f"/{clean}"


def block_location_href(location: BlockLocation, params: dict[str, str] | None = None) -> str:
    """Ссылка на страницу блока с вкладкой кабинета и своими параметрами."""
    from urllib.parse import urlencode

    path = slug_to_path(location.slug)
    query: dict[str, str] = {}
    if getattr(location, "pack_screen", None):
        from services.web.navigation import navigation_params

        query["packScreen"] = location.pack_screen
        if location.presentation:
            query["packPresentation"] = location.presentation
        query.update({f"packParam.{name}": value for name, value in navigation_params(params).items()})
        return f"{path}?{urlencode(query)}"
    if location.tab_id and (path != f"/dashboard/{location.tab_id}" or location.tab_group not in (None, "cabinet")):
        query["tab"] = location.tab_id
        if location.tab_group and location.tab_group != "cabinet":
            query["tabGroup"] = location.tab_group
        elif path.startswith("/dashboard/"):
            query["tabGroup"] = "cabinet"
    if location.screen_group and location.screen_id:
        query["screen"] = f"{location.screen_group}:{location.screen_id}"
    for name, value in (params or {}).items():
        if value:
            query[name] = value
    return f"{path}?{urlencode(query)}" if query else path
