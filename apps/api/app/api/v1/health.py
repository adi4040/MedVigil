import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.paradedb_index import bm25_index_status
from app.db.session import get_paradedb

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/health", summary="Service Health Check")
def get_health():
    return {
        "status": "healthy",
        "app_name": settings.APP_NAME,
        "version": settings.APP_VERSION,
    }


@router.get("/ready", summary="Service Readiness Check")
async def get_ready(paradedb: AsyncSession = Depends(get_paradedb)):
    """Verify downstream search dependencies are provisioned."""
    try:
        search_status = await bm25_index_status(paradedb)
    except (SQLAlchemyError, OSError) as exc:
        logger.warning("ParadeDB readiness check failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="ParadeDB BM25 search is unavailable.",
        )

    missing = [name for name, present in search_status.items() if not present]
    if missing:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"ParadeDB BM25 search is not provisioned (missing: {', '.join(missing)}).",
        )

    return {"status": "ready", "search": {"bm25_index": search_status["index"]}}
