from typing import Any

from core.settings import payred_config
from core.settings.kassa2328_config import KASSA2328_INVOICE_CURRENCY
from hooks.hooks import run_hooks
from settings import config as settings_config


PROVIDERS_BASE: dict[str, dict[str, Any]] = {
    "YOOKASSA": {
        "currency": "RUB",
        "value": "pay_yookassa",
        "fast": "process_custom_amount_input",
        "order": 1,
    },
    "YOOKASSA_SBP": {
        "currency": "RUB",
        "value": "pay_yookassa_sbp",
        "fast": "process_custom_amount_input_sbp",
        "module": "yookassa",
        "order": 1,
    },
    "YOOKASSA_SMART": {
        "currency": "RUB",
        "value": "pay_yookassa_smart",
        "fast": "process_custom_amount_input_smart",
        "module": "yookassa",
        "order": 1,
    },
    "YOOMONEY": {
        "whole_rubles_only": True,
        "currency": "RUB",
        "value": "pay_yoomoney",
        "fast": "process_custom_amount_input_yoomoney",
        "order": 2,
    },
    "ROBOKASSA": {
        "currency": "RUB",
        "value": "pay_robokassa",
        "fast": "handle_custom_amount_input",
        "order": 3,
    },
    "KASSAI_CARDS": {
        "whole_rubles_only": True,
        "currency": "RUB",
        "value": "pay_kassai_cards",
        "fast": "handle_custom_amount_input_kassai_cards",
        "module": "kassai",
        "order": 4,
    },
    "KASSAI_SBP": {
        "whole_rubles_only": True,
        "currency": "RUB",
        "value": "pay_kassai_sbp",
        "fast": "handle_custom_amount_input_kassai_sbp",
        "module": "kassai",
        "order": 5,
    },
    "KASSAI_SBERPAY": {
        "whole_rubles_only": True,
        "currency": "RUB",
        "value": "pay_kassai_sberpay",
        "fast": "handle_custom_amount_input_kassai_sberpay",
        "module": "kassai",
        "order": 28,
    },
    "KASSAI_AUTOPAY": {
        "currency": "RUB",
        "value": "pay_kassai_autopay",
        "fast": "process_fast_renewal_flow",
        "module": "kassai_autopay",
        "order": 20,
    },
    "WATA_CARDS": {
        "whole_rubles_only": True,
        "currency": "RUB",
        "value": "pay_wata_cards",
        "fast": "handle_custom_amount_input_wata_cards",
        "module": "wata",
        "order": 6,
    },
    "WATA_RU": {
        "whole_rubles_only": True,
        "currency": "RUB",
        "value": "pay_wata_ru",
        "fast": "handle_custom_amount_input_wata_ru",
        "module": "wata",
        "order": 6,
    },
    "PARITYPAY_SBP": {
        "whole_rubles_only": True,
        "currency": "RUB",
        "value": "pay_paritypay_sbp",
        "fast": "handle_custom_amount_input_paritypay_sbp",
        "module": "paritypay",
        "order": 7,
    },
    "PARITYPAY_CRYPTO": {
        "whole_rubles_only": True,
        "currency": "RUB",
        "value": "pay_paritypay_crypto",
        "fast": "handle_custom_amount_input_paritypay_crypto",
        "module": "paritypay",
        "order": 7,
    },
    "PARITYPAY_FORM": {
        "whole_rubles_only": True,
        "currency": "RUB",
        "value": "pay_paritypay_form",
        "fast": "handle_custom_amount_input_paritypay_form",
        "module": "paritypay",
        "order": 7,
    },
    "PLATEGA_SBP": {
        "whole_rubles_only": True,
        "currency": "RUB",
        "value": "pay_platega_sbp",
        "fast": "handle_custom_amount_input_platega_sbp",
        "module": "platega",
        "order": 8,
    },
    "PLATEGA_CARDS": {
        "whole_rubles_only": True,
        "currency": "RUB",
        "value": "pay_platega_cards",
        "fast": "handle_custom_amount_input_platega_cards",
        "module": "platega",
        "order": 9,
    },
    "OVERPAY_CARDS": {
        "whole_rubles_only": True,
        "currency": "RUB",
        "value": "pay_overpay_cards",
        "fast": "handle_custom_amount_input_overpay_cards",
        "module": "overpay",
        "order": 10,
    },
    "OVERPAY_SBP": {
        "whole_rubles_only": True,
        "currency": "RUB",
        "value": "pay_overpay_sbp",
        "fast": "handle_custom_amount_input_overpay_sbp",
        "module": "overpay",
        "order": 11,
    },
    "OVERPAY_AUTOPAY": {
        "currency": "RUB",
        "value": "pay_overpay_autopay",
        "fast": "process_fast_renewal_flow",
        "module": "overpay_autopay",
        "order": 25,
    },
    "TRIBUTE": {
        "currency": "RUB+USD",
        "value": "pay_tribute",
        "fast": None,
        "order": 12,
    },
    "HELEKET": {
        "whole_rubles_only": True,
        "currency": "USD",
        "value": "pay_heleket_crypto",
        "fast": "handle_custom_amount_input_heleket",
        "order": 13,
    },
    "WATA_INT": {
        "whole_rubles_only": True,
        "currency": "USD",
        "value": "pay_wata_int",
        "fast": "handle_custom_amount_input_wata_int",
        "module": "wata",
        "order": 14,
    },
    "PLATEGA_INT": {
        "whole_rubles_only": True,
        "currency": "USD",
        "value": "pay_platega_int",
        "fast": "handle_custom_amount_input_platega_int",
        "module": "platega",
        "order": 15,
    },
    "PLATEGA_CRYPTO": {
        "whole_rubles_only": True,
        "currency": "USD",
        "value": "pay_platega_crypto",
        "fast": "handle_custom_amount_input_platega_crypto",
        "module": "platega",
        "order": 16,
    },
    "CRYPTOBOT": {
        "whole_rubles_only": True,
        "currency": "USD",
        "value": "pay_cryptobot",
        "fast": "process_custom_amount_input",
        "order": 17,
    },
    "FREEKASSA": {
        "currency": "USD",
        "value": "pay_freekassa",
        "fast": "handle_custom_amount_input",
        "order": 18,
    },
    "STARS": {
        "currency": "STARS",
        "value": "pay_stars",
        "fast": "process_custom_amount_input_stars",
        "order": 19,
    },
    "YOOKASSA_AUTOPAY": {
        "currency": "RUB",
        "value": "pay_yookassa_autopay",
        "fast": "process_fast_renewal_flow",
        "module": "yookassa_autopay",
        "order": 20,
    },
    "KASSA2328": {
        "currency": KASSA2328_INVOICE_CURRENCY,
        "menu_currency": "USD",
        "value": "pay_2328",
        "fast": "handle_custom_amount_input_kassa2328",
        "module": "kassa2328",
        "order": 21,
    },
    "PAYHOT_CARDS": {
        "currency": "RUB",
        "value": "pay_payhot_cards",
        "fast": "handle_custom_amount_input_payhot_cards",
        "module": "payhot",
        "order": 22,
    },
    "PAYHOT_AUTOPAY": {
        "currency": "RUB",
        "value": "pay_payhot_autopay",
        "fast": "process_fast_renewal_flow",
        "module": "payhot_autopay",
        "order": 26,
    },
    "PAYHOT_SBP": {
        "currency": "RUB",
        "value": "pay_payhot_sbp",
        "fast": "handle_custom_amount_input_payhot_sbp",
        "module": "payhot",
        "order": 23,
    },
    "PAYHOT_SBERPAY": {
        "currency": "RUB",
        "value": "pay_payhot_sberpay",
        "fast": "handle_custom_amount_input_payhot_sberpay",
        "module": "payhot",
        "order": 24,
    },
    "PAYRED": {
        "currency": "RUB",
        "menu_currency": "USD",
        "value": "pay_payred",
        "fast": "pay_checkout",
        "order": 27,
    },
}

WEB_LINK_PROVIDER_IDS = (
    "YOOKASSA",
    "YOOKASSA_SBP",
    "YOOKASSA_SMART",
    "YOOMONEY",
    "ROBOKASSA",
    "KASSAI_CARDS",
    "KASSAI_SBP",
    "KASSAI_SBERPAY",
    "KASSAI_AUTOPAY",
    "WATA_RU",
    "WATA_CARDS",
    "WATA_INT",
    "PARITYPAY_SBP",
    "PARITYPAY_CRYPTO",
    "PARITYPAY_FORM",
    "PLATEGA_SBP",
    "PLATEGA_CARDS",
    "PLATEGA_INT",
    "PLATEGA_CRYPTO",
    "OVERPAY_CARDS",
    "OVERPAY_SBP",
    "OVERPAY_AUTOPAY",
    "HELEKET",
    "FREEKASSA",
    "CRYPTOBOT",
    "YOOKASSA_AUTOPAY",
    "KASSA2328",
    "PAYHOT_CARDS",
    "PAYHOT_SBP",
    "PAYHOT_SBERPAY",
    "PAYHOT_AUTOPAY",
    "PAYRED",
)

TELEGRAM_ONLY_PROVIDER_IDS = (
    "TRIBUTE",
    "STARS",
)

_MODULE_WEB_LINK_PROVIDER_IDS: list[str] = []


def register_web_link_provider(provider_id: str) -> None:
    key = (provider_id or "").strip().upper()
    if not key or key in WEB_LINK_PROVIDER_IDS or key in _MODULE_WEB_LINK_PROVIDER_IDS:
        return
    _MODULE_WEB_LINK_PROVIDER_IDS.append(key)


def get_web_link_provider_ids() -> tuple[str, ...]:
    return tuple(WEB_LINK_PROVIDER_IDS) + tuple(_MODULE_WEB_LINK_PROVIDER_IDS)


def _get_effective_order(name: str, cfg: dict[str, Any]) -> int:
    """Определяет приоритет кассы по настройкам и данным модуля."""
    from core.settings.providers_order_config import PROVIDERS_ORDER

    if name in PROVIDERS_ORDER:
        return PROVIDERS_ORDER[name]
    return cfg.get("order", 999)


def _sort_providers(providers: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Сортирует кассы по возрастанию приоритета."""
    return dict(sorted(providers.items(), key=lambda item: _get_effective_order(item[0], item[1])))


def sort_provider_names(names: list[str], providers_map: dict[str, dict[str, Any]]) -> list[str]:
    """Сортирует платёжные кассы по настроенному порядку."""
    return sorted(names, key=lambda n: _get_effective_order(n, providers_map.get(n) or {}))


def get_provider_menu_currency(provider: dict[str, Any]) -> str:
    """Возвращает раздел меню для платёжной кассы."""
    return str(provider.get("menu_currency") or provider.get("currency") or "").upper()


def is_provider_enabled(name: str, flags: dict[str, bool]) -> bool:
    """Проверяет доступность кассы по флагу и обязательным реквизитам."""
    if name == "WATA_CARDS" and not getattr(settings_config, "WATA_CARDS_TOKEN", "").strip():
        return False
    return bool(flags.get(name)) and (name != "PAYRED" or payred_config.configured())


def get_providers(flags: dict[str, bool]) -> dict[str, dict[str, Any]]:
    providers: dict[str, dict[str, Any]] = {}
    for name, base in PROVIDERS_BASE.items():
        cfg = dict(base)
        cfg["enabled"] = is_provider_enabled(name, flags)
        providers[name] = cfg
    return providers


async def get_providers_with_hooks(flags: dict[str, bool]) -> dict[str, dict[str, Any]]:
    providers = get_providers(flags)
    results = await run_hooks("providers_config", providers=providers, flags=flags)
    for result in results:
        if not isinstance(result, dict):
            continue
        for name, patch in result.items():
            if patch is None:
                providers.pop(name, None)
            elif isinstance(patch, dict):
                base = dict(providers.get(name, {}))
                base.update(patch)
                providers[name] = base
    if "YOOKASSA_AUTOPAY" in providers:
        providers["YOOKASSA_AUTOPAY"]["enabled"] = bool(flags.get("YOOKASSA_AUTOPAY"))
    if "KASSAI_AUTOPAY" in providers:
        providers["KASSAI_AUTOPAY"]["enabled"] = bool(flags.get("KASSAI_AUTOPAY"))
    if "OVERPAY_AUTOPAY" in providers:
        providers["OVERPAY_AUTOPAY"]["enabled"] = bool(flags.get("OVERPAY_AUTOPAY"))
    return _sort_providers(providers)
