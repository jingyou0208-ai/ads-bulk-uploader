from fastapi import APIRouter

from app.services.rule_engine import rule_engine

router = APIRouter()


@router.get("/")
async def list_rules():
    return rule_engine.get_rules()
