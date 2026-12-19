import re

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


SETTING_KEY = "web_marketing_v1"
PATTERNS = {
    "ym": r"[1-9][0-9]{0,11}",
    "ga": r"G-[A-Z0-9]{4,24}",
    "gtm": r"GTM-[A-Z0-9]{4,24}",
    "vk": r"[1-9][0-9]{0,11}",
    "matomo": r"[1-9][0-9]{0,9}",
    "yandex": r"[A-Za-z0-9_-]{6,128}",
    "google": r"[A-Za-z0-9_-]{6,128}",
}


class Counter(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    enabled: bool = False
    id: str = Field(default="", max_length=128)


class MarketingSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    counters: dict[str, Counter] = Field(default_factory=dict, max_length=7)
    matomo_url: str = Field(default="", max_length=240, alias="matomoUrl")
    web: bool = True
    mini: bool = False
    consent: bool = True
    exclude_admins: bool = Field(default=True, alias="excludeAdmins")
    webvisor: bool = False

    @model_validator(mode="after")
    def validate_settings(self):
        """Проверяет идентификаторы и адрес счётчика."""
        for name, item in self.counters.items():
            if name not in PATTERNS or ((item.enabled or item.id) and not re.fullmatch(PATTERNS[name], item.id)):
                raise ValueError(f"Проверьте идентификатор счётчика {name[:20]}")
        if self.matomo_url or self.counters.get("matomo", Counter()).enabled:
            if not re.fullmatch(
                r"https://(?:[a-zA-Z0-9][a-zA-Z0-9-]{0,62}\.)+[a-zA-Z]{2,63}(?:/[a-zA-Z0-9_-]+)*/?",
                self.matomo_url,
            ):
                raise ValueError("Укажите HTTPS-адрес Matomo без параметров")
        return self


def public_marketing(raw: object) -> dict | None:
    """Возвращает только активные публичные настройки."""
    if not raw:
        return None
    try:
        settings = MarketingSettings.model_validate(raw)
    except ValidationError:
        return None
    ids = {key: item.id for key, item in settings.counters.items() if item.enabled}
    if not ids:
        return None
    return {
        **settings.model_dump(by_alias=True, exclude={"counters", "matomo_url"}),
        "ids": ids,
        "matomoUrl": settings.matomo_url.rstrip("/") if "matomo" in ids else "",
    }
