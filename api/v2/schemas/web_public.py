from typing import Literal

from pydantic import BaseModel, Field

from database.models.gifts import GiftCashbackRule

from .cashback import CheckoutCashbackPreview


class AccountSummaryResponse(BaseModel):
    identity_id: str
    email: str | None = None
    tg_id: int | None = None
    linked_telegram: bool = False
    created_at: str | None = None
    password_set: bool = False
    referral_code: str = ""
    balance: float = 0.0
    trial_status: int = 0
    keys_total: int = 0
    referrals_total: int = 0
    referrals_active: int = 0
    referral_bonus_total: float = 0.0
    gifts_sent: int = 0
    gifts_claimed: int = 0
    coupons_used: int = 0
    partner_enabled: bool = False
    partner_code: str = ""
    partner_balance: float = 0.0
    partner_percent: float = 0.0
    partner_percent_custom: bool = False
    partner_referred_total: int = 0
    partner_referred_paid: int = 0
    partner_payout_method: str | None = None
    unread_notifications: int = 0


class AccountKeyActionsAvailability(BaseModel):
    can_connect_device: bool = False
    can_connect_router: bool = False
    can_connect_tv: bool = False
    can_renew: bool = False
    can_addons: bool = False
    can_reset_hwid: bool = False
    can_qr: bool = False
    can_delete: bool = False
    can_change_location: bool = False


class AccountKeyDetailsResponse(BaseModel):
    client_id: str
    email: str
    alias: str | None = None
    expiry_time: int = 0
    is_frozen: bool = False
    tariff_name: str = ""
    subgroup_title: str = ""
    traffic_limit_gb: int = 0
    monthly_traffic_reset: bool = False
    used_traffic_gb: float | None = None
    device_limit: int = 0
    connected_devices: int = 0
    is_tariff_configurable: bool = False
    addons_devices_enabled: bool = False
    addons_traffic_enabled: bool = False
    can_renew: bool = True


class AccountKeyResponse(BaseModel):
    email: str
    alias: str | None = None
    client_id: str
    tariff_id: int | None = None
    server_id: str
    created_at: int = 0
    expiry_time: int = 0
    key: str | None = None
    remnawave_link: str | None = None
    panel_type: Literal["remnawave", "3x-ui"] | None = None
    subscription_page_url: str | None = None
    import_page_pending: bool = False
    is_frozen: bool = False
    actions: AccountKeyActionsAvailability | None = None


class AccountKeyAliasUpdateRequest(BaseModel):
    alias: str = Field(..., min_length=1, max_length=10)


class AccountKeyActionResponse(BaseModel):
    ok: bool = True
    message: str = ""


class WebPaymentInput(BaseModel):
    provider_id: str | None = None
    provider_input: dict | None = Field(
        default=None,
        exclude=True,
        repr=False,
        description="Форма выбранной кассы с ревизией revision, полями fields и согласиями consents",
    )

    def payment_payload(self) -> dict:
        """Добавляет данные кассы только для хеша, сохраняя прежние ключи повторов."""
        data = self.model_dump(mode="json")
        if self.provider_input is not None:
            data["provider_input"] = self.provider_input
        return data


class AccountKeyRenewRequest(WebPaymentInput):
    quote_token: str | None = Field(None, pattern=r"^[a-f0-9]{64}$")
    tariff_id: int | None = None
    payhot_customer_phone: str | None = Field(None, max_length=32)
    payhot_method: Literal["card", "sbp"] | None = None
    autopay_consent: bool = False
    autopay_accepted_amount: float | None = Field(None, gt=0)
    autopay_accepted_gross_amount: float | None = Field(None, gt=0)
    accepted_gross_amount: float | None = Field(None, gt=0)
    autopay_accepted_period_days: int | None = Field(None, ge=1)
    success_url: str | None = None
    failure_url: str | None = None
    coupon_code: str | None = None
    selected_device_limit: int | None = None
    selected_traffic_limit: int | None = None


class AccountKeyRenewResponse(AccountKeyActionResponse):
    quote_token: str | None = None
    payment_providers: list[str] = Field(default_factory=list)
    operation_id: str | None = None
    new_expiry_time: int | None = None
    cashback: CheckoutCashbackPreview | None = None
    client_id: str
    tariff_id: int
    charged_rub: int = 0
    balance_rub: float = 0.0
    base_price_rub: int = 0
    autopay_price_rub: float | None = None
    autopay_period_days: int | None = None
    kassai_autopay_price_rub: float | None = None
    kassai_autopay_period_days: int | None = None
    overpay_autopay_price_rub: float | None = None
    overpay_autopay_period_days: int | None = None
    payhot_autopay_price_rub: float | None = None
    payhot_autopay_period_days: int | None = None
    discount_rub: int = 0
    final_price_rub: int = 0
    applied_coupon_code: str | None = None
    payment_required: bool = False
    required_amount_rub: int = 0
    payment_id: str | None = None
    payment_url: str | None = None
    requires_tariff_selection: bool = False
    available_tariff_group: str | None = None
    available_tariff_ids: list[int] | None = None
    is_switch: bool = False
    credit_to_balance_rub: int = 0
    refund_to_balance_rub: int = 0
    cashback_withheld_rub: int = Field(0, ge=0)
    credit_days: int = 0
    credit_value_rub: int = 0
    keeps_period: bool = False
    new_device_limit: int | None = None
    new_traffic_gb: int | None = None
    carried_addons_rub: int = 0
    carried_device_limit: int | None = None
    carried_traffic_gb: int | None = None


SubscriptionOperationState = Literal[
    "processing", "payment_required", "paid", "succeeded", "failed", "cancelled", "review"
]


class RenewalOperationStatus(BaseModel):
    operation_id: str
    client_id: str
    status: SubscriptionOperationState
    payment_status: str | None = None
    result: AccountKeyRenewResponse | None = None
    message: str


class AccountKeyResetHwidResponse(AccountKeyActionResponse):
    total_devices: int = 0
    reset_devices: int = 0


class AccountKeyQrResponse(AccountKeyActionResponse):
    link: str = ""
    image_data_url: str = ""


class AccountKeyLocationOptionResponse(BaseModel):
    server_name: str


class AccountKeyLocationsResponse(BaseModel):
    client_id: str
    current_server: str = ""
    locations: list[AccountKeyLocationOptionResponse] = []


class AccountKeyChangeLocationRequest(BaseModel):
    server_name: str = Field(..., min_length=1)


class AccountKeyChangeLocationResponse(AccountKeyActionResponse):
    cleanup_pending: bool = False
    client_id: str
    server_id: str = ""
    link: str = ""
    remnawave_link: str | None = None


class AccountKeyAddonOptionResponse(BaseModel):
    value: int
    label: str = ""


class AccountKeyAddonsPreviewRequest(WebPaymentInput):
    quote_token: str | None = Field(None, pattern=r"^[a-f0-9]{64}$")
    selected_device_limit: int | None = None
    selected_traffic_gb: int | None = None
    include_device: bool | None = None
    include_traffic: bool | None = None
    payhot_customer_phone: str | None = Field(None, max_length=32)
    payhot_method: Literal["card", "sbp"] | None = None
    autopay_consent: bool = False
    autopay_accepted_amount: float | None = Field(None, gt=0)
    autopay_accepted_gross_amount: float | None = Field(None, gt=0)
    accepted_gross_amount: float | None = Field(None, gt=0)
    autopay_accepted_period_days: int | None = Field(None, ge=1)
    success_url: str | None = None
    failure_url: str | None = None
    coupon_code: str | None = None


class AccountKeyAddonsPreviewResponse(BaseModel):
    quote_token: str | None = None
    payment_providers: list[str] = Field(default_factory=list)
    payment_required: bool = False
    required_amount_rub: int = 0
    new_device_limit: int | None = None
    new_traffic_gb: int | None = None
    cashback: CheckoutCashbackPreview | None = None
    client_id: str
    tariff_id: int
    addons_mode: str = ""
    has_device_option: bool = False
    has_traffic_option: bool = False
    current_device_limit: int | None = None
    current_traffic_gb: int | None = None
    selected_device_limit: int | None = None
    selected_traffic_gb: int | None = None
    device_options: list[AccountKeyAddonOptionResponse] = []
    traffic_options: list[AccountKeyAddonOptionResponse] = []
    total_price_rub: int = 0
    extra_price_rub: int = 0
    discount_rub: int = 0
    final_price_rub: int = 0
    applied_coupon_code: str | None = None
    balance_rub: float = 0.0


class AccountKeyApplyAddonsResponse(AccountKeyActionResponse):
    operation_id: str | None = None
    quote_token: str | None = None
    new_device_limit: int | None = None
    new_traffic_gb: int | None = None
    client_id: str
    tariff_id: int
    total_price_rub: int = 0
    extra_price_rub: int = 0
    discount_rub: int = 0
    final_price_rub: int = 0
    applied_coupon_code: str | None = None
    charged_rub: int = 0
    balance_rub: float = 0.0
    payment_required: bool = False
    required_amount_rub: int = 0
    payment_id: str | None = None
    payment_url: str | None = None


class AddonsOperationStatus(BaseModel):
    operation_id: str
    client_id: str
    status: SubscriptionOperationState
    payment_status: str | None = None
    result: AccountKeyApplyAddonsResponse | None = None
    message: str


class AccountKeyActionsConfigResponse(BaseModel):
    renew_enabled: bool = True
    delete_enabled: bool = False
    qr_enabled: bool = False
    hwid_reset_enabled: bool = False
    country_change_enabled: bool = False
    instructions_enabled: bool = False
    addons_enabled: bool = False
    addons_mode: str = ""
    tv_connect_enabled: bool = False


class AccountKeyConnectionResponse(BaseModel):
    client_id: str
    online: bool = False
    is_frozen: bool = False
    expiry_time: int = 0
    expires_in_days: int = 0
    server_name: str = ""
    cluster_name: str = ""
    panel_type: str = ""
    protocol: str = ""
    is_online: bool | None = None
    online_at: str | None = None
    connected_devices: int | None = None


class AccountSearchHit(BaseModel):
    kind: str
    label: str
    sublabel: str = ""
    href: str = ""
    meta: str = ""


class AccountSearchResponse(BaseModel):
    query: str
    hits: list[AccountSearchHit] = []
    total: int = 0


class TariffConfigPriceResponse(BaseModel):
    price_rub: int


class CheckoutPaymentRequest(WebPaymentInput):
    quote_token: str | None = Field(None, pattern=r"^[a-f0-9]{64}$")
    payhot_customer_phone: str | None = Field(None, max_length=32)
    payhot_method: Literal["card", "sbp"] | None = None
    autopay_consent: bool = False
    autopay_accepted_amount: float | None = Field(None, gt=0)
    autopay_accepted_gross_amount: float | None = Field(None, gt=0)
    accepted_gross_amount: float | None = Field(None, gt=0)
    autopay_accepted_period_days: int | None = Field(None, ge=1)
    success_url: str | None = None
    failure_url: str | None = None


class TariffPurchaseRequest(CheckoutPaymentRequest):
    tariff_id: int = Field(..., ge=1)
    selected_device_limit: int | None = None
    selected_traffic_gb: int | None = None
    coupon_code: str | None = None


class TariffPurchaseResponse(BaseModel):
    operation_id: str | None = None
    tariff_id: int | None = None
    client_id: str | None = None
    new_expiry_time: int | None = None
    balance_rub: float | None = None
    quote_token: str | None = None
    payment_providers: list[str] = Field(default_factory=list)
    cashback: CheckoutCashbackPreview | None = None
    ok: bool = True
    message: str = ""
    key_email: str | None = None
    charged_rub: int | None = None
    base_price_rub: int = 0
    autopay_price_rub: float | None = None
    autopay_period_days: int | None = None
    kassai_autopay_price_rub: float | None = None
    kassai_autopay_period_days: int | None = None
    overpay_autopay_price_rub: float | None = None
    overpay_autopay_period_days: int | None = None
    payhot_autopay_price_rub: float | None = None
    payhot_autopay_period_days: int | None = None
    discount_rub: int = 0
    final_price_rub: int = 0
    applied_coupon_code: str | None = None
    payment_required: bool = False
    required_amount_rub: int = 0
    payment_id: str | None = None
    payment_url: str | None = None


class PurchaseOperationStatus(BaseModel):
    operation_id: str
    tariff_id: int
    status: SubscriptionOperationState
    payment_status: str | None = None
    result: TariffPurchaseResponse | None = None
    message: str


class TrialActivationResponse(TariffPurchaseResponse):
    tariff_id: int
    tariff_name: str
    duration_days: int
    extra_days: int
    device_limit: int | None = None
    traffic_limit: int | None = None
    quote_token: str


class TrialOperationStatus(BaseModel):
    operation_id: str
    target: Literal["trial"]
    status: SubscriptionOperationState
    payment_status: str | None = None
    result: TrialActivationResponse | None = None
    message: str


class GiftCreateRequest(CheckoutPaymentRequest):
    tariff_id: int = Field(..., ge=1)
    selected_device_limit: int | None = None
    selected_traffic_gb: int | None = None


class GiftCreatePreviewResponse(BaseModel):
    quote_token: str
    tariff_id: int
    selected_device_limit: int | None = None
    selected_traffic_gb: int | None = None
    payment_required: bool
    required_amount_rub: int
    payment_providers: list[str] = Field(default_factory=list)
    cashback: CheckoutCashbackPreview | None = None
    ok: bool = True
    price_rub: int = 0
    balance_rub: float = 0.0
    sufficient_funds: bool = True
    tariff_name: str = ""
    duration_days: int = 0


class GiftCreateResponse(BaseModel):
    ok: bool = True
    message: str = ""
    gift_id: str = ""
    site_gift_link: str = ""
    tariff_name: str = ""
    duration_days: int = 0
    price_charged: int = 0
    cashback_rub: int = Field(0, ge=0)
    pending_cashback_rub: int = Field(0, ge=0)
    gift_rule: GiftCashbackRule | None = None
    balance_rub: float = 0.0
    payment_required: bool = False
    required_amount_rub: int = 0
    payment_id: str | None = None
    payment_url: str | None = None


class GiftCreateOperationResult(GiftCreateResponse):
    operation_id: str
    quote_token: str
    tariff_id: int
    price_rub: int
    selected_device_limit: int | None = None
    selected_traffic_gb: int | None = None


class GiftCreateOperationStatus(BaseModel):
    operation_id: str
    tariff_id: int
    status: SubscriptionOperationState
    payment_status: str | None = None
    result: GiftCreateOperationResult | None = None
    message: str


class GiftUsageEntry(BaseModel):
    user_id: int
    used_at: str | None = None


class MyGiftItem(BaseModel):
    gift_id: str
    tariff_name: str = ""
    duration_days: int = 0
    price_rub: int = 0
    cashback_rub: int = 0
    cashback_offer_rub: int = 0
    cashback_status: str | None = None
    gift_rule: GiftCashbackRule | None = None
    created_at: str | None = None
    expiry_time: str | None = None
    is_used: bool = False
    is_unlimited: bool = False
    max_usages: int | None = None
    site_gift_link: str = ""
    usages: list[GiftUsageEntry] = []


class MyGiftsResponse(BaseModel):
    ok: bool = True
    gifts: list[MyGiftItem] = []
    total: int = 0
    limit: int = 20
    offset: int = 0


class GiftRedeemRequest(BaseModel):
    gift_code: str = Field(..., min_length=1)
    quote_token: str | None = Field(None, pattern=r"^[a-f0-9]{64}$")


class GiftRedeemPreviewResponse(BaseModel):
    ok: bool = True
    gift_hash: str
    quote_token: str
    tariff_id: int
    tariff_name: str
    duration_days: int
    expiry_time: str | None = None
    selected_device_limit: int | None = None
    selected_traffic_gb: int | None = None
    payment_required: Literal[False] = False
    required_amount_rub: Literal[0] = 0
    payment_providers: list[str] = Field(default_factory=list)


class GiftRedeemResponse(BaseModel):
    ok: bool = True
    message: str = ""
    gift_id: str = ""
    tariff_id: int = 0
    duration_days: int = 0


class GiftRedeemOperationResult(GiftRedeemResponse):
    operation_id: str
    gift_hash: str
    quote_token: str
    tariff_name: str
    client_id: str
    payment_required: Literal[False] = False
    required_amount_rub: Literal[0] = 0


class GiftRedeemOperationStatus(BaseModel):
    operation_id: str
    gift_hash: str
    status: SubscriptionOperationState
    payment_status: str | None = None
    result: GiftRedeemOperationResult | None = None
    message: str


class ReferralApplyRequest(BaseModel):
    referrer_code: str | None = Field(None, min_length=1)
    referrer_tg_id: int | None = Field(None, ge=1)


class ReferralApplyResponse(BaseModel):
    ok: bool = True
    message: str = ""
    referrer_code: str = ""
    referrer_user_id: int = 0
    referrer_tg_id: int | None = None
    referred_user_id: int = 0
    referred_tg_id: int | None = None


class ReferralTopEntryResponse(BaseModel):
    position: int
    referrer_user_id: int
    referrals_count: int
    display_id: str


class ReferralTopResponse(BaseModel):
    user_referrals_count: int = 0
    user_position: int | None = None
    top: list[ReferralTopEntryResponse] = []


class ReferralListEntry(BaseModel):
    referred_user_id: int
    referred_tg_id: int | None = None
    display_id: str = ""
    reward_issued: bool = False


class ReferralListResponse(BaseModel):
    total: int = 0
    items: list[ReferralListEntry] = []


class ReferralQrResponse(BaseModel):
    ok: bool = True
    link: str = ""
    image_data_url: str = ""


class GiftQrResponse(BaseModel):
    ok: bool = True
    link: str = ""
    image_data_url: str = ""


class ReferralConditionsResponse(BaseModel):
    title: str = ""
    summary: str = ""
    bonus_mode: str = ""
    bonus_mode_label: str = ""
    level_lines: list[str] = []
    rules: list[str] = []


class PartnerConditionsResponse(BaseModel):
    title: str = ""
    summary: str = ""
    bonus_mode: str = ""
    bonus_mode_label: str = ""
    level_lines: list[str] = []
    rules: list[str] = []
    examples: list[str] = []
    min_payout_rub: float = 0.0
    payout_methods: list[str] = []
    custom_amount_enabled: bool = False


class PartnerQrResponse(BaseModel):
    ok: bool = True
    link: str = ""
    image_data_url: str = ""


class PartnerApplyRequest(BaseModel):
    partner_code: str | None = Field(None, min_length=1)
    partner_tg_id: int | None = Field(None, ge=1)


class PartnerApplyResponse(BaseModel):
    ok: bool = True
    message: str = ""
    partner_code: str = ""
    partner_user_id: int = 0
    partner_tg_id: int | None = None
    joined_user_id: int = 0
    joined_tg_id: int | None = None


class PartnerTopEntryResponse(BaseModel):
    position: int
    partner_user_id: int
    referred_count: int
    display_id: str


class PartnerTopResponse(BaseModel):
    user_referred_count: int = 0
    user_position: int | None = None
    top: list[PartnerTopEntryResponse] = []


class PartnerInvitedEntry(BaseModel):
    user_id: int | None = None
    tg_id: int | None = None
    joined_at: str | None = None
    balance: float = 0.0
    keys_count: int = 0
    payments_count: int = 0


class PartnerInvitedResponse(BaseModel):
    total: int = 0
    items: list[PartnerInvitedEntry] = []


class CouponApplyRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=128)
    client_id: str | None = Field(None, min_length=1, max_length=256)
    quote_token: str | None = Field(None, pattern=r"^[a-f0-9]{64}$")


class CouponApplyResponse(BaseModel):
    ok: bool = True
    message: str = ""
    coupon_code: str = ""
    amount: int = 0
    balance: float = 0.0


class CouponKeyChoice(BaseModel):
    client_id: str
    label: str
    expiry_time: int


class CouponTerms(BaseModel):
    ok: bool = True
    message: str
    action: Literal["apply", "drop"]
    kind: Literal["balance", "percent", "days"]
    code_hash: str
    amount: int = 0
    balance: float
    percent: int | None = None
    max_discount_amount: int | None = None
    min_order_amount: int | None = None
    days: int | None = None
    client_id: str | None = None
    current_expiry_time: int | None = None
    new_expiry_time: int | None = None
    held: bool = False
    payment_required: Literal[False] = False
    required_amount_rub: Literal[0] = 0


class CouponPreviewResponse(CouponTerms):
    quote_token: str | None
    requires_key_selection: bool
    keys: list[CouponKeyChoice] = Field(default_factory=list)
    payment_providers: list[str] = Field(default_factory=list)
    replaces_held_coupon: bool
    new_users_only: bool


class CouponOperationResult(CouponTerms):
    operation_id: str
    quote_token: str
    coupon_code: str
    requires_key_selection: Literal[False] = False


class CouponOperationStatus(BaseModel):
    operation_id: str
    code_hash: str
    status: Literal["processing", "succeeded", "failed", "review"]
    payment_status: None = None
    result: CouponOperationResult | None = None
    message: str


class PartnerPayoutRequestCreate(BaseModel):
    amount_rub: float = Field(..., gt=0)


class PartnerPayoutRequestResponse(BaseModel):
    ok: bool = True
    message: str = ""
    request_id: int | None = None
    amount_rub: float = 0.0
    status: str = "pending"
    balance_rub: float = 0.0


class PartnerPayoutEntryResponse(BaseModel):
    id: int
    amount_rub: float = 0.0
    status: str = ""
    created_at: str | None = None
    method: str | None = None
    destination: str | None = None


class PartnerPayoutHistoryResponse(BaseModel):
    total: int = 0
    items: list[PartnerPayoutEntryResponse] = []


class PartnerPayoutMethodOption(BaseModel):
    key: str
    label: str
    hint: str = ""


class PartnerPayoutMethodState(BaseModel):
    configured: bool = False
    method: str | None = None
    method_label: str | None = None
    masked: str | None = None
    methods: list[PartnerPayoutMethodOption] = []


class PartnerPayoutMethodUpdate(BaseModel):
    method: str = Field(..., min_length=1, max_length=20)
    requisites: str = Field(..., min_length=1, max_length=128)


class DailyBonusStateResponse(BaseModel):
    enabled: bool = False
    can_claim: bool = False
    reason: str = ""
    mode: str = "fixed"
    amount_next: float = 0.0
    amount_min: float = 0.0
    amount_max: float = 0.0
    ladder: list[float] = []
    streak: int = 0
    streak_next: int = 1
    cooldown_hours: int = 24
    period_hours: int = 24
    claims_per_period: int = 1
    claims_left: int = 0
    seconds_left: int = 0
    next_available_at: str | None = None
    claimed_total: float = 0.0
    last_claim_at: str | None = None
    page_slug: str | None = None
    tab_group: str | None = None
    tab_id: str | None = None
    screen_group: str | None = None
    screen_id: str | None = None
    attention_dot: bool = False
    attention_dot_color: str = ""


class DailyBonusClaimResponse(BaseModel):
    ok: bool = False
    reason: str = ""
    amount: float = 0.0
    balance: float = 0.0
    streak: int = 0
    state: DailyBonusStateResponse
