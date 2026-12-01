"""Online cluster detail inspection endpoint: GET /api/v1/clusters/{cluster_id} (1e §7.2)."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from smartrss.api.deps import get_current_device, get_db_session
from smartrss.api.schemas import ClusterDetailResponse, ClusterMemberDTO
from smartrss.db.models import Cluster, Device, Item
from smartrss.feedback.service import load_user_feedback_for_items
from smartrss.sync.schemas import SyncClusterDTO
from smartrss.sync.service import (
    _hydrate_items_enrichments_and_tags,
    _item_hydration_columns,
    _row_to_sync_item_dto,
    load_research_sources_for_items,
)

router = APIRouter(prefix="/api/v1/clusters", tags=["clusters"])

MAX_CLUSTER_DETAIL_ITEMS = 100


@router.get("/{cluster_id}", response_model=ClusterDetailResponse)
async def get_cluster_detail(
    cluster_id: uuid.UUID,
    _device: Device = Depends(get_current_device),
    session: AsyncSession = Depends(get_db_session),
) -> ClusterDetailResponse:
    """Return cluster metadata + ordered hydrated members with merge provenance (J-14)."""
    cluster = await session.get(Cluster, cluster_id)
    if cluster is None or cluster.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Cluster not found",
        )

    rep_order = sa.case(
        (Item.id == cluster.representative_item_id, 0),
        else_=1,
    )
    rows = (
        await session.execute(
            sa.select(
                *_item_hydration_columns(),
                Item.cluster_match_reason,
                Item.cluster_match_similarity,
                Item.cluster_matched_at,
            )
            .where(Item.cluster_id == cluster_id)
            .order_by(rep_order.asc(), Item.fetched_at.asc(), Item.id.asc())
            .limit(MAX_CLUSTER_DETAIL_ITEMS)
        )
    ).all()

    member_ids = [row.id for row in rows]
    enr_map, tags_map = await _hydrate_items_enrichments_and_tags(session, member_ids)
    research_map = await load_research_sources_for_items(
        session, member_ids, enrichments_by_item=enr_map
    )
    feedback_map = await load_user_feedback_for_items(session, member_ids)
    members = []
    for row in rows:
        base = _row_to_sync_item_dto(
            row,
            enrichment=enr_map.get(row.id),
            tags=tags_map.get(row.id),
            research_sources=research_map.get(row.id),
            user_feedback=feedback_map.get(row.id),
        )
        members.append(
            ClusterMemberDTO(
                **base.model_dump(),
                cluster_match_reason=row.cluster_match_reason,
                cluster_match_similarity=row.cluster_match_similarity,
                cluster_matched_at=row.cluster_matched_at,
            )
        )

    return ClusterDetailResponse(
        cluster=SyncClusterDTO.model_validate(cluster),
        items=members,
    )
