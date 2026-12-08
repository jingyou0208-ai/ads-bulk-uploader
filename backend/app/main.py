import logging
from pathlib import Path

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.config import settings

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(level=settings.LOG_LEVEL)
logger = structlog.get_logger(__name__)

app = FastAPI(
    title="Meta Ads AI Agent",
    version="0.1.0",
    docs_url="/docs" if settings.DEBUG else None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
)

# ── Routers ───────────────────────────────────────────────────────────────────
from app.api.routes import campaigns, ads, adsets, insights, rules  # noqa: E402
from app.api.routes import ai  # noqa: E402
from app.api.routes import bulk_upload  # noqa: E402
from app.api.routes import friday  # noqa: E402

app.include_router(campaigns.router, prefix="/api/campaigns", tags=["campaigns"])
app.include_router(ads.router, prefix="/api/ads", tags=["ads"])
app.include_router(adsets.router, prefix="/api/adsets", tags=["adsets"])
app.include_router(insights.router, prefix="/api/insights", tags=["insights"])
app.include_router(rules.router, prefix="/api/rules", tags=["rules"])
app.include_router(ai.router, prefix="/api/ai", tags=["ai"])
app.include_router(bulk_upload.router, prefix="/api/bulk", tags=["bulk"])
app.include_router(friday.router, prefix="/friday", tags=["friday"])


@app.on_event("startup")
async def _start_sheet_sync() -> None:
    import asyncio
    from app.services import sheet_sync
    asyncio.create_task(sheet_sync.loop())


@app.get("/api/sheet-sync/status")
async def sheet_sync_status() -> dict:
    import json as _json
    from app.services import sheet_sync
    raw = sheet_sync._redis.get(sheet_sync._STATUS_KEY)
    return {"enabled": bool(settings.GSHEET_WEBHOOK_URL), "time": settings.GSHEET_TIME,
            "last_done": sheet_sync._redis.get(sheet_sync._DONE_KEY), "last": _json.loads(raw) if raw else None}


@app.post("/api/sheet-sync/run")
async def sheet_sync_run() -> dict:
    """Send yesterday + the day before now (for testing or a manual refresh)."""
    import asyncio
    from fastapi import HTTPException
    from app.services import sheet_sync
    try:
        return await asyncio.to_thread(sheet_sync.run_once, True) or {"skipped": "another upload is running"}
    except Exception as exc:
        raise HTTPException(502, str(exc))


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


# ── Dashboard ─────────────────────────────────────────────────────────────────
_STATIC = Path(__file__).parent / "static"

if _STATIC.exists():
    app.mount("/static", StaticFiles(directory=_STATIC), name="static")

    @app.get("/", include_in_schema=False)
    async def dashboard():
        return RedirectResponse("/bulk-upload")

    @app.get("/copy-library", include_in_schema=False)
    async def copy_library_page():
        return FileResponse(_STATIC / "copy_library.html", headers={"Cache-Control": "no-store"})

    @app.get("/duplicate", include_in_schema=False)
    @app.get("/bulk-upload", include_in_schema=False)
    async def bulk_upload_page():
        content = (_STATIC / "bulk_upload.html").read_text(encoding="utf-8")
        return HTMLResponse(content=content, headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
        })

