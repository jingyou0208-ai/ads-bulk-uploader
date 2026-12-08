import asyncio
from fastapi import APIRouter, Query
from app.services.meta_client import meta_client

router = APIRouter()


@router.get("/")
async def list_campaigns(
    date_preset: str = Query("last_7d"),
    status: list[str] | None = Query(None),
):
    return await asyncio.to_thread(
        meta_client.get_campaigns, status_filter=status, date_preset=date_preset
    )


@router.get("/{campaign_id}")
async def get_campaign(campaign_id: str, date_preset: str = Query("last_7d")):
    return await asyncio.to_thread(meta_client.get_campaign, campaign_id, date_preset=date_preset)
