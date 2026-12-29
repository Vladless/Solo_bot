from pydantic import BaseModel, ConfigDict, Field, field_validator

from database.access.resolution import public_tg_id


class KeyBase(BaseModel):
    user_id: int
    client_id: str
    tg_id: int | None = None
    email: str | None = None
    created_at: int | None = None
    expiry_time: int
    key: str | None = None
    server_id: str | None = None
    remnawave_link: str | None = None
    tariff_id: int | None = None
    is_frozen: bool | None = False
    alias: str | None = None
    notified: bool | None = False
    notified_24h: bool | None = False

    selected_device_limit: int | None = None
    selected_traffic_limit: int | None = None
    selected_price_rub: int | None = None

    current_device_limit: int | None = None
    current_traffic_limit: int | None = None


class KeyResponse(KeyBase):
    _public_tg_id = field_validator("tg_id")(public_tg_id)

    model_config = ConfigDict(from_attributes=True)


class KeyDetailsResponse(BaseModel):
    user_id: int
    key: str | None
    remnawave_link: str | None
    server_id: str | None
    created_at: int | None
    expiry_time: int | None
    client_id: str
    tg_id: int | None
    email: str | None
    is_frozen: bool
    balance: float
    alias: str | None
    expiry_date: str
    days_left_message: str
    link: str | None
    cluster_name: str | None
    location_name: str | None
    tariff_id: int | None

    selected_device_limit: int | None = None
    selected_traffic_limit: int | None = None
    selected_price_rub: int | None = None

    current_device_limit: int | None = None
    current_traffic_limit: int | None = None

    _public_tg_id = field_validator("tg_id")(public_tg_id)

    model_config = ConfigDict(from_attributes=True)


class KeyUpdate(BaseModel):
    email: str | None = None
    expiry_time: int | None = None
    key: str | None = None
    server_id: str | None = None
    remnawave_link: str | None = None
    tariff_id: int | None = None
    is_frozen: bool | None = None
    alias: str | None = None
    notified: bool | None = None
    notified_24h: bool | None = None

    selected_device_limit: int | None = None
    selected_traffic_limit: int | None = None
    selected_price_rub: int | None = None

    current_device_limit: int | None = None
    current_traffic_limit: int | None = None

    model_config = ConfigDict(from_attributes=True)


class KeyCreateRequest(BaseModel):
    tg_id: int = Field(..., description="Telegram ID пользователя")
    cluster_id: str = Field(..., description="Имя кластера или сервера")
    tariff_id: int = Field(..., description="ID тарифа из базы данных")
    client_id: str = Field(..., description="UUID клиента (уникальный)")
    expiry_timestamp: int = Field(..., description="Срок окончания в миллисекундах")

    email: str | None = Field(None, description="Условное имя подписки")
    alias: str | None = Field(None, description="пользовательское имя")
    remnawave_link: str | None = Field(None, description="Ссылка на подписку Remnawave")
    hwid_limit: int | None = Field(None, description="Ограничение по HWID")
    traffic_limit_bytes: int | None = Field(None, description="Ограничение трафика в байтах")
    is_trial: bool | None = Field(False, description="Флаг триального ключа")
