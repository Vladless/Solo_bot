from __future__ import annotations

import re

from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.alias_generators import to_camel


_FLOW_CONFIG = ConfigDict(populate_by_name=True, alias_generator=to_camel, json_schema_mode_override="validation")
_FLOW_REF = r"^[a-zA-Z0-9_-]{1,64}:[a-zA-Z0-9_-]{1,64}$"
FlowRef = Annotated[str, Field(pattern=_FLOW_REF)]


class EdgeConditionSchema(BaseModel):
    model_config = _FLOW_CONFIG

    field: str
    operator: str
    value: Any = None

    @model_validator(mode="after")
    def validate_pack_condition(self) -> Self:
        """Проверяет только параметры условия набора."""
        if self.operator == "pack":
            if not re.fullmatch(_FLOW_REF, self.field) or (self.value is not None and not isinstance(self.value, dict)):
                raise ValueError("Для условия набора нужны имя и объект параметров")
        return self


class EdgeConditionGroupSchema(BaseModel):
    model_config = _FLOW_CONFIG

    logic: Literal["and", "or"] = "and"
    conditions: list[EdgeConditionSchema] = []


class FlowEdgeSchema(BaseModel):
    model_config = _FLOW_CONFIG

    id: str
    source: str
    target: str
    condition: EdgeConditionSchema | None = None
    condition_group: EdgeConditionGroupSchema | None = None
    label: str | None = None
    priority: int | None = None
    event: FlowRef | None = None

    @model_serializer(mode="wrap")
    def serialize_edge(self, handler: SerializerFunctionWrapHandler):
        """Сохраняет прежнюю форму переходов без события."""
        data = handler(self)
        if self.event is None:
            data.pop("event", None)
        return data


class FlowNodeActionConfigSchema(BaseModel):
    model_config = _FLOW_CONFIG

    action_type: str
    params: dict[str, Any] = {}


class FlowStepConfigSchema(BaseModel):
    model_config = _FLOW_CONFIG

    step_type: FlowRef
    params: dict[str, Any] = Field(default_factory=dict)


class FlowNodeSchema(BaseModel):
    model_config = _FLOW_CONFIG

    id: str
    type: str
    label: str
    label_en: str | None = None
    enabled: bool = True
    page_slug: str | None = None
    cabinet_tab: str | None = None
    screen_group: str | None = None
    screen_id: str | None = None
    auto_skip_if: EdgeConditionSchema | EdgeConditionGroupSchema | None = None
    action_config: FlowNodeActionConfigSchema | None = None
    step_config: FlowStepConfigSchema | None = None
    config: dict = {}
    position: dict

    @field_validator("auto_skip_if", mode="before")
    @classmethod
    def parse_pack_condition(cls, value: Any) -> Any:
        """Не позволяет ошибочному условию превратиться в пустую группу с безусловным пропуском."""
        if isinstance(value, dict) and value.get("operator") == "pack":
            return EdgeConditionSchema.model_validate(value)
        return value

    @model_serializer(mode="wrap")
    def serialize_node(self, handler: SerializerFunctionWrapHandler):
        """Сохраняет прежнюю форму узлов без шага набора."""
        data = handler(self)
        if self.step_config is None:
            data.pop("stepConfig", None)
            data.pop("step_config", None)
        return data


class FlowResponse(BaseModel):
    model_config = _FLOW_CONFIG

    id: str
    name: str
    nodes: list[FlowNodeSchema]
    edges: list[FlowEdgeSchema]
    entry_node_id: str | None
    version: int


class FlowUpdate(BaseModel):
    model_config = _FLOW_CONFIG

    name: str | None = None
    nodes: list[FlowNodeSchema]
    edges: list[FlowEdgeSchema]
    entry_node_id: str | None = None


class FlowCreate(BaseModel):
    model_config = _FLOW_CONFIG

    id: str
    name: str
    nodes: list[FlowNodeSchema] = []
    edges: list[FlowEdgeSchema] = []
    entry_node_id: str | None = None
