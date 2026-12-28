from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from typing import Any

from core.bootstrap import TARIFFS_CONFIG
from core.settings.tariffs_config import get_override_value, normalize_tariff_config
from logger import logger

from .tariffs.renewal_groups import is_same_renewal_family
from .tariffs.tariff_display import normalize_tariff_traffic_limit_gb


def get_pack_flags() -> tuple[bool, bool, str]:
    """Определяет доступные опции pack mode из конфига."""
    mode = TARIFFS_CONFIG.get("KEY_ADDONS_PACK_MODE") or ""
    if not mode:
        return False, False, ""
    if mode == "traffic":
        return False, True, mode
    if mode == "devices":
        return True, False, mode
    if mode == "all":
        return True, True, mode

    logger.warning(f"Некорректный KEY_ADDONS_PACK_MODE: {mode!r}")
    return False, False, mode


def addon_tariff_config(
    tariff: dict,
    *,
    pack_mode: bool,
    current_devices: int | None = None,
    current_traffic: int | None = None,
    pack_flags: tuple[bool, bool, str] | None = None,
) -> dict:
    """Собирает варианты, доступные в меню докупки и при оплате."""
    config = normalize_tariff_config(tariff)
    if not tariff.get("configurable"):
        config.update(device_options=[], traffic_options_gb=[])
        return config
    device_enabled, traffic_enabled, _ = (pack_flags or get_pack_flags()) if pack_mode else (True, True, "")
    traffic_base = normalize_tariff_traffic_limit_gb(tariff.get("traffic_limit"))
    for field, base, overrides, enabled, current in (
        ("device_options", tariff.get("device_limit"), tariff.get("device_overrides"), device_enabled, current_devices),
        ("traffic_options_gb", traffic_base, tariff.get("traffic_overrides"), traffic_enabled, current_traffic),
    ):
        if not enabled or (pack_mode and current == 0):
            config[field] = []
            continue
        if pack_mode and field == "traffic_options_gb" and tariff.get("traffic_addon_options_gb") is not None:
            config[field] = sorted({v for v in tariff["traffic_addon_options_gb"] if type(v) is int and v > 0})
            continue
        options = set(config.get(field) or ())
        if any(str(value).strip() == "0" for value in (tariff.get(field) or ())):
            options.add(0)
        if pack_mode:
            if base is not None:
                base_limit = int(base)
                if base_limit > 0 or (field == "device_options" and base_limit == 0):
                    options.add(base_limit)
            if get_override_value(overrides, 0) is not None:
                options.add(0)
        config[field] = sorted(options, key=lambda value: (value == 0, value))
    return config


def calc_pack_devices_price_rub(tariff: dict[str, Any], pack_devices: int | None) -> int:
    if pack_devices is None:
        return 0
    pack_devices = int(pack_devices)
    overrides = tariff.get("device_overrides") or {}
    if pack_devices == 0:
        override = get_override_value(overrides, 0)
        return int(ceil(float(override))) if override is not None else 0
    if pack_devices < 0:
        return 0
    override = get_override_value(overrides, pack_devices)
    if override is not None:
        return int(ceil(float(override)))
    step_price = int(tariff.get("device_step_rub") or 0)
    return int(ceil(pack_devices * step_price))


def calc_pack_traffic_price_rub(tariff: dict[str, Any], pack_traffic_gb: int | None) -> int:
    if pack_traffic_gb is None:
        return 0
    pack_traffic_gb = int(pack_traffic_gb)
    overrides = tariff.get("traffic_overrides") or {}
    if pack_traffic_gb == 0:
        override = get_override_value(overrides, 0)
        return int(ceil(float(override))) if override is not None else 0
    if pack_traffic_gb < 0:
        return 0
    override = get_override_value(overrides, pack_traffic_gb)
    if override is not None:
        return int(ceil(float(override)))
    step_price = int(tariff.get("traffic_step_rub") or 0)
    return int(ceil(pack_traffic_gb * step_price))


def calc_pack_full_price_rub(
    tariff: dict[str, Any],
    has_device_option: bool,
    has_traffic_option: bool,
    selected_devices: int | None,
    selected_traffic_gb: int | None,
) -> int:
    total = 0
    if has_device_option:
        total += calc_pack_devices_price_rub(tariff, selected_devices)
    if has_traffic_option:
        total += calc_pack_traffic_price_rub(tariff, selected_traffic_gb)
    return int(total)


@dataclass
class CarriedAddons:
    """Докупленные сверх базы тарифа опции, переносимые на следующий срок."""

    device_limit: int | None = None
    traffic_gb: int | None = None
    price_rub: int = 0

    @property
    def has_any(self) -> bool:
        return self.device_limit is not None or self.traffic_gb is not None


def is_addons_carry_enabled() -> bool:
    """Включён ли перенос докупленных опций при продлении."""
    if not bool(TARIFFS_CONFIG.get("KEY_ADDONS_CARRY_ON_RENEWAL", False)):
        return False
    has_device, has_traffic, _ = get_pack_flags()
    return has_device or has_traffic


def resolve_carried_addons(
    tariff: dict[str, Any],
    key_details: dict[str, Any],
    new_base_devices: int | None,
    new_base_traffic: int | None,
    *,
    current_tariff: dict[str, Any] | None = None,
) -> CarriedAddons:
    """Рассчитывает перенос докупленных опций и их стоимость при неизменной базе тарифа."""
    if not tariff or not key_details or not is_addons_carry_enabled():
        return CarriedAddons()

    current_tariff_id = key_details.get("tariff_id")
    if current_tariff_id is None and current_tariff is None:
        return CarriedAddons()
    same_tariff = current_tariff_id is not None and int(current_tariff_id) == int(tariff.get("id") or 0)
    if not same_tariff and not is_same_renewal_family(current_tariff, tariff):
        return CarriedAddons()

    has_device, has_traffic, _ = get_pack_flags()
    old_tariff = tariff if same_tariff else current_tariff
    base_devices = key_details.get("selected_device_limit")
    base_traffic = key_details.get("selected_traffic_limit")
    base_devices = int(base_devices) if base_devices is not None else int(old_tariff.get("device_limit") or 0)
    base_traffic = int(base_traffic) if base_traffic is not None else int(old_tariff.get("traffic_limit") or 0)
    new_base_devices = int(new_base_devices) if new_base_devices is not None else int(tariff.get("device_limit") or 0)
    new_base_traffic = int(new_base_traffic) if new_base_traffic is not None else int(tariff.get("traffic_limit") or 0)
    if new_base_devices != base_devices or new_base_traffic != base_traffic:
        return CarriedAddons()

    current_devices = key_details.get("current_device_limit")
    current_traffic = key_details.get("current_traffic_limit")
    current_devices = int(current_devices) if current_devices is not None else None
    current_traffic = int(current_traffic) if current_traffic is not None else None

    carried_devices = current_devices if has_device and current_devices != base_devices else None
    carried_traffic = current_traffic if has_traffic and current_traffic != base_traffic else None
    if carried_devices is None and carried_traffic is None:
        return CarriedAddons()

    return CarriedAddons(
        device_limit=carried_devices,
        traffic_gb=carried_traffic,
        price_rub=calc_carried_addons_price_rub(tariff, base_devices, base_traffic, current_devices, current_traffic),
    )


def calc_carried_addons_price_rub(
    tariff: dict[str, Any],
    base_devices: int | None,
    base_traffic: int | None,
    current_devices: int | None,
    current_traffic: int | None,
    *,
    include_disabled: bool = False,
) -> int:
    """Цена докупленных сверх базы тарифа опций на новый срок."""
    if include_disabled:
        has_device, has_traffic = True, True
    else:
        has_device, has_traffic, _ = get_pack_flags()
    effective_devices = current_devices if has_device and current_devices is not None else base_devices
    effective_traffic = current_traffic if has_traffic and current_traffic is not None else base_traffic
    price = calc_pack_full_price_rub(
        tariff, has_device, has_traffic, effective_devices, effective_traffic
    ) - calc_pack_full_price_rub(tariff, has_device, has_traffic, base_devices, base_traffic)
    return max(0, int(price))


@dataclass
class AddonsPreviewResult:
    """Результат предпросмотра аддонов."""

    total_price_rub: int
    extra_price_rub: int
    balance: float
    required_amount: int
    payment_required: bool
    current_device_limit: int | None
    current_traffic_gb: int | None
    selected_device_limit: int | None
    selected_traffic_gb: int | None
    has_device_option: bool
    has_traffic_option: bool


@dataclass
class AddonsApplyResult:
    """Результат применения аддонов."""

    ok: bool
    client_id: str
    tariff_id: int
    total_price_rub: int
    extra_price_rub: int
    charged_rub: int
    balance_rub: float
