from typing import Final

from core.settings.autopay_locations import AUTOPAY_MANAGEMENT_OPTIONS
from settings.buttons import KASSA2328, PAYRED, YOOKASSA_SBP


BUTTON_TITLES: Final[dict[str, str]] = {
    "CHANNEL_BUTTON_ENABLE": "Канал",
    "DONATIONS_BUTTON_ENABLE": "Донаты",
    "BALANCE_BUTTON_ENABLE": "Баланс",
    "REFERRAL_QR_BUTTON_ENABLE": "QR реф.меню",
    "DELETE_KEY_BUTTON_ENABLE": "Удалить подп-ку",
    "INSTRUCTIONS_BUTTON_ENABLE": "Инструкции",
    "GIFT_BUTTON_ENABLE": "Подарки",
    "REFERRAL_BUTTON_ENABLE": "Реф.система",
    "TOP_REFERRAL_BUTTON_ENABLE": "Топ-5 рефералов",
    "QRCODE_BUTTON_ENABLE": "QR подписки",
    "HWID_RESET_BUTTON_ENABLE": "Сброс HWID",
    "ANDROID_TV_BUTTON_ENABLE": "Android TV",
    "COUPON_BUTTON_ENABLE": "Активировать купон",
}

NOTIFICATION_TITLES: Final[dict[str, str]] = {
    "RENEW_ENABLED": "Авто-продление",
    "EXPIRY_24H_ENABLED": "За 24 часа",
    "EXPIRY_10H_ENABLED": "За 10 часов",
    "DELETE_KEY_ENABLED": "Удалять просроченные",
    "RENEW_EXPIRED_ENABLED": "Продлевать просроченные",
    "HOT_LEADS_ENABLED": "Горячие лиды",
    "COLD_LEADS_ENABLED": "Холодные лиды",
    "RETURNING_ENABLED": "Возврат давно ушедших",
    "EXPIRY_24H_SKIP_TRIAL_ENABLED": "24ч: исключать пробные тарифы",
    "TRAFFIC_WARNING_ENABLED": "Уведомления о трафике",
    "TRAFFIC_WARNING_LEVEL_1_ENABLED": "Трафик: первый порог",
    "TRAFFIC_WARNING_LEVEL_2_ENABLED": "Трафик: второй порог",
    "TRAFFIC_EXHAUSTED_ENABLED": "Трафик: лимит исчерпан",
    "ABANDONED_CHECKOUT_ENABLED": "Напоминания о незавершённой оплате",
    "TRIAL_RESTORED_ENABLED": "Возврат пробного периода",
}

ADMIN_NOTIFICATION_TITLES: Final[dict[str, str]] = {
    "ADMIN_NEW_USER_ENABLED": "Новый пользователь",
    "ADMIN_PAYMENT_ENABLED": "Успешная оплата",
    "ADMIN_BACKUP_S3_ENABLED": "Выгрузка бэкапов в S3",
    "ADMIN_GROUP_COPY_ENABLED": "Копия в личные сообщения",
}

ADMIN_ROUTE_TITLES: Final[dict[str, str]] = {
    "ADMIN_GROUP_ID": "ID группы для регистраций и оплат",
    "ADMIN_NEW_USER_TOPIC_ID": "ID темы регистраций",
    "ADMIN_PAYMENT_TOPIC_ID": "ID темы оплат",
}

NOTIFICATION_TIME_FIELDS: Final[dict[str, str]] = {
    "BASE_NOTIFICATION_MINUTE": "Проверка (сек)",
    "INACTIVE_USER_ENABLED": "Неактивные (ч)",
    "EXPIRY_24H_BEFORE_HOURS": "До 24ч (ч)",
    "EXPIRY_10H_BEFORE_HOURS": "До 10ч (ч)",
    "DELETE_KEY_DELAY_MINUTES": "Удаление (мин)",
    "EXTRA_DAYS_AFTER_EXPIRY": "Дни к пробнику",
    "INACTIVE_TRAFFIC_ENABLED": "Трафик неакт. (ч)",
    "HOT_LEADS_INTERVAL_HOURS": "Гор.лиды (ч)",
    "COLD_LEADS_INTERVAL_HOURS": "Хол.лиды (ч)",
    "RETURNING_MIN_DAYS": "Давно ушли от (дн)",
    "RETURNING_MAX_DAYS": "Давно ушли до (дн)",
    "DISCOUNT_ACTIVE_HOURS": "Скидка (ч)",
    "RENEW_BUTTON_BEFORE_DAYS": "Кнопка продл. за (дн)",
    "HWID_DELETE_PENALTY": "HWID штраф",
    "HWID_DAILY_RECOVERY": "HWID восст/сут",
    "HWID_MIN_TRUST_TO_DELETE": "HWID порог",
    "TRAFFIC_WARNING_LEVEL_1_PERCENT": "Первый порог остатка трафика (%)",
    "TRAFFIC_WARNING_LEVEL_2_PERCENT": "Второй порог остатка трафика (%)",
}

PAYMENT_PROVIDER_TITLES: Final[dict[str, str]] = {
    "YOOKASSA": "ЮКасса · карты",
    "YOOMONEY": "YooMoney",
    "ROBOKASSA": "Robokassa",
    "KASSAI_CARDS": "KassaAI карты",
    "KASSAI_SBP": "KassaAI СБП",
    "KASSAI_AUTOPAY": "KassaAI · автоплатёж СБП",
    "WATA_RU": "WATA карты РФ / СБП",
    "WATA_INT": "WATA международные",
    "PARITYPAY_SBP": "ParityPay СБП",
    "PLATEGA_SBP": "Platega СБП",
    "PLATEGA_CARDS": "Platega карты РФ",
    "PLATEGA_INT": "Platega международные",
    "PLATEGA_CRYPTO": "Platega крипто",
    "OVERPAY_CARDS": "Overpay карты",
    "OVERPAY_SBP": "Overpay СБП",
    "OVERPAY_AUTOPAY": "OverPay · автоплатёж по карте",
    "TRIBUTE": "Tribute",
    "HELEKET": "Heleket",
    "CRYPTOBOT": "CryptoBot",
    "FREEKASSA": "FreeKassa",
    "STARS": "Telegram Stars",
    "YOOKASSA_AUTOPAY": "YooKassa (Автоплатёж)",
    "YOOKASSA_SBP": YOOKASSA_SBP,
    "KASSA2328": KASSA2328,
    "PAYHOT_CARDS": "PayHOT карты",
    "PAYHOT_SBP": "PayHOT СБП",
    "PAYHOT_SBERPAY": "PayHOT SberPay",
    "PAYHOT_AUTOPAY": "PayHOT · автоплатёж карты / СБП",
    "PAYRED": PAYRED,
    "WATA_CARDS": "WATA карты РФ · отдельный терминал",
    "PARITYPAY_CRYPTO": "ParityPay криптовалюта",
    "PARITYPAY_FORM": "ParityPay · выбор на сайте",
    "YOOKASSA_SMART": "ЮКасса · Умный платёж",
    "KASSAI_SBERPAY": "KassaAI SberPay",
}

PAYMENT_CASHBOX_TITLES: Final[dict[str, str]] = {
    "YOOKASSA": "ЮКасса",
    "YOOMONEY": "YooMoney",
    "ROBOKASSA": "Robokassa",
    "KASSAI": "KassaAI",
    "WATA": "WATA",
    "PARITYPAY": "ParityPay",
    "PLATEGA": "Platega",
    "OVERPAY": "Overpay",
    "TRIBUTE": "Tribute",
    "HELEKET": "Heleket",
    "CRYPTOBOT": "CryptoBot",
    "FREEKASSA": "FreeKassa",
    "STARS": "Telegram Stars",
    "KASSA2328": "2328 (криптовалюта)",
    "PAYHOT": "PayHOT",
    "PAYRED": "PayRed",
}

PAYMENT_CASHBOX_GROUPS: Final[dict[str, tuple[str, ...]]] = {
    "YOOKASSA": ("YOOKASSA_SMART", "YOOKASSA", "YOOKASSA_SBP", "YOOKASSA_AUTOPAY"),
    "YOOMONEY": ("YOOMONEY",),
    "ROBOKASSA": ("ROBOKASSA",),
    "KASSAI": ("KASSAI_CARDS", "KASSAI_SBP", "KASSAI_AUTOPAY", "KASSAI_SBERPAY"),
    "WATA": ("WATA_RU", "WATA_CARDS", "WATA_INT"),
    "PARITYPAY": ("PARITYPAY_SBP", "PARITYPAY_CRYPTO", "PARITYPAY_FORM"),
    "PLATEGA": ("PLATEGA_SBP", "PLATEGA_CARDS", "PLATEGA_INT", "PLATEGA_CRYPTO"),
    "OVERPAY": ("OVERPAY_CARDS", "OVERPAY_SBP", "OVERPAY_AUTOPAY"),
    "TRIBUTE": ("TRIBUTE",),
    "HELEKET": ("HELEKET",),
    "CRYPTOBOT": ("CRYPTOBOT",),
    "FREEKASSA": ("FREEKASSA",),
    "STARS": ("STARS",),
    "KASSA2328": ("KASSA2328",),
    "PAYHOT": ("PAYHOT_CARDS", "PAYHOT_SBP", "PAYHOT_SBERPAY", "PAYHOT_AUTOPAY"),
    "PAYRED": ("PAYRED",),
}

MODES_TITLES: Final[dict[str, str]] = {
    "CAPTCHA_ENABLED": "Капча",
    "CHANNEL_CHECK_ENABLED": "Обязат. канал",
    "SHOW_START_MENU_ONLY_ONCE": "Старт один раз",
    "INLINE_MODE_ENABLED": "Инлайн-режим",
    "RANDOM_SUBSCRIPTIONS_ENABLED": "Случайные страны",
    "COUNTRY_SELECTION_ENABLED": "Режим стран",
    "REMNAWAVE_WEBAPP_ENABLED": "Remna WebApp",
    "REMNAWAVE_WEBAPP_OPEN_IN_BROWSER": "WebApp в браузере",
    "HAPP_CRYPTOLINK_ENABLED": "Happ-ссылки",
    "LEGACY_LINKS_ENABLED": "Старые ссылки",
    "DIRECT_START_DISABLED": "Тихий режим",
    "TRIAL_TIME_DISABLED": "Отключить триал",
    "WEB_TRIAL_DISABLED": "Отключить триал на сайте",
    "SUPPORT_TRIAGE_ENABLED": "Опросник поддержки",
    "SUPPORT_TICKETS_ENABLED": "Система тикетов",
    "SUPPORT_SHADOW_MODE": "Тикеты без кнопок",
    "PROTECT_CONTENT_ENABLED": "Защита контента",
    "TARIFF_OPTIONS_PAGINATION": "Слайдер опций",
    "HWID_DELETE_COOLDOWN_ENABLED": "Кулдаун HWID",
    "SINGLE_SUBSCRIPTION_MODE": "Одна подписка",
    "RENEWAL_CREDIT_AS_DAYS": "Перерасчет дни",
    "RENEWAL_SWITCH_KEEP_PERIOD": "Смена: сохранять срок",
    "GIFT_EXTEND_ENABLED": "Подарок продлить",
    "KEYWORD_REPLIES_ENABLED": "Горячие слова",
    "WEBAPP_ONLY_MODE": "Только веб-приложение",
    "SINGLE_SUBSCRIPTION_OPEN_PROFILE": "После создания: кабинет",
    "ALWAYS_CHOOSE_PAYMENT": "Всегда выбирать способ оплаты",
}

SINGLE_SUBSCRIPTION_TITLES: Final[dict[str, str]] = {
    key: MODES_TITLES[key] for key in ("SINGLE_SUBSCRIPTION_MODE", "SINGLE_SUBSCRIPTION_OPEN_PROFILE")
}

REFERRAL_RATE_TITLES: Final[dict[str, str]] = {
    "REFERRAL_LINK_REWARD_RATES": "Ставки по реферальной ссылке",
    "REFERRAL_GIFT_REWARD_RATES": "Ставки по подарочной ссылке",
}

MONEY_FIELDS: Final[dict[str, str]] = {
    "FX_MARKUP": "Наценка FX (%)",
    "RUB_TO_USD": "Курс USD/RUB",
    "CASHBACK": "Пополнение баланса (%)",
    "CASHBACK_MODE": "Начислять кэшбэк",
    "CASHBACK_TARIFF_PERCENT": "Покупка тарифа (%)",
    "CASHBACK_RENEWAL_PERCENT": "Продление (%)",
    "CASHBACK_GIFT_PERCENT": "Покупка подарка (%)",
    "CASHBACK_ADDONS_PERCENT": "Докупка опций (%)",
    "CASHBACK_GIFT_RULE": "Начисление за подарок",
    "REFERRAL_REWARD_NEW_ONLY": "Реферальный бонус только за новых клиентов",
    "REFERRAL_NEW_CLIENT_SOURCE": "Как пришёл новый реферал",
    **REFERRAL_RATE_TITLES,
}

REFERRAL_NEW_CLIENT_SOURCE_TITLES: Final[dict[str, str]] = {
    "link_or_gift": "Ссылка или подарок",
    "link": "Только реферальная ссылка",
    "gift": "Только подарочная ссылка",
}

GIFT_CASHBACK_RULE_TITLES: Final[dict[str, str]] = {
    "purchase": "При покупке",
    "activation": "При активации любым получателем",
    "new_activation": "При активации новым клиентом",
}

TARIFFS_TITLES: Final[dict[str, str]] = {
    "ALLOW_DOWNGRADE": "Разрешить даунгрейд",
    "SUBSCRIPTION_TRANSFER_PRICE": "Перенос подписки, ₽",
    "TARIFF_SWITCH_COOLDOWN_DAYS": "Интервал смены тарифа, дней",
    "KEY_ADDONS_PACK_MODE": "Режим докупки опций",
    "KEY_ADDONS_PRICE_BASE_MODE": "База цены докупки",
    "KEY_ADDONS_RECALC_PRICE": "Перерасчёт цены докупки",
    "KEY_ADDONS_CARRY_ON_RENEWAL": "Переносить опции",
}

WEB_TITLES: Final[dict[str, str]] = {
    "WEB_ENABLED": "Сайт включён",
    "SITE_URL": "URL сайта",
    "SITE_MODE": "Режим сайта",
    "WEB_OPEN_IN_BROWSER": "Открывать в браузере",
    "WEB_NODE_STATUS_INTERVAL_MIN": "Статус серверов (мин)",
    "EMAIL_BINDING_ENABLED": "Привязка почты",
    "EMAIL_BINDING_VERIFY_ENABLED": "Подтверждение почты кодом в боте",
    "EMAIL_BINDING_REMINDER_ENABLED": "Напоминать о привязке почты в WebApp",
    "EMAIL_BINDING_REMINDER_INTERVAL_DAYS": "Повтор напоминания о почте (дни)",
    "WEB_NOTIFY_PAYMENT_TITLE": "Уведомление об оплате — заголовок",
    "WEB_NOTIFY_PAYMENT_MESSAGE": "Уведомление об оплате — текст",
    "WEB_NOTIFY_KEY_CREATED_TITLE": "Подписка создана — заголовок",
    "WEB_NOTIFY_KEY_CREATED_MESSAGE": "Подписка создана — текст",
    "WEB_NOTIFY_KEY_EXPIRY_TITLE": "Подписка истекает — заголовок",
    "WEB_NOTIFY_KEY_EXPIRY_MESSAGE": "Подписка истекает — текст",
    "WEB_NOTIFY_KEY_EXPIRED_TITLE": "Подписка истекла — заголовок",
    "WEB_NOTIFY_KEY_EXPIRED_MESSAGE": "Подписка истекла — текст",
    "WEB_NOTIFY_KEY_RENEWED_TITLE": "Подписка продлена — заголовок",
    "WEB_NOTIFY_KEY_RENEWED_MESSAGE": "Подписка продлена — текст",
    "WEB_NOTIFY_GIFT_TITLE": "Подарок получен — заголовок",
    "WEB_NOTIFY_GIFT_MESSAGE": "Подарок получен — текст",
    "EMAIL_LOGIN_SUBJECT": "Письмо входа — тема",
    "EMAIL_LOGIN_BODY": "Письмо входа — текст",
    "EMAIL_RESET_SUBJECT": "Сброс пароля — тема",
    "EMAIL_RESET_BODY": "Сброс пароля — текст",
    "EMAIL_LINK_SUBJECT": "Привязка email — тема",
    "EMAIL_LINK_BODY": "Привязка email — текст",
    "EMAIL_VERIFY_SUBJECT": "Подтверждение email — тема",
    "EMAIL_VERIFY_BODY": "Подтверждение email — текст",
    "EMAIL_SUPPORT_REPLY_SUBJECT": "Ответ поддержки — тема",
    "EMAIL_SUPPORT_REPLY_BODY": "Ответ поддержки — текст",
    "EMAIL_FROM_NAME": "Имя отправителя писем",
    "EMAIL_REPLY_TO": "Адрес для ответа на письма",
    "EMAIL_BROADCAST_SUBJECT": "Письмо рассылки — тема",
    "EMAIL_BROADCAST_TEMPLATE": "Письмо рассылки — HTML-шаблон",
}

REMNAWAVE_TITLES: Final[dict[str, str]] = {
    "AUTO_MAINTENANCE_ENABLED": "Автотехрежим при потере связи",
    "NODE_HEALTH_ENABLED": "Мониторинг нод",
    "NODE_HEALTH_INTERVAL_MIN": "Интервал проверки (мин)",
    "HOST_AUTO_DISABLE_ON_NODE_DOWN": "Авто-отключение хостов",
    "HOST_ROTATION_ENABLED": "Ротация хостов",
    "HOST_ROTATION_INTERVAL_MIN": "Интервал ротации (мин)",
}

MANAGEMENT_TITLES: Final[dict[str, str]] = {
    "MAINTENANCE_ENABLED": "Режим обслуживания",
    "ADMIN_GRANULAR_PERMISSIONS_ENABLED": "Детальные права модераторов",
}

YOOKASSA_TITLES: Final[dict[str, str]] = {
    "MARKUP_ENABLED": "Наценка ЮКассы",
    "MARKUP_PERCENT": "Наценка ЮКассы (%)",
    "PAGE_ENABLED": "Своя страница оплаты ЮКассы",
    "PAGE_TEST_USERS": "Telegram ID для проверки страницы",
    "PAGE_METHODS": "Способы на странице по порядку",
    "PAGE_LINK_TTL_MINUTES": "Срок ссылки на страницу (мин)",
    "PAGE_PUBLIC_URL": "Внешний адрес страницы оплаты",
}

YOOKASSA_AUTOPAY_TITLES: Final[dict[str, str]] = {
    "DAYS_BEFORE_EXPIRY": "Начинать автопродление за (дни)",
    "MAX_RETRY_ATTEMPTS": "Максимум попыток списания",
    "RETRY_INTERVAL_HOURS": "Интервал повторных попыток (часы)",
    "AUTOPAY_DISCOUNT_PERCENT": "Скидка на автопродление (%)",
    "MIN_PAYMENT_AMOUNT": "Минимальная сумма списания (₽)",
    "QUICK_AMOUNTS": "Готовые суммы пополнения (₽)",
    "NOTIFY_SUCCESS": "Уведомлять об успешном автопродлении",
    "NOTIFY_FAILED_ATTEMPT": "Уведомлять о неудачной попытке",
    "NOTIFY_ALL_ATTEMPTS_FAILED": "Уведомлять об исчерпании попыток",
    "NOTIFY_SUBSCRIPTION_CANCELLED": "Уведомлять об отключении автопродления",
    "MANAGE_BUTTON_LOCATION": "Кнопка управления автоплатежами",
    "SEND_RECEIPT": "Передавать чек в ЮКассу",
    "TAX_SYSTEM_CODE": "Код системы налогообложения ЮКассы",
    "VAT_CODE": "Код ставки НДС ЮКассы",
    "PAYMENT_MODE": "Код способа расчёта ЮКассы",
    "PAYMENT_SUBJECT": "Код предмета расчёта ЮКассы",
}
YOOKASSA_AUTOPAY_OPTIONS: Final[dict[str, list[dict[str, str]]]] = {
    "MANAGE_BUTTON_LOCATION": AUTOPAY_MANAGEMENT_OPTIONS
}

KASSAI_AUTOPAY_TITLES: Final[dict[str, str]] = {
    "DAYS_BEFORE_EXPIRY": "Начинать автопродление за (дни)",
    "MAX_RETRY_ATTEMPTS": "Максимум попыток списания",
    "RETRY_INTERVAL_HOURS": "Интервал повторных попыток (часы)",
    "MIN_PAYMENT_AMOUNT": "Минимальная сумма списания (₽)",
    "MANAGE_BUTTON_LOCATION": "Кнопка управления автоплатежами",
    "API_TIMEOUT": "Ожидание ответа KassaAI (секунды)",
}
KASSAI_AUTOPAY_OPTIONS: Final[dict[str, list[dict[str, str]]]] = {"MANAGE_BUTTON_LOCATION": AUTOPAY_MANAGEMENT_OPTIONS}

OVERPAY_AUTOPAY_TITLES: Final[dict[str, str]] = {
    "DAYS_BEFORE_EXPIRY": "Начинать автопродление за (дни)",
    "MAX_RETRY_ATTEMPTS": "Максимум попыток списания",
    "RETRY_INTERVAL_HOURS": "Интервал повторных попыток (часы)",
    "MIN_PAYMENT_AMOUNT": "Минимальная сумма списания (₽)",
    "MANAGE_BUTTON_LOCATION": "Кнопка управления автоплатежами",
    "API_TIMEOUT": "Ожидание ответа OverPay (секунды)",
}
OVERPAY_AUTOPAY_OPTIONS: Final[dict[str, list[dict[str, str]]]] = {"MANAGE_BUTTON_LOCATION": AUTOPAY_MANAGEMENT_OPTIONS}


PAYHOT_AUTOPAY_TITLES: Final[dict[str, str]] = {
    "DAYS_BEFORE_EXPIRY": "Начинать автопродление за (дни)",
    "MAX_RETRY_ATTEMPTS": "Максимум попыток списания",
    "RETRY_INTERVAL_HOURS": "Интервал повторных попыток (часы)",
    "MIN_PAYMENT_AMOUNT": "Минимальная сумма списания (₽)",
    "MANAGE_BUTTON_LOCATION": "Кнопка управления автоплатежами",
}
PAYHOT_AUTOPAY_OPTIONS: Final[dict[str, list[dict[str, str]]]] = {"MANAGE_BUTTON_LOCATION": AUTOPAY_MANAGEMENT_OPTIONS}
