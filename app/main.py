from pathlib import Path
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, FileResponse

from app.database import init_db
from app.routes.posts import router as posts_router
from app.routes.publishing import router as publishing_router
from app.routes.variants import router as variants_router
from app.services.posts import PostNotFoundError
from fastapi.staticfiles import StaticFiles
from app.routes.health import router as health_router
from app.request_logging import RequestLoggingMiddleware
from app.routes.oauth import router as oauth_router
from app.routes.accounts import router as accounts_router

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(lifespan=lifespan)
app.add_middleware(RequestLoggingMiddleware)
app.include_router(posts_router)
app.include_router(variants_router)
app.include_router(publishing_router)
app.include_router(health_router)
app.include_router(oauth_router)
app.include_router(accounts_router)

@app.exception_handler(PostNotFoundError)
async def handle_missing_post(request: Request, error: PostNotFoundError):
    return JSONResponse(
        status_code=404,
        content={"detail": str(error)},
    )

STATIC_DIR = Path(__file__).resolve().parent / "static"

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/dashboard", include_in_schema=False)
def dashboard():
    return FileResponse(STATIC_DIR / "dashboard.html")