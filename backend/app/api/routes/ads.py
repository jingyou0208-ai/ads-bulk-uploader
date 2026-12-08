import asyncio

from fastapi import APIRouter, Query

from app.services.meta_client import meta_client

router = APIRouter()


@router.get("/performance")
async def ads_performance(
    account_id: str | None = Query(None),
    date_preset: str = Query("today"),
):
    """Return ads grouped by GOOD / STABLE / BAD category."""
    return await asyncio.to_thread(
        meta_client.get_ads_performance,
        account_id=account_id,
        date_preset=date_preset,
    )


@router.get("/")
async def list_ads(
    adset_id: str | None = Query(None),
    campaign_id: str | None = Query(None),
    date_preset: str = Query("last_7d"),
):
    return meta_client.get_ads(
        adset_id=adset_id, campaign_id=campaign_id, date_preset=date_preset
    )


@router.get("/{ad_id}")
async def get_ad(ad_id: str, date_preset: str = Query("last_7d")):
    return meta_client.get_ad(ad_id, date_preset=date_preset)
