import asyncio
from fastapi import APIRouter, Query
from app.services.meta_client import meta_client

router = APIRouter()


@router.get("/account")
async def account_insights(date_preset: str = Query("last_7d")):
    return await asyncio.to_thread(meta_client.get_account_insights, date_preset=date_preset)
