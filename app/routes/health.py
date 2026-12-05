import sqlite3

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.database import connect_db

router = APIRouter(tags=["health"])


@router.get("/health")
def health():
    return {"status": "ok"}


@router.get("/ready")
def readiness():
    try:
        with connect_db() as connection:
            connection.execute(
                "SELECT id FROM publish_jobs LIMIT 1"
            ).fetchone()
    except (sqlite3.Error, OSError):
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable"},
        )

    return {"status": "ready"}