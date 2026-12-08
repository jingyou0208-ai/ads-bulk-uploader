from fastapi import APIRouter, Query

from app.services.ai_engine import ai_engine

router = APIRouter()


@router.get("/pending")
async def pending_recommendations():
    return list(ai_engine.pending.values())


@router.get("/actions")
async def action_log(limit: int = Query(50, le=200)):
    return ai_engine.get_action_log(limit=limit)
