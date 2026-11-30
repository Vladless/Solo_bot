from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from database.invitations import InvitationKind


ContestStatus = Literal["scheduled", "active", "finished"]


class ContestCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: Annotated[str, Field(min_length=1, max_length=120)]
    creation_key: UUID | None = None
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None
    show_leaderboard: bool = False
    kind: InvitationKind | None = None
    source_code: Annotated[str, Field(min_length=1, max_length=64)] | None = None


class ContestVisibility(BaseModel):
    model_config = ConfigDict(extra="forbid")

    show_leaderboard: bool


class ContestSummary(BaseModel):
    id: int
    name: str
    starts_at: datetime
    ends_at: datetime | None
    status: ContestStatus
    kind: InvitationKind | None
    source_code: str | None


class AdminContest(ContestSummary):
    show_leaderboard: bool


class ContestPlace(BaseModel):
    rank: int
    count: int
    is_me: bool


class ContestStandingsPage(BaseModel):
    name: str
    items: list[ContestPlace]
    has_more: bool


class ContestLeaderboard(BaseModel):
    total_invited: int
    participant_count: int
    my_rank: int | None
    top: list[ContestPlace]


class ClientContest(ContestSummary):
    my_count: int
    leaderboard: ContestLeaderboard | None


class ClientContestPage(BaseModel):
    items: list[ClientContest]
    has_more: bool
