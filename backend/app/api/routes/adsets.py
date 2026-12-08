import asyncio
from fastapi import APIRouter, Query
from app.services.meta_client import meta_client

router = APIRouter()


@router.get("/")
async def list_adsets(
    campaign_id: str | None = Query(None),
    date_preset: str = Query("last_7d"),
):
    return await asyncio.to_thread(
        meta_client.get_adsets, campaign_id=campaign_id, date_preset=date_preset
    )
