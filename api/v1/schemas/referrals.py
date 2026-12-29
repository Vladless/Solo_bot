from pydantic import BaseModel, ConfigDict


class ReferralResponse(BaseModel):
    referred_user_id: int
    referrer_user_id: int
    reward_issued: bool = False

    model_config = ConfigDict(from_attributes=True)
