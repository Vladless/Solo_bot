from __future__ import annotations

import json

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.depends import get_session, verify_identity_designer
from api.v2.schemas.flows import FlowCreate, FlowResponse, FlowUpdate
from database.models import WebFlow
from database.site_revision import bump_site_revision
from services.web.pack_flow import validate_pack_flow_data


router = APIRouter()


def _flow_graph(body: FlowCreate | FlowUpdate, previous: WebFlow | None = None) -> tuple[list[dict], list[dict]]:
    """Проверяет параметры до изменения графа и его версии."""
    nodes = [node.model_dump() for node in body.nodes]
    edges = [edge.model_dump() for edge in body.edges]
    try:
        validate_pack_flow_data(
            nodes,
            edges,
            previous_nodes=previous.nodes if previous is not None else None,
            previous_edges=previous.edges if previous is not None else None,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return nodes, edges


def _flow_to_response(flow: WebFlow) -> FlowResponse:
    return FlowResponse(
        id=flow.id,
        name=flow.name,
        nodes=flow.nodes or [],
        edges=flow.edges or [],
        entry_node_id=flow.entry_node_id,
        version=flow.version,
    )


async def restore_flows(session: AsyncSession, flows: list[FlowCreate]) -> None:
    """Проверяет все графы до замены, сохраняя версии неизменённых сценариев."""
    rows = await session.scalars(select(WebFlow).order_by(WebFlow.id).with_for_update())
    current = {row.id: row for row in rows}
    graphs = {}
    for flow in flows:
        node_ids = {node.id for node in flow.nodes}
        if (
            not flow.id.strip()
            or len(flow.id) > 64
            or len(flow.name) > 255
            or flow.id in graphs
            or not {"nodes", "edges"} <= flow.model_fields_set
            or len(node_ids) != len(flow.nodes)
            or "" in node_ids
            or (flow.entry_node_id and (len(flow.entry_node_id) > 64 or flow.entry_node_id not in node_ids))
            or any(edge.source not in node_ids or edge.target not in node_ids for edge in flow.edges)
        ):
            raise HTTPException(422, "Проверьте идентификаторы, шаги и переходы сценариев в резервной копии")
        graphs[flow.id] = _flow_graph(flow, current.get(flow.id))

    for flow in flows:
        nodes, edges = graphs[flow.id]
        row = current.pop(flow.id, None)
        if row is None:
            session.add(WebFlow(id=flow.id, name=flow.name, nodes=nodes, edges=edges, entry_node_id=flow.entry_node_id))
            continue
        previous = _flow_to_response(row).model_dump(exclude={"version"})
        if json.dumps(previous, sort_keys=True) == json.dumps(flow.model_dump(), sort_keys=True):
            continue
        row.name = flow.name
        row.entry_node_id = flow.entry_node_id
        row.replace_graph(nodes, edges)
        row.version += 1
    for row in current.values():
        await session.delete(row)
    await session.flush()


@router.get("/flows/{flow_id}", response_model=FlowResponse, response_model_by_alias=True)
async def get_flow_public(flow_id: str, session: AsyncSession = Depends(get_session)):
    flow = await session.get(WebFlow, flow_id)
    if not flow:
        raise HTTPException(404, "Flow not found")
    return _flow_to_response(flow)


@router.get("/admin/flows", response_model=list[FlowResponse], response_model_by_alias=True)
async def list_flows(
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    result = await session.execute(select(WebFlow))
    return [_flow_to_response(f) for f in result.scalars().all()]


@router.get("/admin/flows/{flow_id}", response_model=FlowResponse, response_model_by_alias=True)
async def get_flow_admin(
    flow_id: str,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    flow = await session.get(WebFlow, flow_id)
    if not flow:
        raise HTTPException(404, "Flow not found")
    return _flow_to_response(flow)


@router.post("/admin/flows", response_model=FlowResponse, status_code=201, response_model_by_alias=True)
async def create_flow(
    body: FlowCreate,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    existing = await session.get(WebFlow, body.id)
    if existing:
        raise HTTPException(409, "Flow with this ID already exists")

    nodes, edges = _flow_graph(body)
    flow = WebFlow(
        id=body.id,
        name=body.name,
        nodes=nodes,
        edges=edges,
        entry_node_id=body.entry_node_id,
        version=1,
        updated_at=datetime.now(UTC),
    )
    session.add(flow)
    await bump_site_revision(session)
    await session.refresh(flow)
    return _flow_to_response(flow)


@router.put("/admin/flows/{flow_id}", response_model=FlowResponse, response_model_by_alias=True)
async def update_flow(
    flow_id: str,
    body: FlowUpdate,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    flow = await session.get(WebFlow, flow_id)
    if not flow:
        raise HTTPException(404, "Flow not found")

    nodes, edges = _flow_graph(body, flow)
    if body.name is not None:
        flow.name = body.name
    flow.replace_graph(nodes, edges)
    flow.entry_node_id = body.entry_node_id
    flow.version = flow.version + 1
    flow.updated_at = datetime.now(UTC)

    await bump_site_revision(session)
    await session.refresh(flow)
    return _flow_to_response(flow)


@router.delete("/admin/flows/{flow_id}", status_code=204)
async def delete_flow(
    flow_id: str,
    session: AsyncSession = Depends(get_session),
    _identity=Depends(verify_identity_designer),
):
    flow = await session.get(WebFlow, flow_id)
    if not flow:
        raise HTTPException(404, "Flow not found")
    await session.delete(flow)
    await bump_site_revision(session)
